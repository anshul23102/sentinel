"""Releases: how they are learned, and when an incident is linked to one."""
import json
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

import anomaly_detector
import calls
import db
import main
import otlp
import releases
import state


@pytest.fixture
def sid():
    return f"live-{uuid.uuid4()}"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = float(int(state.now()))
    monkeypatch.setattr(state, "now", lambda: Clock.now)
    return Clock


async def _traffic(sid, **serving):
    await db.bulk_insert_logs(sid, [{"timestamp": releases._stamp(state.now()), "endpoint": endpoint, "method": "GET", "status_code": 200,
                                     "latency_ms": 20.0, "service": service} for service, endpoint in serving.items()])


async def _versions(sid, *pairs):
    return [r["version"] for r in await releases.notice(sid, set(pairs))]


# learning about releases -------------------------------------------------------
async def test_a_new_version_in_the_traces_is_a_release_but_the_first_one_is_not(sid, clock):
    assert await _versions(sid, ("seats", "1.0"), ("pay", "7")) == []
    assert await _versions(sid, ("seats", "1.0")) == []
    assert await _versions(sid, ("seats", "1.1")) == ["1.1"]
    for _ in range(30):                                      # both answer during a gradual rollout
        clock.now += 30
        assert await _versions(sid, ("seats", "1.0"), ("seats", "1.1")) == []


async def test_going_back_to_an_old_version_is_a_release_too(sid, clock):
    await _versions(sid, ("seats", "1.0"))
    clock.now += 5
    await _versions(sid, ("seats", "1.1"))
    clock.now += releases.RETURN_SECONDS + 60
    await _versions(sid, ("seats", "1.1"))
    assert await _versions(sid, ("seats", "1.0")) == ["1.0"]


async def test_a_quiet_service_that_wakes_up_unchanged_is_no_release(sid, clock):
    await _versions(sid, ("seats", "1.0"))
    clock.now += 5 * releases.RETURN_SECONDS
    assert await _versions(sid, ("seats", "1.0")) == []


async def test_the_release_process_and_the_traces_tell_about_it_once(sid, clock):
    await _versions(sid, ("seats", "1.0"))
    assert (await releases.record(sid, "1.1", "seats"))["version"] == "1.1"
    clock.now += 60
    assert await _versions(sid, ("seats", "1.1")) == []
    assert await releases.record(sid, "1.1", "seats") is None
    assert len(await db.get_releases(sid)) == 1


async def test_a_version_that_is_really_an_instance_id_cannot_flood_the_list(sid, clock):
    for _ in range(40):
        await releases.notice(sid, {("seats", uuid.uuid4().hex)})
    assert len(await db.get_releases(sid)) == releases.MAX_NOTICED_HOUR
    assert await releases.notice(sid, {("seats", "<script>"), ("", "1")}) == []


def test_versions_are_read_from_the_resource():
    def resource(**attrs):
        return {"resource": {"attributes": [{"key": k.replace("_", "."), "value": {"stringValue": v}} for k, v in attrs.items()]}}
    assert otlp.read_versions({"resourceSpans": [resource(service_name="a", service_version="1"), resource(service_name="b"), 7]}) == {("a", "1")}
    assert otlp.read_versions(None) == set() == otlp.read_versions({"resourceSpans": [{"resource": 3}]})


