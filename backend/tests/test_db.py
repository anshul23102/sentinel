import pytest
import db


def _log(endpoint="/api/test", status=200, latency=72.0, ts="2026-01-01T00:00:00"):
    return {
        "timestamp": ts, "endpoint": endpoint, "method": "GET",
        "status_code": status, "latency_ms": latency,
        "error_message": None, "service": "test-service", "user_id": "u1",
        "metadata": {},
    }


@pytest.mark.asyncio
async def test_logs_are_scoped_by_session(sid):
    other = sid + "-other"
    await db.bulk_insert_logs(sid, [_log()])
    await db.bulk_insert_logs(other, [_log(), _log()])

    assert len(await db.get_recent_logs(sid, limit=100)) == 1
    assert len(await db.get_recent_logs(other, limit=100)) == 2

    await db.delete_session_data(other)


@pytest.mark.asyncio
async def test_anomalies_are_scoped_by_session(sid):
    other = sid + "-other"
    anomaly = {
        "detected_at": "2026-01-01T00:00:00", "anomaly_type": "latency_spike",
        "severity": "warning", "endpoint": "/api/test", "description": "test",
        "root_cause_chain": [], "suggested_fix": "",
    }
    await db.insert_anomaly(sid, anomaly)
    assert len(await db.get_recent_anomalies(sid, limit=10)) == 1
    assert len(await db.get_recent_anomalies(other, limit=10)) == 0


@pytest.mark.asyncio
async def test_endpoint_stats_aggregate_correctly(sid):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    await db.bulk_insert_logs(sid, [
        _log(status=200, latency=100.0, ts=now),
        _log(status=200, latency=200.0, ts=now),
        _log(status=500, latency=300.0, ts=now),
    ])
    stats = await db.get_endpoint_stats(sid, minutes=5)
    assert len(stats) == 1
    s = stats[0]
    assert s["total_requests"] == 3
    assert s["error_5xx"] == 1
    assert s["avg_latency"] == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_prune_old_logs_only_affects_the_given_session(sid):
    other = sid + "-other"
    old_ts = "2020-01-01T00:00:00"
    await db.bulk_insert_logs(sid, [_log(ts=old_ts)])
    await db.bulk_insert_logs(other, [_log(ts=old_ts)])

    await db.prune_old_logs(sid, minutes=15)

    assert await db.get_recent_logs(sid, limit=10) == []
    assert len(await db.get_recent_logs(other, limit=10)) == 1  # untouched
    await db.delete_session_data(other)


@pytest.mark.asyncio
async def test_seasonal_buckets_upsert_read_and_prune(sid):
    await db.upsert_seasonal_buckets(sid, 1, [("/api/test", 100.0, 0.01, 30.0)])
    await db.upsert_seasonal_buckets(sid, 1, [("/api/test", 150.0, 0.02, 25.0)])  # same bucket, overwritten
    await db.upsert_seasonal_buckets(sid, 2, [("/api/test", 90.0, 0.0, 40.0)])
    assert await db.get_traffic_history(sid, "/api/test", 10) == [(1, 25.0), (2, 40.0)]
    await db.prune_old_buckets(sid, 2)
    assert await db.get_traffic_history(sid, "/api/test", 10) == [(2, 40.0)]


@pytest.mark.asyncio
async def test_resolving_marks_only_open_incidents_of_that_endpoint_and_type(sid):
    def anomaly(kind, endpoint="/api/a"):
        return {"detected_at": "2026-01-01T00:00:00", "anomaly_type": kind, "severity": "warning",
                "endpoint": endpoint, "description": "test"}
    hit = await db.insert_anomaly(sid, anomaly("latency_spike"))
    await db.insert_anomaly(sid, anomaly("traffic_drop"))
    await db.insert_anomaly(sid, anomaly("latency_spike", "/api/b"))
    assert await db.resolve_anomalies(sid, "/api/a", ["latency_spike"], "2026-01-01T00:05:00") == [hit]
    assert await db.resolve_anomalies(sid, "/api/a", ["latency_spike"], "2026-01-01T00:09:00") == []
    ended = {a["id"]: a["resolved_at"] for a in await db.get_recent_anomalies(sid)}
    assert ended[hit] == "2026-01-01T00:05:00" and list(ended.values()).count(None) == 2


