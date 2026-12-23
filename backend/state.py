import os
import json
import time
import uuid
import redis.asyncio as redis

from session_manager import is_registered

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

WINDOW_MAXLEN  = 60     # tick count cap for the feature window (already one
                        # push per second, so this is already time-aligned)
WINDOW_SECONDS = 60     # wall-clock span of the raw latency/status windows
SESSION_TTL    = 1800   # 30 min — every session key gets this TTL refreshed on
                        # write, so an abandoned session's Redis footprint
                        # self-cleans even if the reaper task's cancel logic
                        # ever has a bug. Defense in depth, not the primary
                        # cleanup mechanism.

REGISTERED_TTL = 8 * 86400  # registered sessions must survive a quiet week

LEASE_SECONDS = 10
WORKER_ID = uuid.uuid4().hex

_client: redis.Redis | None = None

def get_client() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.from_url(REDIS_URL, decode_responses=True)
    return _client

def _ttl(sid: str) -> int:
    return REGISTERED_TTL if is_registered(sid) else SESSION_TTL

def _k(sid: str, *parts: str) -> str:
    return "sentinel:" + sid + ":" + ":".join(parts)

def latency_key(sid: str, endpoint: str) -> str:
    return _k(sid, "win", "latency", endpoint)

def error_key(sid: str, endpoint: str) -> str:
    return _k(sid, "win", "errors", endpoint)

def now() -> float:
    """The detector's clock. One place, so an evaluation can simulate time."""
    return time.time()

async def push_batch(sid: str, at: float, batches: dict[str, list[tuple[float, int]]],
                     features: dict[str, list[float]], bucket: int) -> None:
    """Store one whole tick, for every endpoint in it, in a single round trip.
    `batches` maps endpoint -> [(latency_ms, status_code)]; `features` maps
    endpoint -> [avg_latency, error_rate, requests]. Also adds the tick to the
    endpoint's current time bucket, which feeds the seasonal traffic layer.

    Windows are sorted sets scored by time, so "the last 60 seconds" means that
    for a busy endpoint and a quiet one alike. Members need a unique suffix, or
    two equal latencies in the same instant would collapse into one."""
    if not batches:
        return
    async with get_client().pipeline(transaction=True) as pipe:
        for endpoint, entries in batches.items():
            tag = uuid.uuid4().hex
            for key, position in ((latency_key(sid, endpoint), 0), (error_key(sid, endpoint), 1)):
                pipe.zadd(key, {f"{entry[position]}:{tag}{i}": at for i, entry in enumerate(entries)})
                pipe.zremrangebyscore(key, 0, at - WINDOW_SECONDS)
                pipe.expire(key, _ttl(sid))
            feature_key = _k(sid, "win", "features", endpoint)
            pipe.rpush(feature_key, json.dumps(features[endpoint]))
            pipe.ltrim(feature_key, -WINDOW_MAXLEN, -1)
            pipe.expire(feature_key, _ttl(sid))
            bucket_key = _k(sid, "bucket", str(bucket), endpoint)
            pipe.hincrbyfloat(bucket_key, "latency", sum(e[0] for e in entries))
            pipe.hincrby(bucket_key, "errors", sum(1 for e in entries if e[1] >= 400))
            pipe.hincrby(bucket_key, "requests", len(entries))
            pipe.expire(bucket_key, 600)
        pipe.sadd(_k(sid, "known_endpoints"), *batches)
        pipe.expire(_k(sid, "known_endpoints"), _ttl(sid))
        await pipe.execute()

async def get_windows(sid: str, endpoints: list[str]) -> dict[str, tuple[list[float], list[float]]]:
    """(latencies, status codes) of the last WINDOW_SECONDS for many endpoints
    in one round trip."""
    since = f"({now() - WINDOW_SECONDS}"
    async with get_client().pipeline(transaction=False) as pipe:
        for endpoint in endpoints:
            pipe.zrangebyscore(latency_key(sid, endpoint), since, "+inf")
            pipe.zrangebyscore(error_key(sid, endpoint), since, "+inf")
        raw = await pipe.execute()
    values = [[float(m.rsplit(":", 1)[0]) for m in members] for members in raw]
    return {ep: (values[2 * i], values[2 * i + 1]) for i, ep in enumerate(endpoints)}

async def get_buckets(sid: str, bucket: int, endpoints: list[str]) -> dict[str, dict]:
    """Totals of one time bucket. An endpoint with no traffic reads as zeros,
    which is exactly the signal a traffic-drop check needs."""
    async with get_client().pipeline(transaction=False) as pipe:
        for endpoint in endpoints:
            pipe.hgetall(_k(sid, "bucket", str(bucket), endpoint))
        raw = await pipe.execute()
    return {ep: {k: float(r.get(k, 0)) for k in ("latency", "errors", "requests")} for ep, r in zip(endpoints, raw)}

async def load_models(sid: str, kind: str, endpoints: list[str]) -> dict[str, dict | None]:
    """Detector state per endpoint; `kind` is "requests" or "traffic"."""
    if not endpoints:
        return {}
    raw = await get_client().mget([_k(sid, "model", kind, ep) for ep in endpoints])
    return {ep: json.loads(r) if r else None for ep, r in zip(endpoints, raw)}

