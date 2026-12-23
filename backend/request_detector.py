"""Streaming failure detection for one endpoint, from its raw requests.

Pure logic: no Redis, no Postgres, no clock. The caller passes the time in and
stores `to_state()`. That is what lets scripts/benchmark_real_data.py measure
exactly the code that runs in production.

How it works
------------
1. BASELINE. Every healthy request goes into an exponentially decayed histogram
   with ~5% wide logarithmic buckets, so any percentile is available from a few
   dozen numbers however much traffic there is. New ticks wait in a short
   quarantine before they are learned, and nothing is learned while an incident
   is suspected or open, so a failure cannot teach the detector it is normal.

2. FOUR QUESTIONS per tick, each a count out of n requests:
     latency_shift  how many were clearly slower than a TYPICAL request?
     latency_tail   how many were clearly slower than the SLOW END (p95)?
     errors         how many failed, looking for a small lasting rise?
     error_burst    how many failed, looking for a severe outage? It needs
                    only about four failures, so quiet endpoints are fast too
   Counting against the endpoint's own percentiles needs no assumption about
   the shape of the latency distribution, and one 30 s timeout is one count
   rather than something that drags an average.

   Real services also wander: the slow share drifts up and down over minutes
   with cache state, traffic mix and noisy neighbours. The detector measures
   that wander in short blocks and judges against the top of the endpoint's
   normal range, not its average.

3. EVIDENCE OVER TIME. Each count feeds a Bernoulli CUSUM (Page 1954): the
   running log-likelihood ratio of "the rate has risen" to "nothing changed".
   A severe failure crosses the threshold in a couple of ticks, a mild one
   takes longer, and 1 failure out of 3 requests is never enough by itself.
"""
from __future__ import annotations

import math
from collections import Counter

BUCKET_WIDTH = 0.05            # log-scale width, i.e. ~5% relative resolution
MIN_LATENCY_MS = 0.01
BASELINE_REFRESH_TICKS = 5
DECAY_STEP_S = 10.0            # forget in 10 s steps rather than on every tick

DEFAULTS = {
    "half_life_s":      900.0,  # how fast the healthy baseline forgets
    "quarantine_ticks": 20,     # ticks held back before they may be learned
    "min_requests":     60,     # baseline size before it can be judged against
    "min_ticks":        10,
    "min_age_s":        60.0,
    "shift_ratio":      2.0,    # "clearly slower than typical" = 2 x median
    "tail_ratio":       2.5,    # "clearly slower than the slow end" = 2.5 x p95
    "min_delta_ms":     5.0,    # a change smaller than this never matters
    "block_ticks":      10,     # block length for measuring natural wander
    "wander":           2.0,    # how many wander-sigmas still count as normal
    "threshold":        18.0,   # evidence (nats) needed to open an incident
    "tick_cap":         0.2,    # one second may supply at most this share of it
    # An endpoint that keeps raising alerts must show more evidence for the next
    # one: each incident multiplies the bar, up to a maximum, and it relaxes.
    "caution_step":     1.3,
    "caution_max":      4.0,
    "caution_half_life_s": 3600.0,
    "suspect":          0.35,   # above this share, stop learning
    "clear_requests":   20,     # recent requests needed to call it recovered
    "clear_ticks":      10,
    "clear_after_s":    60.0,   # or this long, for services that report rarely
    # Fixed limits, independent of any baseline. The first catches a service
    # that was already broken when monitoring started and so never had a healthy
    # normal; the second lets an operator mute latency alerts below some value.
    "failure_limit":    0.15,   # share of service failures over the last minute
    "failure_clear":    0.05,
    "failure_requests": 10,
    "latency_floor_ms": 0.0,
    "adopt_after_s":    1800.0, # a steady change this old is the new normal
}

SIGNALS = ("latency_shift", "latency_tail", "errors", "error_burst")
LIMIT = "failure_limit"
HELD = ("latency_tail", "errors", "error_burst")    # signals whose wander is learned with a delay


def bucket_of(latency_ms: float) -> int:
    return math.floor(math.log(max(latency_ms, MIN_LATENCY_MS)) / BUCKET_WIDTH)


def bucket_value(bucket: int) -> float:
    """Geometric midpoint of a bucket, in ms."""
    return math.exp((bucket + 0.5) * BUCKET_WIDTH)


