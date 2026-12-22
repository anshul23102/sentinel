"""Streaming detector for one regularly sampled metric with a daily rhythm
(requests per minute, median latency per minute). Pure logic, like
request_detector.py: state in, state out, no clock and no I/O.

    expected = what this time of day usually looks like
             + how far the last few samples have been from that

so a normal evening peak is expected, and a level that has settled somewhere
new is followed. The surprise is measured in units of how unpredictable this
metric normally is AT THIS TIME OF DAY. Learning is clipped: an outlier can
nudge the model by a bounded amount only, so an outage does not become the
expectation. Before one full day has been seen, the seasonal part is simply
absent and the layer behaves as a robust short-term forecast.
"""
from __future__ import annotations

DEFAULTS = {
    "level_rate":  0.25,   # how quickly the recent offset follows
    "season_rate": 0.25,   # how much one new day moves the daily profile
    "scale_rate":  0.002,
    "clip":        3.0,    # an update may move the model by at most this many scales
    "z":           6.0,    # surprise needed from one sample
    "z_sum":       9.0,   # or accumulated over consecutive samples
    "drift":       3.0,    # surprise per sample that never accumulates
    "warmup":      60,
    "clear_after": 15,
    "min_scale_ratio": 0.01,
    # A metric that keeps raising alerts must show more surprise for the next
    # one: each alert multiplies the bar, up to a maximum, and it relaxes daily.
    "caution_step": 1.3,
    "caution_max":  4.0,
    "counts":     False,   # the metric is a count, so sqrt(n) noise is a floor
    "min_change": 0.0,     # ignore changes smaller than this share of expected
}


class MetricDetector:
    def __init__(self, period: int, state: dict | None = None, **overrides):
        self.cfg = {**DEFAULTS, **overrides}
        self.period = period
        s = state or {}
        self.season = s.get("season") or [None] * period
        self.noise = s.get("noise") or [None] * period
        self.offset = s.get("offset")
        self.scale = s.get("scale")
        self.seen = s.get("seen", 0)
        self.size = s.get("size", 0.0)
        self.up, self.down = s.get("up", 0.0), s.get("down", 0.0)
        self.caution = s.get("caution", 1.0)
        self.active, self.calm = s.get("active"), s.get("calm", 0)

    def to_state(self) -> dict:
        def pack(xs):
            return [None if x is None else float(f"{x:.5g}") for x in xs]
        return {"season": pack(self.season), "noise": pack(self.noise), "offset": self.offset, "scale": self.scale,
                "seen": self.seen, "size": self.size, "up": self.up, "down": self.down,
                "caution": self.caution, "active": self.active, "calm": self.calm}

    def update(self, slot: int, x: float) -> dict:
        """Feed one sample; `slot` is its position in the day. Returns the
        expectation, the surprise and, on a change, an "event"."""
        cfg = self.cfg
        slot %= self.period
        seasonal = self.season[slot]
        if self.offset is None:
            self.offset, self.scale, self.size = (0.0 if seasonal is not None else x), 0.0, abs(x)
        base = seasonal if seasonal is not None else 0.0
        if seasonal is None and self.season[slot - 1] is not None:
            base = self.season[slot - 1]           # a gap in the profile
        expected = base + self.offset
        error = x - expected
        floor = max(self.size * cfg["min_scale_ratio"], 1e-9)
        if cfg["counts"]:
            floor = max(floor, max(expected, 1.0) ** 0.5)
        scale = max(self.scale, self.noise[slot] or 0.0, floor)
        self.caution = 1 + (self.caution - 1) * 0.5 ** (1 / self.period)
        warm = self.seen >= cfg["warmup"]
        z = error / (scale * self.caution)

        event = None
        if warm:
            self.up = max(0.0, self.up + z - cfg["drift"])
            self.down = max(0.0, self.down - z - cfg["drift"])
            strong = ((abs(z) >= cfg["z"] or max(self.up, self.down) >= cfg["z_sum"])
                      and abs(error) >= cfg["min_change"] * abs(expected))
            if strong:
                self.calm = 0
                if self.active is None:
                    self.active = "above" if (z > 0 if abs(z) >= cfg["z"] else self.up > self.down) else "below"
                    event = "opened"
                    self.caution = min(cfg["caution_max"], self.caution * cfg["caution_step"])
                self.up, self.down = min(self.up, cfg["z_sum"]), min(self.down, cfg["z_sum"])
            elif self.active is not None:
                self.calm = self.calm + 1 if abs(z) < cfg["drift"] else 0
                if self.calm >= cfg["clear_after"]:
                    self.active, self.calm, self.up, self.down = None, 0, 0.0, 0.0
                    event = "resolved"

        self._learn(slot, x, error, base, scale, warm)
        return {"expected": expected, "z": z, "event": event, "direction": self.active,
                "seasonal": seasonal is not None}

    def _learn(self, slot, x, error, base, scale, warm) -> None:
        cfg = self.cfg
        limit = cfg["clip"] * scale
        step = max(-limit, min(limit, error)) if warm else error
        self.offset += cfg["level_rate"] * step
        rate = max(cfg["scale_rate"], 1 / (self.seen + 1))
        size = min(abs(error), limit) if warm else abs(error)
        self.scale += rate * (1.5 * size - self.scale)
        self.size += rate * (abs(x) - self.size)
        prior = self.season[slot]
        if prior is None:
            self.season[slot], self.noise[slot] = x, None
        else:
            # Hand the slow part of the offset over to the daily profile.
            target = prior + max(-limit, min(limit, x - prior))
            self.season[slot] = prior + cfg["season_rate"] * (target - prior)
            old = self.noise[slot]
            self.noise[slot] = 1.5 * size if old is None else old + 0.25 * (1.5 * size - old)
        self.seen += 1
        if self.seen == self.period:
            # The profile has just become available: offsets are now relative to it.
            self.offset = 0.0
