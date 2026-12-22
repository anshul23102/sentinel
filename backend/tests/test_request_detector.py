"""Behaviour of the per-endpoint detector, on seeded synthetic requests. How it
does on real incidents is measured by scripts/benchmark_real_data.py."""
import json
import random

import pytest

from request_detector import RequestDetector, bucket_of, bucket_value, percentiles


class Feed:
    """One endpoint's traffic, one tick per `step` seconds."""

    def __init__(self, seed=1, step=1.0, **settings):
        self.rng, self.now, self.step = random.Random(seed), 1000.0, step
        self.detector = RequestDetector(**settings)

    def run(self, ticks, n=20, median=50.0, spread=0.4, errors=0.0, failures=None, until=None):
        events = []
        for _ in range(ticks):
            latencies = [self.rng.lognormvariate(0, spread) * median for _ in range(n)]
            bad = sum(self.rng.random() < errors for _ in range(n))
            new = self.detector.update(self.now, latencies, bad, bad if failures is None else failures)
            events += new
            self.now += self.step
            if until and any(e["kind"] == until for e in new):
                break
        return events


def kinds(events):
    return [e["kind"] for e in events]


def test_percentiles_match_the_data_within_one_bucket():
    values = [float(v) for v in range(1, 1001)]
    hist = {}
    for v in values:
        hist[bucket_of(v)] = hist.get(bucket_of(v), 0) + 1
    p50, p95 = percentiles(hist, 0.5, 0.95)
    assert p50 == pytest.approx(500, rel=0.06)
    assert p95 == pytest.approx(950, rel=0.06)
    assert bucket_of(bucket_value(37)) == 37


def test_steady_traffic_stays_quiet_for_an_hour():
    assert Feed().run(3600) == []


@pytest.mark.parametrize("median", [2.0, 50.0, 4000.0])
def test_a_tripled_latency_is_caught_whatever_the_endpoints_normal_speed(median):
    """The old fixed 250 ms floor missed this on every fast endpoint."""
    feed = Feed(min_delta_ms=1.0)
    assert feed.run(300, median=median) == []
    events = feed.run(30, median=median * 3, until="opened")
    assert kinds(events) == ["opened"]
    assert events[0]["at"] - events[0]["onset"] <= 10


def test_a_slow_tail_is_caught_when_the_median_does_not_move():
    feed = Feed()
    feed.run(300)
    events = []
    for _ in range(60):
        latencies = [feed.rng.lognormvariate(0, 0.4) * 50 for _ in range(17)] + [900.0] * 3
        events += feed.detector.update(feed.now, latencies, 0)
        feed.now += 1
    assert events[0]["kind"] == "opened" and events[0]["signal"] == "latency_tail"


def test_one_extreme_request_is_not_an_incident():
    feed = Feed()
    feed.run(300)
    assert feed.detector.update(feed.now, [50.0] * 9 + [30_000.0], 0) == []
    feed.now += 1
    assert feed.run(120) == []


def test_an_incident_ends_and_the_next_one_is_reported_again():
    """Regression: alerts used to stay open until a 30 minute expiry, so a
    second outage inside that time was never reported."""
    feed = Feed()
    feed.run(300)
    first = feed.run(40, median=600)
    assert kinds(first)[0] == "opened" and "resolved" not in kinds(first)
    assert kinds(feed.run(120)) == ["resolved"]
    assert kinds(feed.run(40, median=600))[0] == "opened"


def test_an_outage_does_not_teach_the_baseline_that_it_is_normal():
    feed = Feed()
    feed.run(300)
    before = feed.detector.baseline()["p95"]
    feed.run(600, median=600)
    assert feed.detector.active
    assert feed.detector.baseline()["p95"] == pytest.approx(before, rel=0.1)


def test_a_change_that_lasts_becomes_the_new_normal():
    feed = Feed()
    feed.run(300)
    events = feed.run(2200, median=150)
    assert events[-1]["kind"] == "resolved" and events[-1]["new_normal"]
    assert feed.detector.baseline()["p50"] == pytest.approx(150, rel=0.15)


def test_a_small_rise_in_errors_is_caught_below_the_fixed_limit():
    feed = Feed()
    feed.run(300, errors=0.002)
    events = feed.run(90, errors=0.10, until="opened")
    assert kinds(events) == ["opened"] and events[0]["signal"].startswith("error")


def test_routine_client_errors_are_normal_for_an_endpoint():
    feed = Feed()
    assert feed.run(900, errors=0.3, failures=0) == []


def test_a_service_broken_from_the_start_is_reported_without_a_baseline():
    feed = Feed()
    events = feed.run(3, errors=0.6)
    assert kinds(events) == ["opened"] and events[0]["signal"] == "failure_limit"
    assert not feed.detector.ready
    # and however long it lasts, a failing service is never adopted as normal
    feed.run(2500, errors=0.6)
    assert "failure_limit" in feed.detector.active


def test_a_service_that_reports_once_a_minute_still_works():
    feed = Feed(step=60.0)
    assert feed.run(120, n=30) == []
    events = feed.run(3, n=30, median=400, until="opened")
    assert kinds(events)[0] == "opened"
    assert "resolved" in kinds(feed.run(6, n=30))


def test_errors_joining_a_latency_incident_are_a_new_type_not_a_new_incident():
    feed = Feed()
    feed.run(300)
    events = feed.run(60, median=600, errors=0.4)
    assert kinds(events).count("opened") == 1
    assert [e["new_type"] for e in events if e["signal"] in ("errors", "error_burst", "failure_limit")].count(True) == 1


def test_latency_floor_mutes_changes_that_stay_fast():
    feed = Feed(latency_floor_ms=500.0)
    feed.run(300, median=10)
    assert feed.run(60, median=40) == []
    assert "opened" in kinds(feed.run(60, median=900))


def test_state_survives_a_json_round_trip_exactly():
    a, b = Feed(seed=5), Feed(seed=5)
    results = []
    for feed, reload in ((a, False), (b, True)):
        events = []
        for median in (50, 600, 50):
            for _ in range(150):
                events += feed.run(1, median=median)
                if reload:
                    feed.detector = RequestDetector(json.loads(json.dumps(feed.detector.to_state())))
        results.append([(e["kind"], e["signal"], e["at"]) for e in events])
    assert results[0] == results[1] and results[0]


def test_state_stays_small_under_heavy_traffic():
    feed = Feed()
    feed.run(400, n=400, spread=1.0)
    assert len(json.dumps(feed.detector.to_state())) < 40_000
