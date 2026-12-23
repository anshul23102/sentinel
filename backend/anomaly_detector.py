"""Turns request logs into incidents.

    process_log_batch   every tick: per-endpoint latency and error detection
    run_anomaly_scan    every few seconds: traffic volume, cross-endpoint
                        cascades and which endpoint they probably started at
    get_health_snapshot current status of every endpoint, against its own normal

The statistics live in request_detector.py and metric_detector.py, which do no
I/O and are measured on public incident data by scripts/benchmark_real_data.py.
This module loads and saves their state, applies the operator's fixed limits,
and explains each alert with the numbers that caused it.
"""
import logging
import math
from collections import defaultdict
from datetime import datetime, timezone

import numpy as np
from redis.exceptions import LockError
from sklearn.ensemble import IsolationForest

import calls
import state
from config import (
    ANOMALY_ERROR_RATE_CLEAR_THRESHOLD,
    ANOMALY_ERROR_RATE_THRESHOLD,
    ANOMALY_EVIDENCE_THRESHOLD,
    ANOMALY_LATENCY_THRESHOLD_MS,
    SLO_TARGET,
)
from db import (
    get_traffic_history,
    insert_anomaly,
    load_learned_models,
    prune_old_buckets,
    resolve_anomalies,
    save_learned_models,
    upsert_seasonal_buckets,
)
from log_generator import BUCKETS_PER_DAY, SIM_DAY_SECONDS
from metric_detector import MetricDetector
from request_detector import RequestDetector
from seasonal import holt_linear_forecast
from session_manager import is_live_session
from slo import burn_rate, error_budget_remaining

log = logging.getLogger("sentinel.detector")

ISOLATION_MIN_SAMPLES = 15
PREDICTION_WINDOW = 5            # seconds ahead to project
BUCKET_HISTORY_DAYS = 14
# Statuses that mean the service failed, as opposed to the caller asking for
# something it may not have. A login route answering 401 all day is healthy.
SERVICE_FAILURES = {408, 429}
ALERT_TYPE = {"latency_shift": "latency_spike", "latency_tail": "latency_spike",
              "errors": "error_surge", "error_burst": "error_surge", "failure_limit": "error_surge"}

DETECTOR_SETTINGS = {
    "threshold": ANOMALY_EVIDENCE_THRESHOLD,
    "failure_limit": ANOMALY_ERROR_RATE_THRESHOLD,
    "failure_clear": ANOMALY_ERROR_RATE_CLEAR_THRESHOLD,
    "latency_floor_ms": ANOMALY_LATENCY_THRESHOLD_MS,
}


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _is_service_failure(status: int) -> bool:
    return status >= 500 or status in SERVICE_FAILURES


def _error_rate(window: list[float]) -> float:
    """Share of failed requests (any 4xx or 5xx), as the dashboard shows it."""
    return sum(1 for x in window if x >= 400) / len(window) if window else 0.0


def _confidence(evidence: float) -> float:
    """Probability that an incident is under way, from the detector's
    log-likelihood ratio and a deliberately sceptical prior of about one
    incident per 3 million ticks (e^-15)."""
    return round(min(0.99, 1 / (1 + math.exp(min(50.0, 15.0 - evidence)))), 2)


def _multivariate_anomaly(feature_window: list[list[float]]) -> tuple[float, float]:
    """Isolation Forest on this endpoint's recent [latency, error rate, traffic]
    ticks: how unusual is the latest combination? Supporting evidence only. It
    refits a model, so it runs when an alert opens, never on every tick.
    Returns (raw_score, percentile among recent ticks)."""
    if len(feature_window) < ISOLATION_MIN_SAMPLES:
        return 0.0, 0.0
    X = np.array(feature_window)
    forest = IsolationForest(n_estimators=64, contamination=0.15, random_state=42).fit(X)
    scores = -forest.decision_function(X)
    return float(scores[-1]), round(float((scores[:-1] < scores[-1]).mean()), 2)


