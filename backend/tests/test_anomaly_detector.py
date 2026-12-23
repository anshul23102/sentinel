"""The production path end to end, against real Postgres and Redis, on a
simulated clock. The statistics themselves are tested in
test_request_detector.py and test_metric_detector.py."""
import random

import pytest

import anomaly_detector
import db
import log_generator
import state
from anomaly_detector import (
    _error_rate, _multivariate_anomaly, get_health_snapshot, process_log_batch, rank_origins, run_anomaly_scan,
)


class World:
    """A session whose clock only moves when a tick is sent."""

    def __init__(self, sid, monkeypatch):
        self.sid, self.now, self.rng = sid, 1_800_000_000.0, random.Random(7)
        self.resolved, self.messages = [], []
        monkeypatch.setattr(state, "now", lambda: self.now)

    async def run(self, seconds, endpoints, scan_every=0):
        """`endpoints` maps endpoint -> (median ms, error rate, status, requests)."""
        found = []
        for i in range(seconds):
            logs = [{"endpoint": ep, "latency_ms": ms * self.rng.lognormvariate(0, 0.3),
                     "status_code": status if self.rng.random() < rate else 200}
                    for ep, (ms, rate, status, n) in endpoints.items() for _ in range(n)]
            found += await process_log_batch(self.sid, logs, self.resolved)
            if scan_every and i % scan_every == 0:
                found += await run_anomaly_scan(self.sid, self._collect)
            self.now += 1
        return found

    async def _collect(self, message):
        self.messages.append(message)


@pytest.fixture
def world(sid, monkeypatch):
    return World(sid, monkeypatch)


HEALTHY = (40.0, 0.0, 500, 10)


def test_error_rate_counts_4xx_and_5xx():
    assert _error_rate([200, 200, 404, 500, 200]) == pytest.approx(0.4)
    assert _error_rate([]) == 0.0


def test_multivariate_evidence_flags_a_joint_deviation_and_needs_history():
    assert _multivariate_anomaly([[70, 0.01, 30]] * 5) == (0.0, 0.0)
    score, confidence = _multivariate_anomaly([[72 + i % 3, 0.01, 30] for i in range(30)] + [[400, 0.2, 30]])
    assert score > 0 and confidence > 0.8


@pytest.mark.asyncio
async def test_healthy_traffic_raises_nothing(world):
    assert await world.run(150, {"/api/products": HEALTHY}) == []


@pytest.mark.asyncio
async def test_a_fast_endpoint_slowing_to_120ms_is_an_incident_with_its_own_numbers(world):
    await world.run(80, {"/api/orders": HEALTHY})
    found = await world.run(15, {"/api/orders": (160.0, 0.0, 500, 10)})
    assert [a["anomaly_type"] for a in found] == ["latency_spike"]
    alert = found[0]
    assert alert["baseline_p95"] < 100 < alert["p95_latency"]
    assert alert["root_cause_chain"][0]["component"] == "Latency"
    assert [s["step"] for s in alert["root_cause_chain"]] == list(range(1, len(alert["root_cause_chain"]) + 1))
    assert all(0.0 <= s["confidence"] <= 1.0 for s in alert["root_cause_chain"])


@pytest.mark.asyncio
async def test_incident_is_resolved_and_a_second_one_is_reported(world, sid):
    """Regression: the first alert used to stay active for 30 minutes and hide
    every later failure of the same endpoint."""
    bad = {"/api/orders": (500.0, 0.3, 503, 10)}
    await world.run(80, {"/api/orders": HEALTHY})
    first = await world.run(20, bad)
    for a in first:
        await db.insert_anomaly(sid, a)
    assert {a["anomaly_type"] for a in first} == {"latency_spike", "error_surge"}
    assert world.resolved == []

    await world.run(90, {"/api/orders": HEALTHY})
    assert [r["endpoint"] for r in world.resolved] == ["/api/orders"]
    assert len(world.resolved[0]["ids"]) == 2 and world.resolved[0]["lasted_seconds"] >= 20
    assert all(a["resolved_at"] for a in await db.get_recent_anomalies(sid))

    assert await world.run(20, bad)


