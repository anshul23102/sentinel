import { useEffect, useRef, useState, useCallback } from 'react'
import {
  generateLogBatch, generateHealthSnapshot, generateAnomalies,
  generateAiAnalyses, generateTimeseriesPoint, generateInitialTimeseries,
  generateInitialHealthHistory, setMockScenario, mockAnswer, generateCoverage, mockRehearsal,
} from './mockData'
import { CALLS } from '../lib/shop'

const BACKEND = import.meta.env.VITE_BACKEND_URL || 'http://localhost:8000'
const API_URL = BACKEND

// Every browser gets its own isolated simulated world on the backend — two
// people on the same public demo link no longer see each other's scenario
// changes or anomalies. The id is generated once and persisted, so a page
// reload keeps the same world instead of starting a fresh one.
// Opening the dashboard as /?session=live-myapp attaches it to that session
// instead (and remembers it), which is how you watch data you are sending to
// POST /api/ingest. The value must match the backend's accepted id shape;
// anything else is ignored. Sessions carry no authentication by design, so
// treat a session id like an unlisted URL, not like a password.
const SESSION_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/

function getSessionId() {
  const requested = new URLSearchParams(window.location.search).get('session')
  if (requested && SESSION_ID_PATTERN.test(requested)) {
    localStorage.setItem('sentinel_session_id', requested)
    return requested
  }
  let sid = localStorage.getItem('sentinel_session_id')
  if (!sid) {
    sid = crypto.randomUUID()
    localStorage.setItem('sentinel_session_id', sid)
  }
  return sid
}
export const SESSION_ID = getSessionId()

// A private session needs its key. Open the dashboard once as
// /?session=live-shop#key=THE_KEY: the part after # is never sent to any
// server, and it is removed from the address bar straight away.
function getSessionKey() {
  const slot = `sentinel_key_${SESSION_ID}`
  const given = new URLSearchParams(window.location.hash.slice(1)).get('key')
  if (given && /^[A-Za-z0-9_-]{16,200}$/.test(given)) {
    localStorage.setItem(slot, given)
    window.history.replaceState(null, '', window.location.pathname + window.location.search)
  }
  return localStorage.getItem(slot)
}
const SESSION_KEY = getSessionKey()

/** Headers that identify this browser's session on every API request. */
export const sessionHeaders = (extra = {}) => ({
  ...extra, 'X-Session-Id': SESSION_ID, ...(SESSION_KEY ? { 'X-Session-Key': SESSION_KEY } : {}),
})

/** Attach this browser to a service that sends its own traffic, or go back to
 *  the practice shop. Both reload, so nothing from the old session lingers. */
export function openSession(name, key) {
  localStorage.setItem('sentinel_session_id', name)
  if (key) localStorage.setItem(`sentinel_key_${name}`, key)
  window.location.assign(window.location.pathname)
}
export function leaveSession() {
  localStorage.removeItem(`sentinel_key_${SESSION_ID}`)
  localStorage.removeItem('sentinel_session_id')
  window.location.assign(window.location.pathname)
}

const WS_URL = BACKEND.replace(/^http/, 'ws') + `/ws?session=${SESSION_ID}`

// How long to wait for a real backend before switching to demo mode (ms)
const DEMO_FALLBACK_MS = 8000

// A sleeping server needs a moment to start. Until then it is waking up, not broken.
const WAKING_MS = 60000

// How far back Now can be rewound: five minutes, a snapshot every five seconds
const SNAPSHOTS = 60, SECONDS = 300

