import pytest
import state


async def _push(sid, endpoint, latencies, at, status=200):
    await state.push_batch(sid, at, {endpoint: [(v, status) for v in latencies]}, {endpoint: [1.0, 0.0, 1.0]}, int(at // 15))


@pytest.mark.asyncio
async def test_window_is_time_bounded_not_count_bounded(sid, monkeypatch):
    base = 1_000_000.0
    for i in range(10):
        await _push(sid, "/api/test", [float(10 * i + k) for k in range(10)], base + i * 0.5)
    monkeypatch.setattr(state, "now", lambda: base + 5.0)
    latencies, statuses = (await state.get_windows(sid, ["/api/test"]))["/api/test"]
    assert sorted(latencies) == [float(v) for v in range(100)] and statuses == [200.0] * 100

    later = base + 70.0
    await _push(sid, "/api/test", [999.0], later)
    monkeypatch.setattr(state, "now", lambda: later)
    assert (await state.get_windows(sid, ["/api/test"]))["/api/test"][0] == [999.0]


@pytest.mark.asyncio
async def test_a_quiet_endpoint_does_not_show_stale_samples(sid, monkeypatch):
    await _push(sid, "/api/test", [5.0], 1_000_000.0)
    monkeypatch.setattr(state, "now", lambda: 1_000_061.0)
    assert await state.get_windows(sid, ["/api/test"]) == {"/api/test": ([], [])}


@pytest.mark.asyncio
async def test_equal_values_in_one_tick_are_all_kept(sid, monkeypatch):
    monkeypatch.setattr(state, "now", lambda: 1_000_000.0)
    await _push(sid, "/api/test", [70.0] * 25, 1_000_000.0)
    assert len((await state.get_windows(sid, ["/api/test"]))["/api/test"][0]) == 25


@pytest.mark.asyncio
async def test_known_endpoints_tracked_per_session(sid):
    await _push(sid, "/api/a", [1.0], 1_000_000.0)
    await _push(sid, "/api/b", [1.0], 1_000_000.0)
    assert set(await state.get_known_endpoints(sid)) == {"/api/a", "/api/b"}
    assert await state.get_known_endpoints(sid + "-other") == []


@pytest.mark.asyncio
async def test_buckets_add_up_and_missing_ones_read_as_zero(sid):
    await _push(sid, "/api/a", [10.0, 20.0], 1_500.0)
    await _push(sid, "/api/a", [30.0], 1_501.0, status=500)
    got = await state.get_buckets(sid, 100, ["/api/a", "/api/silent"])
    assert got["/api/a"] == {"latency": 60.0, "errors": 1.0, "requests": 3.0}
    assert got["/api/silent"]["requests"] == 0.0


@pytest.mark.asyncio
async def test_only_one_worker_holds_a_lease_and_it_can_be_taken_over(sid, monkeypatch):
    monkeypatch.setattr(state, "WORKER_ID", "worker-a")
    assert await state.hold_lease(sid, "job") and await state.hold_lease(sid, "job")
    monkeypatch.setattr(state, "WORKER_ID", "worker-b")
    assert not await state.hold_lease(sid, "job")
    await state.get_client().delete(state._k(sid, "lease", "job"))   # worker-a died, its lease ran out
    assert await state.hold_lease(sid, "job")


@pytest.mark.asyncio
async def test_a_claim_is_granted_once(sid):
    assert await state.claim(sid, "bucket:7")
    assert not await state.claim(sid, "bucket:7")


@pytest.mark.asyncio
async def test_active_anomaly_lifecycle(sid):
    assert await state.get_active_anomaly(sid, "test_key") is None
    await state.set_active_anomaly(sid, "test_key", {"severity": "critical"})
    got = await state.get_active_anomaly(sid, "test_key")
    assert got == {"severity": "critical"}
    await state.clear_active_anomaly(sid, "test_key")
    assert await state.get_active_anomaly(sid, "test_key") is None


@pytest.mark.asyncio
async def test_scenario_round_trip(sid):
    default = await state.get_scenario(sid)
    assert default["current"] == "normal"  # honest default before anything is set

    await state.set_scenario(sid, "db_slowdown", 1.5, 1234.5)
    got = await state.get_scenario(sid)
    assert got == {"current": "db_slowdown", "intensity": 1.5, "start_time": 1234.5}


@pytest.mark.asyncio
async def test_scenario_isolated_between_sessions(sid):
    other = sid + "-other"
    await state.set_scenario(sid, "memory_leak", 1.0, 0.0)
    other_scenario = await state.get_scenario(other)
    assert other_scenario["current"] == "normal"  # unaffected by sid's change
