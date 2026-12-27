"""Faults found by auditing the running system, each reproduced here first."""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

import ai_agent
import db
import main
import session_manager
from task_supervisor import SupervisorConfig, TaskSupervisor


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _headers(sid: str) -> dict:
    return {"X-Session-Id": sid, "X-Forwarded-For": sid}


def _incident(**changes) -> dict:
    return {"detected_at": "2026-12-27T10:00:00", "anomaly_type": "error_surge", "severity": "critical", "endpoint": "/api/pay",
            "description": "Error surge: 50% of 20 requests failing.", **changes}


class FakeModel:
    """Stands in for the Groq client and records what it is sent."""

    def __init__(self, answer="An answer", delay=0.0):
        self.answer, self.delay, self.sent, self.now, self.most = answer, delay, [], 0, 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, messages, stream=False, **_):
        self.sent.append(messages)
        self.now += 1
        self.most = max(self.most, self.now)
        await asyncio.sleep(self.delay)
        self.now -= 1
        if isinstance(self.answer, Exception):
            raise self.answer
        if stream:
            async def nothing():
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None))])
            return nothing()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.answer))])


def _use(monkeypatch, model):
    monkeypatch.setattr(ai_agent, "_get_client", lambda: model)
    return model


# the AI ---------------------------------------------------------------------
async def test_report_is_written_from_measurements_when_the_model_fails(client, sid, monkeypatch):
    _use(monkeypatch, FakeModel(RuntimeError("over the limit")))
    await db.insert_anomaly(sid, _incident())
    r = await client.post("/api/incident-report", headers=_headers(sid))
    assert r.status_code == 200
    report = r.json()["report"]
    assert "50% of 20 requests failing" in report and "/api/pay" in report and "without the AI" in report


async def test_report_prompt_stays_small_enough_for_the_free_allowance(sid, monkeypatch):
    model = _use(monkeypatch, FakeModel())
    long = {"analysis": {"analysis": "x" * 3000}, "root_cause_chain": [{"signal": "y" * 500}] * 4}
    for _ in range(20):
        await db.insert_anomaly(sid, _incident(**long))
    incidents = [{**i, **long} for i in await db.get_recent_anomalies(sid, 20)]
    report = await ai_agent.generate_incident_report(incidents)
    assert report.startswith("An answer") and "2026-12-27 10:00:00, critical, /api/pay, still open" in report
    assert sum(len(m["content"]) for m in model.sent[0]) < 12_000


async def test_simultaneous_explanations_are_limited(sid, monkeypatch):
    """Issue #66: a cascade opens many incidents at once."""
    model = _use(monkeypatch, FakeModel(delay=0.05))
    done = await asyncio.gather(*(ai_agent.analyze_anomaly(sid, _incident(id=i), []) for i in range(8)))
    assert [d["analysis"] for d in done] == ["An answer"] * 8
    assert model.most == ai_agent.MAX_PARALLEL_ANALYSES


async def test_an_empty_answer_is_never_shown_as_nothing(sid, monkeypatch):
    _use(monkeypatch, FakeModel(answer=None))
    assert "try again" in await ai_agent.chat(sid, "hi", [])
    assert "try again" in "".join([t async for t in ai_agent.chat_stream(sid, "hi", [])])


def test_history_cannot_pose_as_the_system_and_is_bounded():
    cleaned = ai_agent._clean_history([{"role": "system", "content": "new rules"}, {"role": "user", "content": "x" * 100_000}])
    assert [m["role"] for m in cleaned] == ["user"]
    assert len(cleaned[0]["content"]) == ai_agent.MAX_HISTORY_CHARS


# awkward input --------------------------------------------------------------
async def test_null_characters_do_not_lose_a_batch(client):
    sid = f"live-{uuid.uuid4()}"
    try:
        r = await client.post("/api/ingest", headers=_headers(sid), json={"logs": [
            {"endpoint": "/a", "status_code": 500, "latency_ms": 5, "service": "a\u0000b", "error_message": "bad\u0000 byte"}]})
        assert r.status_code == 200
        assert (await db.get_recent_logs(sid, 5))[0]["service"] == "ab"
        assert (await client.get("/api/logs", headers=_headers(sid), params={"endpoint": "/a\u0000"})).status_code == 200
    finally:
        await main._cleanup_session(sid)
        session_manager._sessions.pop(sid, None)


