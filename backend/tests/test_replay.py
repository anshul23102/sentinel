"""Rewinding the last few minutes, and the measurements kept with an incident."""
from datetime import datetime, timedelta, timezone

import pytest

import db
import replay


def _at(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime(replay.FORMAT)


def _log(seconds_ago, latency=50.0, status=200, endpoint="/api/pay"):
    return {"timestamp": _at(seconds_ago), "endpoint": endpoint, "method": "GET", "status_code": status,
            "latency_ms": latency, "error_message": None, "service": "t", "user_id": None, "metadata": {}}


async def _incident(sid, seconds_ago, **more):
    return await db.insert_anomaly(sid, {
        "detected_at": _at(seconds_ago), "anomaly_type": "latency_spike", "severity": "critical",
        "endpoint": "/api/pay", "description": "slow", **more})


@pytest.mark.asyncio
async def test_a_past_moment_shows_what_was_true_then(sid):
    await db.bulk_insert_logs(sid, [_log(s) for s in range(100, 280)] + [_log(s, 500.0, 500) for s in range(5, 100)])
    await _incident(sid, 60)
    history = await replay.snapshots(sid, 5)
    before = min(history, key=lambda h: abs(h["ts"] / 1000 - datetime.now().timestamp() + 150))["data"]["/api/pay"]
    after = history[-1]["data"]["/api/pay"]
    assert before["status"] == "healthy" and before["avg_latency_ms"] == 50 and before["error_rate"] == 0
    assert after["status"] == "critical" and after["avg_latency_ms"] == 500 and after["error_rate"] == 1
    assert [h["ts"] for h in history] == sorted(h["ts"] for h in history)


@pytest.mark.asyncio
async def test_no_requests_means_no_history(sid):
    assert await replay.snapshots(sid) == []


@pytest.mark.asyncio
async def test_an_incident_keeps_its_measurements_after_the_requests_are_pruned(sid):
    await db.bulk_insert_logs(sid, [_log(s, 50.0 if s > 40 else 500.0) for s in range(5, 120)] + [_log(30, endpoint="/api/other")])
    incident = await _incident(sid, 30, started_seconds_ago=10)
    await replay.keep_trace(sid, incident)
    await db.resolve_anomalies(sid, "/api/pay", ["latency_spike"], _at(10))
    await db.prune_old_logs(sid, 0)
    await db.bulk_insert_logs(sid, [_log(12, 60.0)])
    await replay.keep_trace(sid, incident)
    await db.prune_old_logs(sid, 0)
    kept = await replay.trace(sid, incident)
    points = kept["series"]["/api/pay"]
    assert list(kept["series"]) == ["/api/pay"] and kept["complete"]
    assert points[0]["avg_latency"] == 50 and max(p["avg_latency"] for p in points) == 500
    assert [p["second"] for p in points] == sorted(p["second"] for p in points)


@pytest.mark.asyncio
async def test_a_trace_belongs_to_one_session(sid):
    incident = await _incident(sid, 30)
    assert await replay.trace(sid + "-other", incident) is None