@pytest.mark.asyncio
async def test_delete_session_data_removes_everything(sid):
    await db.bulk_insert_logs(sid, [_log()])
    anomaly = {
        "detected_at": "2026-01-01T00:00:00", "anomaly_type": "latency_spike",
        "severity": "warning", "endpoint": "/api/test", "description": "test",
        "root_cause_chain": [], "suggested_fix": "",
    }
    await db.insert_anomaly(sid, anomaly)
    await db.upsert_seasonal_buckets(sid, 1, [("/api/test", 100.0, 0.01, 30.0)])

    await db.delete_session_data(sid)

    assert await db.get_recent_logs(sid, limit=10) == []
    assert await db.get_recent_anomalies(sid, limit=10) == []
    assert await db.get_traffic_history(sid, "/api/test", 10) == []


@pytest.mark.asyncio
async def test_negative_log_limit_is_clamped_not_unlimited(sid):
    await db.bulk_insert_logs(sid, [_log() for _ in range(5)])
    rows = await db.get_recent_logs(sid, limit=-1)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_huge_log_limit_is_capped_at_max_row_limit(sid):
    await db.bulk_insert_logs(sid, [_log() for _ in range(5)])
    rows = await db.get_recent_logs(sid, limit=10_000_000)
    assert len(rows) == 5
    assert db.MAX_ROW_LIMIT == 1000


@pytest.mark.asyncio
async def test_negative_anomaly_limit_is_clamped(sid):
    rows = await db.get_recent_anomalies(sid, limit=-1)
    assert rows == []


@pytest.mark.asyncio
async def test_negative_minutes_still_returns_data_for_endpoint_stats(sid):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    await db.bulk_insert_logs(sid, [_log(ts=now)])
    stats = await db.get_endpoint_stats(sid, minutes=-5)
    assert stats, "negative minutes should be clamped, not silently return empty"
    assert stats[0]["total_requests"] == 1


@pytest.mark.asyncio
async def test_timeseries_negative_minutes_is_clamped(sid):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    await db.bulk_insert_logs(sid, [_log(ts=now)])
    series = await db.get_timeseries(sid, minutes=-10)
    assert series, "negative minutes should be clamped for timeseries too"
    assert db.MAX_WINDOW_MINUTES == 1440


@pytest.mark.asyncio
async def test_prune_old_anomalies_only_affects_the_given_session(sid):
    other = sid + "-other"
    old_anomaly = {
        "detected_at": "2020-01-01T00:00:00", "anomaly_type": "latency_spike",
        "severity": "warning", "endpoint": "/api/test", "description": "test",
        "root_cause_chain": [], "suggested_fix": "",
    }
    await db.insert_anomaly(sid, old_anomaly)
    await db.insert_anomaly(other, old_anomaly)

    await db.prune_old_anomalies(sid, minutes=15)

    assert await db.get_recent_anomalies(sid, limit=10) == []
    assert len(await db.get_recent_anomalies(other, limit=10)) == 1  # untouched
    await db.delete_session_data(other)


@pytest.mark.asyncio
async def test_an_incident_keeps_its_details_and_explanation(sid):
    anomaly_id = await db.insert_anomaly(sid, {
        "detected_at": "2026-01-01T00:00:00", "anomaly_type": "cascade_failure",
        "severity": "critical", "endpoint": "multiple", "description": "test",
        "origin": "/api/db", "affected_endpoints": ["/api/db", "/api/front"],
    })
    assert (await db.get_recent_anomalies(sid))[0]["analysis"] is None
    await db.save_analysis(sid, anomaly_id, {"analysis": "It was the database."})
    stored = (await db.get_recent_anomalies(sid))[0]
    assert stored["origin"] == "/api/db" and stored["affected_endpoints"] == ["/api/db", "/api/front"]
    assert stored["analysis"]["analysis"] == "It was the database."
    await db.insert_anomaly(sid, {
        "detected_at": "2026-01-01T00:00:01", "anomaly_type": "latency_spike",
        "severity": "warning", "endpoint": "/api/db", "description": "test",
    })
    plain, cascade = await db.get_recent_anomalies(sid)
    assert plain.keys() == cascade.keys()
