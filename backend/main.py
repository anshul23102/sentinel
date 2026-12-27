import asyncio
import csv
import io
import json
import os
import re
import time
import uuid
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, Path, Request, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

load_dotenv()

from db import init_db, ping as db_ping, bulk_insert_logs, get_recent_logs, get_recent_anomalies, get_endpoint_stats, get_timeseries, insert_anomaly, prune_old_logs, prune_old_anomalies, prune_abandoned, delete_session_data, save_analysis, get_releases, get_services  # noqa: E402
from log_generator import run_generator, set_scenario, get_current_scenario, SCENARIOS  # noqa: E402
from anomaly_detector import process_log_batch, get_health_snapshot, restore_learned, run_anomaly_scan, save_learned  # noqa: E402
from ai_agent import analyze_anomaly, chat, chat_stream, generate_incident_report  # noqa: E402
from ratelimit import rate_limit, require_api_key  # noqa: E402
from task_supervisor import TaskSupervisor, SupervisorConfig  # noqa: E402
import blind_spots  # noqa: E402
import calls  # noqa: E402
import coverage  # noqa: E402
import mutes  # noqa: E402
import notify  # noqa: E402
import releases  # noqa: E402
import otlp  # noqa: E402
import replay  # noqa: E402
import session_manager  # noqa: E402
from session_manager import is_live_session  # noqa: E402
import state  # noqa: E402

# Synthetic traffic rate per session's log_pipeline. 30 rps is the real
# demo/production rate. Every unique session id — including a throwaway one
# a test creates just to check an HTTP status code — runs this generator
# continuously in the background until reaped, so a low-traffic environment
# like CI (a handful of concurrently-active sessions, but each generating
# real Redis writes at full rate) benefits from being able to turn this
# down without changing the actual demo experience for real visitors.
LOG_RPS = int(os.environ.get("SENTINEL_LOG_RPS", "30"))

# One supervisor for every session's background tasks — register()/start_task()
# per session with a unique name, stop_task() on reap. Auto-restarts a crashed
# log_pipeline/periodic_scan with exponential backoff instead of leaving that
# session's simulated world silently dead until the whole process restarts.
supervisor = TaskSupervisor(SupervisorConfig(initial_backoff=1.0, max_backoff=60.0, backoff_multiplier=2.0))

# Per-session "did the pipeline actually complete a cycle recently" — surfaced
# on /api/health so a stuck-but-not-crashed pipeline is visible, not just a
# crashed one (which the supervisor's own status already covers).
_last_monitoring_cycle: dict[str, float] = {}

# WebSocket connection manager — keyed by session, so a broadcast for one
# visitor's simulated world only ever reaches that visitor's own tabs.
class ConnectionManager:
    def __init__(self):
        self.active: dict[str, list[WebSocket]] = {}

    async def connect(self, sid: str, ws: WebSocket, subprotocol: str | None = None):
        await ws.accept(subprotocol=subprotocol)
        self.active.setdefault(sid, []).append(ws)

    def disconnect(self, sid: str, ws: WebSocket):
        if sid in self.active and ws in self.active[sid]:
            self.active[sid].remove(ws)
            if not self.active[sid]:
                del self.active[sid]

    async def broadcast(self, sid: str, message: dict):
        """Reach every tab of this session, whichever worker it is connected
        to: publish once, and each worker delivers to its own sockets."""
        await state.publish_event(sid, message)

    async def deliver(self, sid: str, message: dict):
        """Send concurrently, not one-by-one — a sequential loop lets dead
        connections stack: if N dead sockets each burn the timeout, a single
        broadcast can take N*timeout, and since log_pipeline calls broadcast
        every second, ticks pile up faster than they drain and peg the CPU."""
        conns = self.active.get(sid)
        if not conns:
            return

        async def _send(ws: WebSocket) -> WebSocket | None:
            try:
                await asyncio.wait_for(ws.send_json(message), timeout=1)
                return None
            except Exception:
                return ws

        results = await asyncio.gather(*(_send(ws) for ws in conns))
        for ws in results:
            if ws is not None:
                self.disconnect(sid, ws)

manager = ConnectionManager()

async def relay_events():
    """Carry events from Redis to this worker's sockets. Sessions are handled
    concurrently so one stalled browser cannot hold up everyone else, while a
    per-session lock keeps each session's own events in order."""
    locks: dict[str, asyncio.Lock] = {}
    running: set[asyncio.Task] = set()

    async def _in_order(sid: str, message: dict):
        async with locks.setdefault(sid, asyncio.Lock()):
            await manager.deliver(sid, message)

    async for sid, message in state.events():
        if sid not in manager.active:
            locks.pop(sid, None)
            continue
        task = asyncio.create_task(_in_order(sid, message))
        running.add(task)
        task.add_done_callback(running.discard)

