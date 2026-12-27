import asyncio
import json
import os
from datetime import datetime, timezone
from groq import AsyncGroq, RateLimitError
from db import get_endpoint_stats, get_recent_anomalies, get_releases
from anomaly_detector import get_health_snapshot
import coverage
from session_manager import is_live_session
from prompt_guard import wrap_if_suspicious, SYSTEM_PROMPT_ADDENDUM

# AsyncGroq is the SDK's native async client (built on httpx.AsyncClient) —
# network I/O is genuinely non-blocking at the asyncio level, no thread
# offloading needed. An earlier version of this file used the sync Groq
# client wrapped in asyncio.to_thread plus a manual threading.Thread +
# asyncio.Queue bridge for streaming; this is simpler and has no extra
# moving parts, so it replaced that approach entirely.
_api_key = os.environ.get("GROQ_API_KEY", "")
# One quick retry only: waiting out a used-up allowance would hold a person, or
# the queue of incidents behind this one, for a minute or more.
_CLIENT_OPTIONS = {"max_retries": 1, "timeout": 30.0}
client = AsyncGroq(api_key=_api_key, **_CLIENT_OPTIONS) if _api_key else None
MODEL = "openai/gpt-oss-120b"  # llama-3.3-70b-versatile was retired by Groq — see README/commit history

def _get_client():
    global client, _api_key
    if client is None:
        _api_key = os.environ.get("GROQ_API_KEY", "")
        if _api_key:
            client = AsyncGroq(api_key=_api_key, **_CLIENT_OPTIONS)
    return client

# A cascade opens many incidents at once. Explaining them all at the same moment
# would use up the model's allowance per minute, so the rest wait their turn.
MAX_PARALLEL_ANALYSES = 2
_analysis_slots = asyncio.Semaphore(MAX_PARALLEL_ANALYSES)

MAX_HISTORY_CHARS = 4000        # per earlier message
MAX_REPORT_INCIDENTS = 12

BASE_SYSTEM_PROMPT = """You are Sentinel, an expert SRE AI embedded inside a live API monitoring dashboard.
You have real-time access to API health, error rates, latency metrics, and anomaly logs.

Personality:
- Direct, concise, sharp: engineers need fast answers at 3AM
- Match the tone to the question: diagnostic questions get structured analysis, follow-up questions get conversational replies
- Do NOT always repeat "Root Cause / Evidence / Fix Steps": only use that structure when you are doing a fresh diagnosis
- If someone asks a follow-up like "are you sure?", "why?", "tell me more", "how do I fix it?", respond conversationally based on what was already discussed
- Use technical terminology but be clear
- Describe a chain of causes in a sentence: the cart slowed down first, then checkout, which waits for it
- Write plain, short sentences. Never use em dashes, arrows, emoji or symbols in place of words
- Use bullet points and bold headers only when it aids clarity, not as a template

When diagnosing a fresh issue, look for:
1. Error cascades (one service failing causing others to fail)
2. Latency correlation (a slow database makes the API slow, then users time out)
3. Traffic patterns (sudden spikes, drops, rate limiting)
4. Service dependencies (root vs downstream victim)

How to read the data:
- normal_p50_ms and normal_p95_ms are what each endpoint usually does. Judge slowness against those, never against a generic idea of "fast".
- "learning": true means there is no baseline yet, so say that rather than guessing.
- A cascade's "origin" is an estimate, not a proven cause: the endpoint that changed most relative to its own normal, after setting aside callers whose trouble is accounted for by something they call.
- A release shortly before an incident is a strong lead, not proof. Say what would confirm it, such as rolling back and watching.
- "Blind spots" lists failures Sentinel could NOT detect in time at the moment. When asked whether everything is fine, a healthy endpoint with a blind spot is "nothing seen, but this would be missed", not "fine".
- Sentinel only observes. Never offer changes to its alert thresholds or sensitivity as a way to fix an incident.
- Separate what the numbers show from what you infer. If the logs do not show a cause, say what to check to find it.""" + SYSTEM_PROMPT_ADDENDUM

def _source_note(sid: str) -> str:
    if is_live_session(sid):
        return "\n\nThis session receives telemetry from a real service. You know nothing about its architecture beyond the data shown."
    return "\n\nThis session shows Tidewater, a simulated online shop used for practice."

