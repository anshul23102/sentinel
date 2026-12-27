import os
import json
import asyncpg
from datetime import datetime, timedelta, timezone

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://localhost/sentinel")

_pool: asyncpg.Pool | None = None

async def init_db():
    global _pool
    # command_timeout bounds how long any single query can hold a checked-out
    # connection. Without it, a hung or unusually slow query holds its
    # connection forever, and since this pool is a fixed size, enough of
    # those eventually starve every other caller waiting on pool.acquire()
    # indefinitely too — a saturated pool should fail loudly, not hang the
    # whole process.
    _pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10, command_timeout=30)
    async with _pool.acquire() as conn:
        # Workers start together, and CREATE ... IF NOT EXISTS is not safe
        # against itself: one at a time. Not one big transaction, which would
        # hold table locks and could deadlock with a worker already serving.
        await conn.execute("SELECT pg_advisory_lock(hashtext('sentinel:schema'))")
        try:
            await _create_schema(conn)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(hashtext('sentinel:schema'))")


async def _create_schema(conn) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS logs (
            id BIGSERIAL PRIMARY KEY,
            session_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            method TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            latency_ms DOUBLE PRECISION NOT NULL,
            error_message TEXT,
            service TEXT NOT NULL,
            user_id TEXT,
            metadata JSONB
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS anomalies (
            id BIGSERIAL PRIMARY KEY,
            session_id TEXT NOT NULL,
            detected_at TEXT NOT NULL,
            anomaly_type TEXT NOT NULL,
            severity TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            description TEXT NOT NULL,
            root_cause_chain JSONB,
            suggested_fix TEXT,
            resolved INTEGER DEFAULT 0
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS incidents (
            id BIGSERIAL PRIMARY KEY,
            session_id TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            title TEXT NOT NULL,
            status TEXT DEFAULT 'open',
            root_cause TEXT,
            impact TEXT,
            affected_endpoints TEXT
        )
    """)
    # Downsampled rollup for the seasonal traffic model: raw
    # logs get pruned every 15 minutes, but the seasonal model needs
    # history spanning multiple simulated days, so this keeps one small
    # aggregate row per session per endpoint per bucket.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS seasonal_buckets (
            session_id TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            bucket_index BIGINT NOT NULL,
            avg_latency DOUBLE PRECISION NOT NULL,
            error_rate DOUBLE PRECISION NOT NULL,
            req_count DOUBLE PRECISION NOT NULL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (session_id, endpoint, bucket_index)
        )
    """)
    # What registered sessions have learned, so that a restart or a lost Redis
    # does not mean starting from nothing.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS learned_models (
            session_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            model TEXT NOT NULL,
            saved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (session_id, kind, endpoint)
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS releases (
            id BIGSERIAL PRIMARY KEY,
            session_id TEXT NOT NULL,
            released_at TEXT NOT NULL,
            service TEXT,
            version TEXT NOT NULL
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS mutes (
            session_id TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            until TEXT NOT NULL,
            PRIMARY KEY (session_id, endpoint)
        )
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_releases_sid ON releases(session_id, released_at)")
    # Migration for pre-existing installs: add session_id to tables that
    # predate multi-tenancy, backfilling old rows into one 'legacy' bucket.
    for table in ("logs", "anomalies", "incidents"):
        await conn.execute(f"""
            DO $$ BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = '{table}' AND column_name = 'session_id'
                ) THEN
                    ALTER TABLE {table} ADD COLUMN session_id TEXT NOT NULL DEFAULT 'legacy';
                END IF;
            END $$;
        """)
    await conn.execute("ALTER TABLE anomalies ADD COLUMN IF NOT EXISTS resolved_at TEXT")
    await conn.execute("ALTER TABLE anomalies ADD COLUMN IF NOT EXISTS details JSONB")
    await conn.execute("ALTER TABLE anomalies ADD COLUMN IF NOT EXISTS analysis JSONB")
    await conn.execute("ALTER TABLE anomalies ADD COLUMN IF NOT EXISTS trace JSONB")
    # Indexes for the hot query paths — session_id first, since every
    # query now filters on it before anything else.
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_sid_ts ON logs(session_id, timestamp)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_sid_ep_ts ON logs(session_id, endpoint, timestamp)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_anomalies_sid ON anomalies(session_id, detected_at)")

async def ping() -> None:
    """Cheapest possible round trip to Postgres, for the /readyz probe. Raises
    if the pool is missing, saturated (3s acquire timeout) or the DB is down."""
    async with _pool.acquire(timeout=3) as conn:
        await conn.fetchval("SELECT 1")

def _cutoff(minutes: int) -> str:
    """Compute the ISO timestamp cutoff in Python, not SQL — keeps queries DB-agnostic."""
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")

# Bounds for user-supplied query params, clamped here at the shared DB
# boundary rather than per-handler so every caller is protected: an
# unbounded LIMIT would dump the whole table, and a negative `minutes`
# produces a cutoff that never matches, silently returning [].
MAX_ROW_LIMIT = 1000
MAX_WINDOW_MINUTES = 1440  # 24h

async def bulk_insert_logs(session_id: str, logs: list[dict]):
    """Insert multiple logs in a single transaction for performance."""
    async with _pool.acquire() as conn:
        await conn.executemany("""
            INSERT INTO logs (session_id, timestamp, endpoint, method, status_code, latency_ms, error_message, service, user_id, metadata)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        """, [
            (
                session_id, log["timestamp"], log["endpoint"], log["method"],
                log["status_code"], log["latency_ms"], log.get("error_message"),
                log["service"], log.get("user_id"), json.dumps(log.get("metadata", {}))
            )
            for log in logs
        ])

# What an incident carries beyond its own columns, kept so it reads the same after a reload.
DETAIL_KEYS = ("affected_endpoints", "origin", "accounts_for", "release", "started_seconds_ago", "muted")

async def insert_anomaly(session_id: str, anomaly: dict) -> int:
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO anomalies (session_id, detected_at, anomaly_type, severity, endpoint, description, root_cause_chain, suggested_fix, details)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            RETURNING id
        """,
            session_id, anomaly["detected_at"], anomaly["anomaly_type"], anomaly["severity"],
            anomaly["endpoint"], anomaly["description"],
            json.dumps(anomaly.get("root_cause_chain", [])),
            anomaly.get("suggested_fix", ""),
            json.dumps({k: anomaly[k] for k in DETAIL_KEYS if k in anomaly}),
        )
        return row["id"]

async def add_release(session_id: str, at: str, service: str | None, version: str, same_since: str, most: int | None = None) -> dict | None:
    """Store a release, unless the service's latest one since `same_since` is of
    the same version, or it already had `most` releases since then."""
    async with _pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('sentinel:releases:' || $1))", session_id)
        recent = await conn.fetch("""SELECT version FROM releases WHERE session_id = $1 AND service IS NOT DISTINCT FROM $2 AND released_at >= $3
                                     ORDER BY released_at DESC, id DESC""", session_id, service, same_since)
        if (recent and recent[0]["version"] == version) or (most is not None and len(recent) >= most):
            return None
        row = await conn.fetchrow("""INSERT INTO releases (session_id, released_at, service, version) VALUES ($1, $2, $3, $4)
                                     RETURNING id, released_at, service, version""", session_id, at, service, version)
        return dict(row)

async def get_releases(session_id: str, limit: int = 50, since: str = "", until: str = "9") -> list[dict]:
    """Releases between two moments, latest first."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""SELECT id, released_at, service, version FROM releases
                                   WHERE session_id = $1 AND released_at >= $2 AND released_at <= $3
                                   ORDER BY released_at DESC, id DESC LIMIT $4""", session_id, since, until, max(1, min(limit, MAX_ROW_LIMIT)))
        return [dict(r) for r in rows]

async def get_services(session_id: str) -> dict[str, set[str]]:
    """{service: the endpoints it answered in the stored requests}"""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT DISTINCT service, endpoint FROM logs WHERE session_id = $1", session_id)
    found: dict[str, set[str]] = {}
    for r in rows:
        found.setdefault(r["service"], set()).add(r["endpoint"])
    return found

async def set_mutes(session_id: str, endpoints: list[str], until: str) -> None:
    async with _pool.acquire() as conn:
        await conn.executemany("""INSERT INTO mutes (session_id, endpoint, until) VALUES ($1, $2, $3)
                                  ON CONFLICT (session_id, endpoint) DO UPDATE SET until = EXCLUDED.until""",
                               [(session_id, endpoint, until) for endpoint in endpoints])

async def get_mutes(session_id: str, now: str) -> dict[str, str]:
    """{endpoint: until} of the mutes still running"""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT endpoint, until FROM mutes WHERE session_id = $1 AND until > $2", session_id, now)
        return {r["endpoint"]: r["until"] for r in rows}

async def remove_mutes(session_id: str, endpoints: list[str] | None = None, until: str = "") -> list[str]:
    """Remove the mutes of these endpoints, or those that ended by `until`. Each is returned to one caller only."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("DELETE FROM mutes WHERE session_id = $1 AND (endpoint = ANY($2) OR until <= $3) RETURNING endpoint",
                                session_id, endpoints or [], until)
        return [r["endpoint"] for r in rows]

async def get_open_anomalies(session_id: str) -> list[dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM anomalies WHERE session_id = $1 AND resolved_at IS NULL ORDER BY id DESC LIMIT 100", session_id)
        return [_incident(r) for r in rows]

async def get_unannounced(session_id: str, ids: list[int]) -> set[int]:
    """Those of these incidents nobody was sent a message about"""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM anomalies WHERE session_id = $1 AND id = ANY($2) AND details @> '{\"muted\": true}'", session_id, ids)
        return {r["id"] for r in rows}

async def mark_announced(session_id: str, ids: list[int]) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("""UPDATE anomalies SET details = details || '{"muted": false}'
                              WHERE session_id = $1 AND id = ANY($2) AND details @> '{"muted": true}'""", session_id, ids)

async def save_analysis(session_id: str, anomaly_id: int, analysis: dict) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("UPDATE anomalies SET analysis = $3 WHERE session_id = $1 AND id = $2",
                           session_id, anomaly_id, json.dumps(analysis))

async def resolve_anomalies(session_id: str, endpoint: str, types: list[str], resolved_at: str) -> list[int]:
    """Mark this endpoint's open incidents of the given types as over."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            UPDATE anomalies SET resolved_at = $4
            WHERE session_id = $1 AND endpoint = $2 AND anomaly_type = ANY($3) AND resolved_at IS NULL
            RETURNING id
        """, session_id, endpoint, types, resolved_at)
        return [r["id"] for r in rows]

async def get_recent_logs(session_id: str, limit: int = 200, endpoint: str = None):
    limit = max(1, min(limit, MAX_ROW_LIMIT))
    async with _pool.acquire() as conn:
        if endpoint:
            endpoint = endpoint.replace("\x00", "")     # Postgres text cannot hold one
            rows = await conn.fetch(
                "SELECT * FROM logs WHERE session_id = $1 AND endpoint = $2 ORDER BY timestamp DESC LIMIT $3",
                session_id, endpoint, limit
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM logs WHERE session_id = $1 ORDER BY timestamp DESC LIMIT $2", session_id, limit
            )
        return [dict(r) for r in rows]

def _incident(row) -> dict:
    d = dict(row)
    try:
        d["root_cause_chain"] = json.loads(d["root_cause_chain"] or "[]")
    except (json.JSONDecodeError, TypeError):
        d["root_cause_chain"] = []
    d.update(dict.fromkeys(DETAIL_KEYS), **json.loads(d.pop("details") or "{}"))  # same keys on every row, as the CSV export needs
    d["analysis"] = json.loads(d["analysis"]) if d["analysis"] else None
    return d

async def get_anomaly(session_id: str, anomaly_id: int) -> dict | None:
    """One incident, with the measurements saved around it."""
    async with _pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM anomalies WHERE session_id = $1 AND id = $2", session_id, anomaly_id)
    return row and {**_incident(row), "trace": json.loads(row["trace"]) if row["trace"] else None}

async def save_trace(session_id: str, anomaly_id: int, trace: dict) -> None:
    async with _pool.acquire() as conn:
        await conn.execute("UPDATE anomalies SET trace = $3 WHERE session_id = $1 AND id = $2",
                           session_id, anomaly_id, json.dumps(trace, separators=(",", ":")))

async def get_buckets(session_id: str, start: str, end: str, seconds: int, endpoints: list[str] | None = None) -> list[dict]:
    """Requests between two moments, summed per endpoint per `seconds`, oldest first."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT floor(extract(epoch FROM timestamp::timestamp) / $4)::bigint AS bucket, endpoint,
                   AVG(latency_ms)::float AS avg_latency, COUNT(*) AS req_count,
                   COUNT(*) FILTER (WHERE status_code >= 400) AS errors
            FROM logs
            WHERE session_id = $1 AND timestamp >= $2 AND timestamp <= $3 AND ($5::text[] IS NULL OR endpoint = ANY($5))
            GROUP BY bucket, endpoint ORDER BY bucket
        """, session_id, start, end, seconds, endpoints)
        return [dict(r) for r in rows]