# linking them to incidents -----------------------------------------------------
async def test_only_a_release_that_could_matter_is_linked(sid, clock, monkeypatch):
    async def known(_):
        return [["/book", "/seats"]]
    monkeypatch.setattr(calls, "known", known)
    await _traffic(sid, seats="/seats", book="/book", ads="/ads")
    await releases.record(sid, "3.0", "seats")
    clock.now += 40
    await releases.record(sid, "9.9", "ads")                 # later, but nothing here needs it
    began = clock.now + 10
    own = await releases.suspect(sid, "/seats", began)
    assert (own["service"], own["version"], own["seconds_before"]) == ("seats", "3.0", 50)
    assert (await releases.suspect(sid, "/book", began))["service"] == "seats"      # it relies on seats
    assert (await releases.suspect(sid, "/ads", began))["service"] == "ads"
    assert await releases.suspect(sid, "/other", began) is None
    assert await releases.suspect(sid, "/seats", began + releases.LOOKBACK_SECONDS) is None
    assert await releases.suspect(sid, "/seats", began - 50 - releases.SLACK_SECONDS - 1) is None   # it came after
    await releases.record(sid, "all-1")
    assert (await releases.suspect(sid, "/other", began))["service"] is None


@pytest.mark.parametrize("seconds, words", [(0, "about when"), (40, "40s before"), (600, "10 min before")])
def test_the_link_is_said_in_words(seconds, words):
    assert releases.describe({"service": "seats", "version": "3.0", "seconds_before": seconds}) == f"Version 3.0 of seats was released {words} it began."


async def test_an_incident_carries_its_release_and_keeps_it(sid, clock):
    await _traffic(sid, seats="/seats")

    async def tick(latency):
        clock.now += 1
        return await anomaly_detector.process_log_batch(sid, [{"endpoint": "/seats", "latency_ms": latency + i % 7, "status_code": 200} for i in range(12)])
    for _ in range(90):
        assert await tick(20.0) == []
    await releases.record(sid, "3.0", "seats")
    clock.now += 5
    found = []
    while not found:
        found = await tick(400.0)
    assert found[0]["release"]["version"] == "3.0" and "Version 3.0 of seats was released" in found[0]["description"]
    await db.insert_anomaly(sid, found[0])
    assert (await db.get_recent_anomalies(sid))[0]["release"] == found[0]["release"]


# the outside -------------------------------------------------------------------
@pytest.fixture
async def client(sid):
    headers = {"X-Session-Id": sid, "X-Forwarded-For": sid}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test", headers=headers) as c:
        yield c


async def test_reporting_a_release(client, sid):
    await _traffic(sid, seats="/seats")
    r = (await client.post("/api/releases", json={"service": "seats", "version": "v3.0.1+build.7"})).json()
    assert r["recorded"] and r["endpoints"] == ["/seats"]
    assert not (await client.post("/api/releases", json={"service": "seats", "version": "v3.0.1+build.7"})).json()["recorded"]
    assert (await client.post("/api/releases", json={"service": "typo", "version": "1"})).json()["endpoints"] == []
    assert [x["service"] for x in (await client.get("/api/releases")).json()] == ["typo", "seats"]
    for bad in ({}, {"version": ""}, {"version": "<b>"}, {"version": "x" * 101}, {"version": "1", "service": "a\nb"}):
        assert (await client.post("/api/releases", json=bad)).status_code == 422
    await db.delete_session_data(sid)
    assert await db.get_releases(sid) == []


async def test_the_bad_release_drill_releases_something(client):
    demo = {"X-Session-Id": f"demo-{uuid.uuid4()}"}
    for _ in range(2):
        assert (await client.post("/api/scenario", headers=demo, json={"scenario": "bad_release"})).status_code == 200
    out = (await client.get("/api/releases", headers=demo)).json()
    assert [(r["service"], r["version"]) for r in out] == [("cart-service", "2.2.0"), ("cart-service", "2.1.0")]
    await db.delete_session_data(demo["X-Session-Id"])


async def test_the_export_stays_one_line_per_incident(client, sid):
    await db.insert_anomaly(sid, {"detected_at": "2026-01-01T00:00:00", "anomaly_type": "error_surge", "severity": "warning", "endpoint": "/seats",
                                  "description": "d", "release": {"service": "seats", "version": "3.0", "released_at": "x", "seconds_before": 4}})
    text = (await client.get("/api/incidents/export?format=csv")).text
    assert "seats 3.0" in text and json.dumps("seconds_before") not in text