# ── Session identity ────────────────────────────────────────────────────────
# A caller can put whatever string it wants in X-Session-Id — the frontend
# always sends a crypto.randomUUID(), but nothing on the wire enforces that.
# Bound the shape so a hostile caller can't hand this process an arbitrarily
# large or control-character-laden key that ends up embedded in Redis keys
# and Postgres rows on every downstream write.
_SID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")

# Every unauthenticated caller can mint a brand-new session id and get one
# for free — that's the point, for anonymous demo visitors. But an unbounded
# rate of *new* sessions each spins up its own traffic generator + detector
# background tasks and Postgres/Redis footprint, so without a limit here a
# single script looping with a fresh id per request exhausts the process
# long before the idle reaper (session_manager.IDLE_TIMEOUT) ever runs.
# This only throttles *creating* a new world — a returning visitor touching
# their existing session is never rate-limited by it.
_new_session_rate_limit = rate_limit("new_session", limit=10, window_seconds=60)

_wrong_key_limit = rate_limit("wrong_key", limit=20, window_seconds=60)

async def get_session_id(request: Request, x_session_id: Optional[str] = Header(None), x_session_key: Optional[str] = Header(None)) -> str:
    """Every REST call and WebSocket connection resolves to a session id.
    The frontend generates one UUID per browser and sends it on every
    request; a caller with no header (curl, a fresh test) gets a fresh
    ephemeral session rather than falling into one shared global world."""
    sid = x_session_id or str(uuid.uuid4())
    if not _SID_PATTERN.fullmatch(sid):
        raise HTTPException(400, "Invalid session id")
    if not session_manager.key_accepted(sid, x_session_key):
        await _wrong_key_limit(request)
        raise HTTPException(401, "This session is private: send its key in the X-Session-Key header")
    if not session_manager.session_exists(sid):
        await _new_session_rate_limit(request)
    try:
        await _ensure_session(sid)
    except session_manager.CapacityExceeded:
        raise HTTPException(503, "Sentinel is at capacity — please try again shortly")
    session_manager.touch(sid)
    return sid

async def _ensure_session(sid: str):
    async def _start() -> list[asyncio.Task]:
        supervisor.register(f"periodic_scan:{sid}", lambda: periodic_scan(sid))
        await supervisor.start_task(f"periodic_scan:{sid}")
        tasks = [supervisor._tasks[f"periodic_scan:{sid}"].task]
        if not is_live_session(sid):
            supervisor.register(f"log_pipeline:{sid}", lambda: log_pipeline(sid))
            await supervisor.start_task(f"log_pipeline:{sid}")
            tasks.insert(0, supervisor._tasks[f"log_pipeline:{sid}"].task)
        return tasks
    await session_manager.ensure_running(sid, _start)

# ── Background pipeline (per session) ───────────────────────────────────────
async def _detect_and_publish(sid: str, logs: list[dict]) -> list[dict]:
    """The shared detection step for BOTH data sources (the built-in simulator
    and POST /api/ingest): run the detector over a batch of log dicts, persist
    each new anomaly, push it to the session's dashboards, and kick off AI
    root-cause analysis without blocking. Returns the anomalies it raised."""
    resolved: list[dict] = []
    new_anomalies = await process_log_batch(sid, logs, resolved)
    for ended in resolved:
        await manager.broadcast(sid, {"type": "resolved", "data": ended})
    notify.resolved(sid, await mutes.announced(sid, resolved))
    await mutes.mark(sid, new_anomalies)
    for anomaly in new_anomalies:
        # Insert FIRST so anomaly has an ID before AI analysis references it
        anomaly_id     = await insert_anomaly(sid, anomaly)
        anomaly["id"]  = anomaly_id
        await manager.broadcast(sid, {"type": "anomaly", "data": anomaly})
        _start_ai_analysis(sid, anomaly)
    notify.alerts(sid, new_anomalies)
    await _keep_traces(sid, [i for ended in resolved for i in ended["ids"]])
    return new_anomalies

_ai_tasks: set[asyncio.Task] = set()   # asyncio only keeps weak references to tasks

def _start_ai_analysis(sid: str, anomaly: dict) -> None:
    """Explain an anomaly in the background; its id is already set."""
    task = asyncio.create_task(_async_ai_analysis(sid, anomaly))
    _ai_tasks.add(task)
    task.add_done_callback(_ai_tasks.discard)

async def log_pipeline(sid: str):
    """One session's pipeline: generate logs → detect anomalies → broadcast,
    scoped entirely to that session's own simulated world."""
    async def broadcast_and_detect(message: dict):
        if message["type"] == "logs":
            await _detect_and_publish(sid, message["data"])
        await manager.broadcast(sid, message)

    await run_generator(sid, broadcast_and_detect, rps=LOG_RPS,
                        should_run=lambda: state.hold_lease(sid, "log_pipeline"))