def _compact(data) -> str:
    """No indentation: whitespace counts against the model's token allowance."""
    return json.dumps(data, separators=(",", ":"), default=str)

EMPTY_ANSWER = "The AI model returned an empty answer. Please try again."

def _apology(exc: Exception) -> str:
    """What the person sees when the model fails. The real reason is logged and
    never shown, because it can contain request details."""
    print(f"[AI] chat failed: {type(exc).__name__}: {exc}")
    if isinstance(exc, RateLimitError):
        return "The AI model has reached its usage limit for the moment. Please try again in about a minute. Detection and alerts are not affected."
    return "AI error: something went wrong generating a response. Please try again."

def _build_system_with_context(sid: str, health: dict, recent_anomalies: list, stats: list, blind: list[str] | None = None,
                               releases: list[dict] | None = None) -> str:
    """Inject live system state into the system message so user messages stay clean."""
    KEYS = {'anomaly_type', 'severity', 'endpoint', 'description', 'detected_at', 'resolved_at'}
    trimmed = [{k: v for k, v in a.items() if k in KEYS} for a in recent_anomalies[:5]]
    context_block = (
        "\n\n--- LIVE SYSTEM STATE (refreshed now) ---\n"
        "Health snapshot:\n" + _compact(health) + "\n\n"
        f"Recent anomalies ({len(recent_anomalies)} detected):\n"
        + _compact(trimmed) + "\n\n"
        "Blind spots right now:\n" + ("\n".join(blind[:12]) if blind else "none known") + "\n\n"
        "Latest releases (service and version):\n"
        + (_compact([{k: r[k] for k in ("released_at", "service", "version")} for r in releases]) if releases else "none reported") + "\n\n"
        "Endpoint stats (last 5 min):\n" + _compact(stats)
        + "\n--- END LIVE STATE ---"
    )
    return BASE_SYSTEM_PROMPT + _source_note(sid) + context_block

async def _generate(prompt: str, max_tokens: int = 600, system: str = BASE_SYSTEM_PROMPT) -> str:
    c = _get_client()
    if not c:
        return "AI unavailable: GROQ_API_KEY not configured."
    response = await c.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt}
        ],
        max_tokens=max_tokens,
        temperature=0.5,
        reasoning_effort="low",
    )
    return response.choices[0].message.content

async def analyze_anomaly(sid: str, anomaly: dict, recent_logs: list[dict]) -> dict:
    subject = anomaly.get("origin") or anomaly["endpoint"]
    log_summary = _summarize_logs(recent_logs, subject)
    health = await get_health_snapshot(sid)

    prompt = f"""ANOMALY: {anomaly['anomaly_type']} on {anomaly['endpoint']}, severity: {anomaly['severity']}
Description: {anomaly['description']}
Detected at: {anomaly['detected_at']}

Statistical evidence: {_compact(anomaly.get('root_cause_chain', []))}

System health at detection:
{_compact(health)}

Log data for {subject} (most recent requests):
{_compact(log_summary)}

Give a sharp SRE diagnosis: what is actually happening, why, and the top 3 immediate actions to resolve it.
Be specific to this anomaly and use actual numbers from the logs. Plain short sentences, no arrows or em dashes. Under 200 words."""

    model = MODEL
    try:
        if not _get_client():
            raise RuntimeError("GROQ_API_KEY not configured")
        async with _analysis_slots:
            analysis = await _generate(prompt, system=BASE_SYSTEM_PROMPT + _source_note(sid))
        if not analysis:
            raise RuntimeError("empty response")
    except Exception as e:
        # The incident still deserves an explanation when the model is
        # unreachable, so fall back to what the detector measured.
        print(f"[AI] using measured summary instead: {type(e).__name__}: {e}")
        analysis, model = _measured_summary(anomaly, health, log_summary), "measured summary (no AI)"
    return {
        "anomaly_id": anomaly.get("id"),
        "analysis": analysis,
        "analyzed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
        "model": model,
    }