@pytest.mark.asyncio
async def test_a_service_already_failing_at_startup_is_reported(world):
    found = await world.run(3, {"/api/orders": (40.0, 0.7, 503, 10)})
    assert [a["anomaly_type"] for a in found] == ["error_surge"]
    assert "fixed 15% limit" in found[0]["description"]


@pytest.mark.asyncio
async def test_a_login_route_that_answers_401_a_lot_is_healthy(world, sid):
    assert await world.run(150, {"/api/login": (40.0, 0.3, 401, 10)}) == []
    assert (await get_health_snapshot(sid))["/api/login"]["status"] == "healthy"


@pytest.mark.asyncio
async def test_health_is_relative_to_each_endpoints_own_normal(world, sid):
    slow_but_normal, fast = (900.0, 0.0, 500, 10), (10.0, 0.0, 500, 10)
    broken = (10.0, 1.0, 500, 10)
    await world.run(5, {"/api/export": slow_but_normal, "/api/ping": fast, "/api/broken": broken})
    early = await get_health_snapshot(sid)
    # Nobody knows yet whether 900 ms is slow here, but failing is failing.
    assert early["/api/export"]["learning"] and early["/api/export"]["status"] == "healthy"
    assert early["/api/broken"]["learning"] and early["/api/broken"]["status"] == "critical"

    await world.run(80, {"/api/export": slow_but_normal, "/api/ping": fast})
    known = await get_health_snapshot(sid)
    assert known["/api/export"]["status"] == "healthy" and known["/api/export"]["normal_p50_ms"] == pytest.approx(900, rel=0.1)

    await world.run(15, {"/api/export": slow_but_normal, "/api/ping": (90.0, 0.0, 500, 10)})
    now = await get_health_snapshot(sid)
    assert now["/api/ping"]["status"] == "degraded" and now["/api/ping"]["incident_seconds"] > 0
    assert now["/api/export"]["status"] == "healthy"


@pytest.mark.asyncio
async def test_health_error_rate_and_isolation_between_sessions(world, sid):
    logs = [{"endpoint": "/api/search", "latency_ms": 80.0, "status_code": 200 if i < 20 else 500} for i in range(25)]
    await process_log_batch(sid, logs)
    assert (await get_health_snapshot(sid))["/api/search"]["error_rate"] == pytest.approx(0.2)
    assert await get_health_snapshot(sid + "-other") == {}


def test_origin_is_the_largest_relative_change_not_the_slowest_endpoint():
    def incident(p95, normal, errors=0.0):
        return {"p95": p95, "baseline_p95": normal, "error_rate": errors, "baseline_error_rate": 0.0}
    ranked = rank_origins({"/frontend": incident(2000, 400), "/db-api": incident(900, 30), "/cart": incident(300, 100)})
    assert [ep for ep, *_ in ranked] == ["/db-api", "/frontend", "/cart"]
    ranked = rank_origins({"/slow": incident(200, 100), "/failing": incident(30, 30, errors=0.9)})
    assert ranked[0][0] == "/failing"


def _trouble(p95, normal, errors=0.0):
    return {"p95": p95, "baseline_p95": normal, "error_rate": errors, "baseline_error_rate": 0.0}


CHAIN = [("/trips", "/book"), ("/book", "/seats"), ("/book", "/pay")]


def test_a_caller_that_looks_worse_is_not_blamed_for_what_it_calls():
    incidents = {"/trips": _trouble(400, 200), "/book": _trouble(900, 100, 0.4), "/seats": _trouble(150, 30, 0.1)}
    assert rank_origins(incidents)[0][0] == "/book"
    ranked = rank_origins(incidents, CHAIN)
    assert ranked[0][0] == "/seats" and ranked[0][2] == ["/book", "/trips"]
    # /book is missing from the incidents, and the far caller is still understood
    assert rank_origins({"/trips": _trouble(900, 100), "/seats": _trouble(150, 30)}, CHAIN)[0][0] == "/seats"