async def save_models(sid: str, kind: str, models: dict[str, dict]) -> None:
    if not models:
        return
    async with get_client().pipeline(transaction=True) as pipe:
        for endpoint, model in models.items():
            pipe.set(_k(sid, "model", kind, endpoint), json.dumps(model, separators=(",", ":")), ex=_ttl(sid))
        await pipe.execute()

async def restore_endpoints(sid: str, endpoints: list[str]) -> None:
    async with get_client().pipeline(transaction=True) as pipe:
        pipe.sadd(_k(sid, "known_endpoints"), *endpoints)
        pipe.expire(_k(sid, "known_endpoints"), _ttl(sid))
        await pipe.execute()

async def watching_since(sid: str) -> float:
    """When uninterrupted monitoring of this session began. A gap means no worker
    was running, so whatever is missing from that time says nothing."""
    key = _k(sid, "watching")
    async with get_client().pipeline(transaction=True) as pipe:
        pipe.set(key, now(), nx=True)
        pipe.expire(key, 30)
        pipe.get(key)
        return float((await pipe.execute())[2])

def session_lock(sid: str):
    """Detector state is read, updated and written back, so two batches of the
    same session must not interleave, even when they land on different workers."""
    return get_client().lock(_k(sid, "lock"), timeout=15, blocking_timeout=10)

async def claim(sid: str, name: str, ttl: int = 600) -> bool:
    """True for exactly one caller, across all workers, per `name`."""
    return bool(await get_client().set(_k(sid, "claim", name), WORKER_ID, nx=True, ex=ttl))

# Takes the lease if it is free, renews it if we hold it; atomic in Redis.
_LEASE = """
local owner = redis.call('get', KEYS[1])
if not owner or owner == ARGV[1] then
  redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2])
  return 1
end
return 0
"""

async def hold_lease(sid: str, name: str, ttl: int = LEASE_SECONDS) -> bool:
    """Whether THIS worker should run a session's background job right now.
    With several workers, each may have started the same session's loops; only
    the lease holder does the work, and another takes over if it dies."""
    return bool(await get_client().eval(_LEASE, 1, _k(sid, "lease", name), WORKER_ID, ttl))

# Redis pub/sub ignores the logical database number, so the channel names it:
# otherwise a test run would talk to a development server on the same Redis.
EVENT_CHANNEL = f"sentinel:events:{redis.connection.parse_url(REDIS_URL).get('db', 0)}"

async def publish_event(sid: str, message: dict) -> None:
    await get_client().publish(EVENT_CHANNEL, json.dumps({"sid": sid, "message": message}, default=str))

async def events():
    """Every event published by any worker, as (sid, message)."""
    async with get_client().pubsub(ignore_subscribe_messages=True) as pubsub:
        await pubsub.subscribe(EVENT_CHANNEL)
        async for raw in pubsub.listen():
            event = json.loads(raw["data"])
            yield event["sid"], event["message"]

async def get_known_endpoints(sid: str) -> list[str]:
    c = get_client()
    return list(await c.smembers(_k(sid, "known_endpoints")))

async def get_feature_window(sid: str, endpoint: str) -> list[list[float]]:
    c = get_client()
    raw = await c.lrange(_k(sid, "win", "features", endpoint), 0, -1)
    return [json.loads(v) for v in raw]

async def get_active_anomaly(sid: str, key: str) -> dict | None:
    c = get_client()
    raw = await c.get(_k(sid, "active", key))
    return json.loads(raw) if raw else None

async def set_active_anomaly(sid: str, key: str, value: dict) -> None:
    c = get_client()
    await c.set(_k(sid, "active", key), json.dumps(value), ex=_ttl(sid))

async def clear_active_anomaly(sid: str, key: str) -> None:
    c = get_client()
    await c.delete(_k(sid, "active", key))

async def get_scenario(sid: str) -> dict:
    c = get_client()
    current, intensity, start_time = await c.mget(
        _k(sid, "scenario", "current"),
        _k(sid, "scenario", "intensity"),
        _k(sid, "scenario", "start_time"),
    )
    return {
        "current":    current or "normal",
        "intensity":  float(intensity) if intensity else 1.0,
        "start_time": float(start_time) if start_time else 0.0,
    }

async def set_scenario(sid: str, name: str, intensity: float, start_time: float) -> None:
    c = get_client()
    async with c.pipeline(transaction=True) as pipe:
        pipe.mset({
            _k(sid, "scenario", "current"):    name,
            _k(sid, "scenario", "intensity"):  str(intensity),
            _k(sid, "scenario", "start_time"): str(start_time),
        })
        pipe.expire(_k(sid, "scenario", "current"), SESSION_TTL)
        pipe.expire(_k(sid, "scenario", "intensity"), SESSION_TTL)
        pipe.expire(_k(sid, "scenario", "start_time"), SESSION_TTL)
        await pipe.execute()

async def touch_session(sid: str, ttl: int = SESSION_TTL) -> None:
    """Tell every worker this session is in use, so none of them deletes its data."""
    c = get_client()
    await c.set(_k(sid, "heartbeat"), "1", ex=ttl)

async def session_alive(sid: str) -> bool:
    c = get_client()
    return await c.exists(_k(sid, "heartbeat")) > 0
