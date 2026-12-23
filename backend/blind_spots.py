"""What would Sentinel miss right now?

A monitor that stays quiet is saying one of two things: nothing is wrong, or it
could not have told. This module tells them apart. For one endpoint it takes a
private copy of the detector exactly as it stands, replays that endpoint's own
traffic into the copy with a failure added, and records whether and when the
copy raises an alert. Repeating that for smaller and smaller failures gives the
smallest one that would be caught. Anything below it is a blind spot.

Nothing real is touched: no request is sent, the live detector is not modified,
and no alert is raised. Like request_detector.py this is pure logic, with no
I/O and no clock, so scripts/benchmark_blind_spots.py can check its predictions
against recorded traffic.

Faults rehearsed
    slowdown  every request takes `size` times as long
    hanging   a share of requests takes ten times as long
    errors    a share of requests fails that would have succeeded
    silence   a share of the requests stops arriving
"""
from __future__ import annotations

import math
import random
from bisect import bisect_left
from itertools import accumulate

from metric_detector import MetricDetector
from request_detector import RequestDetector, bucket_value

WITHIN_S = 300.0        # an alert later than this does not count as caught
REPEATS = 10            # rehearsals per question
CAUGHT = 0.9            # share of rehearsals that must alert to say "would catch"
HANG_FACTOR = 10.0
MAX_TICK = 60           # requests replayed per tick; more adds cost, not insight
MAX_GAP_S = 60.0

SIZES = {
    "slowdown": (1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 6.0, 10.0),
    "hanging":  (0.02, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0),
    "errors":   (0.01, 0.02, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 1.0),
    "silence":  (0.5, 0.6, 0.7, 0.8, 0.9, 1.0),
}
# What a team would normally expect to be told about. An endpoint is covered
# when all of these would be caught in time; each one that would not is a gap.
EXPECTED = {"slowdown": 3.0, "hanging": 0.2, "errors": 0.1, "silence": 1.0}


class Traffic:
    """Draws healthy traffic that looks like this endpoint's own: request counts
    and spacing from its recent ticks, latencies from its learned normal."""

    def __init__(self, detector: RequestDetector, volume: float = 1.0):
        ticks = detector.pending or detector.recent
        self.sizes = [t[1] for t in ticks] or [1]
        gaps = [b[0] - a[0] for a, b in zip(ticks, ticks[1:])]
        self.gaps = [min(MAX_GAP_S, max(0.05, g)) for g in gaps] or [1.0]
        self.volume = volume
        self.buckets = sorted(detector.hist)
        self.weights = list(accumulate(detector.hist[b] for b in self.buckets))
        self.failing = detector.err / detector.req if detector.req else 0.0

    @property
    def per_minute(self) -> float:
        return 60 * self.volume * sum(self.sizes) / len(self.sizes) / (sum(self.gaps) / len(self.gaps))

    def tick(self, rng: random.Random) -> tuple[float, int]:
        """-> (seconds since the previous tick, requests in it)"""
        gap, size = rng.choice(self.gaps), rng.choice(self.sizes) * self.volume
        if size < 1:                        # thinner than one a tick: wait longer
            return gap / size, 1
        whole = int(size)
        return gap, min(MAX_TICK, whole + (rng.random() < size - whole))

    def latency(self, rng: random.Random) -> float:
        i = bisect_left(self.weights, rng.random() * self.weights[-1])
        return bucket_value(self.buckets[min(i, len(self.buckets) - 1)])


def _rehearse_once(state: dict, traffic: Traffic, fault: str | None, size: float, rng, settings: dict) -> float | None:
    """Seconds until the copy alerts, or None if it stays quiet."""
    detector = RequestDetector(state, **settings)
    start = now = detector.last
    # Join the running stream at a random point rather than always at a tick.
    now += rng.random() * traffic.gaps[0]
    while True:
        gap, n = traffic.tick(rng)
        now += gap
        if now - start > WITHIN_S:
            return None
        latencies, errors = [], 0
        for _ in range(n):
            ms = traffic.latency(rng)
            if fault == "slowdown":
                ms *= size
            elif fault == "hanging" and rng.random() < size:
                ms *= HANG_FACTOR
            failed = rng.random() < traffic.failing
            if fault == "errors" and rng.random() < size:
                failed = True
            latencies.append(ms)
            errors += failed
        # Injected errors are the service's own fault; usual ones may be the caller's.
        failures = errors if fault == "errors" else 0
        if any(e["kind"] == "opened" for e in detector.update(now, latencies, errors, failures)):
            return now - start