async def _keep_traces(sid: str, ids: list[int]) -> None:
    for incident_id in ids:
        try:
            await replay.keep_trace(sid, incident_id)
        except Exception as e:
            print(f"[replay] could not save the trace of incident {incident_id}: {type(e).__name__}: {e}")

async def _async_ai_analysis(sid: str, anomaly: dict):
    """Run AI root cause analysis in background and broadcast result."""
    if anomaly.get("id") is not None:
        await _keep_traces(sid, [anomaly["id"]])     # the lead-up, before it is pruned
    try:
        # A cascade is best explained by the endpoint it probably started at.
        recent_logs = await get_recent_logs(sid, 120, anomaly.get("origin") or anomaly["endpoint"])
        result      = await analyze_anomaly(sid, anomaly, recent_logs)
        if anomaly.get("id") is not None:
            await save_analysis(sid, anomaly["id"], result)
        await manager.broadcast(sid, {"type": "ai_analysis", "data": result})
    except Exception as e:
        print(f"[AI] Analysis failed for {anomaly.get('endpoint')}: {e}")

async def periodic_scan(sid: str):
    """Every 5s, for one session: run the cross-endpoint and traffic checks,
    broadcast health and prune old rows. Only the worker holding the session's
    lease does the work; the others stand by to take over."""
    tick = 0
    while True:
        await asyncio.sleep(5)
        tick += 1
        if session_manager.in_use(sid):
            await state.touch_session(sid, ttl=90)
        if not await state.hold_lease(sid, "periodic_scan"):
            _last_monitoring_cycle[sid] = time.time()
            continue
        ended: list[dict] = []

        async def publish(message: dict):
            if message["type"] == "resolved":
                ended.append(message["data"])
            await manager.broadcast(sid, message)

        found = await run_anomaly_scan(sid, publish, await state.watching_since(sid))
        for anomaly in found:
            _start_ai_analysis(sid, anomaly)
        notify.alerts(sid, found)
        notify.resolved(sid, await mutes.announced(sid, ended))
        if await mutes.expire(sid):
            await manager.broadcast(sid, {"type": "mutes", "data": await mutes.overview(sid)})
        await _keep_traces(sid, [i for e in ended for i in e["ids"]])
        health = await get_health_snapshot(sid)
        await manager.broadcast(sid, {"type": "health", "data": health})
        _last_monitoring_cycle[sid] = time.time()
        if session_manager.is_registered(sid) or session_manager.in_use(sid):
            await _refresh_coverage(sid)
        if tick % 12 == 0 and session_manager.is_registered(sid):
            await save_learned(sid)
        # Prune old rows every 60s to keep the DB lean: logs (15 min) and
        # the anomalies table (24h), which otherwise grows unbounded for
        # any session that stays alive longer than the reaper's idle timeout.
        if tick % 12 == 0:
            await prune_old_logs(sid, minutes=15)
            # A company needs last month's incidents; a demo visitor does not.
            await prune_old_anomalies(sid, minutes=43200 if session_manager.is_registered(sid) else 1440)

async def _refresh_coverage(sid: str):
    """Re-examine one endpoint for blind spots. Never allowed to stop monitoring."""
    try:
        lost = await coverage.refresh(sid)
        await manager.broadcast(sid, {"type": "coverage", "data": await coverage.overview(sid)})
        # Extra caution after an alert wears off by itself, and once a day per
        # endpoint is enough for the rest: quiet nights come round every night.
        if lost and lost["why"]["cause"] != "recent_alerts" and await mutes.not_muted(sid, lost["endpoint"]) and await state.claim(sid, f"blind:{lost['endpoint']}", ttl=86400):
            notify.send(sid, "coverage", [coverage.describe_gaps(lost)], [lost])
    except Exception as exc:
        print(f"[coverage] {sid}: {type(exc).__name__}: {exc}", flush=True)

async def _cleanup_session(sid: str):
    print(f"[session] reaping idle session {sid}", flush=True)
    # session_manager's reaper already cancelled the raw tasks directly —
    # this just unregisters them from the supervisor too, so a reaped
    # session's entries don't linger in supervisor._tasks forever.
    await supervisor.stop_task(f"log_pipeline:{sid}")
    await supervisor.stop_task(f"periodic_scan:{sid}")
    _last_monitoring_cycle.pop(sid, None)
    if await state.session_alive(sid):
        return   # still open on another worker: its data is not ours to delete
    await delete_session_data(sid)