def _flatten(hist: dict) -> list:
    """{bucket: count} as [bucket, count, ...]: far quicker to parse as JSON."""
    return [x for item in hist.items() for x in item]


def _unflatten(flat: list) -> dict:
    return dict(zip(flat[::2], flat[1::2]))


def percentiles(hist: dict[int, float], *qs: float) -> list[float]:
    """Several percentiles (ascending `qs`) in one pass over the histogram."""
    total = sum(hist.values())
    if total <= 0:
        return [0.0] * len(qs)
    out, seen, b = [], 0.0, 0
    for b in sorted(hist):
        seen += hist[b]
        while len(out) < len(qs) and seen >= qs[len(out)] * total:
            out.append(bucket_value(b))
        if len(out) == len(qs):
            return out
    return out + [bucket_value(b)] * (len(qs) - len(out))


def _share_above(hist: dict[int, float], limit_ms: float) -> float:
    total = sum(hist.values())
    first = bucket_of(limit_ms) + 1
    return sum(w for b, w in hist.items() if b >= first) / total if total else 0.0


def _count_above(hist: dict[int, int], limit_ms: float) -> int:
    first = bucket_of(limit_ms) + 1
    return sum(c for b, c in hist.items() if b >= first)


def _alternative(signal: str, p0: float) -> float:
    """The raised rate each CUSUM tests for, given the healthy rate p0."""
    if signal in ("latency_shift", "error_burst"):
        return min(0.95, p0 + 0.35)
    if signal == "latency_tail":
        return min(0.95, max(4 * p0, p0 + 0.12))
    return min(0.95, max(4 * p0, p0 + 0.04))


_RATE_FLOOR = {"latency_shift": 0.02, "latency_tail": 0.01, "errors": 0.003, "error_burst": 0.003}