async def get_recent_anomalies(session_id: str, limit: int = 20):
    limit = max(1, min(limit, MAX_ROW_LIMIT))
    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM anomalies WHERE session_id = $1 ORDER BY detected_at DESC LIMIT $2", session_id, limit
        )
        result = []
        for r in rows:
            d = _incident(r)
            d.pop("trace")      # large, and only needed one incident at a time
            result.append(d)
        return result

async def get_endpoint_stats(session_id: str, minutes: int = 5):
    minutes = max(1, min(minutes, MAX_WINDOW_MINUTES))
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT
                endpoint,
                COUNT(*) as total_requests,
                AVG(latency_ms) as avg_latency,
                MAX(latency_ms) as max_latency,
                SUM(CASE WHEN status_code >= 500 THEN 1 ELSE 0 END) as error_5xx,
                SUM(CASE WHEN status_code >= 400 AND status_code < 500 THEN 1 ELSE 0 END) as error_4xx,
                SUM(CASE WHEN status_code < 400 THEN 1 ELSE 0 END) as success_count
            FROM logs
            WHERE session_id = $1 AND timestamp >= $2
            GROUP BY endpoint
            ORDER BY total_requests DESC
        """, session_id, _cutoff(minutes))
        return [dict(r) for r in rows]

async def prune_old_logs(session_id: str, minutes: int = 15):
    """Keep the DB lean — delete this session's logs older than `minutes`."""
    async with _pool.acquire() as conn:
        await conn.execute("DELETE FROM logs WHERE session_id = $1 AND timestamp < $2", session_id, _cutoff(minutes))

