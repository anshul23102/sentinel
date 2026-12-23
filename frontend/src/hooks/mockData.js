// Made-up readings for when no server answers. They use the same endpoint names
// and response shapes as the real server (backend/log_generator.py and
// backend/anomaly_detector.py), so every page works the same way offline.
const USUAL = {
  '/api/products': 60, '/api/search': 85, '/api/inventory': 48, '/api/cart': 66,
  '/api/auth/login': 92, '/api/orders': 74, '/api/checkout': 128, '/api/users/profile': 55,
}
const ENDPOINTS = Object.keys(USUAL)
const SLO_TARGET = 0.99  // mirrors backend config.SLO_TARGET's default

const rand = (min, max) => min + Math.random() * (max - min)
const randInt = (min, max) => Math.floor(rand(min, max + 1))
const pick = arr => arr[randInt(0, arr.length - 1)]

// What each drill does, and to which endpoints; the first is where it starts.
const DRILLS = {
  db_slowdown:        { hits: ['/api/orders', '/api/checkout', '/api/cart'], slower: 7, failing: 0.12, status: 500, error: 'connection pool exhausted',
    advice: 'The database has run out of connections, so requests wait for a free one. Orders slowed down first, then checkout and cart, which use the same database.\n\n1. Look for queries that hold a connection for a long time.\n2. Raise the connection limit if the database has room.\n3. Restart the orders service to free stuck connections.' },
  memory_leak:        { hits: ['/api/search', '/api/products'], slower: 4, failing: 0.06, status: 500, error: 'out of memory',
    advice: 'The search server is running out of memory and keeps pausing to free some. Products is slow because it waits for search.\n\n1. Restart search to recover now.\n2. Check what grew in memory since the last release.\n3. Put a limit on its cache.' },
  rate_limit_cascade: { hits: ['/api/auth/login', '/api/users/profile'], slower: 1.2, failing: 0.45, status: 429, error: 'too many requests',
    advice: 'The login provider is refusing requests because too many were sent. Profiles fail because they need a login first.\n\n1. Find out which client sends the most login requests.\n2. Retry with growing pauses instead of at once.\n3. Ask the provider for a higher limit.' },
  bad_release:        { hits: ['/api/cart', '/api/checkout'], slower: 5, failing: 0.45, status: 500, error: 'cannot read quantity of undefined', releases: 'cart-service',
    advice: 'The new version of the cart service fails on many requests, and checkout fails with it because it reads the cart. The trouble began when that version went out.\n\n1. Roll the cart service back to the previous version.\n2. Check that failures stop, which confirms the cause.\n3. Find out why the tests did not catch it.' },
  network_partition:  { hits: ['/api/inventory', '/api/checkout'], slower: 3, failing: 0.6, status: 503, error: 'network unreachable',
    advice: 'The warehouse system cannot be reached over the network. Checkout fails because it checks stock first.\n\n1. Check the network route to the warehouse.\n2. Let checkout continue with the last known stock.\n3. Move traffic to a working location.' },
}
const NOTICED_AFTER = 7, WINDOW = 60  // seconds

let _scenario = 'normal'
// Incidents keep the same id and start time for as long as a drill runs.
let _scenarioStartedAt = Date.now()
let _release = null, _releases = 0

export function setMockScenario(s) {
  _scenario = DRILLS[s] ? s : 'normal'
  _scenarioStartedAt = Date.now()
  const service = DRILLS[_scenario]?.releases
  _release = service ? { id: ++_releases, service, version: `2.${_releases}.0`, released_at: new Date().toISOString() } : null
  return _release
}
const drillOn = endpoint => DRILLS[_scenario]?.hits.includes(endpoint) ? DRILLS[_scenario] : null

export function generateLogBatch(batchSize = 30) {
  return Array.from({ length: batchSize }, (_, i) => {
    const endpoint = pick(ENDPOINTS), drill = drillOn(endpoint)
    const failed = Math.random() < (drill?.failing ?? 0.004)
    return {
      id: Date.now() + i,
      endpoint,
      method: /checkout|login/.test(endpoint) ? 'POST' : 'GET',
      status_code: failed ? drill?.status ?? 500 : 200,
      latency_ms: Math.round(USUAL[endpoint] * rand(0.75, 1.3) * (drill?.slower ?? 1)),
      timestamp: new Date().toISOString(),
      error_message: failed ? drill?.error ?? 'internal server error' : null,
    }
  })
}

function healthEntry(endpoint, status, latency, errorRate) {
  const allowed = 1 - SLO_TARGET
  return {
    status,
    avg_latency_ms: Math.round(latency),
    p95_latency_ms: Math.round(latency * 1.5),
    error_rate: +errorRate.toFixed(3),
    burn_rate: +(errorRate / allowed).toFixed(2),
    sample_size: randInt(200, 240),
    learning: false,
    normal_p50_ms: USUAL[endpoint],
    normal_p95_ms: Math.round(USUAL[endpoint] * 1.35),
  }
}