def test_a_slightly_slower_dependency_does_not_take_the_blame():
    assert rank_origins({"/book": _trouble(2000, 100), "/pay": _trouble(40, 30)}, CHAIN)[0][0] == "/book"
    assert rank_origins({"/book": _trouble(100, 100, 0.9), "/pay": _trouble(40, 30)}, CHAIN)[0][0] == "/book"


def test_calls_in_a_circle_and_unrelated_endpoints_still_get_an_order():
    circle = [("/a", "/b"), ("/b", "/a"), ("/c", "/a")]
    ranked = rank_origins({"/a": _trouble(200, 100), "/b": _trouble(400, 100), "/c": _trouble(900, 100)}, circle)
    assert [ep for ep, *_ in ranked] == ["/b", "/a", "/c"]
    assert rank_origins({"/x": _trouble(200, 100), "/y": _trouble(400, 100)}, circle)[0] == ("/y", 4.0, [])


@pytest.mark.asyncio
async def test_the_shop_blames_what_the_others_rely_on(world, sid):
    ok = {"/api/inventory": (72.0, 0.0, 200, 10), "/api/checkout": (72.0, 0.0, 200, 10), "/api/products": HEALTHY}
    await world.run(80, ok)
    found = await world.run(20, {**ok, "/api/inventory": (900.0, 0.0, 200, 10), "/api/checkout": (1400.0, 0.0, 200, 10)}, scan_every=5)
    cascade = next(a for a in found if a["anomaly_type"] == "cascade_failure")
    assert cascade["origin"] == "/api/inventory" and cascade["accounts_for"] == ["/api/checkout"]
    assert "the trouble in /api/checkout, which relies on it" in cascade["description"]


@pytest.mark.asyncio
async def test_cascade_names_its_origin_and_ends(world, sid):
    ok = {"/api/db": (10.0, 0.0, 500, 10), "/api/front": (150.0, 0.0, 500, 10), "/api/other": HEALTHY}
    await world.run(80, ok)
    found = await world.run(20, {**ok, "/api/db": (500.0, 0.0, 500, 10), "/api/front": (650.0, 0.0, 500, 10)}, scan_every=5)
    cascades = [a for a in found if a["anomaly_type"] == "cascade_failure"]
    assert len(cascades) == 1
    assert cascades[0]["origin"] == "/api/db" and set(cascades[0]["affected_endpoints"]) == {"/api/db", "/api/front"}
    await world.run(60, ok, scan_every=5)
    assert any(m["type"] == "resolved" and m["data"]["endpoint"] == "multiple" for m in world.messages)


@pytest.mark.asyncio
async def test_traffic_that_stops_is_reported(world, sid, monkeypatch):
    """No request means no latency and no error, so only this layer can see it."""
    async def collect(message):
        world.messages.append(message)
    seconds, _ = anomaly_detector.bucket_plan(sid)

    async def bucket(requests):
        if requests:
            await state.push_batch(sid, world.now, {"/api/orders": [(40.0, 200)] * requests, "/api/x": [(40.0, 200)]},
                                   {"/api/orders": [40.0, 0.0, 1.0], "/api/x": [40.0, 0.0, 1.0]}, int(world.now // seconds))
        world.now += seconds
        return await run_anomaly_scan(sid, collect)

    for i in range(80):
        assert await bucket(100 + i % 7) == []
    found = await bucket(0) + await bucket(0)
    assert [(a["anomaly_type"], a["endpoint"], a["severity"]) for a in found] == [("traffic_drop", "/api/orders", "critical")]
    for i in range(20):
        await bucket(100 + i % 7)
    assert any(m["type"] == "resolved" and m["data"]["endpoint"] == "/api/orders" for m in world.messages)


def test_the_simulators_bucket_plan_matches_its_day():
    seconds, per_day = anomaly_detector.bucket_plan("some-demo-session")
    assert seconds * per_day == log_generator.SIM_DAY_SECONDS
    assert anomaly_detector.bucket_plan("live-x") == (60, 1440)
