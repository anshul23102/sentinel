"""What the recent past looked like, rebuilt from the stored requests.

`snapshots` gives the health of every endpoint at each moment of the last few
minutes, so the interface can be rewound. `trace` gives the measurements around
one incident; it is saved with the incident, because raw requests are only kept
for minutes and an incident is read about for weeks."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import db
from anomaly_detector import get_health_snapshot
from state import WINDOW_SECONDS

STEP_SECONDS = 5
LEAD_SECONDS = 90        # of normal traffic shown before an incident began
TRACE_POINTS = 150
FORMAT = "%Y-%m-%dT%H:%M:%S"


def _time(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)


def _endpoints(incident: dict) -> list[str]:
    return incident.get("affected_endpoints") or ([] if incident["endpoint"] == "multiple" else [incident["endpoint"]])


def _status(endpoint: str, at: str, incidents: list[dict]) -> str:
    """The status an endpoint had at a moment, going by the incidents open then."""
    open_then = [i["severity"] for i in incidents if endpoint in _endpoints(i)
                 and i["detected_at"] <= at and (not i["resolved_at"] or i["resolved_at"] > at)]
    return "critical" if "critical" in open_then else "degraded" if open_then else "healthy"


async def snapshots(sid: str, minutes: int = 5) -> list[dict]:
    minutes = max(1, min(minutes, 14))      # raw requests are kept for 15
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=minutes)
    rows = await db.get_buckets(sid, (start - timedelta(seconds=WINDOW_SECONDS)).strftime(FORMAT), end.strftime(FORMAT), STEP_SECONDS)
    if not rows:
        return []
    now = await get_health_snapshot(sid)
    incidents = await db.get_recent_anomalies(sid, 200)
    buckets = {(r["bucket"], r["endpoint"]): r for r in rows}
    endpoints = sorted({r["endpoint"] for r in rows})
    span = WINDOW_SECONDS // STEP_SECONDS
    first = max(min(r["bucket"] for r in rows) + 1, int(start.timestamp()) // STEP_SECONDS)
    result = []
    for bucket in range(first, int(end.timestamp()) // STEP_SECONDS):
        at = datetime.fromtimestamp((bucket + 1) * STEP_SECONDS, timezone.utc)
        data = {}
        for endpoint in endpoints:
            # The same sliding minute that the live figures are measured over.
            recent = [r for b in range(bucket - span + 1, bucket + 1) if (r := buckets.get((b, endpoint)))]
            count = sum(r["req_count"] for r in recent)
            if not count:
                continue
            usual = now.get(endpoint, {})
            data[endpoint] = {
                "status": _status(endpoint, at.strftime(FORMAT), incidents),
                "avg_latency_ms": round(sum(r["avg_latency"] * r["req_count"] for r in recent) / count, 1),
                "error_rate": round(sum(r["errors"] for r in recent) / count, 3),
                "sample_size": count,
                "learning": usual.get("learning", True),
                "normal_p50_ms": usual.get("normal_p50_ms"),
                "normal_p95_ms": usual.get("normal_p95_ms"),
            }
        if data:
            result.append({"ts": int(at.timestamp() * 1000), "data": data})
    return result


async def trace(sid: str, incident_id: int) -> dict | None:
    """Per-endpoint measurements from before the incident until its end, or now."""
    incident = await db.get_anomaly(sid, incident_id)
    if incident is None:
        return None
    if (incident["trace"] or {}).get("complete"):
        return incident["trace"]
    began = _time(incident["detected_at"]) - timedelta(seconds=incident["started_seconds_ago"] or 0)
    start = began - timedelta(seconds=LEAD_SECONDS)
    end = _time(incident["resolved_at"]) if incident["resolved_at"] else datetime.now(timezone.utc)
    width = max(1, int((end - start).total_seconds() // TRACE_POINTS) + 1)
    series = defaultdict(list)
    for r in await db.get_buckets(sid, start.strftime(FORMAT), end.strftime(FORMAT), width, _endpoints(incident)):
        series[r["endpoint"]].append({
            "second": datetime.fromtimestamp(r["bucket"] * width, timezone.utc).strftime(FORMAT),
            "avg_latency": round(r["avg_latency"], 1), "req_count": r["req_count"], "errors": r["errors"],
        })
    # Whatever has been pruned since the beginning was saved while it was there.
    for endpoint, saved in (incident["trace"] or {}).get("series", {}).items():
        oldest = series[endpoint][0]["second"] if series[endpoint] else "9"
        series[endpoint] = [p for p in saved if p["second"] < oldest] + series[endpoint]
    return {"series": {ep: points for ep, points in series.items() if points}, "seconds": width,
            "complete": bool(incident["resolved_at"])}


async def keep_trace(sid: str, incident_id: int) -> None:
    found = await trace(sid, incident_id)
    if found and found["series"]:
        await db.save_trace(sid, incident_id, found)
