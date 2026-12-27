"""Per-session lifecycle: each visitor gets their own isolated simulated
world (traffic generator, detector state, scenario control) instead of one
process-global shared world that every visitor collided in. A session's
background tasks start on first contact and stop after it's been idle with
zero open connections for a while — a public demo link accumulates visitors
who never come back, and their tasks/data shouldn't run and grow forever.
"""
import asyncio
import hmac
import os
import re
import time

IDLE_TIMEOUT = 300  # 5 min with zero WebSocket connections before reaping

# Hard ceiling on concurrent simulated worlds. Each session runs its own
# background traffic generator + detector loop and holds Postgres/Redis
# connections — with no cap, any caller who can send an unauthenticated
# request with a fresh session id (which is every caller, by design, for
# anonymous demo visitors) can create sessions as fast as the process can
# schedule them, exhausting the Postgres pool, Redis memory, and CPU long
# before the 5-minute idle reaper ever runs. This caps the worst case
# regardless of how many source IPs an attacker spreads across — the
# per-IP creation rate limit in main.py is the first line of defense,
# this is the backstop.
MAX_SESSIONS = int(os.environ.get("MAX_SESSIONS", "500"))

# Session ids starting with this prefix are "real data" sessions: nothing in
# them is ever simulated. They exist to be fed through POST /api/ingest by an
# actual service, so the synthetic traffic generator must never run for them.
LIVE_SESSION_PREFIX = "live-"


def _parse_live_keys(raw: str) -> dict[str, str]:
    """"live-shop:secret,live-app:secret" -> {session id: key}. Refuses to start
    on a mistake, because the alternative is a session that looks private."""
    keys = {}
    for item in filter(None, (part.strip() for part in raw.split(","))):
        sid, _, key = item.partition(":")
        if not re.fullmatch(r"live-[A-Za-z0-9_-]{1,123}", sid) or not re.fullmatch(r"[A-Za-z0-9_-]{16,200}", key):
            raise ValueError("SENTINEL_LIVE_KEYS must look like live-name:key,live-other:key, with keys of at least "
                             "16 letters, digits, _ or -")
        keys[sid] = key
    return keys


# Sessions the operator has registered. They are private (every request needs the
# key), watched around the clock with or without a viewer, and keep what they
# have learned across restarts. Everything else stays an open, short-lived demo.
LIVE_KEYS = _parse_live_keys(os.environ.get("SENTINEL_LIVE_KEYS", ""))


def is_registered(sid: str) -> bool:
    return sid in LIVE_KEYS


def key_accepted(sid: str, supplied: str | None) -> bool:
    """True for an open session, or for a registered one with the right key."""
    return sid not in LIVE_KEYS or hmac.compare_digest((supplied or "").encode(), LIVE_KEYS[sid].encode())


def is_live_session(sid: str) -> bool:
    return sid.startswith(LIVE_SESSION_PREFIX)


_sessions: dict[str, dict] = {}  # sid -> {"tasks": [Task], "connections": int, "last_active": float}


class CapacityExceeded(Exception):
    """Raised when a brand-new session would push past MAX_SESSIONS.
    Never raised for a sid that already has an entry — only refuses new
    worlds, existing visitors are never evicted to make room."""


def _entry(sid: str) -> dict:
    if sid not in _sessions:
        if len(_sessions) >= MAX_SESSIONS:
            raise CapacityExceeded(f"at capacity ({MAX_SESSIONS} concurrent sessions)")
        _sessions[sid] = {"tasks": [], "connections": 0, "last_active": time.time()}
    return _sessions[sid]


def touch(sid: str) -> None:
    """Call on every REST request too, not just WebSocket activity — an
    actively-chatting-but-no-open-tab session shouldn't get reaped either."""
    _entry(sid)["last_active"] = time.time()


async def ensure_running(sid: str, start_fn) -> None:
    """Idempotent: starts this session's background tasks (log generator +
    periodic scan) if they aren't already running. `start_fn` is an async
    callable returning the list of asyncio.Task objects to track."""
    entry = _entry(sid)
    entry["last_active"] = time.time()
    if not entry["tasks"]:
        entry["tasks"] = await start_fn()


def session_exists(sid: str) -> bool:
    """Whether this sid already has a live entry — used to tell a returning
    visitor apart from a brand-new one before touch()/ensure_running() would
    otherwise create the entry as a side effect."""
    return sid in _sessions


def connection_opened(sid: str) -> None:
    entry = _entry(sid)
    entry["connections"] += 1
    entry["last_active"] = time.time()


def connection_closed(sid: str) -> None:
    if sid in _sessions:
        _sessions[sid]["connections"] = max(0, _sessions[sid]["connections"] - 1)
        _sessions[sid]["last_active"] = time.time()


async def reaper_loop(cleanup_fn, poll_interval: float = 30) -> None:
    """Every `poll_interval` seconds, cancel and drop any session with zero
    open WebSocket connections that's been idle past IDLE_TIMEOUT.
    `cleanup_fn(sid)` deletes that session's Postgres rows (Redis keys expire
    on their own via TTL)."""
    while True:
        await asyncio.sleep(poll_interval)
        now = time.time()
        for sid in list(_sessions.keys()):
            entry = _sessions[sid]
            if is_registered(sid):
                continue    # silence from a real service is a finding, not a reason to stop watching
            if entry["connections"] == 0 and now - entry["last_active"] > IDLE_TIMEOUT:
                for t in entry["tasks"]:
                    t.cancel()
                del _sessions[sid]
                try:
                    await cleanup_fn(sid)
                except Exception as exc:
                    # The hourly sweep removes the rows. What must not happen is
                    # this loop ending: sessions would then pile up until MAX_SESSIONS.
                    print(f"[session] cleanup of {sid} failed: {type(exc).__name__}: {exc}", flush=True)


def in_use(sid: str, within: float = 60) -> bool:
    """Whether this worker has served the session recently."""
    entry = _sessions.get(sid)
    return bool(entry) and (entry["connections"] > 0 or time.time() - entry["last_active"] < within)


def active_session_count() -> int:
    return len(_sessions)