async def sweep_loop(every: float = 3600):
    """The reaper only knows the sessions of this process, so whatever a restart
    left behind is removed here. Without it, that data would stay forever."""
    while True:
        try:
            await prune_abandoned(list(session_manager.LIVE_KEYS))
        except Exception as exc:
            print(f"[session] could not remove abandoned data: {type(exc).__name__}: {exc}", flush=True)
        await asyncio.sleep(every)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    reaper = asyncio.create_task(session_manager.reaper_loop(_cleanup_session))
    sweeper = asyncio.create_task(sweep_loop())
    supervisor.register("relay_events", relay_events)
    await supervisor.start_task("relay_events")
    # Registered services are watched from the first second, not from the first
    # request: if they went down while Sentinel was down, no request may come.
    for sid in session_manager.LIVE_KEYS:
        restored = await restore_learned(sid)
        await _ensure_session(sid)
        print(f"[session] watching {sid}" + (f", {restored} endpoints restored" if restored else ""), flush=True)
    try:
        yield
    finally:
        reaper.cancel()
        sweeper.cancel()
        await supervisor.stop_task("relay_events")
        await supervisor.shutdown()
        coverage.shutdown()

app = FastAPI(title="Sentinel — API Intelligence Platform", lifespan=lifespan)

@app.exception_handler(RequestValidationError)
async def refuse_input(request: Request, exc: RequestValidationError):
    """Say what is wrong without repeating the input: a value like Infinity has
    no JSON form, so repeating it turned a refusal into a server error."""
    return JSONResponse({"detail": [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]}, status_code=422)

class BodyLimit:
    """Refuse a request body over the largest size any route accepts, before it
    is read into memory. Ingest applies their own, tighter limits."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        size = 0

        async def counted():
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > MAX_OTLP_BODY_BYTES:
                raise HTTPException(413, f"Request body too large (max {MAX_OTLP_BODY_BYTES} bytes)")
            return message
        await self.app(scope, counted, send)

app.add_middleware(BodyLimit)

# CORS_ORIGINS: comma-separated allowlist. Defaults to local dev only —
# a deployed frontend must set this explicitly rather than relying on "*",
# which allows any site on the internet to call this API from a browser.
_cors_origins = os.environ.get("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _cors_origins.split(",") if o.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Orchestrator probes. Deliberately NOT session-scoped: /api/health creates a
# session (and its background tasks) for any caller with a fresh id, so a
# probe that polled it every few seconds would mint sessions forever.
@app.get("/healthz")
async def healthz():
    """Liveness: the process is up and the event loop is responsive."""
    return {"status": "ok"}

@app.get("/readyz")
async def readyz():
    """Readiness: can this instance actually serve traffic, i.e. are both
    Postgres and Redis reachable right now. 503 (not 500) when they aren't, so
    a load balancer or `docker compose --wait` treats it as "not ready yet"."""
    checks: dict[str, str] = {}
    try:
        await db_ping()
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"unavailable: {type(exc).__name__}"
    try:
        await asyncio.wait_for(state.get_client().ping(), timeout=3)
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"unavailable: {type(exc).__name__}"
    ready = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ready" if ready else "not_ready", "checks": checks},
                        status_code=200 if ready else 503)

# REST endpoints
# GET routes are read-only but were previously completely unguarded — no
# auth, no rate limit — while every mutating/AI-cost route already had one.
# A generous per-IP limit here still stops unbounded scraping/DoS without
# affecting normal dashboard polling (the WebSocket carries most live
# updates; these are occasional fetches, not a tight poll loop).
@app.get("/api/health", dependencies=[Depends(rate_limit("health", limit=120, window_seconds=60))])
async def health(sid: str = Depends(get_session_id)):
    health_data = dict(await get_health_snapshot(sid))
    pipeline_status = supervisor.get_task_status(f"log_pipeline:{sid}")
    scan_status     = supervisor.get_task_status(f"periodic_scan:{sid}")
    health_data["_monitoring"] = {
        "connected_websocket_clients": len(manager.active.get(sid, [])),
        "last_monitoring_cycle": _last_monitoring_cycle.get(sid),
        "log_pipeline_running": pipeline_status.get("running", False),
        "anomaly_detector_running": scan_status.get("running", False),
    }
    return health_data

@app.get("/api/logs", dependencies=[Depends(rate_limit("logs", limit=60, window_seconds=60))])
async def logs(limit: int = 100, endpoint: Optional[str] = None, sid: str = Depends(get_session_id)):
    return await get_recent_logs(sid, limit, endpoint)

@app.get("/api/anomalies", dependencies=[Depends(rate_limit("anomalies", limit=60, window_seconds=60))])
async def anomalies(limit: int = 20, sid: str = Depends(get_session_id)):
    return await get_recent_anomalies(sid, limit)

@app.get("/api/stats", dependencies=[Depends(rate_limit("stats", limit=60, window_seconds=60))])
async def stats(minutes: int = 5, sid: str = Depends(get_session_id)):
    return await get_endpoint_stats(sid, minutes)

@app.get("/api/timeseries", dependencies=[Depends(rate_limit("timeseries", limit=60, window_seconds=60))])
async def timeseries(minutes: int = 10, sid: str = Depends(get_session_id)):
    return await get_timeseries(sid, minutes)

@app.get("/api/replay", dependencies=[Depends(rate_limit("replay", limit=20, window_seconds=60))])
async def get_replay(minutes: int = 5, sid: str = Depends(get_session_id)):
    """The health of every endpoint at each moment of the last few minutes."""
    return await replay.snapshots(sid, minutes)

@app.get("/api/incidents/{incident_id}/trace", dependencies=[Depends(rate_limit("trace", limit=60, window_seconds=60))])
async def get_trace(incident_id: int = Path(..., ge=1, le=2**63 - 1), sid: str = Depends(get_session_id)):
    """What was measured around one incident, from before it began."""
    found = await replay.trace(sid, incident_id)
    if found is None:
        raise HTTPException(status_code=404, detail="No such incident")
    return found

@app.get("/api/scenario", dependencies=[Depends(rate_limit("scenario-get", limit=60, window_seconds=60))])
async def get_scenario(sid: str = Depends(get_session_id)):
    return {"current": await get_current_scenario(sid), "available": list(SCENARIOS.keys())}

@app.get("/api/calls", dependencies=[Depends(rate_limit("calls", limit=60, window_seconds=60))])
async def get_calls(sid: str = Depends(get_session_id)):
    """Which endpoint calls which, as [caller, called] pairs read from traces."""
    return await calls.known(sid)

@app.get("/api/coverage", dependencies=[Depends(rate_limit("coverage", limit=60, window_seconds=60))])
async def get_coverage(sid: str = Depends(get_session_id)):
    """What would be missed right now, per endpoint."""
    return await coverage.overview(sid)

class ReleaseRequest(BaseModel):
    version: str = Field(..., pattern=releases.NAME)
    service: Optional[str] = Field(None, pattern=releases.NAME)

@app.get("/api/releases", dependencies=[Depends(rate_limit("releases-get", limit=60, window_seconds=60))])
async def list_releases(limit: int = 50, sid: str = Depends(get_session_id)):
    """Recent releases, latest first."""
    return await get_releases(sid, limit)

@app.post("/api/releases", dependencies=[Depends(rate_limit("releases", limit=30, window_seconds=60)), Depends(require_api_key)])
async def report_release(req: ReleaseRequest, sid: str = Depends(get_session_id)):
    """A release process says that a new version is going out now. The time is
    the server's, as everywhere. Without a service it concerns all of them."""
    release = await releases.record(sid, req.version, req.service)
    if release:
        await manager.broadcast(sid, {"type": "release", "data": release})
    serving = await get_services(sid)
    reached = set().union(*serving.values()) if req.service is None else serving.get(req.service, set())
    # An empty list tells the caller that the name matches no monitored service.
    return {"recorded": release is not None, "release": release, "endpoints": sorted(reached)}

