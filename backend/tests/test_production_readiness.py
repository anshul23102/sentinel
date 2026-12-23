"""What a real deployment needs: private sessions, memory that survives a
restart, alerts that leave the dashboard, and standard telemetry."""
import asyncio
import gzip
import json
import uuid

import httpx
import pytest
from starlette.testclient import TestClient

import anomaly_detector
import coverage
import db
import main
import notify
import otlp
import session_manager
import state
from request_detector import RequestDetector

KEY = "k" * 24


@pytest.fixture
async def client():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def live(monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    monkeypatch.setitem(session_manager.LIVE_KEYS, sid, KEY)
    yield sid
    await main._cleanup_session(sid)
    session_manager._sessions.pop(sid, None)
    await db.delete_session_data(sid)
    c = state.get_client()
    if keys := await c.keys(f"sentinel:{sid}:*"):
        await c.delete(*keys)


def _headers(sid, key=KEY):
    return {"X-Session-Id": sid, "X-Forwarded-For": sid, **({"X-Session-Key": key} if key else {})}


def _learned(ticks=300, rps=8):
    detector = RequestDetector()
    at = state.now() - ticks
    for i in range(ticks):
        detector.update(at + i, [70.0 + (i * 7 + k * 13) % 40 for k in range(rps)], 0)
    return detector.to_state()


# private sessions ------------------------------------------------------------
@pytest.mark.parametrize("key", [None, "", "wrong", KEY + "x", "é"])
async def test_a_registered_session_refuses_everyone_without_its_key(client, live, key):
    headers = {k: v.encode() for k, v in _headers(live, key).items()}
    for method, path in (("GET", "/api/health"), ("GET", "/api/logs"), ("GET", "/api/coverage"), ("POST", "/api/ingest"), ("POST", "/v1/traces")):
        assert (await client.request(method, path, headers=headers)).status_code == 401
    assert (await client.get("/api/health", headers=_headers(live))).status_code == 200


def test_a_registered_socket_needs_the_key(monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    monkeypatch.setitem(session_manager.LIVE_KEYS, sid, KEY)
    from starlette.websockets import WebSocketDisconnect
    ws = TestClient(main.app)
    for protocols in ([], ["sentinel", "key.wrong"]):
        with pytest.raises(WebSocketDisconnect) as refused, ws.websocket_connect(f"/ws?session={sid}", subprotocols=protocols):
            pass
        assert refused.value.code == 4401


@pytest.mark.parametrize("raw", ["shop:" + KEY, "live-shop:short", "live-shop", "live-shop:" + KEY + ",oops"])
def test_a_mistyped_key_list_stops_the_server(raw):
    with pytest.raises(ValueError):
        session_manager._parse_live_keys(raw)


async def test_a_registered_session_is_watched_even_when_nobody_looks(live, monkeypatch):
    monkeypatch.setattr(session_manager, "IDLE_TIMEOUT", 0.05)
    session_manager.touch(live)
    cleaned = []

    async def cleanup(sid):
        cleaned.append(sid)

    reaper = asyncio.create_task(session_manager.reaper_loop(cleanup, poll_interval=0.05))
    await asyncio.sleep(0.3)
    reaper.cancel()
    assert live not in cleaned and session_manager.session_exists(live)


# memory ----------------------------------------------------------------------
async def test_what_was_learned_survives_losing_redis(live):
    model = _learned()
    await state.save_models(live, "requests", {"/api/pay": model})
    await state.restore_endpoints(live, ["/api/pay"])
    await anomaly_detector.save_learned(live)
    c = state.get_client()
    await c.delete(*await c.keys(f"sentinel:{live}:*"))
    assert await anomaly_detector.restore_learned(live) == 1
    assert (await state.load_models(live, "requests", ["/api/pay"]))["/api/pay"] == model
    assert await anomaly_detector.restore_learned(live) == 0     # nothing lost, nothing overwritten


async def test_time_nobody_was_watching_is_not_called_an_outage(live, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(state, "now", lambda: clock[0])
    model = anomaly_detector.MetricDetector(1440, counts=True, min_change=0.4)
    for i in range(200):
        model.update(i, 100)
    await state.save_models(live, "traffic", {"/api/pay": model.to_state()})
    await state.restore_endpoints(live, ["/api/pay"])

    async def ignore(_):
        pass

    since, found = clock[0], []
    for _ in range(2):
        found += await anomaly_detector.run_anomaly_scan(live, ignore, since)
        clock[0] += 30
    assert found == []
    for _ in range(6):
        clock[0] += 60
        found += await anomaly_detector.run_anomaly_scan(live, ignore, since)
    assert [a["anomaly_type"] for a in found] == ["traffic_drop"]


# coverage --------------------------------------------------------------------
async def test_coverage_is_reported_and_questions_are_answered(client, live):
    await state.save_models(live, "requests", {"/api/pay": _learned()})
    await state.restore_endpoints(live, ["/api/pay"])
    assert await coverage.refresh(live) is None
    body = (await client.get("/api/coverage", headers=_headers(live))).json()
    row = body["endpoints"][0]
    assert row["endpoint"] == "/api/pay" and row["status"] in ("covered", "blind")
    assert row["smallest"]["slowdown"]["size"] <= 3
    ask = {"endpoint": "/api/pay", "fault": "slowdown", "size": 6}
    answer = (await client.post("/api/rehearse", headers=_headers(live), json=ask)).json()
    assert answer["caught"] is True and answer["seconds"] < 60
    for bad in ({**ask, "endpoint": "/nope"}, {**ask, "size": 1e9}, {**ask, "fault": "fire"}):
        assert (await client.post("/api/rehearse", headers=_headers(live), json=bad)).status_code in (404, 422)
    assert await db.get_recent_anomalies(live) == []       # rehearsing raises nothing


async def test_losing_coverage_is_noticed_once(live):
    quiet = RequestDetector()
    for i in range(80):
        quiet.update(state.now() - 1600 + i * 20, [70.0 + i % 9], 0)
    await state.save_models(live, "requests", {"/api/pay": quiet.to_state()})
    await state.save_models(live, "coverage", {"/api/pay": {"status": "covered", "settled": "covered", "at": 0, "since": 0}})
    await state.restore_endpoints(live, ["/api/pay"])
    lost = await coverage.refresh(live)
    assert lost["endpoint"] == "/api/pay" and "requests a minute" in coverage.describe_gaps(lost)
    assert await coverage.refresh(live) is None


# alerts ----------------------------------------------------------------------
class Hook:
    def __init__(self, *codes):
        self.codes, self.got = list(codes), []

    def __call__(self, request):
        self.got.append(request)
        return httpx.Response(self.codes.pop(0))


@pytest.fixture
def hook(monkeypatch):
    def install(*codes):
        found, real = Hook(*codes), httpx.AsyncClient
        monkeypatch.setattr(notify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(found), **kw))
        return found
    return install


@pytest.mark.parametrize("codes,delivered,calls", [((200,), True, 1), ((500, 429, 200), True, 3), ((404,), False, 1), ((500,) * 4, False, 4)])
async def test_delivery_retries_what_can_succeed(hook, codes, delivered, calls):
    found = hook(*codes)
    assert await notify._deliver("https://example.test/x", b"{}", {}, pause=0) is delivered
    assert len(found.got) == calls


async def test_only_registered_sessions_send(live, hook, monkeypatch):
    found = hook(200, 200)
    monkeypatch.setattr(notify, "WEBHOOK_URL", "https://example.test/x")
    alert = {"severity": "critical", "endpoint": "/api/pay", "description": "down"}
    notify.alerts("some-visitor", [alert])
    notify.alerts(live, [alert])
    await asyncio.gather(*notify._tasks)
    assert len(found.got) == 1 and "/api/pay: down" in json.loads(found.got[0].content)["text"]


def test_messages_fit_the_receiver_and_cannot_mention_people(monkeypatch):
    monkeypatch.setattr(notify, "WEBHOOK_SECRET", "s")
    raw, headers = notify._request("https://hooks.slack.com/a", "live-a", "alert", ["<!channel> @here"], [])
    assert set(json.loads(raw)) == {"text"} and "<!channel>" not in raw.decode() and "@here" not in json.loads(raw)["text"]
    assert headers["X-Sentinel-Signature"].startswith("sha256=")
    assert json.loads(notify._request("https://discord.com/a", "live-a", "alert", ["@everyone"], [])[0])["allowed_mentions"] == {"parse": []}


@pytest.mark.parametrize("url", ["ftp://x.test", "http://x.test/hook", "nonsense"])
def test_an_unsafe_webhook_address_stops_the_server(url):
    with pytest.raises(ValueError):
        notify._checked(url)


# OpenTelemetry ---------------------------------------------------------------
def _span(route="/api/users/{id}", status=200, ms=25, kind=2, **extra):
    attributes = [{"key": "http.request.method", "value": {"stringValue": "GET"}},
                  {"key": "http.response.status_code", "value": {"intValue": str(status)}}]
    if route:
        attributes.append({"key": "http.route", "value": {"stringValue": route}})
    start = 1_800_000_000_000_000_000
    return {"kind": kind, "startTimeUnixNano": str(start), "endTimeUnixNano": str(start + ms * 1_000_000), "attributes": attributes, **extra}


def _trace(*spans):
    return {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "users"}}]},
                               "scopeSpans": [{"spans": list(spans)}]}]}