export function useWebSocket() {
  const ws        = useRef(null)
  const logBuffer = useRef([])
  const demoTimer = useRef(null)
  const demoLoop  = useRef(null)
  const isMock    = useRef(false)
  const isPageVisible = useRef(!document.hidden)

  const [connected,       setConnected]       = useState(false)
  const [denied,          setDenied]          = useState(false)
  const [drill,           setDrill]           = useState(null)  // { scenario, startedAt, noticedAt }
  const [demoMode,        setDemoMode]        = useState(false)
  const [waking,          setWaking]          = useState(true)   // never reached yet, and not for long
  const [health,          setHealth]          = useState({})
  const [healthHistory,   setHealthHistory]   = useState([])
  const [anomalies,       setAnomalies]       = useState([])
  const [coverage,        setCoverage]        = useState(null)
  const [mutes,           setMutes]           = useState({ alerts: false, mutes: [] })
  const [releases,        setReleases]        = useState([])
  const [tracedCalls,     setTracedCalls]     = useState([])
  const [aiAnalyses,      setAiAnalyses]      = useState({})
  const [timeseries,      setTimeseries]      = useState([])
  const [currentScenario, setCurrentScenario] = useState('normal')
  const [recentLogs,      setRecentLogs]      = useState([])
  const [liveStats,       setLiveStats]       = useState({ avgLatency: 0, errorRate: 0, rps: 0, maxLatency: 0 })

  const currentScenarioRef = useRef(currentScenario)
  currentScenarioRef.current = currentScenario
  const coverageRef = useRef(null)
  coverageRef.current = coverage

  const noticed = useCallback(() => {
    setDrill(d => d?.startedAt && !d.noticedAt ? { ...d, noticedAt: Date.now() } : d)
  }, [])

  // The last time each drill was noticed, shown on its button.
  const [records, setRecords] = useState(() => {
    try { return JSON.parse(localStorage.getItem('sentinel-drill-times')) ?? {} } catch { return {} }
  })
  useEffect(() => {
    if (!drill?.noticedAt || isMock.current) return  // made-up times are not a record
    setRecords(prev => {
      const next = { ...prev, [drill.scenario]: (drill.noticedAt - drill.startedAt) / 1000 }
      localStorage.setItem('sentinel-drill-times', JSON.stringify(next))
      return next
    })
  }, [drill?.noticedAt, drill?.scenario, drill?.startedAt])

  // ── Demo mode: generate mock state every second ──────────────────────────
  const startDemoMode = useCallback(() => {
    if (isMock.current) return
    logBuffer.current = []
    setRecentLogs([])
    setAnomalies([])
    setAiAnalyses({})
    setReleases([])
    setMockScenario(currentScenarioRef.current)
    isMock.current = true
    setDemoMode(true)
    setConnected(true)  // show as "Live" in sidebar

    // Seed initial state
    setTimeseries(generateInitialTimeseries(SECONDS))
    setHealthHistory(generateInitialHealthHistory(SNAPSHOTS))
    setHealth(generateHealthSnapshot())
    setCoverage(generateCoverage())

    // Tick every second
    demoLoop.current = setInterval(() => {
      if (!isPageVisible.current) {return}
      const batch   = generateLogBatch(30)
      const buf     = [...batch, ...logBuffer.current].slice(0, 180)
      logBuffer.current = buf

      const avgLatency = Math.round(buf.reduce((s, l) => s + l.latency_ms, 0) / buf.length)
      const maxLatency = Math.round(Math.max(...buf.map(l => l.latency_ms)))
      const errorRate  = +((buf.filter(l => l.status_code >= 400).length / buf.length) * 100).toFixed(1)
      setLiveStats({ avgLatency, errorRate, rps: batch.length, maxLatency })
      setRecentLogs(prev => [...batch, ...prev].slice(0, 200))
      setTimeseries(prev => [...prev, generateTimeseriesPoint()].slice(-SECONDS))

      // Health every 5s
      if (Date.now() % 5000 < 1100) {
        const snap = generateHealthSnapshot()
        setHealth(snap)
        setHealthHistory(prev => [...prev.slice(1 - SNAPSHOTS), { ts: Date.now(), data: snap, coverage: coverageRef.current }])
      }

      // Anomalies when in a failure scenario
      const anom = generateAnomalies()
      setAnomalies(anom)
      setAiAnalyses(generateAiAnalyses(anom))
      if (anom.length) noticed()
    }, 1000)
  }, [noticed])

  const stopDemoMode = useCallback(() => {
    if (!isMock.current) return
    isMock.current = false
    setDemoMode(false)
    clearInterval(demoLoop.current)
    demoLoop.current = null
    logBuffer.current = []
    setHealth({})
    setHealthHistory([])
    setTimeseries([])
    setRecentLogs([])
    setAnomalies([])
    setAiAnalyses({})
    setCoverage(null)
    setLiveStats({ avgLatency: 0, errorRate: 0, rps: 0, maxLatency: 0 })
  }, [])

  // ── Real backend fetch ────────────────────────────────────────────────────
  const fetchTimeseries = useCallback(async () => {
    if (isMock.current || !isPageVisible.current) return
    try {
      const r    = await fetch(`${API_URL}/api/timeseries?minutes=5`, { headers: sessionHeaders() })
      const data = await r.json()
      if (Array.isArray(data) && data.length > 0) {
        setTimeseries(prev => {
          const map = new Map(prev.map(p => [p.second, p]))
          data.forEach(p => { if (!map.has(p.second)) map.set(p.second, p) })
          return Array.from(map.values()).sort((a, b) => a.second.localeCompare(b.second)).slice(-SECONDS)
        })
      }
    } catch {}
  }, [])

  // The minutes before this page was opened, rebuilt by the server.
  const fetchHistory = useCallback(async () => {
    try {
      const past = await (await fetch(`${API_URL}/api/replay?minutes=5`, { headers: sessionHeaders() })).json()
      if (!Array.isArray(past) || isMock.current) return
      setHealthHistory(prev => [...past.filter(s => !prev[0] || s.ts < prev[0].ts - 2000), ...prev].slice(-SNAPSHOTS))
    } catch { /* the history fills up as new readings arrive */ }
  }, [])

  // ── WebSocket connection ──────────────────────────────────────────────────
  useEffect(() => {
    const handleVisibilityChange = () => {isPageVisible.current = !document.hidden}

    let reconnectTimer
    let disposed = false

    function connect() {
      if (disposed) return
      const socket = SESSION_KEY ? new WebSocket(WS_URL, ['sentinel', `key.${SESSION_KEY}`]) : new WebSocket(WS_URL)
      ws.current = socket

      // Guards against a stale socket's async close/message handlers firing
      // after a newer connect() has already replaced ws.current — without
      // this, React StrictMode's rapid mount→cleanup→mount can leave an
      // old socket's onclose seeing state meant for the socket that
      // superseded it, and schedule a spurious extra reconnect.
      const isCurrent = () => ws.current === socket

      socket.onopen = () => {
        if (!isCurrent()) { socket.close(); return }
        // Real backend connected — cancel demo fallback and stop mock if running
        if (demoTimer.current) {
          clearTimeout(demoTimer.current)
          demoTimer.current = null
        }
        stopDemoMode()
        setConnected(true)
        setWaking(false)
        setDenied(false)
        fetchTimeseries()
        fetchHistory()
      }

      socket.onclose = () => {
        if (!isCurrent()) return  // superseded by a newer socket — not a real disconnect
        if (!isMock.current) {
          setConnected(false)
          if (!demoTimer.current && !SESSION_ID.startsWith('live-')) {
            demoTimer.current = setTimeout(() => {
              startDemoMode()
              demoTimer.current = null
            }, DEMO_FALLBACK_MS)
          }
        }
        // A refused key looks like any other dropped connection from here, so ask.
        if (SESSION_ID.startsWith('live-')) {
          fetch(`${API_URL}/api/scenario`, { headers: sessionHeaders() })
            .then(r => { if (!disposed) setDenied(r.status === 401) }).catch(() => {})
        }
        reconnectTimer = setTimeout(connect, 2000)
      }

      socket.onerror = () => socket.close()

      socket.onmessage = (e) => {
        if (!isCurrent()) return  // stale socket — its state has already been superseded
        if (isMock.current) return  // ignore real messages while in demo mode (shouldn't happen)
        let msg
        try { msg = JSON.parse(e.data) } catch { return }

        switch (msg.type) {
          case 'health':
            setHealth(msg.data)
            setHealthHistory(prev => [...prev.slice(1 - SNAPSHOTS), { ts: Date.now(), data: msg.data, coverage: coverageRef.current }])
            break

          case 'anomaly':
            noticed()
            setAnomalies(prev =>
              prev.some(a => a.id === msg.data.id) ? prev : [msg.data, ...prev].slice(0, 50)
            )
            break

          case 'resolved': {
            const { ids = [], resolved_at } = msg.data ?? {}
            setAnomalies(prev => prev.map(a => ids.includes(a.id) ? { ...a, resolved_at } : a))
            break
          }

          case 'coverage':
            setCoverage(msg.data)
            break

          case 'mutes':
            setMutes(msg.data)
            break

          case 'releases':
            setReleases(msg.data)
            break

          case 'release':
            setReleases(prev => prev.some(r => r.id === msg.data.id) ? prev : [msg.data, ...prev].slice(0, 50))
            break

          case 'calls':
            setTracedCalls(msg.data)
            break

          case 'init_anomalies':
            setAnomalies(msg.data)
            setAiAnalyses(prev => ({ ...Object.fromEntries(msg.data.filter(a => a.analysis).map(a => [a.id, a.analysis])), ...prev }))
            break

          case 'ai_analysis':
            if (msg.data?.anomaly_id != null) {
              setAiAnalyses(prev => ({ ...prev, [msg.data.anomaly_id]: msg.data }))
            }
            break

          case 'logs': {
            const batch = msg.data
            if (!batch?.length) break
            logBuffer.current = [...batch, ...logBuffer.current].slice(0, 180)
            const buf = logBuffer.current
            const avgLatency = Math.round(buf.reduce((s, l) => s + l.latency_ms, 0) / buf.length)
            const maxLatency = Math.round(Math.max(...buf.map(l => l.latency_ms)))
            const errorRate  = +((buf.filter(l => l.status_code >= 400).length / buf.length) * 100).toFixed(1)
            setLiveStats({ avgLatency, errorRate, rps: batch.length, maxLatency })
            const avgLat = batch.reduce((s, l) => s + l.latency_ms, 0) / batch.length
            const errors = batch.filter(l => l.status_code >= 400).length
            setTimeseries(prev => [...prev, {
              second:      new Date().toISOString().slice(0, 19),
              avg_latency: Math.round(avgLat),
              req_count:   batch.length,
              errors,
            }].slice(-SECONDS))
            setRecentLogs(prev => [...batch, ...prev].slice(0, 200))
            break
          }

          case 'scenario_change':
            if (msg.data?.scenario) {
              setCurrentScenario(msg.data.scenario)
              setDrill(d => msg.data.scenario === 'normal' ? null
                : d?.scenario === msg.data.scenario ? d : { scenario: msg.data.scenario })
              logBuffer.current = []
            }
            break
        }
      }
    }

    // Start connection attempt immediately, demo fallback fires after DEMO_FALLBACK_MS
    if (!SESSION_ID.startsWith('live-')) demoTimer.current = setTimeout(() => {
      startDemoMode()
      demoTimer.current = null
    }, DEMO_FALLBACK_MS)
    reconnectTimer = setTimeout(connect, 0)
    const wakingTimer = setTimeout(() => setWaking(false), WAKING_MS)

    document.addEventListener("visibilitychange",handleVisibilityChange)

    const interval = setInterval(fetchTimeseries, 10000)
    return () => {
      disposed = true
      clearTimeout(reconnectTimer)
      clearTimeout(wakingTimer)
      document.removeEventListener("visibilitychange",handleVisibilityChange)
      const socketToClose = ws.current
      ws.current = null  // marks socketToClose as stale before its async onclose fires
      socketToClose?.close()
      clearInterval(interval)
      if (demoTimer.current) {
        clearTimeout(demoTimer.current)
        demoTimer.current = null
      }
      clearInterval(demoLoop.current)
    }
  }, [fetchTimeseries, startDemoMode, stopDemoMode, noticed, fetchHistory])

  // ── Scenario injection ────────────────────────────────────────────────────
  const injectScenario = useCallback(async (scenario, intensity = 1.0) => {
    setDrill(scenario === 'normal' ? null : { scenario, startedAt: Date.now() })
    if (isMock.current) {
      logBuffer.current = []
      setCurrentScenario(scenario)
      const release = setMockScenario(scenario)
      if (release) setReleases(prev => [release, ...prev])
      return
    }
    const response = await fetch(`${API_URL}/api/scenario`, {
      method: 'POST',
      headers: sessionHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ scenario, intensity }),
    })
    if (!response.ok) {
      setDrill(null)
      throw new Error(response.status === 429 ? 'Too many drills in a row. Try again in a minute.' : 'The drill could not be started. Try again.')
    }
    logBuffer.current = []
    setCurrentScenario(scenario)
  }, [])

  /** Hold back messages about these endpoints (null: everything). 0 minutes ends it. */
  const setMute = useCallback(async (endpoints, minutes) => {
    const r = await fetch(`${API_URL}/api/mutes`, {
      method:  'POST',
      headers: sessionHeaders({ 'Content-Type': 'application/json' }),
      body:    JSON.stringify({ endpoints, minutes }),
    }).catch(() => null)
    if (!r?.ok) throw new Error(`Alerts could not be ${minutes ? 'muted' : 'unmuted'}. Try again.`)
    setMutes(await r.json())
  }, [])

  // "If this happened right now, would we know?"
  const rehearse = useCallback(async (endpoint, fault, size) => {
    if (isMock.current) {
      await new Promise(r => setTimeout(r, 500))
      return mockRehearsal(endpoint, fault, size)
    }
    const r = await fetch(`${API_URL}/api/rehearse`, {
      method:  'POST',
      headers: sessionHeaders({ 'Content-Type': 'application/json' }),
      body:    JSON.stringify({ endpoint, fault, size }),
    })
    if (!r.ok) throw new Error(r.status === 429 ? 'Too many questions at once. Try again in a minute.' : 'The rehearsal could not be run. Try again.')
    return r.json()
  }, [])

  const sendChat = useCallback(async (message, history) => {
    if (isMock.current) {
      await new Promise(r => setTimeout(r, 800))
      return { response: mockAnswer() }
    }
    const r = await fetch(`${API_URL}/api/chat`, {
      method:  'POST',
      headers: sessionHeaders({ 'Content-Type': 'application/json' }),
      body:    JSON.stringify({ message, history }),
    })
    return r.json()
  }, [])

  /** What was measured around one incident, from before it began. */
  const getTrace = useCallback(async id => {
    if (isMock.current) return null
    const r = await fetch(`${API_URL}/api/incidents/${id}/trace`, { headers: sessionHeaders() })
    return r.ok ? r.json() : null
  }, [])

  const getIncidentReport = useCallback(async () => {
    if (isMock.current) {
      await new Promise(r => setTimeout(r, 600))
      return { report: `## Incident report\n\n${mockAnswer()}` }
    }
    const r = await fetch(`${API_URL}/api/incident-report`, {
      method: 'POST',
      headers: sessionHeaders(),
    })
    if (r.status === 429) return { report: 'That was a lot of reports at once. Try again in a minute.' }
    if (!r.ok) throw new Error('The report could not be written.')
    return r.json()
  }, [])

  return {
    connected, waking, denied, releases, mutes, setMute, demoMode, drill, health, healthHistory, anomalies, aiAnalyses, coverage,
    timeseries, currentScenario, recentLogs, liveStats,
    externalSession: SESSION_ID.startsWith('live-'),
    // Who calls whom: read from traces, or known in advance for the practice shop.
    calls: SESSION_ID.startsWith('live-') ? tracedCalls : CALLS,
    injectScenario, sendChat, getIncidentReport, getTrace, rehearse, records,
  }
}
