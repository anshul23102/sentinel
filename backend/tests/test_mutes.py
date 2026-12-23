"""Muting holds messages back. It must never lose one."""
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

import db
import main
import mutes
import notify
import session_manager
import state

KEY = "k" * 24


@pytest.fixture
async def sid(monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    monkeypatch.setitem(session_manager.LIVE_KEYS, sid, KEY)
    monkeypatch.setattr(notify, "WEBHOOK_URL", "https://example.test/x")
    yield sid
    await db.delete_session_data(sid)


@pytest.fixture
def sent(monkeypatch):
    messages = []
    monkeypatch.setattr(notify, "send", lambda sid, kind, lines, details: lines and messages.append((kind, [d["endpoint"] for d in details])))
    return messages


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = float(int(state.now()))
    monkeypatch.setattr(state, "now", lambda: Clock.now)
    return Clock


async def _incident(sid, endpoint, **more):
    """As the server does it: flag, store, send."""
    a = {"detected_at": "2026-01-01T00:00:00", "anomaly_type": "error_surge", "severity": "critical", "endpoint": endpoint, "description": "down", **more}
    await mutes.mark(sid, [a])
    a["id"] = await db.insert_anomaly(sid, a)
    notify.alerts(sid, [a])
    return a


async def _recover(sid, endpoint):
    ids = await db.resolve_anomalies(sid, endpoint, ["error_surge"], "2026-01-01T01:00:00")
    notify.resolved(sid, await mutes.announced(sid, [{"endpoint": endpoint, "ids": ids}]))


async def test_only_the_muted_endpoint_is_silent_and_its_incident_is_kept(sid, sent):
    await mutes.start(sid, ["/a"], 60)
    await _incident(sid, "/a")
    await _incident(sid, "/b")
    assert sent == [("alert", ["/b"])]
    assert {a["endpoint"]: a["muted"] for a in await db.get_recent_anomalies(sid)} == {"/a": True, "/b": None}


async def test_a_group_is_silent_only_if_all_of_it_is_muted(sid, sent):
    await mutes.start(sid, ["/a"], 60)
    await _incident(sid, "multiple", affected_endpoints=["/a", "/b"])
    assert sent == [("alert", ["multiple"])]
    await mutes.start(sid, ["/b"], 60)
    await _incident(sid, "multiple", affected_endpoints=["/a", "/b"])
    assert len(sent) == 1


async def test_what_is_still_open_when_the_mute_ends_is_sent_once(sid, sent, clock):
    await _incident(sid, "/a")                    # known before the mute
    await mutes.start(sid, None, 60)
    await _incident(sid, "/b")                    # began during it, still open
    await _incident(sid, "/c")                    # began and ended during it
    await _recover(sid, "/c")
    clock.now += 59 * 60
    assert not await mutes.expire(sid) and sent == [("alert", ["/a"])]
    clock.now += 60
    assert await mutes.expire(sid)
    assert not await mutes.expire(sid)
    assert sent[1:] == [("still_open", ["/b", "/a"])]
    await _recover(sid, "/b")                     # its beginning was told, so its end is too
    assert sent[2:] == [("resolved", ["/b"])]


async def test_a_recovery_is_sent_if_its_incident_was(sid, sent):
    await _incident(sid, "/a")
    await mutes.start(sid, ["/a"], 60)
    await _recover(sid, "/a")
    assert sent == [("alert", ["/a"]), ("resolved", ["/a"])]


async def test_one_mute_ending_does_not_break_another(sid, sent, clock):
    await mutes.start(sid, ["/a"], 10)
    await mutes.start(sid, None, 60)
    await _incident(sid, "/a")
    clock.now += 600
    assert await mutes.expire(sid) and sent == []
    await mutes.end(sid, None)
    assert sent == [("still_open", ["/a"])]


async def test_muting_again_replaces_the_end(sid, clock):
    await mutes.start(sid, ["/a"], 600)
    await mutes.start(sid, ["/a"], 10)
    clock.now += 600
    assert (await mutes.overview(sid))["mutes"] == []


@pytest.fixture
async def client(sid):
    headers = {"X-Session-Id": sid, "X-Session-Key": KEY, "X-Forwarded-For": sid}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test", headers=headers) as c:
        yield c


async def test_the_api(client, sid, monkeypatch):
    async def known(_):
        return ["/a", "/b"]
    monkeypatch.setattr(state, "get_known_endpoints", known)
    r = await client.post("/api/mutes", json={"endpoints": ["/a"], "minutes": 60})
    assert r.status_code == 200 and r.json()["alerts"] and [m["endpoint"] for m in r.json()["mutes"]] == ["/a"]
    assert (await client.post("/api/mutes", json={"minutes": 5})).json()["mutes"][0]["endpoint"] is None
    assert len((await client.get("/api/mutes")).json()["mutes"]) == 2
    assert [m["endpoint"] for m in (await client.post("/api/mutes", json={"minutes": 0})).json()["mutes"]] == ["/a"]
    assert (await client.post("/api/mutes", json={"endpoints": ["/typo"], "minutes": 5})).status_code == 404
    for bad in ({}, {"minutes": -1}, {"minutes": mutes.MAX_MINUTES + 1}, {"minutes": 5, "endpoints": []}):
        assert (await client.post("/api/mutes", json=bad)).status_code == 422
    assert (await client.post("/api/mutes", json={"minutes": 5}, headers={"X-Session-Key": "wrong"})).status_code == 401
    monkeypatch.setattr(notify, "WEBHOOK_URL", "")
    assert (await client.post("/api/mutes", json={"minutes": 5})).status_code == 409