def _measured_summary(anomaly: dict, health: dict, log_summary: dict) -> str:
    """A plain account of the incident, built only from measured facts."""
    lines = [anomaly["description"], "", "What the data shows:"]
    lines += [f"- {step['component']}: {step['signal']}" for step in anomaly.get("root_cause_chain", [])]
    if log_summary.get("unique_error_messages"):
        lines += ["", "Errors seen in the logs:"] + [f"- {m}" for m in log_summary["unique_error_messages"]]
    others = [ep for ep, h in health.items() if h["status"] != "healthy" and ep != anomaly["endpoint"]]
    lines += ["", f"Also unhealthy right now: {', '.join(others)}." if others else "No other endpoint is unhealthy right now."]
    return "\n".join(lines)

def _clean_history(conversation_history: list[dict]) -> list[dict]:
    """Keep only well-formed {role, content} items from the last 8 turns.

    `ChatRequest.history` is typed `list[dict]`, so Pydantic accepts arbitrary
    dicts; indexing `msg["role"]`/`msg["content"]` on a malformed item raised a
    KeyError that surfaced as an unhandled 500. Skip anything that isn't a dict
    with string role+content so one bad entry can't crash the request (#70).

    Only the two sides of a conversation are accepted: a caller who could add a
    "system" message would be rewriting the assistant's instructions.
    """
    cleaned = []
    for msg in (conversation_history or [])[-8:]:
        if not isinstance(msg, dict):
            continue
        role, content = msg.get("role"), msg.get("content")
        if role in ("user", "assistant") and isinstance(content, str):
            cleaned.append({"role": role, "content": content[:MAX_HISTORY_CHARS]})
    return cleaned


async def chat_stream(sid: str, message: str, conversation_history: list[dict]):
    """Streaming version — yields text chunks as they arrive from Groq."""
    health          = await get_health_snapshot(sid)
    recent_anomalies = await get_recent_anomalies(sid, 10)
    stats           = await get_endpoint_stats(sid, 5)

    system_with_context = _build_system_with_context(sid, health, recent_anomalies, stats, await coverage.for_assistant(sid), await get_releases(sid, 5))

    messages = [{"role": "system", "content": system_with_context}]
    messages.extend(_clean_history(conversation_history))
    messages.append({"role": "user", "content": wrap_if_suspicious(message)})

    c = _get_client()
    if not c:
        yield "AI unavailable: GROQ_API_KEY not configured."
        return

    try:
        stream = await c.chat.completions.create(
            model=MODEL,
            messages=messages,
            max_tokens=600,
            temperature=0.55,
            reasoning_effort="low",
            stream=True,
        )
        answered = False
        async for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta:
                answered = True
                yield delta
        if not answered:
            yield EMPTY_ANSWER
    except Exception as e:
        yield _apology(e)

async def chat(sid: str, message: str, conversation_history: list[dict]) -> str:
    health = await get_health_snapshot(sid)
    recent_anomalies = await get_recent_anomalies(sid, 10)
    stats = await get_endpoint_stats(sid, 5)

    # Live context goes into the system prompt ONCE — keeps conversation history clean
    # so the model can actually follow the thread instead of re-anchoring on the same data
    system_with_context = _build_system_with_context(sid, health, recent_anomalies, stats, await coverage.for_assistant(sid), await get_releases(sid, 5))

    messages = [{"role": "system", "content": system_with_context}]

    # Replay conversation history with clean messages (no embedded context blobs)
    messages.extend(_clean_history(conversation_history))

    # Current user message — just the raw text, no context injected here
    messages.append({"role": "user", "content": wrap_if_suspicious(message)})

    c = _get_client()
    if not c:
        return "AI unavailable: GROQ_API_KEY not configured."
    try:
        response = await c.chat.completions.create(
            model=MODEL,
            messages=messages,
            max_tokens=600,
            temperature=0.55,
            reasoning_effort="low",
        )
    except Exception as e:
        return _apology(e)
    return response.choices[0].message.content or EMPTY_ANSWER

_REPORT_KEYS = ("detected_at", "resolved_at", "severity", "anomaly_type", "endpoint", "description", "origin", "affected_endpoints", "release")