export function generateHealthSnapshot() {
  const running = (Date.now() - _scenarioStartedAt) / 1000
  const share = Math.min(1, running / WINDOW)  // the figures cover a sliding minute
  return Object.fromEntries(ENDPOINTS.map(endpoint => {
    const drill = drillOn(endpoint)
    const latency = USUAL[endpoint] * rand(0.98, 1.04) * (1 + share * ((drill?.slower ?? 1) - 1))
    const status = !drill || running < NOTICED_AFTER ? 'healthy' : drill.hits[0] === endpoint ? 'critical' : 'degraded'
    return [endpoint, healthEntry(endpoint, status, latency, (drill?.failing ?? 0) * share)]
  }))
}

export function generateAnomalies() {
  const drill = DRILLS[_scenario]
  if (!drill) return []
  const running = (Date.now() - _scenarioStartedAt) / 1000
  const slow = drill.slower > 2
  return drill.hits.map((endpoint, i) => {
    const after = NOTICED_AFTER + i * 3
    const signal = slow ? `Takes ${drill.slower}x its usual time` : `${Math.round(drill.failing * 100)}% of requests failing`
    return {
      id: (_scenarioStartedAt % 1e6) * 10 + i,
      anomaly_type: slow ? 'latency_spike' : 'error_surge',
      severity: i === 0 ? 'critical' : 'warning',
      endpoint,
      description: `${signal}. Began about ${after} s before it was noticed.`,
      detected_at: new Date(_scenarioStartedAt + after * 1000).toISOString(),
      root_cause_chain: [{ step: 1, component: slow ? 'Latency' : 'Error rate', signal, confidence: 0.97 }],
      started_seconds_ago: after,
      after,
      ...(_release && { release: { ..._release, seconds_before: 0 } }),
    }
  }).filter(a => running >= a.after)
}

export const generateAiAnalyses = anomalies => Object.fromEntries(anomalies.map(a => [a.id, {
  anomaly_id: a.id, analysis: DRILLS[_scenario]?.advice ?? '', analyzed_at: a.detected_at, model: 'a prepared example',
}]))

export function mockAnswer() {
  return DRILLS[_scenario]?.advice ?? 'Everything is quiet. Response times are close to usual and almost nothing is failing.'
}

export function generateTimeseriesPoint(at = Date.now()) {
  const batch = generateLogBatch(randInt(26, 34))
  return {
    second:      new Date(at).toISOString().slice(0, 19),
    avg_latency: Math.round(batch.reduce((sum, l) => sum + l.latency_ms, 0) / batch.length),
    req_count:   batch.length,
    errors:      batch.filter(l => l.status_code >= 400).length,
  }
}
export const generateInitialTimeseries = points =>
  Array.from({ length: points }, (_, i) => generateTimeseriesPoint(Date.now() - (points - i) * 1000))
export const generateInitialHealthHistory = snapshots =>
  Array.from({ length: snapshots }, (_, i) => ({ ts: Date.now() - (snapshots - i) * 5000, data: generateHealthSnapshot() }))

// Blind spots, in the shape GET /api/coverage returns.
const COVERAGE_SIZES = {
  slowdown: [1.25, 1.5, 1.75, 2, 2.5, 3, 4, 6, 10],
  hanging:  [0.02, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1],
  errors:   [0.01, 0.02, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 1],
  silence:  [0.5, 0.6, 0.7, 0.8, 0.9, 1],
}
const mockLimits = quiet => ({
  slowdown: { size: quiet ? 2.5 : 1.75, seconds: quiet ? 74 : 12 },
  hanging:  { size: quiet ? 0.5 : 0.15, seconds: quiet ? 58 : 21 },
  errors:   { size: quiet ? 0.2 : 0.1, seconds: quiet ? 41 : 25 },
  silence:  { size: quiet ? 1 : 0.7, seconds: quiet ? 60 : 30 },
})
export function generateCoverage() {
  const rows = ENDPOINTS.map(endpoint => {
    const quiet = endpoint === '/api/users/profile'
    return {
      endpoint, status: quiet ? 'blind' : 'covered', smallest: mockLimits(quiet), gaps: quiet ? ['hanging', 'errors'] : [],
      requests_per_minute: quiet ? 36 : 240, normal_p50_ms: 72, at: Date.now() / 1000,
      ...(quiet ? { why: { cause: 'low_traffic', requests_per_minute: 36, needed_per_minute: 144 } } : {}),
    }
  }).sort((a, b) => b.gaps.length - a.gaps.length)
  return { endpoints: rows, totals: { blind: 1, alerting: 0, learning: 0, covered: rows.length - 1 }, sizes: COVERAGE_SIZES,
           expected: { slowdown: 3, hanging: 0.2, errors: 0.1, silence: 1 }, within_seconds: 300 }
}
export function mockRehearsal(endpoint, fault, size) {
  const limit = mockLimits(endpoint === '/api/users/profile')[fault]
  const caught = size >= limit.size
  return { status: 'ok', caught, share: caught ? 1 : 0, seconds: caught ? Math.max(3, Math.round(limit.seconds * limit.size / size)) : null }
}
