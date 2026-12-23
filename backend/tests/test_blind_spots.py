"""The rehearsal must be right about what the real detector does, must leave the
real detector alone, and must explain a gap by what really closes it."""
import json
import random

import pytest

import blind_spots
from blind_spots import SIZES, Rehearsal
from metric_detector import MetricDetector
from request_detector import RequestDetector


def _live(rps: float, seconds: int = 1500, seed: int = 1, errors: float = 0.005, spread: float = 0.35):
    rng, detector = random.Random(seed), RequestDetector()
    for t in range(1, seconds):
        n = int(rps) + (rng.random() < rps % 1)
        detector.update(float(t), [rng.lognormvariate(4.3, spread) for _ in range(n)], sum(rng.random() < errors for _ in range(n)))
    return detector


def _really_caught(state: dict, fault: str, size: float, rps: int, seed: int) -> bool:
    rng, detector = random.Random(seed), RequestDetector(state)
    for t in range(1, 301):
        latencies = [rng.lognormvariate(4.3, 0.35) * (size if fault == "slowdown" else 1) for _ in range(rps)]
        failed = sum(rng.random() < 0.005 + (size if fault == "errors" else 0) for _ in latencies)
        if any(e["kind"] == "opened" for e in detector.update(detector.last + 1, latencies, failed)):
            return True
    return False


@pytest.mark.parametrize("fault", ["slowdown", "errors"])
def test_what_it_says_would_be_caught_is_caught(fault):
    state = _live(8).to_state()
    found = Rehearsal(state).smallest(fault)
    assert sum(_really_caught(state, fault, found["size"], 8, seed) for seed in range(20)) >= 17
    lower = SIZES[fault][max(0, SIZES[fault].index(found["size"]) - 2)]
    assert sum(_really_caught(state, fault, lower, 8, seed) for seed in range(20)) <= 5


def test_a_rehearsal_changes_nothing_and_repeats_exactly():
    state = _live(2).to_state()
    traffic = MetricDetector(1440, counts=True, min_change=0.4)
    for i in range(100):
        traffic.update(i, 120)
    silence = {"state": traffic.to_state(), "period": 1440, "seconds": 60, "slot": 99}
    before = json.dumps([state, silence])
    first = blind_spots.examine(state, silence, seed=3)
    assert json.dumps([state, silence]) == before
    assert blind_spots.examine(state, silence, seed=3) == first


def test_a_quiet_endpoint_is_blind_and_more_traffic_would_fix_it():
    report = blind_spots.examine(_live(0.05, 3000).to_state())
    assert report["status"] == "blind" and "errors" in report["gaps"]
    assert report["why"]["cause"] == "low_traffic"
    assert report["why"]["needed_per_minute"] > 2 * report["requests_per_minute"]


def test_a_busy_steady_endpoint_is_covered():
    report = blind_spots.examine(_live(30).to_state())
    assert report["status"] == "covered" and report["gaps"] == []


def test_an_erratic_endpoint_hides_a_slowdown():
    report = blind_spots.examine(_live(8, spread=1.5).to_state())
    assert "slowdown" in report["gaps"] and report["why"]["cause"] == "unsteady"


def test_nothing_is_claimed_before_there_is_a_normal_or_during_an_incident():
    assert blind_spots.examine(None) == {"status": "learning"}
    detector = _live(8)
    for _ in range(60):
        detector.update(detector.last + 1, [2000.0] * 8, 0)
    assert blind_spots.examine(detector.to_state()) == {"status": "alerting"}


def test_a_mild_lasting_error_rise_is_not_excused_as_natural_variation():
    """Found by the rehearsal itself: 10% errors on a steady endpoint used to be
    learned as wander after ten seconds and were then never reported."""
    state = _live(8).to_state()
    assert sum(_really_caught(state, "errors", 0.1, 8, seed) for seed in range(10)) >= 9


def test_a_share_of_hanging_requests_is_not_excused_either():
    assert Rehearsal(_live(8).to_state()).smallest("hanging")["size"] <= 0.15