MAX_ENDPOINTS_PER_SESSION  = 100          # distinct endpoints a session may ever track

class MuteRequest(BaseModel):
    endpoints: Optional[list[str]] = Field(None, min_length=1, max_length=MAX_ENDPOINTS_PER_SESSION)
    minutes: int = Field(..., ge=0, le=mutes.MAX_MINUTES)

@app.get("/api/mutes", dependencies=[Depends(rate_limit("mutes-get", limit=60, window_seconds=60))])
async def list_mutes(sid: str = Depends(get_session_id)):
    return await mutes.overview(sid)

@app.post("/api/mutes", dependencies=[Depends(rate_limit("mutes", limit=30, window_seconds=60)), Depends(require_api_key)])
async def set_mute(req: MuteRequest, sid: str = Depends(get_session_id)):
    """Hold back the messages about these endpoints, or about everything if
    none are named, for so many minutes. 0 ends a mute. Muting again replaces
    the end. Incidents are detected, stored and shown as always."""
    if not notify.sends(sid):
        raise HTTPException(409, "This session sends no alerts, so there is nothing to mute.")
    if req.minutes == 0:
        await mutes.end(sid, req.endpoints)
    else:
        if unknown := set(req.endpoints or []) - set(await state.get_known_endpoints(sid)):
            raise HTTPException(404, f"Sentinel has not seen {', '.join(sorted(unknown))[:300]}")
        await mutes.start(sid, req.endpoints, req.minutes)
    current = await mutes.overview(sid)
    await manager.broadcast(sid, {"type": "mutes", "data": current})
    return current

class RehearseRequest(BaseModel):
    endpoint: str = Field(..., max_length=200)
    fault: Literal["slowdown", "hanging", "errors", "silence"]
    size: float

@app.post("/api/rehearse", dependencies=[Depends(rate_limit("rehearse", limit=30, window_seconds=60)), Depends(require_api_key)])
async def rehearse(req: RehearseRequest, sid: str = Depends(get_session_id)):
    """If this failure happened now, would we know? Runs on a private copy of
    the detector: nothing is sent to the service and no alert is raised."""
    sizes = blind_spots.SIZES[req.fault]
    if not sizes[0] <= req.size <= sizes[-1]:
        raise HTTPException(422, f"size for {req.fault} must be between {sizes[0]} and {sizes[-1]}")
    if req.endpoint not in await state.get_known_endpoints(sid):
        raise HTTPException(404, "Sentinel has not seen this endpoint")
    return await coverage.what_if(sid, req.endpoint, req.fault, req.size)

