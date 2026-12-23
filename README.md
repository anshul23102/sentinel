<div align="center">

# Sentinel
### API Failure Detection Platform

**Detects API failures, explains what broke, and tells you which failures it would miss.**

### [Try it live](https://sentinel-monitor-vb1p.onrender.com)

Give it about a minute to learn what normal looks like, then break something in the practice shop.<br>
It runs on free hosting, so the first visit can take a little longer to connect.

[![CI](https://github.com/anshul23102/sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/anshul23102/sentinel/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.162-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-19-61DAFB?style=flat-square&logo=react&logoColor=black)](https://react.dev)
[![Groq](https://img.shields.io/badge/Groq-GPT--OSS_120B-F55036?style=flat-square)](https://groq.com)
[![License](https://img.shields.io/badge/License-MIT-a78bfa?style=flat-square)](LICENSE)

</div>

---

## The Problem

Modern APIs fail quietly. A database connection pool exhausts itself at 2 AM. A network partition splits an inventory service. A memory leak slowly degrades search for 40 minutes before anyone notices. By the time a user reports it, the damage is done.

Sentinel watches every endpoint continuously, decides statistically when behavior has stopped being normal, and produces an evidence-backed explanation of what changed.

It also answers the question a quiet dashboard leaves open: is everything fine, or is the problem just too small for the monitor to see?

---

## What Makes It Different: Blind Spots

Plenty of tools detect anomalies, and newer ones use AI to investigate an alert once it has fired. Both start from an alert. In a [Microsoft study of incidents that monitoring missed](https://jonathanmace.github.io/papers/ganatra2023detection.pdf), over 40% had no relevant monitor and in another 30% the monitor was wrong or lacked the right signal. Silence was taken for health.

Sentinel tests itself continuously. For every endpoint it copies the live detector, replays that endpoint's own recent traffic into the copy with a failure added, and records whether and when the copy alerts. Smaller and smaller failures give the smallest one it would catch:

> `/shop/checkout` covered. 10% of requests failing would be caught in about 11 seconds.
>
> `/shop/refunds` **blind spot.** 20% of requests hanging could go unnoticed for more than 5 minutes. It gets only about 30 requests a minute; about 120 would be enough.

- **Nothing real is touched.** No request is sent to the service, the live detector is not modified, no alert is raised. Chaos engineering answers a similar question by breaking the real system.
- **It explains the gap and tests the fix.** The advice (more traffic, or waiting for extra caution to wear off) comes from changing that one thing and rehearsing again.
- **You can ask.** "If checkout became twice as slow, would we know?" on the Blind Spots page or through `POST /api/rehearse`.
- **It warns when coverage is lost**, and the AI assistant knows about it, so "is everything fine?" gets an honest answer.

**Are the predictions true?** `backend/scripts/benchmark_blind_spots.py` lets Sentinel predict from the past of a real recording, then adds the failure to the real traffic that came next. It covers slowdowns, hanging requests and errors; predictions about silence are only covered by unit tests:

| What Sentinel predicted | Really caught, Online Boutique (6,021 added failures) | Really caught, Train Ticket (10,881) |
|---|---|---|
| Would catch it | 99% | 99% |
| Uncertain | 63% | 56% |
| Would miss it | 15% | 7% |
| *No failure added* | *9% alerted anyway* | *0%* |

On the incidents recorded in that data, those larger than the limit Sentinel had stated were caught in 181 of 181 cases across Online Boutique, Sock Shop and Train Ticket. Those that changed something but stayed below the limit were caught 24% to 56% of the time.

Limits: it rehearses four kinds of failure (slowdown, hanging, errors, silence), so a failure that changes none of them is still invisible. When it says "would miss" it is cautious: noisy real traffic sometimes tips the detector over anyway. In a limited search of existing tools and papers we found alert previews on past data, manual coverage reviews and fault injection into real systems, but none that reports this for its own live detector. That is not proof that none exists.

---

## Two Ways to Use It

Sentinel has one detection engine and two data sources.

| Data source | What it is | Session ids |
|---|---|---|
| **Built-in simulator** | Tidewater, a traffic generator for a fictional online shop (8 endpoints, 5 injectable failure scenarios). Anyone who opens Sentinel starts here, and can break something and watch it get caught. | Any id (the browser generates a UUID) |
| **Real ingestion** (OpenTelemetry traces, or `POST /api/ingest`) | Your own service sends its requests and they go through the same detector, storage, and dashboard. No synthetic traffic is ever mixed in. | Must start with `live-` |

See [Monitoring Your Own API](#monitoring-your-own-api) for the second one.

---

## Screenshots

**Now**, during a drill on the practice shop. Three endpoints are failing together, and Sentinel noticed after 4 seconds.

![The Now page during a drill, with three endpoints marked as failing on the light disc](docs/screenshots/now.jpg)

**Blind spots**, the smallest failure each endpoint would report.

![The Blind spots page, asking whether a slowdown would be noticed](docs/screenshots/blind-spots.jpg)

**Incidents**, with the measurements from before, during and after.

![An incident with charts marking when it began and when it was noticed](docs/screenshots/incidents.jpg)

---

## How It Works

```
 Simulator (30 rps)  or  POST /api/ingest (your real logs)
                 |
                 v
        PostgreSQL: every log row, every anomaly (durable history)
                 |
                 v
   Detector, per endpoint, per session:
     learns that endpoint's own normal, from every single request
     sequential tests (CUSUM) for slower, much slower and failing requests
     a daily traffic profile that notices when requests stop arriving
                 |
        anomaly raised? ---> evidence chain ---> GPT-OSS 120B analysis (Groq)
                 |
                 v
   Redis pub/sub  --->  every worker  --->  WebSocket  --->  React dashboard
```

Every piece of state, in Postgres, in Redis, and in the WebSocket fan-out, is scoped to a session id. Two visitors on the same server never see each other's data, scenarios, or alerts.

---

## Detection Methods

There are no fixed latency limits to tune. Each endpoint is compared with its own learned normal, so a 10 ms endpoint that slows to 60 ms is an incident and a report that always takes 2 seconds is not.

| Layer | Question it answers | How |
|---|---|---|
| **Learned normal** | What is usual for this endpoint? | A decayed histogram of individual latencies plus an error rate. New data waits in quarantine before it is learned, so the start of an incident never teaches the detector that failure is normal. |
| **Latency shift** | Are most requests slower? | Counts requests above twice the learned median, tested with a CUSUM of log-likelihood ratios (Page, 1954) |
| **Latency tail** | Is a minority of requests much slower? | The same test on requests above 2.5 times the learned p95 |
| **Errors** | Are more requests failing than usual? | The same test on 4xx and 5xx, in a sensitive version for small lasting rises and a fast version for outages |
| **Fixed failure limit** (15% by default) | Is it failing no matter what is "normal"? | 5xx, 408 and 429 over the last minute. Works from the first requests, before a normal is known. |
| **Traffic volume** | Did requests stop, or flood in? | A daily profile with a recent offset, plus a test for how unlikely a run of empty minutes is. An endpoint that nobody can reach produces no slow requests and no errors, so no other layer can see it. |
| **Cascade and origin** | Several endpoints fail: where did it start? | Sets aside callers whose trouble is explained by something they call, then ranks by how far each moved from its own normal, not by which is slowest |
| **Isolation Forest** | Is the combination of latency, errors and traffic unusual? | Supporting evidence on an alert, never an alert by itself |
| **Holt smoothing** | Where is latency heading in the next seconds? | Short forecast for the dashboard |
| **SLO error budget and burn rate** | How urgent is it? | Standard SRE accounting, 99% target by default |

What keeps it quiet:

- **Evidence accumulates.** One odd request cannot open an incident; a real change does so within seconds.
- **It knows how much an endpoint wanders.** Slow swings in healthy traffic widen that endpoint's tolerance. Errors and hanging requests are learned with a delay, so the start of a mild failure is not mistaken for a swing.
- **It becomes careful after repeated alerts.** Each alert raises that endpoint's bar for a while.
- **Incidents end.** An incident opens once, is marked resolved when the endpoint recovers, and a later failure is reported again. A change that lasts 30 minutes is accepted as the new normal, unless the endpoint is failing.

---

## Results on Real Incident Data

Measured on public data with `backend/scripts/benchmark_real_data.py`, which explains where to get the data and how to repeat this.

**Injected faults in three microservice applications** ([RCAEval](https://zenodo.org/records/14590730)). "Previous" is the detector this one replaced. A detector that alerts constantly finds everything, so the chance column shows what each false-alert rate would hit by luck.

| | Online Boutique (75 faults) | Sock Shop (125) | Train Ticket (125) |
|---|---|---|---|
| Alert on the faulty service | 69% (chance 19%) | 87% (chance 1%) | 63% (chance 0%) |
| Previous | 80% (chance 81%) | 86% (chance 3%) | 69% (chance 11%) |
| False alerts per service-hour | 2.11 | 0.06 | 0.04 |
| Previous | 16.72 | 0.26 | 1.14 |
| Origin named correctly, of detected faults | 80% (chance 10%) | 96% (chance 12%) | 67% (chance 4%) |
| Same, without knowing who calls whom | 77% | 96% | 67% |
| Median time to first alert | 28 s | 25 s | 32 s |

Alert on the faulty service, by type of fault:

| | CPU | Memory | Disk | Network delay | Packet loss |
|---|---|---|---|---|---|
| Online Boutique | 40% | 87% | 80% | 100% | 40% |
| Sock Shop | 96% | 100% | 60% | 100% | 80% |
| Train Ticket | 40% | 96% | 4% | 96% | 80% |

The previous detector caught more CPU and disk faults on Train Ticket (52% and 40%), at about 28 times the false alerts. On Online Boutique, whose traffic is very noisy, 2 false alerts per service-hour is still too many, and "some service alerted" (81%) is no better than chance (88%); only the alert on the right service carries information there.

**Labelled production metrics** ([KPI](https://github.com/NetManAIOps/KPI-Anomaly-Detection), 14 metrics, 178 events), for the metric detector behind the traffic layer:

| | Events caught promptly | False alerts per metric per day | Precision |
|---|---|---|---|
| Metric detector | 44% | 0.10 | 68% |
| Rolling robust z-score, cutoff 3.5 | 71% | 9.09 | 3% |
| Rolling robust z-score, cutoff 15 | 39% | 0.20 | 47% |

The origin is ranked with the published call map of Online Boutique and Sock Shop; Train Ticket is ranked without one. Changing the origin again later in an incident was tried too, and did not make it more accurate, so Sentinel names it once.

How far to trust this: settings were chosen on other Online Boutique repeats and the other half of the KPI metrics. Sock Shop was looked at during development; Train Ticket was never used to choose a setting. It and the held-out Online Boutique repeats have been measured after each finished version, so they are no longer completely unseen. RCAEval publishes percentiles per second, so single requests are redrawn from them.

---

## Monitoring Your Own API

### 1. Register a session

Any `live-` session works for a quick try, but it is open to anyone who knows its name and is forgotten after a few idle minutes. For a real service, register it on the server:

```bash
SENTINEL_LIVE_KEYS=live-shop:choose-a-long-random-key
SENTINEL_WEBHOOK_URL=https://hooks.slack.com/services/...
```

A registered session is **private** (every request needs the key in `X-Session-Key`), is **watched around the clock** with or without a dashboard open, **keeps what it learned** across restarts and Redis loss, is not held to the ingest rate limit, and **sends alerts, recoveries and lost coverage** to the webhook. Slack and Discord addresses get their own format; anything else receives JSON, signed with `SENTINEL_WEBHOOK_SECRET` if set.

Open the dashboard once as `https://your-dashboard/?session=live-shop#key=your-key`. The part after `#` is never sent to any server, and the page removes it from the address bar at once.

### 2a. Send OpenTelemetry traces

If the service already uses OpenTelemetry, add one exporter to the collector:

```yaml
exporters:
  otlphttp/sentinel:
    endpoint: https://your-sentinel-host
    encoding: json
    headers:
      X-Session-Id: live-shop
      X-Session-Key: your-key
```

Server spans with `http.route` and a status code become monitored requests. The spans in between show which endpoint called which, so **the dependency map draws itself**, even when each service exports its own part of a trace. That needs trace context to be passed along between services, which OpenTelemetry's HTTP instrumentation does, and the client spans to be exported too. The parts of a trace have two minutes to arrive, and a connection not used for a week is forgotten. Send unsampled traces, or traces sampled at random: tail sampling that keeps only slow or failed requests would distort what is normal.

### 2b. Tell Sentinel about releases

New versions are a common cause of incidents, so Sentinel links an incident to what was released just before it: on the incident page, in the alert, on the charts and in what the AI assistant sees.

If your traces carry `service.version`, there is nothing to do: a version not seen before is a release, and so is a return to an old one. Otherwise add one line to the release process, just before the rollout starts:

```bash
curl -X POST https://your-sentinel-host/api/releases \
  -H "Content-Type: application/json" \
  -H "X-Session-Id: live-shop" -H "X-Session-Key: your-key" \
  -d '{"service": "seats", "version": "3.0"}'
```

`service` has to match the service name in your traces or logs. The reply lists the endpoints it serves, so an empty list means the name matched nothing. Leave `service` out for a change that concerns everything.

An incident is linked to the latest release in the 30 minutes before it began, and only if that release was of the service in trouble or of one it relies on. That makes it a lead, not proof.

### 2c. Or send request logs

Send request logs to `POST /api/ingest`. Use a session id that starts with `live-`, which guarantees no synthetic traffic is generated for it.

```bash
curl -X POST http://localhost:8000/api/ingest \
  -H "Content-Type: application/json" \
  -H "X-Session-Id: live-myapp" \
  -d '{"logs": [
        {"endpoint": "/api/checkout", "method": "POST", "status_code": 200, "latency_ms": 84.2},
        {"endpoint": "/api/checkout", "method": "POST", "status_code": 503, "latency_ms": 912.0}
      ]}'
```

The response reports how many records were accepted and any anomalies they raised. To watch it live, open `http://localhost:5173/?session=live-myapp`.

Rules, all enforced server side:

- Fields per record: `endpoint` (required, a path such as `/api/users/{id}`), `status_code` (100 to 599, required), `latency_ms` (0 to 600000, required), and optionally `method`, `service`, `error_message`.
- Send **route templates**, not raw URLs. Every distinct endpoint becomes its own set of windows and models, so a session may track at most 100 endpoints, and one request may contain at most 50 distinct ones.
- At most 500 records and 256 KB per request, enforced on the bytes actually received (so chunked uploads cannot bypass it).
- Timestamps are **always assigned by the server**. A client-supplied timestamp is ignored, because accepting one would let a caller write into the past of the time-windowed baselines.
- Rate limited to 60 requests per minute per client IP, except for registered sessions. With `REQUIRE_API_KEY=true`, an `X-API-Key` header is also required.
- Detection works best when you send roughly one batch per second, since each batch is scored against the history before it.

### Muting alerts

For planned work, or a problem you already know about, mute the messages from an endpoint page, an incident or the Incidents page: for one endpoint or for everything, from an hour to a week. The same works from a script, for example at the start of a maintenance job:

```bash
curl -X POST https://your-sentinel-host/api/mutes \
  -H "Content-Type: application/json" \
  -H "X-Session-Id: live-shop" -H "X-Session-Key: your-key" \
  -d '{"endpoints": ["/seats"], "minutes": 60}'
```

Leave `endpoints` out to mute everything, and send `"minutes": 0` to end a mute early.

- Incidents are still detected, stored and shown, and every page says that alerts are muted.
- **A mute always ends**, and whatever is still open then is sent. A recovery is sent if its incident was.
- When several endpoints fail together, the alert is only held back if all of them are muted.

---

## Failure Simulation

| Scenario | What happens |
|---|---|
| **DB Slowdown** | Connection pool exhaustion; checkout, orders and cart slow to about 850 ms with 15% errors |
| **Memory Leak** | Heap pressure builds over roughly 45 seconds; search and products degrade progressively |
| **Rate Limit Cascade** | Auth 429s ripple through the login-dependent endpoints |
| **Bad Release** | A new version of the cart service goes out; 45% of cart and checkout requests fail |
| **Network Partition** | Inventory unreachable; 65% of the affected requests fail |
| **Normal** | Healthy baseline, about 72 ms latency and under 1% errors |

---

## Dashboard

The interface is drawn like a lighthouse on a sea chart, because that is what Sentinel is: a light with sectors it cannot reach.

- **Now** says the state of everything in one sentence. The light disc has a sector for each endpoint, and light reaching further means smaller failures would be noticed. Red-orange is only ever used for trouble.
- **Rewind** the last five minutes: the headline, the disc, the endpoints and the charts all show the moment you pick. The server rebuilds it from the stored requests (`GET /api/replay`), so it works right after the page opens.
- **Drills** break the practice shop and time how long Sentinel takes to notice.
- **Endpoints** puts every endpoint on one scale: its speed compared with its own usual speed.
- **What depends on what** maps which endpoint calls which. Point at one to see everything that would go down with it. During an incident the map marks where it started and what is next in line. For your own services the map draws itself from OpenTelemetry traces.
- **Blind spots** answers "if this broke, would we know?" and shows the smallest failure each endpoint would report, and why.
- **Incidents** shows when each one began, was noticed and recovered, with the measurements around it. Those are stored with the incident, so they are still there after the requests are pruned. CSV and JSON export.
- **Ask** is a streaming assistant that is given the live state.
- Day, Dusk and Night brightness, a command box (`/`), full keyboard use, and phone layouts.
- With no server, the interface says so and runs on made-up readings in the same shapes.

---

## Tech Stack

| Layer | Technology |
|---|---|
| **Backend** | Python 3.13, FastAPI, asyncpg, redis-py (asyncio), WebSockets, Server-Sent Events |
| **AI** | Groq Cloud, GPT-OSS 120B, async client |
| **Detection** | NumPy, scikit-learn (Isolation Forest), statsmodels (Holt) |
| **Frontend** | React 19, Vite, hand-drawn SVG charts, self-hosted Sofia Sans |
| **Storage** | PostgreSQL for durable logs and anomalies, Redis for hot sliding-window state and scenario control |
| **Delivery** | Docker Compose, GitHub Actions, CodeQL, Dependabot, config for Vercel (frontend) and Railway (backend) |

---

## Quick Start

### Prerequisites
- Python 3.13
- Node.js 22.12 or newer
- PostgreSQL and Redis running locally (`brew install postgresql@16 redis`, then `brew services start postgresql@16 redis`)
- Optional: a free Groq API key from [console.groq.com](https://console.groq.com) for AI analysis

### 1. Clone
```bash
git clone https://github.com/anshul23102/sentinel.git
cd sentinel
```

### 2. Backend
```bash
createdb sentinel   # one time; the tables are created automatically on first run
cd backend
pip install -r requirements.txt
cp .env.example .env
# add GROQ_API_KEY to .env; DATABASE_URL and REDIS_URL default to localhost
python3 -m uvicorn main:app --port 8000 --host 0.0.0.0 --forwarded-allow-ips=""
```

The `--forwarded-allow-ips=""` flag matters. Uvicorn otherwise trusts `X-Forwarded-For` from loopback connections on its own, which would let a caller defeat the per-IP rate limits. See [SECURITY.md](SECURITY.md).

### 3. Frontend
```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`.

### Docker

The compose file starts Postgres, Redis, the backend, and the frontend together.

```bash
GROQ_API_KEY=your_groq_api_key_here docker compose up --build
```

The key is optional. Without it everything works except AI analysis.

- Frontend: `http://localhost:8080`
- Backend: `http://localhost:8000` (interactive API docs at `/docs`)

The database credentials in `docker-compose.yml` are for local development only. CI builds this stack and smoke tests it on every push (readiness, the frontend, and a real ingest round trip).

---

## Configuration

Set these in `backend/.env`. Every detection threshold is validated at startup; an invalid value stops the server with a clear message instead of silently misbehaving.

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | none | Enables AI analysis and chat |
| `DATABASE_URL` | `postgresql://localhost/sentinel` | PostgreSQL connection |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection |
| `CORS_ORIGINS` | local dev origins | Comma separated browser origins allowed to call the API. Never use `*`. |
| `ADMIN_API_KEY` | none | Bypasses rate limits when sent as `X-API-Key` |
| `REQUIRE_API_KEY` | off | Turns the guarded POST routes into a hard lockdown that needs `ADMIN_API_KEY` |
| `TRUST_PROXY_HEADERS` | off | Behind a reverse proxy, where a visitor's address is read from: `true` for `X-Forwarded-For`, `x-real-ip` for `X-Real-IP` (Railway). Only if the proxy overwrites that header |
| `MAX_SESSIONS` | `500` | Ceiling on concurrent sessions |
| `SENTINEL_LOG_RPS` | `30` | Simulator requests per second per session; `0` disables the simulator |
| `SENTINEL_SLO_TARGET` | `0.99` | Success-ratio target behind error budget and burn rate |
| `SENTINEL_ANOMALY_EVIDENCE_THRESHOLD` | `18` | Evidence needed to open an incident. Lower alerts sooner and more often |
| `SENTINEL_LIVE_KEYS` | none | Registered sessions, `live-name:key,live-other:key`. Keys need at least 16 characters |
| `SENTINEL_WEBHOOK_URL` | none | Where registered sessions send alerts. Must be https |
| `SENTINEL_WEBHOOK_SECRET` | none | Signs webhook bodies (`X-Sentinel-Signature`, HMAC SHA-256) |
| `SENTINEL_EXPECT_SLOWDOWN` | `3` | Slowdown your team expects to hear about within 5 minutes; if it would be missed, the endpoint is a blind spot |
| `SENTINEL_EXPECT_HANGING` | `0.2` | The same for the share of requests that hang |
| `SENTINEL_EXPECT_ERRORS` | `0.1` | The same for the share of requests that fail |
| `WEB_CONCURRENCY` | `1` | Number of backend workers; they share sessions through Redis |
| `SENTINEL_ANOMALY_ERROR_RATE_THRESHOLD` | `0.15` | Fraction of 5xx, 408 and 429 over a minute that is always an incident |
| `SENTINEL_ANOMALY_ERROR_RATE_CLEAR_THRESHOLD` | `0.05` | Error-rate fraction below which an error alert clears |
| `SENTINEL_ANOMALY_LATENCY_THRESHOLD_MS` | `0` | Optional floor: no latency incident while p95 is below this |

---

## API

All routes are session scoped through the `X-Session-Id` header (letters, digits, `_` and `-`, up to 128 characters). A request with no header gets a fresh anonymous session. Registered sessions also need `X-Session-Key`.

| Route | Purpose | Limit per IP |
|---|---|---|
| `GET /healthz` | Liveness probe, no session created | none |
| `GET /readyz` | Readiness probe, checks Postgres and Redis, 503 when either is down | none |
| `GET /api/health` | Per-endpoint health, SLO fields, and monitoring status | 120 per minute |
| `GET /api/logs`, `/api/anomalies`, `/api/stats`, `/api/timeseries`, `/api/scenario` | Read data | 60 per minute |
| `GET /api/incidents/export` | CSV or JSON export of anomalies | 10 per minute |
| `GET /api/replay?minutes=5` | Health of every endpoint at each moment of the last minutes | 20 per minute |
| `GET /api/incidents/{id}/trace` | Measurements around one incident | 60 per minute |
| `GET /api/calls` | Which endpoint calls which, read from traces | 60 per minute |
| `GET /api/releases` | Recent releases | 60 per minute |
| `POST /api/releases` | Report that a version is going out now | 30 per minute |
| `GET /api/mutes` | What is muted, and until when | 60 per minute |
| `POST /api/mutes` | Mute alerts for some minutes, or end a mute | 30 per minute |
| `GET /api/coverage` | Blind spots of every endpoint | 60 per minute |
| `POST /api/rehearse` | Ask whether one failure would be caught | 30 per minute |
| `POST /api/ingest` | Send real request logs | 60 per minute, none for registered sessions |
| `POST /v1/traces` | Send OpenTelemetry traces (OTLP/HTTP, JSON, gzip allowed) | shares the limit above |
| `POST /api/scenario` | Switch the simulator scenario (refused for `live-` sessions) | 20 per minute |
| `POST /api/chat`, `/api/chat/stream` | AI assistant, plain or streamed | 10 per minute |
| `POST /api/incident-report` | Generate a structured incident report | 5 per minute |
| `WS /ws?session=ID` | Real-time feed | new-session limit |

Creating a brand-new session is limited to 10 per minute per IP, on top of the process-wide `MAX_SESSIONS` ceiling.

---

## Security

Sentinel is a public, multi-tenant demo, so the defaults are built around abuse resistance. Highlights, with the full threat model in [SECURITY.md](SECURITY.md):

- Per-IP rate limits on every route, a per-IP limit on creating sessions, and a hard session ceiling
- Proxy headers are not trusted unless explicitly enabled, and uvicorn's own proxy trust is disabled at every launch path
- Session ids are validated for shape and length before they touch Redis or Postgres
- All SQL is parameterized; the markdown renderer builds React elements and never uses `dangerouslySetInnerHTML`
- Constant-time API key comparison
- Heuristic prompt-injection guard on the chat endpoint (defense in depth, not a guarantee)
- Ingestion is hardened separately: strict schema, byte-counted body cap, endpoint-cardinality caps, server-assigned timestamps
- Dependency and code scanning: pinned CI actions, Dependabot, CodeQL, and a clean `pip-audit`

---

## Background Task Supervision

Each session runs a `log_pipeline` (simulator sessions only) and a `periodic_scan` task, managed by a `TaskSupervisor` that restarts a crashed task with exponential backoff (1s, 2s, 4s, up to 60s, with jitter) and cancels everything cleanly on shutdown. Registered sessions start with the server and are never reaped. Other idle sessions with no open connection are reaped after 5 minutes, which also stops their tasks and deletes their rows.

`/api/health` includes a `_monitoring` block showing whether each task is running and when the last scan completed.

---

## Testing

```bash
createdb sentinel_test   # one time; a separate database, never the demo's data
cd backend
pip install -r requirements-dev.txt
pytest
```

Tests run against a real Postgres (`sentinel_test`) and a real Redis (logical database 1) with no database mocks, because a mocked test passing while the real system broke is exactly the failure this avoids. `GROQ_API_KEY` is forced empty in tests, so the suite never calls an external service.

What is covered:

- The detection math: learned percentiles, shifts, tails, error rises, recovery, quarantine, adoption of a new normal, daily traffic profiles, Holt, SLO accounting
- The whole detection path on a simulated clock, including incidents that resolve and then happen again, cascades and traffic that stops
- Several workers sharing a session: leases, event order, one detection per tick
- Regression tests pinned to real bugs found during development
- Session isolation between simultaneous visitors, and the rate limit, session cap, and proxy-trust behavior
- The ingest endpoint: validation, size caps, endpoint caps, end-to-end detection, API key lockdown
- Blind spots: predictions checked against the real detector, nothing modified, gaps explained by what really closes them
- Private sessions, learned state surviving the loss of Redis, webhook delivery, and trace ingestion with malformed input
- The task supervisor's restart, backoff, and cancellation behavior

CI runs three jobs on every push and pull request: backend (ruff and pytest against service containers), frontend (production build), and a Docker job that builds the whole compose stack and smoke tests it.

---

## Known Limitations

Stated plainly, because they shape how to read the results.

- **Faults that do not change latency, errors or traffic are invisible.** Sentinel sees requests, not CPU, disk or memory. The CPU and disk rows above show it.
- **It needs a minute to learn.** Until an endpoint has 60 requests over 60 seconds, only the fixed failure limit applies.
- **Origin ranking is a statistical hint**, not proof. It knows which endpoint calls which only for services that send traces, and it can only name endpoints it monitors, not a database or a network behind them.
- **A linked release is a coincidence in time**, narrowed down by who relies on whom. A team that releases every few minutes will see unrelated ones linked.
- **The traffic layer needs two days** of real history (6 minutes in the demo, whose day lasts 3 minutes).
- **The demo data is synthetic**, and the simulated failures are easier to find than real ones.
- **Only registered sessions are private.** For any other, the session id is an identifier, not a credential. Treat it like an unlisted URL.
- **There is one key per session**, no user accounts, roles, single sign-on or audit trail, so Sentinel cannot say who muted an alert.
- **Nothing watches Sentinel itself.** Point an uptime check at `/readyz`.
- **Workers share Redis and Postgres.** Set `WEB_CONCURRENCY` to run several; detection for a session runs on one worker at a time and events reach every worker. Redis and Postgres themselves are single instances here.
- **Fixed-window rate limiting** can admit up to roughly twice the limit across a window boundary.
- **Prompt-injection defenses are heuristic.**
- **AI analysis depends on an external API** and falls back to a summary built from the measured facts when it cannot be reached.

---

## Project Structure

```
sentinel/
+-- backend/
|   +-- main.py              # FastAPI app: routes, session identity, WebSocket manager, ingest, SSE chat
|   +-- anomaly_detector.py  # Connects detectors to storage: incidents, evidence, health, cascades
|   +-- request_detector.py  # Learned normal and sequential tests for one endpoint (pure math)
|   +-- blind_spots.py       # Rehearses failures on a copy of a detector: what would be missed (pure math)
|   +-- coverage.py          # Keeps the blind-spot reports current, in one low-priority process
|   +-- notify.py            # Webhook alerts with retries and signatures
|   +-- mutes.py             # Holds back alerts for a while, and sends what is still open afterwards
|   +-- otlp.py              # OpenTelemetry trace reader
|   +-- metric_detector.py   # Daily profile detector, used for traffic volume (pure math)
|   +-- seasonal.py          # Holt forecast
|   +-- scripts/             # Simulator evaluation and the two real-data benchmarks
|   +-- slo.py               # Error budget and burn rate (pure math)
|   +-- log_generator.py     # Traffic simulator and the 6 scenarios
|   +-- state.py             # Redis: windows, learned models, locks and leases, event relay
|   +-- db.py                # PostgreSQL via asyncpg: logs, anomalies, seasonal buckets, pruning
|   +-- calls.py             # Which endpoint calls which, joined from parts of traces
|   +-- releases.py          # Learns about releases and links incidents to them
|   +-- replay.py            # Rewinding the last minutes, measurements kept with incidents
|   +-- ai_agent.py          # Groq integration: analysis, streaming chat, incident reports
|   +-- prompt_guard.py      # Heuristic prompt-injection detection and input wrapping
|   +-- ratelimit.py         # Redis fixed-window limiter, API key gate, proxy-trust logic
|   +-- session_manager.py   # Session lifecycle, idle reaping, session ceiling
|   +-- task_supervisor.py   # Background task supervision with restart and backoff
|   +-- config.py            # Validated, environment-driven thresholds
|   +-- tests/               # pytest suite against real Postgres and Redis
+-- frontend/
|   +-- src/
|       +-- pages/           # Landing, Now, Endpoints, BlindSpots, Incidents, Ask
|       +-- components/      # Light disc, charts, replay bar, navigation, markdown renderer
|       +-- lib/             # Wording, fault descriptions, routes
|       +-- hooks/           # useWebSocket (live feed, session id, demo fallback), mockData
+-- docker-compose.yml       # Postgres, Redis, backend, frontend
+-- .github/workflows/       # CI (backend, frontend, docker smoke test) and CodeQL
+-- SECURITY.md
```

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Sentinel is part of the Elite Coders Summer of Code 2026 program. Security issues should be reported privately; see [SECURITY.md](SECURITY.md).

---

## Team

| Name | Institute | Team |
|---|---|---|
| Anshul Jain | Indraprastha Institute of Information Technology, Delhi | BLOODWYRM |

Contributors are listed on the [contributors graph](https://github.com/anshul23102/sentinel/graphs/contributors).

---

<div align="center">

Built for **Elite Coders Open Source Hackathon 2026**

</div>