async def generate_incident_report(anomalies: list[dict]) -> str:
    """A report on the latest incidents, given newest first. Only the facts are
    sent: with every stored explanation included, a single report was larger
    than the model's free allowance for a whole minute."""
    latest = sorted(anomalies, key=lambda a: a["detected_at"])[-MAX_REPORT_INCIDENTS:]
    facts = [{k: a[k] for k in _REPORT_KEYS if a.get(k)} for a in latest]
    for fact, incident in list(zip(facts, latest))[-4:]:
        if explained := (incident.get("analysis") or {}).get("analysis"):
            fact["earlier_ai_explanation"] = explained[:500]
    prompt = f"""Write one concise incident report that covers all {len(facts)} of these alerts together, oldest first below. Several alerts close together usually describe the same event, so do not report on each one separately. All times are UTC. An alert without resolved_at is still open.

{_compact(facts)}

Use each of these headings exactly once:
## Incident Summary
[1-2 sentences]

## Root Cause
[Most likely cause with evidence]

## Impact
[Services affected, estimated user impact]

## Resolution Steps
[Numbered steps recommended. Nothing is known about steps already taken]

## Prevention
[2-3 specific actions to prevent recurrence]

Use only the facts above. Never state an action, event, person or time that is not in them, and say so when the cause is not known. Do not write a timeline, it is added separately. Plain short sentences, engineering-focused, under 350 words."""

    try:
        if not _get_client():
            raise RuntimeError("GROQ_API_KEY not configured")
        if report := await _generate(prompt, max_tokens=1200):
            # Written from the records, because a model asked for a timeline made
            # up plausible events, such as an engineer being paged.
            return report.strip() + "\n\n" + _timeline(latest)
        raise RuntimeError("empty response")
    except Exception as e:
        print(f"[AI] using measured report instead: {type(e).__name__}: {e}")
        return _measured_report(latest)

def _measured_report(incidents: list[dict]) -> str:
    """The same report without a model: what happened, when, and what is still open."""
    still = [a for a in incidents if not a.get("resolved_at")]
    where = sorted({e for a in incidents for e in (a.get("affected_endpoints") or [a["endpoint"]])})
    lines = ["## Incident report", "The AI model is not available right now, so this was written without the AI, from the measurements alone.", "",
             f"{len(incidents)} incident{'s' if len(incidents) != 1 else ''}, {len(still)} still open. Endpoints affected: {', '.join(where)}."]
    return "\n".join(lines) + "\n\n" + _timeline(incidents)

def _timeline(incidents: list[dict]) -> str:
    lines = ["## Timeline (UTC)"]
    for a in incidents:
        end = f"over at {a['resolved_at'].replace('T', ' ')}" if a.get("resolved_at") else "still open"
        lines.append(f"- {a['detected_at'].replace('T', ' ')}, {a['severity']}, {a['endpoint']}, {end}. {a['description']}")
    return "\n".join(lines)

def _summarize_logs(logs: list[dict], endpoint: str) -> dict:
    endpoint_logs = [entry for entry in logs if entry["endpoint"] == endpoint]
    if not endpoint_logs:
        return {"message": "No logs found for this endpoint"}

    total = len(endpoint_logs)
    # Count any failure (>= 400), matching the anomaly detector's error-surge
    # threshold. Counting only >= 500 handed the LLM "error_count: 0" during
    # 4xx surges (e.g. 429 rate-limit cascades) it was asked to diagnose.
    errors = [entry for entry in endpoint_logs if entry["status_code"] >= 400]
    latencies = [entry["latency_ms"] for entry in endpoint_logs]
    error_msgs = list({entry["error_message"] for entry in errors if entry.get("error_message")})[:5]

    return {
        "total_requests": total,
        "error_count": len(errors),
        "error_rate": round(len(errors) / total, 3) if total else 0,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else 0,
        "max_latency_ms": max(latencies) if latencies else 0,
        "unique_error_messages": error_msgs,
        "status_distribution": _count_by(endpoint_logs, "status_code"),
    }

def _count_by(items: list[dict], key: str) -> dict:
    counts: dict = {}
    for item in items:
        val = str(item.get(key, "unknown"))
        counts[val] = counts.get(val, 0) + 1
    return dict(sorted(counts.items()))