async def save_learned(sid: str) -> None:
    """Copy what a registered session has learned from Redis to Postgres."""
    endpoints = await state.get_known_endpoints(sid)
    for kind in ("requests", "traffic"):
        models = {ep: m for ep, m in (await state.load_models(sid, kind, endpoints)).items() if m}
        if models:
            await save_learned_models(sid, kind, models)


async def restore_learned(sid: str) -> int:
    """Put it back if Redis has lost it. Returns how many endpoints came back."""
    if await state.get_known_endpoints(sid):
        return 0
    endpoints = set()
    for kind in ("requests", "traffic"):
        models = await load_learned_models(sid, kind)
        await state.save_models(sid, kind, models)
        endpoints |= models.keys()
    if endpoints:
        await state.restore_endpoints(sid, sorted(endpoints))
    return len(endpoints)


# per tick -------------------------------------------------------------------
async def process_log_batch(sid: str, logs: list[dict], resolved: list[dict] | None = None) -> list[dict]:
    """Feed one batch of logs to this session's detectors and return the
    incidents it opened. Incidents that ended are appended to `resolved`.

    Cost per call is a fixed handful of round trips, however many endpoints or
    requests the batch holds."""
    if not logs:
        return []
    batches: dict[str, list[dict]] = defaultdict(list)
    for entry in logs:
        batches[entry["endpoint"]].append(entry)

    now = state.now()
    rows = {ep: [(float(e["latency_ms"]), int(e["status_code"])) for e in batch] for ep, batch in batches.items()}
    features = {ep: [float(np.mean([r[0] for r in rs])), _error_rate([r[1] for r in rs]), float(len(rs))]
                for ep, rs in rows.items()}
    await state.push_batch(sid, now, rows, features, int(now // bucket_plan(sid)[0]))

    opened, ended = [], []
    try:
        async with state.session_lock(sid):
            saved = await state.load_models(sid, "requests", list(rows))
            models = {}
            for endpoint, entries in rows.items():
                detector = RequestDetector(saved[endpoint], **DETECTOR_SETTINGS)
                events = detector.update(
                    now, [r[0] for r in entries],
                    errors=sum(1 for r in entries if r[1] >= 400),
                    failures=sum(1 for r in entries if _is_service_failure(r[1])),
                )
                for event in events:
                    if event["kind"] == "resolved":
                        ended.append((endpoint, event))
                    elif event["new_type"]:
                        opened.append((endpoint, event))
                models[endpoint] = detector.to_state()
            await state.save_models(sid, "requests", models)
    except LockError:
        # Another worker is holding this session for longer than we can wait.
        # The logs are stored; only this tick's detection is skipped.
        log.warning("detector for session %s is busy, skipped one tick", sid)
        return []

    for endpoint, event in ended:
        ids = await resolve_anomalies(sid, endpoint, ["latency_spike", "error_surge"], _timestamp())
        if resolved is not None:
            resolved.append({"endpoint": endpoint, "ids": ids, "resolved_at": _timestamp(),
                             "lasted_seconds": round(event["at"] - event["since"]),
                             "new_normal": event.get("new_normal", False)})
    return [await _describe_incident(sid, endpoint, event) for endpoint, event in opened]


async def _describe_incident(sid: str, endpoint: str, event: dict) -> dict:
    window = await state.get_feature_window(sid, endpoint)
    mv_score, mv_confidence = _multivariate_anomaly(window)
    kind = ALERT_TYPE[event["signal"]]
    rate, usual = event["rate"], event["baseline_rate"]
    started = max(0, round(event["at"] - event["onset"]))
    anomaly = {
        "detected_at": _timestamp(),
        "anomaly_type": kind,
        "endpoint": endpoint,
        "root_cause_chain": _build_evidence_chain(event, mv_confidence),
        "multivariate_score": round(mv_score, 3),
        "started_seconds_ago": started,
    }
    if kind == "latency_spike":
        forecast = holt_linear_forecast([row[0] for row in window], PREDICTION_WINDOW)
        slower = event["p95"] / max(event["baseline_p95"], 0.01)
        big = event["p50"] >= 3 * event["baseline_p50"] and event["p50"] - event["baseline_p50"] >= 100
        anomaly |= {
            "severity": "critical" if big else "warning",
            "description": (f"Slower than this endpoint's own normal: p95 {event['p95']:.0f}ms vs {event['baseline_p95']:.0f}ms "
                            f"({slower:.1f}x), median {event['p50']:.0f}ms vs {event['baseline_p50']:.0f}ms. "
                            f"Began about {started}s ago. Forecast average: {forecast:.0f}ms in {PREDICTION_WINDOW}s."),
            "avg_latency": round(window[-1][0], 1) if window else None,
            "p95_latency": round(event["p95"], 1),
            "baseline_p95": round(event["baseline_p95"], 1),
            "predicted_latency": round(max(0.0, forecast), 1),
        }
    else:
        against = (f"above the fixed {ANOMALY_ERROR_RATE_THRESHOLD * 100:.0f}% limit" if event["signal"] == "failure_limit"
                   else f"vs a normal {usual * 100:.1f}%")
        anomaly |= {
            "severity": "critical" if rate >= 0.35 else "warning",
            "description": f"Error surge: {rate * 100:.1f}% of {event['requests']} requests failing, {against}. Began about {started}s ago.",
            "error_rate": round(rate, 3),
            "baseline_error_rate": round(usual, 4),
        }
    return anomaly


def _build_evidence_chain(event: dict, mv_confidence: float = 0.0) -> list[dict]:
    """What the alert rests on. Every number is measured from this endpoint's
    own requests since the change began, next to its own healthy baseline."""
    sure, kind = _confidence(event["evidence"]), ALERT_TYPE[event["signal"]]
    if event["signal"] == "failure_limit":
        first = ("Error rate", f"{event['rate'] * 100:.1f}% of {event['requests']} requests failed in the last minute, "
                               f"over the fixed {ANOMALY_ERROR_RATE_THRESHOLD * 100:.0f}% limit")
    elif event["signal"] in ("errors", "error_burst"):
        first = ("Error rate", f"{event['rate'] * 100:.1f}% of {event['requests']} requests failed vs a "
                               f"{event['baseline_rate'] * 100:.1f}% baseline")
    else:
        first = ("Latency", f"{event['rate'] * 100:.0f}% of {event['requests']} requests took over {event['limit_ms']:.0f}ms, "
                            f"normally {event['baseline_rate'] * 100:.1f}% do")
    steps = [(*first, sure)]
    if kind == "error_surge" and event["p95"] > 1.5 * event["baseline_p95"] > 0:
        steps.append(("Latency", f"p95 also rose from {event['baseline_p95']:.0f}ms to {event['p95']:.0f}ms", sure))
    if event["signal"] != "failure_limit":
        steps.append(("Sustained change (CUSUM)",
                      f"Accumulated evidence {event['evidence']:.0f}, alert threshold {event['threshold']:.0f}: "
                      "a lasting change rather than a single odd request", sure))
    if mv_confidence > 0:
        steps.append(("Combined signal (Isolation Forest)",
                      f"Latency, errors and traffic together are more unusual than {mv_confidence * 100:.0f}% of recent ticks",
                      mv_confidence))
    return [{"step": i, "component": c, "signal": s, "confidence": p} for i, (c, s, p) in enumerate(steps, 1)]


# health ---------------------------------------------------------------------
async def _load_detectors(sid: str) -> dict[str, RequestDetector]:
    saved = await state.load_models(sid, "requests", await state.get_known_endpoints(sid))
    return {ep: RequestDetector(s, **DETECTOR_SETTINGS) for ep, s in sorted(saved.items()) if s}


async def get_health_snapshot(sid: str) -> dict:
    """Current health of every endpoint this session has traffic for. "Slow"
    always means slow for that endpoint, so until its normal is known only
    failing requests count against it."""
    detectors = await _load_detectors(sid)
    windows = await state.get_windows(sid, list(detectors))
    snapshot = {}
    for endpoint, detector in detectors.items():
        latencies, statuses = windows[endpoint]
        if not latencies:
            continue
        err_rate, avg = _error_rate(statuses), float(np.mean(latencies))
        failing = sum(map(_is_service_failure, statuses)) / len(statuses)
        base = detector.baseline() if detector.ready else None
        incident = detector.incident()

        if failing > 0.28 or (incident and incident["impact"] == "critical"):
            status = "critical"
        elif incident or failing > 0.08:
            status = "degraded"
        else:
            status = "healthy"

        uptime = round((1 - err_rate) * 100, 1)
        snapshot[endpoint] = {
            "status":         status,
            "avg_latency_ms": round(avg, 1),
            "p95_latency_ms": round(float(np.percentile(latencies, 95)), 1) if len(latencies) >= 5 else round(avg, 1),
            "error_rate":     round(err_rate, 3),
            "uptime_pct":     uptime,
            "error_budget_remaining_pct": round(error_budget_remaining(SLO_TARGET, uptime / 100) * 100, 1),
            "burn_rate":      round(burn_rate(SLO_TARGET, err_rate), 2),
            "sample_size":    len(latencies),
            "learning":       base is None,
            "normal_p50_ms":  round(base["p50"], 1) if base else None,
            "normal_p95_ms":  round(base["p95"], 1) if base else None,
            "incident_seconds": round(state.now() - incident["since"]) if incident else None,
        }
    return snapshot


# cross-endpoint -------------------------------------------------------------
# A dependency accounts for its caller's trouble when it added at least this
# share of the time or errors the caller gained. Chosen on real incidents, see
# scripts/benchmark_real_data.py. Without it, a dependency that is a few
# milliseconds slower would take the blame for a caller that is broken itself.
EXPLAINS_SHARE = 0.1


def _follow(links: dict[str, set[str]], start: str) -> set[str]:
    """Everything reachable from `start`, without `start` itself."""
    seen, queue = set(), [start]
    while queue:
        for name in links.get(queue.pop(), ()):
            if name not in seen:
                seen.add(name)
                queue.append(name)
    return seen - {start}


def _accounts_for(incidents: dict[str, dict], pairs) -> dict[str, set[str]]:
    """{endpoint: the callers, near or far, whose trouble it can account for}"""
    needs: dict[str, set[str]] = {}
    for caller, called in pairs:
        needs.setdefault(caller, set()).add(called)

    def added(ep: str) -> tuple[float, float]:
        i = incidents[ep]
        return max(0.0, i["p95"] - i["baseline_p95"]), max(0.0, i["error_rate"] - i["baseline_error_rate"])

    victims: dict[str, set[str]] = {}
    for caller in incidents:
        slower, failing = added(caller)
        for called in _follow(needs, caller) & incidents.keys():
            its_slower, its_failing = added(called)
            if (slower > 5 and its_slower >= EXPLAINS_SHARE * slower) or (failing > 0.02 and its_failing >= EXPLAINS_SHARE * failing):
                victims.setdefault(called, set()).add(caller)
    return {ep: _follow(victims, ep) for ep in incidents}


def rank_origins(incidents: dict[str, dict], pairs=()) -> list[tuple[str, float, list[str]]]:
    """Order simultaneously failing endpoints by how likely each is to be where
    the trouble started. An endpoint whose trouble is accounted for by one it
    calls is a victim, so it comes after those that are not. Within each group
    the one whose p95 (or error rate) grew most RELATIVE TO ITS OWN NORMAL is
    first: callers of a broken service also slow down, but they were slower to
    begin with. `pairs` are (caller, called). Returns (endpoint, growth factor,
    callers it accounts for), most likely origin first."""
    def growth(i: dict) -> float:
        latency = max(i["p95"], 5.0) / max(i["baseline_p95"], 5.0)
        errors = (i["error_rate"] + 0.02) / (i["baseline_error_rate"] + 0.02)
        return max(latency, errors)
    callers = _accounts_for(incidents, pairs)
    # Endpoints that call each other in a circle account for one another; that makes neither a victim.
    victim = {ep: any(ep in hit and other not in callers[ep] for other, hit in callers.items()) for ep in incidents}
    return sorted(((ep, growth(i), sorted(callers[ep])) for ep, i in incidents.items()), key=lambda x: (victim[x[0]], -x[1]))


async def run_anomaly_scan(sid: str, broadcast_fn, watching_since: float = 0.0) -> list[dict]:
    """Checks that look across endpoints or over longer spans than one tick.
    Stores and broadcasts what it finds, and returns the new anomalies.
    Traffic from before `watching_since` was not fully seen, so it is not judged."""
    found = await _scan_traffic(sid, broadcast_fn, watching_since)
    detectors = await _load_detectors(sid)
    incidents = {ep: i for ep, d in detectors.items() if (i := d.incident())}
    cascade = await _cascade(sid, incidents, len(detectors), broadcast_fn)
    if cascade:
        found.append(cascade)
    for anomaly in found:
        anomaly["id"] = await insert_anomaly(sid, anomaly)
        await broadcast_fn({"type": "anomaly", "data": anomaly})
    return found


async def _cascade(sid: str, incidents: dict[str, dict], total: int, broadcast_fn) -> dict | None:
    key = "multi_endpoint_cascade"
    active = await state.get_active_anomaly(sid, key)
    serious = [ep for ep, i in incidents.items() if i["impact"] == "critical"]
    if active:
        if len(incidents) < 2:
            await state.clear_active_anomaly(sid, key)
            await _announce_end(sid, "multiple", ["cascade_failure"], broadcast_fn)
        return None
    if len(incidents) < 2 or not serious:
        return None
    ranked = rank_origins(incidents, await calls.known(sid))
    origin, factor, callers = ranked[0]
    names = [ep for ep, *_ in ranked]
    basis = "its own normal" if incidents[origin].get("learned", True) else "its first readings (normal not learned yet)"
    share = round(len(names) / max(total, 1), 2)
    # How far the leader is ahead of the strongest rival, as a share of the two.
    # Callers whose trouble it accounts for are no rivals.
    rival = max((change for ep, change, _ in ranked[1:] if ep not in callers), default=None)
    lead = round(factor / (factor + rival), 2) if rival else 0.95
    if callers:
        listed = ", ".join(callers[:3]) + (", ..." if len(callers) > 3 else "")
        why = f"It changed {factor:.1f}x from {basis}, and it can account for the trouble in {listed}, which {'relies' if len(callers) == 1 else 'rely'} on it."
        signal = f"Changed {factor:.1f}x from {basis}, and can account for {listed} through the calls between them"
    else:
        why = f"It changed most relative to {basis} ({factor:.1f}x)."
        signal = f"Changed {factor:.1f}x from {basis}; next is {ranked[1][0]} at {ranked[1][1]:.1f}x"
    anomaly = {
        "detected_at": _timestamp(),
        "anomaly_type": "cascade_failure",
        "severity": "critical",
        "endpoint": "multiple",
        "description": (f"{len(names)} endpoints are failing together ({', '.join(names[:3])}{', ...' if len(names) > 3 else ''}). "
                        f"Most likely origin: {origin}. {why}"),
        "root_cause_chain": [
            {"step": 1, "component": f"Likely origin: {origin}", "confidence": lead, "signal": signal},
            {"step": 2, "component": "Affected endpoints", "confidence": share,
             "signal": f"{', '.join(names)} ({len(names)} of {total} monitored)"},
        ],
        "affected_endpoints": names,
        "origin": origin,
        "accounts_for": callers,
    }
    await state.set_active_anomaly(sid, key, anomaly)
    return anomaly


async def _announce_end(sid: str, endpoint: str, types: list[str], broadcast_fn) -> None:
    at = _timestamp()
    ids = await resolve_anomalies(sid, endpoint, types, at)
    await broadcast_fn({"type": "resolved", "data": {"endpoint": endpoint, "ids": ids, "resolved_at": at}})


# traffic volume -------------------------------------------------------------
def bucket_plan(sid: str) -> tuple[int, int]:
    """(seconds per bucket, buckets per day). Real sessions use real minutes and
    days; the simulator runs on its own compressed day."""
    return (60, 1440) if is_live_session(sid) else (SIM_DAY_SECONDS // BUCKETS_PER_DAY, BUCKETS_PER_DAY)


async def _scan_traffic(sid: str, broadcast_fn, watching_since: float = 0.0) -> list[dict]:
    """Once per closed time bucket: is each endpoint getting the traffic it
    usually gets at this time of day? Catches the failure no latency or error
    check can see, requests that never arrive."""
    seconds, per_day = bucket_plan(sid)
    bucket = int(state.now() // seconds) - 1
    if bucket * seconds < watching_since or not await state.claim(sid, f"bucket:{bucket}"):
        return []
    endpoints = await state.get_known_endpoints(sid)
    if not endpoints:
        return []
    totals = await state.get_buckets(sid, bucket, endpoints)
    saved = await state.load_models(sid, "traffic", endpoints)
    models, found = {}, []
    for endpoint in endpoints:
        detector = MetricDetector(per_day, saved[endpoint], counts=True, min_change=0.4)
        if saved[endpoint] is None:
            for index, requests in await get_traffic_history(sid, endpoint, per_day * BUCKET_HISTORY_DAYS):
                detector.update(index, requests)
        count = totals[endpoint]["requests"]
        result = detector.update(bucket, count)
        models[endpoint] = detector.to_state()
        if result["event"] == "opened":
            found.append(_describe_traffic(endpoint, count, seconds, result))
        elif result["event"] == "resolved":
            await _announce_end(sid, endpoint, ["traffic_drop", "traffic_surge"], broadcast_fn)
    await state.save_models(sid, "traffic", models)
    await upsert_seasonal_buckets(sid, bucket, [
        (ep, t["latency"] / t["requests"] if t["requests"] else 0.0,
         t["errors"] / t["requests"] if t["requests"] else 0.0, t["requests"]) for ep, t in totals.items()])
    if bucket % per_day == 0:
        await prune_old_buckets(sid, bucket - per_day * BUCKET_HISTORY_DAYS)
    return found


def _describe_traffic(endpoint: str, count: float, seconds: int, result: dict) -> dict:
    expected = max(0.0, result["expected"])
    dropped = result["direction"] == "below"
    basis = "for this time of day" if result["seasonal"] else "from recent traffic"
    return {
        "detected_at": _timestamp(),
        "anomaly_type": "traffic_drop" if dropped else "traffic_surge",
        "severity": "critical" if dropped and count <= 0.1 * expected else "warning",
        "endpoint": endpoint,
        "description": (f"Traffic {'drop' if dropped else 'surge'}: {count:.0f} requests in {seconds}s, "
                        f"about {expected:.0f} expected {basis}."),
        "root_cause_chain": [{
            "step": 1, "component": "Traffic volume", "confidence": round(min(0.99, max(0.0, 1 - 1 / max(abs(result["z"]), 1.0) ** 2)), 2),
            "signal": f"{count:.0f} requests vs {expected:.0f} expected {basis}, {abs(result['z']):.1f}x its usual variation",
        }],
        "requests": count,
        "expected_requests": round(expected, 1),
    }
