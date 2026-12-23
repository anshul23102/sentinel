"""Reads OpenTelemetry traces (OTLP over HTTP, JSON encoding).

Any service already instrumented with OpenTelemetry can be monitored by adding
one exporter to its collector. Only spans of kind SERVER are used: one per
request a service answered, with its route, status and duration.
"""
import re

SERVER = (2, "SPAN_KIND_SERVER")
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _attributes(items) -> dict:
    out = {}
    for item in items if isinstance(items, list) else []:
        value = item.get("value") if isinstance(item, dict) else None
        if isinstance(value, dict) and value:
            out[item.get("key")] = next(iter(value.values()))
    return out


def _route(raw) -> str | None:
    """The route template. Without one the span is unusable: raw URLs would turn
    every user id into an endpoint of its own."""
    if not isinstance(raw, str) or not raw:
        return None
    route = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", raw)      # Flask and Django: <int:id>
    route = route if route.startswith("/") else "/" + route
    return route if len(route) <= 200 and re.fullmatch(r"/[A-Za-z0-9_\-./:{}]*", route) else None


def _record(span: dict, service: str) -> dict | None:
    attrs = _attributes(span.get("attributes"))
    try:
        endpoint = _route(attrs.get("http.route"))
        status = int(attrs.get("http.response.status_code", attrs.get("http.status_code")))
        latency = (int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"])) / 1e6
    except (KeyError, TypeError, ValueError):
        return None
    if endpoint is None or not 100 <= status <= 599 or not 0 <= latency <= 600_000:
        return None
    method = str(attrs.get("http.request.method", attrs.get("http.method", "GET"))).upper()
    message = (span.get("status") or {}).get("message") if isinstance(span.get("status"), dict) else None
    return {"endpoint": endpoint, "status_code": status, "latency_ms": latency, "service": service,
            "method": method if method in METHODS else "GET",
            "error_message": str(message)[:500] if message and status >= 400 else None}


def read_traces(payload) -> tuple[list[dict], int]:
    """-> (request records, how many server spans could not be used)"""
    records, rejected = [], 0

    def items(parent, name):
        found = parent.get(name) if isinstance(parent, dict) else None
        return [x for x in found if isinstance(x, dict)] if isinstance(found, list) else []

    for resource in items(payload, "resourceSpans"):
        described = resource.get("resource")
        names = _attributes(described.get("attributes")) if isinstance(described, dict) else {}
        service = str(names.get("service.name") or "external")[:100]
        for scope in items(resource, "scopeSpans"):
            for span in items(scope, "spans"):
                if span.get("kind") not in SERVER:
                    continue
                record = _record(span, service)
                if record:
                    records.append(record)
                else:
                    rejected += 1
    return records, rejected