async def prune_old_anomalies(session_id: str, minutes: int = 1440):
    """The anomalies table grows on every state transition and was never
    pruned on its own — session reaping handles abandoned sessions, but a
    long-lived session's anomaly history would otherwise grow unbounded.
    Default retention (24h) is far longer than logs since anomalies are
    sparse and are the incident record, not high-volume raw data."""
    async with _pool.acquire() as conn:
        await conn.execute("DELETE FROM anomalies WHERE session_id = $1 AND detected_at < $2", session_id, _cutoff(minutes))
        await conn.execute("DELETE FROM releases WHERE session_id = $1 AND released_at < $2", session_id, _cutoff(minutes))

async def get_timeseries(session_id: str, minutes: int = 10):
    minutes = max(1, min(minutes, MAX_WINDOW_MINUTES))
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT
                timestamp as second,
                AVG(latency_ms) as avg_latency,
                COUNT(*) as req_count,
                SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) as errors
            FROM logs
            WHERE session_id = $1 AND timestamp >= $2
            GROUP BY timestamp
            ORDER BY timestamp ASC
        """, session_id, _cutoff(minutes))
        return [dict(r) for r in rows]

async def upsert_seasonal_buckets(session_id: str, bucket_index: int, rows: list[tuple[str, float, float, float]]):
    """One closed time bucket for many endpoints: (endpoint, avg_latency, error_rate, requests)."""
    recorded = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    async with _pool.acquire() as conn:
        await conn.executemany("""
            INSERT INTO seasonal_buckets (session_id, endpoint, bucket_index, avg_latency, error_rate, req_count, recorded_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (session_id, endpoint, bucket_index)
            DO UPDATE SET avg_latency = $4, error_rate = $5, req_count = $6
        """, [(session_id, ep, bucket_index, lat, err, n, recorded) for ep, lat, err, n in rows])

async def get_traffic_history(session_id: str, endpoint: str, limit: int) -> list[tuple[int, float]]:
    """(bucket_index, requests), oldest first: rebuilds the traffic model after Redis loses it."""
    async with _pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT bucket_index, req_count FROM seasonal_buckets
            WHERE session_id = $1 AND endpoint = $2 ORDER BY bucket_index DESC LIMIT $3
        """, session_id, endpoint, limit)
        return [(r["bucket_index"], r["req_count"]) for r in reversed(rows)]