def _silence_once(state: dict, period: int, seconds: int, slot: int, size: float, rng) -> float | None:
    detector = MetricDetector(period, state, copy=True, counts=True, min_change=0.4)
    for i in range(1, max(1, int(WITHIN_S // seconds)) + 1):
        usual = max(0.0, detector.expect(slot + i)[0]) * (1 - size)
        arrived = max(0.0, round(rng.gauss(usual, math.sqrt(usual)))) if usual else 0.0
        if detector.update(slot + i, arrived)["event"] == "opened":
            return float(i * seconds)
    return None


class Rehearsal:
    """All questions about one endpoint. `volume` pictures the same endpoint
    with that many times its traffic, which is how a fix is tested."""

    def __init__(self, state: dict, silence: dict | None = None, seed: int = 0, volume: float = 1.0, **settings):
        self.state, self.silence, self.seed, self.settings = state, silence, seed, settings
        self.detector = RequestDetector(state, **settings)
        self.traffic = Traffic(self.detector, volume)
        self._answers: dict = {}

    def ask(self, fault: str, size: float) -> dict:
        """Would this failure be caught? Same question, same answer."""
        if (fault, size) in self._answers:
            return self._answers[fault, size]
        delays, missed = [], 0
        for i in range(REPEATS):
            rng = random.Random(f"{self.seed}:{fault}:{i}")
            if fault == "silence":
                delay = _silence_once(rng=rng, size=size, **self.silence)
            else:
                delay = _rehearse_once(self.state, self.traffic, fault, size, rng, self.settings)
            if delay is None:
                missed += 1
                if missed > REPEATS * (1 - CAUGHT) + 1e-9 and len(delays) == 0 and i >= 2:
                    # Three straight misses already settle it: skip the rest.
                    missed = REPEATS
                    break
            else:
                delays.append(delay)
        delays.sort()
        share = 1 - missed / REPEATS
        answer = {"caught": share >= CAUGHT, "share": round(share, 2),
                  "seconds": round(delays[len(delays) // 2], 1) if delays else None}
        self._answers[fault, size] = answer
        return answer

    def smallest(self, fault: str) -> dict | None:
        """The smallest failure that would be caught, by bisection."""
        sizes = SIZES[fault]
        low, high = 0, len(sizes)
        while low < high:
            middle = (low + high) // 2
            if self.ask(fault, sizes[middle])["caught"]:
                high = middle
            else:
                low = middle + 1
        return {"size": sizes[low], "seconds": self.ask(fault, sizes[low])["seconds"]} if low < len(sizes) else None


def _tidy(rate: float) -> float:
    return round(rate) if rate >= 10 else round(rate, 1)


def _covers(found: dict | None, fault: str, expected: dict) -> bool:
    return found is not None and found["size"] <= expected[fault]


def _explain(rehearsal: Rehearsal, gaps: list[str], expected: dict) -> dict:
    """Why the gaps exist and what would close them, found by changing one thing
    at a time and rehearsing again."""
    asked = [g for g in gaps if g != "silence"]
    now = rehearsal.traffic.per_minute
    if not asked:
        return {"cause": "low_traffic", "requests_per_minute": _tidy(now), "needed_per_minute": None}

    def closes(state: dict, volume: float = 1.0) -> bool:
        trial = Rehearsal(state, None, rehearsal.seed, volume, **rehearsal.settings)
        return all(trial.ask(g, expected[g])["caught"] for g in asked)

    if rehearsal.detector.caution > 1.05 and closes({**rehearsal.state, "caution": 1.0}):
        return {"cause": "recent_alerts", "requests_per_minute": _tidy(now), "needed_per_minute": None}
    # Beyond this many times today's traffic it is no longer a practical fix
    # for a busy endpoint, though it can be for one that is nearly idle.
    for volume in (v for v in (2, 4, 8, 16, 32, 64) if v <= 4 or now * v <= 300):
        if closes(rehearsal.state, volume):
            return {"cause": "low_traffic", "requests_per_minute": _tidy(now),
                    "needed_per_minute": math.ceil(now * volume)}
    return {"cause": "unsteady", "requests_per_minute": _tidy(now), "needed_per_minute": None}


def examine(state: dict | None, silence: dict | None = None, seed: int = 0, expected: dict | None = None,
            settings: dict | None = None) -> dict:
    """The full report for one endpoint.

    `silence` holds the traffic model: {"state", "period", "seconds", "slot"}.
    Status is "learning" (no normal yet), "alerting" (an incident is open, so
    there is nothing to rehearse), "blind" (at least one gap) or "covered"."""
    expected, settings = {**EXPECTED, **(expected or {})}, settings or {}
    detector = RequestDetector(state, **settings)
    if detector.active:
        return {"status": "alerting"}
    if not detector.ready or not detector.hist:
        return {"status": "learning"}
    if silence and (silence.get("state") or {}).get("active"):
        silence = None
    rehearsal = Rehearsal(state, silence, seed, **settings)
    faults = ["slowdown", "hanging", "errors"] + (["silence"] if silence else [])
    smallest = {f: rehearsal.smallest(f) for f in faults}
    gaps = [f for f in faults if not _covers(smallest[f], f, expected)]
    report = {
        "status": "blind" if gaps else "covered",
        "smallest": smallest,
        "gaps": gaps,
        "requests_per_minute": _tidy(rehearsal.traffic.per_minute),
        "normal_p50_ms": round(detector.baseline()["p50"], 1),
    }
    if gaps:
        report["why"] = _explain(rehearsal, gaps, expected)
    return report


def ask(state: dict | None, fault: str, size: float, silence: dict | None = None, seed: int = 0,
        settings: dict | None = None) -> dict:
    """One "what if" question about one endpoint."""
    settings = settings or {}
    detector = RequestDetector(state, **settings)
    if detector.active:
        return {"status": "alerting"}
    if not detector.ready or not detector.hist or (fault == "silence" and not silence):
        return {"status": "learning"}
    return {"status": "ok", **Rehearsal(state, silence, seed, **settings).ask(fault, size)}