class RequestDetector:
    def __init__(self, state: dict | None = None, **overrides):
        self.cfg = {**DEFAULTS, **overrides}
        s = state or {}
        self.hist = _unflatten(s.get("hist", []))
        self.req = s.get("req", 0.0)
        self.err = s.get("err", 0.0)
        self.ticks = s.get("ticks", 0)
        self.last = s.get("last")
        self.first = s.get("first")
        self.minute = [list(m) for m in s.get("minute", [])]    # [time, requests, failures]
        self.decay_due = s.get("decay_due", 0.0)
        self.caution = s.get("caution", 1.0)
        self._base = s.get("base")
        # each tick: [time, n, errors, {bucket: count}]
        # Both lists are the tail end of the same stream, so one copy is stored.
        ticks = [[t, n, e, _unflatten(h)] for t, n, e, h in s.get("tail", [])]
        held, kept = s.get("pending", 0), s.get("recent", 0)
        self.pending = ticks[len(ticks) - held:]
        self.recent = ticks[len(ticks) - kept:]
        self.score = {k: s.get("score", {}).get(k, 0.0) for k in SIGNALS}
        self.onset = {k: s.get("onset", {}).get(k) for k in SIGNALS}
        self.active = dict(s.get("active", {}))
        # wander: per signal [blocks seen, mean rate, between-block variance]
        self.wander = {k: list(s.get("wander", {}).get(k, [0, 0.0, 0.0])) for k in SIGNALS}
        self.block = s.get("block") or [0, 0, {k: 0 for k in SIGNALS}]   # ticks, requests, hits
        self.held = list(s.get("held", []))     # finished blocks in quarantine: [requests, hits]

    def to_state(self) -> dict:
        tail = max(self.pending, self.recent, key=len)
        return {
            "hist": _flatten({k: round(v, 3) for k, v in self.hist.items() if v > 1e-3}),
            "req": round(self.req, 3), "err": round(self.err, 4), "ticks": self.ticks, "last": self.last,
            "first": self.first, "minute": self.minute,
            "decay_due": round(self.decay_due, 2), "base": self._base,
            "caution": round(self.caution, 4),
            "tail": [[round(t, 2), n, e, _flatten(h)] for t, n, e, h in tail],
            "pending": len(self.pending), "recent": len(self.recent),
            "score": {k: round(v, 3) for k, v in self.score.items()},
            "onset": self.onset, "active": self.active,
            "wander": {k: [v[0], round(v[1], 5), round(v[2], 7)] for k, v in self.wander.items()},
            "block": self.block, "held": self.held,
        }

    # baseline -------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return (self.req >= self.cfg["min_requests"] and self.ticks >= self.cfg["min_ticks"]
                and self.last - self.first >= self.cfg["min_age_s"])

    def baseline(self) -> dict:
        """Healthy percentiles, alert limits and healthy rates. Rebuilt every few
        learned ticks: the baseline moves far too slowly to need it more often."""
        if self._base is None or self.ticks - self._base["built_at"] >= BASELINE_REFRESH_TICKS or self.ticks < self._base["built_at"]:
            self._base = self._build_baseline()
        return self._base

    def _build_baseline(self) -> dict:
        p50, p95 = percentiles(self.hist, 0.50, 0.95)
        gap = self.cfg["min_delta_ms"]
        shift_limit = max(p50 * self.cfg["shift_ratio"], p50 + gap)
        tail_limit = max(p95 * self.cfg["tail_ratio"], p95 + gap)
        failing = self.err / self.req if self.req else 0.0
        rates = {
            "latency_shift": _share_above(self.hist, shift_limit),
            "latency_tail":  _share_above(self.hist, tail_limit),
            "errors":        failing,
            "error_burst":   failing,
        }
        return {"p50": p50, "p95": p95, "shift_limit": shift_limit, "tail_limit": tail_limit,
                "rates": rates, "built_at": self.ticks}

    def _learn(self, tick) -> None:
        _, n, errors, hist = tick
        for b, c in hist.items():
            self.hist[b] = self.hist.get(b, 0.0) + c
        self.req += n
        self.err += errors
        self.ticks += 1

    def _decay(self, seconds: float) -> None:
        self.decay_due += seconds
        if self.decay_due < DECAY_STEP_S:
            return
        f = 0.5 ** (self.decay_due / self.cfg["half_life_s"])
        self.decay_due = 0.0
        self.hist = {b: w * f for b, w in self.hist.items() if w * f > 1e-3}
        self.req *= f
        self.err *= f

    def _observe_block(self, n: int, counts: dict) -> None:
        """Track how much each rate moves between blocks beyond what counting
        noise alone would produce (variance above the binomial p(1-p)/n)."""
        ticks, reqs, hits = self.block
        ticks, reqs, hits = ticks + 1, reqs + n, {k: hits[k] + counts[k] for k in SIGNALS}
        if ticks < self.cfg["block_ticks"] or reqs < self.cfg["clear_requests"]:
            self.block = [ticks, reqs, hits]
            return
        self.block = [0, 0, {k: 0 for k in SIGNALS}]
        # Typical response times really do wander within seconds, so that is
        # learned at once. Errors and hanging requests do not: learning them at
        # once took the first seconds of a mild failure for natural variation
        # and excused the rest of it. They wait one block, and longer while a
        # failure is suspected.
        self._learn_wander(reqs, {k: v for k, v in hits.items() if k not in HELD})
        self.held.append([reqs, {k: hits[k] for k in HELD}])
        if max(self.score[k] for k in HELD) >= self.cfg["suspect"] * self.cfg["threshold"]:
            self.held = self.held[-3:]
            return
        while len(self.held) > 1:
            self._learn_wander(*self.held.pop(0))

    def _learn_wander(self, reqs: int, hits: dict) -> None:
        for sig in hits:
            seen, mean, var = self.wander[sig]
            rate = hits[sig] / reqs
            weight = max(1 / (seen + 1), 0.03)
            if seen:
                excess = max(0.0, (rate - mean) ** 2 - mean * (1 - mean) / reqs)
                var += weight * (excess - var)
            self.wander[sig] = [seen + 1, mean + weight * (rate - mean), var]

    def _normal_rate(self, sig: str, rate: float) -> float:
        """Top of the healthy range for a signal: its average rate plus wander."""
        top = rate + self.cfg["wander"] * math.sqrt(self.wander[sig][2])
        return min(max(top, _RATE_FLOOR[sig]), 0.6)

    # update ---------------------------------------------------------------
    def update(self, now: float, latencies: list[float], errors: int, failures: int = 0) -> list[dict]:
        """Feed one tick: its latencies, how many requests got any error, and how
        many of those were the service's own fault. Returns events, each with a
        "kind": opened, escalated (another signal joined) or resolved. A service
        that reports rarely is judged on elapsed time, not on number of ticks."""
        n = len(latencies)
        if n == 0:
            return []
        cfg = self.cfg
        elapsed = max(0.0, now - self.last) if self.last is not None else 0.0
        self.last = now
        if self.first is None:
            self.first = now
        hist = dict(Counter(map(bucket_of, latencies)))
        tick = [now, n, errors, hist]
        self.recent = (self.recent + [tick])[-30:]

        events = self._check_limit(now, n, failures)
        if not self.ready:
            if LIMIT not in self.active:
                self._learn(tick)
            return events

        base = self.baseline()
        counts = {
            "latency_shift": _count_above(hist, base["shift_limit"]),
            "latency_tail":  _count_above(hist, base["tail_limit"]),
            "errors":        errors,
            "error_burst":   errors,
        }
        self.caution = 1 + (self.caution - 1) * 0.5 ** (elapsed / cfg["caution_half_life_s"])
        threshold = cfg["threshold"] * self.caution
        cap = min(1.0, cfg["tick_cap"] * max(1.0, elapsed)) * cfg["threshold"]
        for sig in SIGNALS:
            p0 = self._normal_rate(sig, base["rates"][sig])
            p1 = _alternative(sig, p0)
            k = counts[sig]
            gain = k * math.log(p1 / p0) + (n - k) * math.log((1 - p1) / (1 - p0))
            before = self.score[sig]
            after = max(0.0, before + min(gain, 2 * cap if sig == "error_burst" else cap))
            if before == 0.0 and after > 0.0:
                self.onset[sig] = now
            self.score[sig] = min(after, 2 * threshold)

            if sig in self.active:
                if self._recovered(sig, base, p0, p1):
                    self.score[sig] = 0.0
                    events += self._close(sig, now)
            elif self.score[sig] >= threshold and not self._below_floor(sig, base):
                if not self.active:
                    self.caution = min(cfg["caution_max"], self.caution * cfg["caution_step"])
                events.append(self._open(sig, now, base, threshold))

        if not self.active:
            self._observe_block(n, counts)
        self._advance_baseline(tick, elapsed, now, events)
        return events

    def _open(self, sig: str, now: float, base: dict, threshold: float) -> dict:
        """One endpoint has one incident, however many signals show it."""
        def is_latency(s):
            return s.startswith("latency")
        kind = "escalated" if self.active else "opened"
        new_type = all(is_latency(a) != is_latency(sig) for a in self.active)
        self.active[sig] = {"since": self.onset.get(sig) or now, "opened": now}
        return {"kind": kind, "signal": sig, "at": now, "new_type": new_type, "threshold": threshold,
                **self.describe(sig, base)}

    def _close(self, sig: str, now: float) -> list[dict]:
        since = self.active.pop(sig)["since"]
        if self.active:
            next(iter(self.active.values()))["since"] = min(since, *(a["since"] for a in self.active.values()))
            return []
        return [{"kind": "resolved", "signal": sig, "at": now, "since": since}]

    def _below_floor(self, sig: str, base: dict) -> bool:
        floor = self.cfg["latency_floor_ms"]
        return floor > 0 and sig.startswith("latency") and self.describe(sig, base)["p95"] < floor

    def _check_limit(self, now: float, n: int, failures: int) -> list[dict]:
        cfg = self.cfg
        self.minute = [m for m in self.minute if m[0] > now - 60] + [[now, n, failures]]
        total, bad = sum(m[1] for m in self.minute), sum(m[2] for m in self.minute)
        rate = bad / total
        if LIMIT in self.active:
            return self._close(LIMIT, now) if rate < cfg["failure_clear"] else []
        if rate <= cfg["failure_limit"] or total < cfg["failure_requests"]:
            return []
        self.onset[LIMIT] = next(m[0] for m in self.minute if m[2])
        return [self._open(LIMIT, now, self.baseline(), cfg["threshold"])]

    def _advance_baseline(self, tick, elapsed, now, events) -> None:
        cfg = self.cfg
        if self.active:
            self.pending, self.held = [], []    # whatever led up to the incident is not healthy data
            oldest = min(a["opened"] for a in self.active.values())
            # A service failing over the fixed limit is never the new normal.
            if now - oldest > cfg["adopt_after_s"] and LIMIT not in self.active:
                # Unchanged for this long: a new release or a new load level,
                # not an outage. Relearn from the recent ticks.
                sig, first = min(self.active.items(), key=lambda kv: kv[1]["since"])
                events.append({"kind": "resolved", "signal": sig, "at": now, "since": first["since"], "new_normal": True})
                self.active, self.hist, self.req, self.err, self.ticks = {}, {}, 0.0, 0.0, 0
                self._base = None
                self.score = {k: 0.0 for k in SIGNALS}
                for t in self.recent:
                    self._learn(t)
            return
        self.pending.append(tick)
        if max(self.score.values()) >= cfg["suspect"] * cfg["threshold"]:
            self.pending = self.pending[-3 * cfg["quarantine_ticks"]:]
            return
        self._decay(min(elapsed, 60.0))
        while len(self.pending) > cfg["quarantine_ticks"]:
            self._learn(self.pending.pop(0))

    def _rate(self, sig: str, ticks, base) -> tuple[float, int]:
        n = sum(t[1] for t in ticks)
        if not n:
            return 0.0, 0
        if sig == LIMIT:
            total = sum(m[1] for m in self.minute)
            return sum(m[2] for m in self.minute) / total, total
        if sig.startswith("error"):
            return sum(t[2] for t in ticks) / n, n
        limit = base["shift_limit"] if sig == "latency_shift" else base["tail_limit"]
        return sum(_count_above(t[3], limit) for t in ticks) / n, n

    def _recovered(self, sig, base, p0, p1) -> bool:
        ticks = self.recent[-self.cfg["clear_ticks"]:]
        opened = self.active[sig]["opened"]
        ticks = [t for t in ticks if t[0] > opened]
        fresh = len(ticks) == self.cfg["clear_ticks"] or (
            len(ticks) >= 3 and ticks[-1][0] - opened >= self.cfg["clear_after_s"])
        rate, n = self._rate(sig, ticks, base)
        return fresh and n >= self.cfg["clear_requests"] and rate < p0 + 0.35 * (p1 - p0)

    # explanation ----------------------------------------------------------
    def incident(self) -> dict | None:
        """The open incident as it stands now, or None."""
        if not self.active:
            return None
        base = self.baseline()
        opened = min(a["opened"] for a in self.active.values())
        since = min(a["since"] for a in self.active.values())
        ticks = [t for t in self.recent[-20:] if t[0] >= since] or self.recent[-1:]
        merged: Counter = Counter()
        for t in ticks:
            merged.update(t[3])
        p50, p95 = percentiles(merged, 0.5, 0.95)
        errors, _ = self._rate("errors", ticks, base)
        slow = p50 >= 3 * base["p50"] and p50 - base["p50"] >= 100 and any(s.startswith("latency") for s in self.active)
        return {"since": since, "opened": opened, "learned": self.ready, "signals": sorted(self.active), "p50": p50, "p95": p95,
                "baseline_p50": base["p50"], "baseline_p95": base["p95"], "error_rate": errors,
                "baseline_error_rate": base["rates"]["errors"],
                "impact": "critical" if slow or errors >= 0.35 else "warning"}

    def describe(self, sig: str, base: dict | None = None) -> dict:
        """The numbers behind an alert, all measured since its onset."""
        base = base or self.baseline()
        since = self.onset.get(sig) or 0.0
        ticks = [t for t in self.recent if t[0] >= since] or self.recent[-1:]
        merged: Counter = Counter()
        for t in ticks:
            merged.update(t[3])
        rate, n = self._rate(sig, ticks, base)
        p50, p95 = percentiles(merged, 0.5, 0.95)
        return {
            "onset": since, "requests": n, "rate": rate, "baseline_rate": base["rates"]["errors" if sig == LIMIT else sig],
            "p50": p50, "p95": p95,
            "baseline_p50": base["p50"], "baseline_p95": base["p95"],
            "limit_ms": base["shift_limit"] if sig == "latency_shift" else base["tail_limit"],
            "evidence": self.score.get(sig, 2 * self.cfg["threshold"]),
        }