class ScenarioRequest(BaseModel):
    scenario: str
    intensity: float = Field(1.0, ge=0.1, le=2, allow_inf_nan=False)

@app.post("/api/scenario", dependencies=[Depends(rate_limit("scenario", limit=20, window_seconds=60)), Depends(require_api_key)])
async def inject_scenario(req: ScenarioRequest, sid: str = Depends(get_session_id)):
    if is_live_session(sid):
        raise HTTPException(409, "Failure simulation is disabled for live-* sessions: they only ever contain data sent to /api/ingest.")
    if req.scenario not in SCENARIOS:
        raise HTTPException(400, f"Unknown scenario. Valid: {list(SCENARIOS.keys())}")
    if service := SCENARIOS[req.scenario].get("releases"):
        number = 1 + sum(r["service"] == service for r in await get_releases(sid, 1000))
        if release := await releases.record(sid, f"2.{number}.0", service):
            await manager.broadcast(sid, {"type": "release", "data": release})
    await set_scenario(sid, req.scenario, req.intensity)
    await manager.broadcast(sid, {
        "type": "scenario_change",
        "data": {
            "scenario":    req.scenario,
            "description": SCENARIOS[req.scenario]["description"],
            "intensity":   req.intensity,
        }
    })
    return {"status": "ok", "scenario": req.scenario}

class ChatRequest(BaseModel):
    message: str = Field(..., max_length=2000)
    history: list[dict] = Field([], max_length=100)

@app.post("/api/chat", dependencies=[Depends(rate_limit("chat", limit=10, window_seconds=60)), Depends(require_api_key)])
async def chat_endpoint(req: ChatRequest, sid: str = Depends(get_session_id)):
    response = await chat(sid, req.message, req.history)
    return {"response": response}

@app.post("/api/chat/stream", dependencies=[Depends(rate_limit("chat", limit=10, window_seconds=60)), Depends(require_api_key)])
async def chat_stream_endpoint(req: ChatRequest, sid: str = Depends(get_session_id)):
    """Server-Sent Events streaming chat — tokens arrive as they're generated."""
    async def event_generator():
        try:
            async for chunk in chat_stream(sid, req.message, req.history):
                # SSE format: data: <text>\n\n
                yield f"data: {json.dumps({'token': chunk})}\n\n"
        except Exception as e:
            print(f"[AI] stream failed: {type(e).__name__}: {e}", flush=True)
            yield f"data: {json.dumps({'error': 'something went wrong, please try again'})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":  "no-cache",
            "X-Accel-Buffering": "no",
        }
    )

@app.post("/api/incident-report", dependencies=[Depends(rate_limit("incident-report", limit=5, window_seconds=60)), Depends(require_api_key)])
async def incident_report(sid: str = Depends(get_session_id)):
    anomalies_data = await get_recent_anomalies(sid, 20)
    if not anomalies_data:
        return {"report": "No anomalies detected in the current monitoring window."}
    report = await generate_incident_report(anomalies_data)
    return {"report": report}

@app.get("/api/incidents/export", dependencies=[Depends(rate_limit("export", limit=10, window_seconds=60))])
async def export_incidents(format: str = "csv", limit: int = 1000, sid: str = Depends(get_session_id)):
    # Bound the export so it can't materialize an unbounded result — same
    # clamp db.py applies at the query boundary, enforced again here since
    # `limit` is a raw query param.
    limit = max(1, min(limit, 10000))
    incidents = await get_recent_anomalies(sid, limit)

    if format.lower() == "json":
        content = json.dumps(incidents, indent=2, default=str)
        return StreamingResponse(
            io.StringIO(content),
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=sentinel_incidents.json"},
        )

    output = io.StringIO()
    if incidents:
        # root_cause_chain is a list (already parsed by get_recent_anomalies)
        # — flatten it to a string so it fits a CSV cell instead of breaking
        # the writer on a non-scalar value.
        rows = [{**row, "root_cause_chain": json.dumps(row.get("root_cause_chain", [])),
                 "affected_endpoints": " ".join(row.get("affected_endpoints") or []),
                 "accounts_for": " ".join(row.get("accounts_for") or []),
                 "release": " ".join(filter(None, ((row.get("release") or {}).get(k) for k in ("service", "version")))),
                 "analysis": (row.get("analysis") or {}).get("analysis", "")} for row in incidents]
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    else:
        output.write("No incidents found")
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=sentinel_incidents.csv"},
    )

