"""
Centralized configuration for Sentinel anomaly detection thresholds.

All anomaly-detection sensitivity values are loaded from environment variables
with sensible defaults that preserve the existing hardcoded behavior.
"""

from __future__ import annotations

import os


def _load_float(name: str, default: float, validator) -> float:
    """Load a float from env, validate it, or use default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"Invalid value for {name}: '{raw}'. "
            f"Expected a number, got '{raw}'."
        ) from None
    return validator(value, name)


def _validate_positive(value: float, name: str) -> float:
    if value <= 0:
        raise ValueError(f"{name} must be positive (got {value}).")
    return value


def _validate_slo_target(value: float, name: str) -> float:
    if not (0.0 < value < 1.0):
        raise ValueError(
            f"{name} must be strictly between 0 and 1 (got {value}). "
            f"An SLO target of 1.0 would leave no error budget."
        )
    return value


def _validate_rate(value: float, name: str, max_value: float = 1.0) -> float:
    if not (0.0 <= value <= max_value):
        raise ValueError(
            f"{name} must be between 0 and {max_value} (got {value})."
        )
    return value


def _validate_clear_vs_detect(clear: float, detect: float, clear_name: str, detect_name: str) -> float:
    if clear >= detect:
        raise ValueError(
            f"{clear_name} ({clear}) must be less than {detect_name} ({detect}) "
            f"so anomalies can clear."
        )
    return clear


# ---------------------------------------------------------------------------
# Anomaly detection thresholds
# ---------------------------------------------------------------------------

#: Evidence (log-likelihood ratio, in nats) needed before a change in latency or
#: errors opens an incident. Higher means fewer and later alerts. 18 was chosen
#: on the development split of scripts/benchmark_real_data.py.
ANOMALY_EVIDENCE_THRESHOLD: float = _load_float(
    "SENTINEL_ANOMALY_EVIDENCE_THRESHOLD",
    18.0,
    _validate_positive,
)

#: Share of service failures (5xx, 408, 429) over the last minute that always
#: raises an error surge, whatever this endpoint's own history says.
ANOMALY_ERROR_RATE_THRESHOLD: float = _load_float(
    "SENTINEL_ANOMALY_ERROR_RATE_THRESHOLD",
    0.15,
    lambda v, n: _validate_rate(v, n),
)

#: Target success ratio for the service-level objective, used to compute the
#: error budget and burn rate in the health snapshot. Must be strictly between
#: 0 and 1 (e.g. 0.99 = "99% of requests should succeed").
SLO_TARGET: float = _load_float(
    "SENTINEL_SLO_TARGET",
    0.99,
    _validate_slo_target,
)

#: Optional floor: never alert on latency while p95 stays below this many ms.
#: Off by default, because "slow" is judged against each endpoint's own normal.
ANOMALY_LATENCY_THRESHOLD_MS: float = _load_float(
    "SENTINEL_ANOMALY_LATENCY_THRESHOLD_MS",
    0.0,
    lambda v, n: _validate_rate(v, n, max_value=10000.0),
)

#: Service-failure share below which that fixed-limit alert ends.
ANOMALY_ERROR_RATE_CLEAR_THRESHOLD: float = _load_float(
    "SENTINEL_ANOMALY_ERROR_RATE_CLEAR_THRESHOLD",
    0.05,
    lambda v, n: _validate_clear_vs_detect(v, ANOMALY_ERROR_RATE_THRESHOLD, n, "ANOMALY_ERROR_RATE_THRESHOLD"),
)

# ---------------------------------------------------------------------------
# Blind spots: the failures a team expects to hear about within five minutes.
# An endpoint where one of these would go unnoticed is reported as blind.
# ---------------------------------------------------------------------------


def _validate_slowdown(value: float, name: str) -> float:
    if value <= 1:
        raise ValueError(f"{name} must be above 1 (got {value}): 2 means twice as slow.")
    return value


EXPECT_SLOWDOWN: float = _load_float("SENTINEL_EXPECT_SLOWDOWN", 3.0, _validate_slowdown)
EXPECT_HANGING: float = _load_float("SENTINEL_EXPECT_HANGING", 0.2, _validate_rate)
EXPECT_ERRORS: float = _load_float("SENTINEL_EXPECT_ERRORS", 0.1, _validate_rate)
