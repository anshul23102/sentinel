import json
import math
import random

from metric_detector import MetricDetector

PERIOD = 96


def traffic(day_slot, rng, peak=300.0):
    mean = peak * (1.2 + math.sin(2 * math.pi * day_slot / PERIOD)) / 2.2
    return max(0, round(rng.gauss(mean, math.sqrt(mean) + 0.03 * mean)))


def trained(days=6, seed=1):
    rng, d = random.Random(seed), MetricDetector(PERIOD, counts=True, min_change=0.4)
    events = [e for i in range(days * PERIOD) if (e := d.update(i, traffic(i % PERIOD, rng))["event"])]
    return d, rng, events


def test_the_daily_rhythm_is_not_an_anomaly():
    _, _, events = trained(days=10)
    assert events == []


def test_traffic_stopping_is_reported_then_resolved():
    d, rng, _ = trained()
    start = 6 * PERIOD + PERIOD // 4
    results = [d.update(start + i, 0) for i in range(3)]
    assert results[0]["event"] == "opened" and results[0]["direction"] == "below"
    after = [d.update(start + 3 + i, traffic((start + 3 + i) % PERIOD, rng))["event"] for i in range(40)]
    assert after.count("resolved") == 1 and "opened" not in after


def test_expected_follows_the_time_of_day():
    d, _, _ = trained()
    at_peak = d.update(6 * PERIOD + PERIOD // 4, 300)
    assert at_peak["seasonal"] and 250 < at_peak["expected"] < 350


def test_a_metric_that_keeps_alarming_needs_more_surprise():
    d, _, _ = trained()
    before = d.caution
    d.update(6 * PERIOD, 5000)
    assert d.caution > before


def test_nothing_is_claimed_before_warmup():
    d = MetricDetector(PERIOD)
    assert all(d.update(i, v)["event"] is None for i, v in enumerate([10, 0, 5000, 3, 9000]))


def test_state_round_trips_through_json():
    d, _, _ = trained(days=2)
    e = MetricDetector(PERIOD, json.loads(json.dumps(d.to_state())), counts=True, min_change=0.4)
    a, b = d.update(2 * PERIOD, 120), e.update(2 * PERIOD, 120)
    assert abs(a["z"] - b["z"]) < 0.01 and a["event"] == b["event"]


def test_a_sudden_stop_on_the_first_day_is_reported_and_stays_open():
    """Found by the blind-spot rehearsal: the last sample stood in for a missing
    profile, so silence was "expected" one minute after it began."""
    import random
    for level in (5, 20, 60):
        rng = random.Random(level)
        detector = MetricDetector(1440, counts=True, min_change=0.4)
        for i in range(200):
            assert detector.update(i, max(0, round(rng.gauss(level, level ** 0.5))))["event"] is None
        events = [detector.update(200 + i, 0)["event"] for i in range(60)]
        assert "opened" in events[:5] and "resolved" not in events
        assert "resolved" in [detector.update(260 + i, level)["event"] for i in range(20)]


def test_an_endpoint_that_is_often_empty_is_not_called_silent():
    import random
    rng = random.Random(4)
    detector = MetricDetector(1440, counts=True, min_change=0.4)
    events = [detector.update(i, int(rng.random() < 0.3))["event"] for i in range(3000)]
    assert events.count("opened") <= 1