# ── Real log ingestion ─────────────────────────────────────────────────────
# Everything above this point can run on Sentinel's built-in traffic
# simulator. This is the other data source: a real service posts its own
# request telemetry here and it goes through the exact same detector, storage,
# and dashboard path. Use a session id starting with "live-" (see
# session_manager.LIVE_SESSION_PREFIX) so no synthetic traffic is ever mixed into it.
MAX_INGEST_BODY_BYTES      = 256 * 1024   # hard cap on one request body
MAX_INGEST_BATCH           = 500          # log records per request
MAX_INGEST_ENDPOINTS_BATCH = 50           # distinct endpoints per request
_HTTP_METHODS = r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)$"

class IngestLog(BaseModel):
    # Route TEMPLATES ("/api/users/{id}"), not raw URLs: every distinct value
    # here becomes its own tracked endpoint with its own Redis windows and
    # detector models, so a caller sending /users/1, /users/2, ... would
    # otherwise create unbounded state. The per-session cap below enforces it.
    endpoint:      str   = Field(..., min_length=1, max_length=200, pattern=r"^/[A-Za-z0-9_\-./:{}]*$")
    status_code:   int   = Field(..., ge=100, le=599)
    latency_ms:    float = Field(..., ge=0, le=600_000)
    method:        str   = Field("GET", pattern=_HTTP_METHODS)
    service:       str   = Field("external", min_length=1, max_length=100)
    error_message: Optional[str] = Field(None, max_length=500)

class IngestRequest(BaseModel):
    logs: list[IngestLog] = Field(..., min_length=1, max_length=MAX_INGEST_BATCH)