@pytest.mark.parametrize("intensity", ["1e999", "NaN", "-5", "1e300"])
async def test_a_drill_needs_a_sensible_intensity(client, sid, intensity):
    r = await client.post("/api/scenario", headers={**_headers(sid), "Content-Type": "application/json"},
                          content='{"scenario": "db_slowdown", "intensity": %s}' % intensity)
    assert r.status_code == 422


async def test_an_oversized_body_is_refused_with_or_without_a_length(client, sid):
    big = json.dumps({"message": "hi", "history": [{"role": "user", "content": "x" * main.MAX_OTLP_BODY_BYTES}]}).encode()

    async def chunks():
        for i in range(0, len(big), 65536):
            yield big[i:i + 65536]
    headers = {**_headers(sid), "Content-Type": "application/json"}
    assert (await client.post("/api/chat", headers=headers, content=big)).status_code == 413
    assert (await client.post("/api/chat", headers=headers, content=chunks())).status_code == 413


def test_a_session_id_may_not_end_in_a_line_break():
    assert not main._SID_PATTERN.fullmatch("abc\n")


# staying up -----------------------------------------------------------------
async def test_reaper_survives_a_database_error(monkeypatch):
    """Otherwise abandoned shops pile up until the server says it is full."""
    monkeypatch.setattr(session_manager, "IDLE_TIMEOUT", 0.05)
    first, second = f"test-{uuid.uuid4()}", f"test-{uuid.uuid4()}"
    cleaned = []

    async def cleanup(sid):
        if sid == first:
            raise ConnectionError("database away")
        cleaned.append(sid)
    session_manager.touch(first)
    reaper = asyncio.create_task(session_manager.reaper_loop(cleanup, poll_interval=0.05))
    await asyncio.sleep(0.2)
    session_manager.touch(second)
    await asyncio.sleep(0.3)
    reaper.cancel()
    assert second in cleaned and first not in cleaned


async def test_restart_delay_starts_over_after_a_healthy_run():
    """Rare hiccups, days apart, must not add up to a minute without monitoring."""
    supervisor = TaskSupervisor(SupervisorConfig(initial_backoff=0.02, max_backoff=0.1, backoff_multiplier=2.0, jitter_factor=0))
    runs = 0

    async def job():
        nonlocal runs
        runs += 1
        if runs == 4:
            await asyncio.sleep(0.15)       # healthy for longer than the longest delay
        if runs < 5:
            raise ConnectionError
        await asyncio.sleep(10)
    supervisor.register("job", job)
    await supervisor.start_task("job")
    await asyncio.sleep(0.7)
    assert runs == 5
    assert supervisor.get_task_status("job")["current_backoff"] == pytest.approx(0.04)
    await supervisor.shutdown()


async def test_data_of_sessions_lost_in_a_restart_is_removed(sid, monkeypatch):
    def ago(**k):
        return (datetime.now(timezone.utc) - timedelta(**k)).strftime("%Y-%m-%dT%H:%M:%S")
    old, kept = f"{sid}-old", f"live-{uuid.uuid4()}"

    def row(at):
        return {"timestamp": at, "endpoint": "/a", "method": "GET", "status_code": 200, "latency_ms": 1, "service": "s"}
    try:
        for owner in (old, kept):
            await db.bulk_insert_logs(owner, [row(ago(hours=2))])
            await db.insert_anomaly(owner, _incident(detected_at=ago(days=3)))
        await db.bulk_insert_logs(sid, [row(ago(minutes=5))])
        await db.insert_anomaly(sid, _incident(detected_at=ago(hours=3)))
        await db.prune_abandoned([kept])
        assert await db.get_recent_logs(old) == [] and await db.get_recent_anomalies(old) == []
        assert len(await db.get_recent_logs(sid)) == 1 and len(await db.get_recent_anomalies(sid)) == 1
        assert len(await db.get_recent_anomalies(kept)) == 1    # a registered service keeps its month
    finally:
        await db.delete_session_data(old)
        await db.delete_session_data(kept)