@pytest.mark.parametrize("compress", [False, True])
async def test_traces_become_monitored_requests(client, live, compress):
    body = json.dumps(_trace(_span(), _span("/items/<int:id>", 503), _span(kind=3), _span(route=None))).encode()
    headers = {**_headers(live), "Content-Type": "application/json", **({"Content-Encoding": "gzip"} if compress else {})}
    r = await client.post("/v1/traces", headers=headers, content=gzip.compress(body) if compress else body)
    assert r.status_code == 200 and r.json()["partialSuccess"]["rejectedSpans"] == "1"
    rows = await db.get_recent_logs(live)
    assert {(x["endpoint"], x["status_code"], x["latency_ms"], x["service"]) for x in rows} == {
        ("/api/users/{id}", 200, 25.0, "users"), ("/items/{id}", 503, 25.0, "users")}


async def test_a_compression_bomb_and_other_formats_are_refused(client, live):
    headers = {**_headers(live), "Content-Type": "application/json", "Content-Encoding": "gzip"}
    assert (await client.post("/v1/traces", headers=headers, content=gzip.compress(b" " * 50_000_000))).status_code == 413
    assert (await client.post("/v1/traces", headers=headers, content=b"junk")).status_code == 400
    assert (await client.post("/v1/traces", headers={**_headers(live), "Content-Type": "application/x-protobuf"}, content=b"x")).status_code == 415
    assert (await client.post("/v1/traces", headers={"X-Session-Id": "demo-1", "X-Forwarded-For": live}, content=b"{}")).status_code == 409


@pytest.mark.parametrize("junk", [None, [], 5, {"resourceSpans": 1}, {"resourceSpans": [{"scopeSpans": [{"spans": [{"kind": 2}, 7]}]}]},
                                  _trace(_span(status="x")), _trace(_span(ms=-5)), {"resourceSpans": [{"resource": 3, "scopeSpans": [4]}]}])
def test_malformed_traces_never_crash(junk):
    assert otlp.read_traces(junk)[0] == []