async def _read_capped_body(request: Request, limit: int) -> bytes:
    """Read the request body but abort the moment it exceeds `limit`.
    Checking Content-Length alone isn't enough (chunked uploads omit it), so
    this counts the bytes actually received."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"Request body too large (max {limit} bytes)")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(413, f"Request body too large (max {limit} bytes)")
    return bytes(body)

async def _store_and_detect(sid: str, entries: list[dict], source: str) -> list[dict]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    rows = [{**entry, "timestamp": now, "user_id": None, "metadata": {"source": source}} for entry in entries]
    for row in rows:        # Postgres text cannot hold a null character
        for key in ("service", "error_message"):
            row[key] = row[key] and row[key].replace("\x00", "")
    await bulk_insert_logs(sid, rows)
    new_anomalies = await _detect_and_publish(sid, rows)
    shown = ("timestamp", "endpoint", "method", "status_code", "latency_ms", "error_message")
    await manager.broadcast(sid, {"type": "logs", "data": [{k: row[k] for k in shown} for row in rows[:500]]})
    return new_anomalies

@app.post("/api/ingest", dependencies=[Depends(rate_limit("ingest", limit=60, window_seconds=60, trust_registered=True)), Depends(require_api_key)])
async def ingest_logs(request: Request, sid: str = Depends(get_session_id)):
    """Accept a batch of real request logs for this session and run them
    through the detector. Timestamps are always stamped server-side: letting
    a client back-date records would let it write into (and poison) the
    time-windowed baselines the detector depends on."""
    raw = await _read_capped_body(request, MAX_INGEST_BODY_BYTES)
    try:
        payload = IngestRequest.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(422, json.loads(exc.json(include_url=False, include_context=False)))

    endpoints_in_batch = {entry.endpoint for entry in payload.logs}
    if len(endpoints_in_batch) > MAX_INGEST_ENDPOINTS_BATCH:
        raise HTTPException(422, f"Too many distinct endpoints in one request (max {MAX_INGEST_ENDPOINTS_BATCH}). Send route templates, not raw URLs.")
    known = set(await state.get_known_endpoints(sid))
    if len(known | endpoints_in_batch) > MAX_ENDPOINTS_PER_SESSION:
        raise HTTPException(422, f"This session already tracks {len(known)} endpoints; the limit is {MAX_ENDPOINTS_PER_SESSION}. Send route templates, not raw URLs.")

    new_anomalies = await _store_and_detect(sid, [entry.model_dump() for entry in payload.logs], "ingest")
    return {
        "accepted": len(payload.logs),
        "session_id": sid,
        "anomalies": [
            {"id": a.get("id"), "type": a["anomaly_type"], "severity": a["severity"], "endpoint": a["endpoint"]}
            for a in new_anomalies
        ],
    }

MAX_OTLP_BODY_BYTES = 4 * 1024 * 1024
MAX_OTLP_SPANS      = 5000

@app.post("/v1/traces", dependencies=[Depends(rate_limit("ingest", limit=60, window_seconds=60, trust_registered=True)), Depends(require_api_key)])
async def ingest_traces(request: Request, sid: str = Depends(get_session_id)):
    """OpenTelemetry traces (OTLP/HTTP with JSON encoding), at the standard path,
    so an existing collector only needs one more exporter. A collector does not
    resend part of a batch, so spans that cannot be used are counted in the
    reply instead of failing the ones that can."""
    if not is_live_session(sid):
        raise HTTPException(409, "Send traces to a session whose id starts with live-")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Only the JSON encoding is supported: set `encoding: json` on the otlphttp exporter")
    encoding = request.headers.get("content-encoding", "identity")
    if encoding not in ("identity", "gzip"):
        raise HTTPException(415, "Use gzip or no compression")
    raw = await _read_capped_body(request, MAX_OTLP_BODY_BYTES)
    try:
        if encoding == "gzip":
            # Stop at the limit while unpacking: a tiny body can expand to gigabytes.
            unpacker = zlib.decompressobj(wbits=31)
            raw = unpacker.decompress(raw, MAX_OTLP_BODY_BYTES + 1)
            if len(raw) > MAX_OTLP_BODY_BYTES:
                raise HTTPException(413, f"Unpacked body too large (max {MAX_OTLP_BODY_BYTES} bytes)")
        payload = json.loads(raw)
    except (ValueError, RecursionError, zlib.error):
        raise HTTPException(400, "The body is not valid JSON")
    # Before the requests, so that an incident they open can point to it.
    for release in await releases.notice(sid, otlp.read_versions(payload)):
        await manager.broadcast(sid, {"type": "release", "data": release})
    records, rejected = otlp.read_traces(payload)
    rejected += max(0, len(records) - MAX_OTLP_SPANS)
    records = records[:MAX_OTLP_SPANS]
    allowed = set(await state.get_known_endpoints(sid))
    for record in records:
        if len(allowed) < MAX_ENDPOINTS_PER_SESSION:
            allowed.add(record["endpoint"])
    usable = [r for r in records if r["endpoint"] in allowed]
    rejected += len(records) - len(usable)
    if usable:
        await _store_and_detect(sid, usable, "otlp")
    # Also for a batch without a single request in it: the outgoing half of a
    # call often arrives on its own.
    if await calls.learn(sid, otlp.read_links(payload), allowed):
        await manager.broadcast(sid, {"type": "calls", "data": await calls.known(sid)})
    if not rejected:
        return {}
    return {"partialSuccess": {"rejectedSpans": str(rejected), "errorMessage":
            f"Server spans need http.route, a status code and a duration, and a session tracks at most {MAX_ENDPOINTS_PER_SESSION} routes"}}

# WebSocket
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, session: Optional[str] = None):
    sid = session or str(uuid.uuid4())
    if not _SID_PATTERN.fullmatch(sid):
        await ws.close(code=1008)  # policy violation
        return
    # Browsers cannot set headers on a WebSocket, and a key in the address would
    # end up in access logs, so it travels as a second subprotocol.
    offered = [p.strip() for p in ws.headers.get("sec-websocket-protocol", "").split(",")]
    key = next((p[4:] for p in offered if p.startswith("key.")), None)
    if not session_manager.key_accepted(sid, key):
        await ws.close(code=4401)
        return
    try:
        # rate_limit()'s dependency only reads .headers / .client — a
        # WebSocket exposes the same shape as Request, so it works unchanged
        # here despite being written for HTTP routes.
        if not session_manager.session_exists(sid):
            await _new_session_rate_limit(ws)
        await _ensure_session(sid)
    except HTTPException:
        await ws.close(code=1008)  # too many new sessions from this IP
        return
    except session_manager.CapacityExceeded:
        await ws.close(code=1013)  # try again later
        return
    session_manager.connection_opened(sid)
    await manager.connect(sid, ws, "sentinel" if "sentinel" in offered else None)
    try:
        # Push current state immediately on connect — a client that disconnects
        # mid-handshake can throw here too, so this must be inside the same
        # try/finally as the main loop or the connection never gets cleaned up
        # and becomes a permanent zombie in manager.active.
        health          = await get_health_snapshot(sid)
        recent_anomalies = await get_recent_anomalies(sid, 50)
        await ws.send_json({"type": "session",          "data": {"session_id": sid}})
        await ws.send_json({"type": "health",          "data": health})
        await ws.send_json({"type": "coverage",        "data": await coverage.overview(sid)})
        await ws.send_json({"type": "calls",           "data": await calls.known(sid)})
        await ws.send_json({"type": "releases",        "data": await get_releases(sid)})
        await ws.send_json({"type": "mutes",           "data": await mutes.overview(sid)})
        await ws.send_json({"type": "init_anomalies",  "data": recent_anomalies})
        await ws.send_json({"type": "scenario_change", "data": {"scenario": await get_current_scenario(sid)}})
        while True:
            try:
                await ws.receive_text()  # keep-alive / ping
                session_manager.touch(sid)
            except WebSocketDisconnect:
                raise
            except Exception:
                pass  # ignore malformed frames — only WebSocketDisconnect exits the loop
    except Exception:
        pass
    finally:
        manager.disconnect(sid, ws)
        session_manager.connection_closed(sid)