async def save_learned_models(session_id: str, kind: str, models: dict[str, dict]):
    async with _pool.acquire() as conn:
        await conn.executemany("""
            INSERT INTO learned_models (session_id, kind, endpoint, model) VALUES ($1, $2, $3, $4)
            ON CONFLICT (session_id, kind, endpoint) DO UPDATE SET model = $4, saved_at = now()
        """, [(session_id, kind, ep, json.dumps(model, separators=(",", ":"))) for ep, model in models.items()])

async def load_learned_models(session_id: str, kind: str) -> dict[str, dict]:
    async with _pool.acquire() as conn:
        rows = await conn.fetch("SELECT endpoint, model FROM learned_models WHERE session_id = $1 AND kind = $2", session_id, kind)
        return {r["endpoint"]: json.loads(r["model"]) for r in rows}

async def prune_old_buckets(session_id: str, before_index: int):
    async with _pool.acquire() as conn:
        await conn.execute("DELETE FROM seasonal_buckets WHERE session_id = $1 AND bucket_index < $2", session_id, before_index)

async def prune_abandoned(registered: list[str]) -> None:
    """Remove what sessions left behind that no process remembers. The ages are
    those a running session keeps anyway, with room to spare."""
    async with _pool.acquire() as conn:
        await conn.execute("DELETE FROM logs WHERE timestamp < $1", _cutoff(60))
        for table, column in (("anomalies", "detected_at"), ("releases", "released_at"), ("seasonal_buckets", "recorded_at"), ("mutes", "until")):
            await conn.execute(f"DELETE FROM {table} WHERE {column} < $1 AND session_id <> ALL($2)", _cutoff(1500), registered)

async def delete_session_data(session_id: str):
    """Called when a session is reaped for inactivity — drops its rows so a
    public multi-tenant demo doesn't accumulate abandoned sessions' data
    forever in Postgres the way the old single-tenant prune never had to."""
    async with _pool.acquire() as conn:
        await conn.execute("DELETE FROM logs WHERE session_id = $1", session_id)
        await conn.execute("DELETE FROM anomalies WHERE session_id = $1", session_id)
        await conn.execute("DELETE FROM releases WHERE session_id = $1", session_id)
        await conn.execute("DELETE FROM mutes WHERE session_id = $1", session_id)
        await conn.execute("DELETE FROM seasonal_buckets WHERE session_id = $1", session_id)
        await conn.execute("DELETE FROM learned_models WHERE session_id = $1", session_id)
