import { useState } from 'react'
import './BlindSpots.css'

const STATUS = {
  blind:    { label: 'Blind spot', color: 'var(--blind)',   rgb: '251,191,36' },
  covered:  { label: 'Covered',    color: 'var(--covered)', rgb: '52,211,153' },
  alerting: { label: 'Alerting',   color: 'var(--alerting)', rgb: '248,113,113' },
  learning: { label: 'Learning',   color: 'var(--text-50)', rgb: '148,163,184' },
}

const share = s => `${Math.round(s * 100)}%`
const FAULTS = {
  slowdown: { label: 'Slowdown',       ask: 'every response got slower',   size: s => `${s}x slower` },
  hanging:  { label: 'Hanging',        ask: 'some requests started to hang', size: s => `${share(s)} hanging` },
  errors:   { label: 'Errors',         ask: 'requests started to fail',    size: s => `${share(s)} failing` },
  silence:  { label: 'Going silent',   ask: 'requests stopped arriving',   size: s => s >= 1 ? 'all traffic gone' : `${share(s)} missing` },
}

function duration(seconds) {
  return seconds < 90 ? `${Math.max(1, Math.round(seconds))} seconds` : `${(seconds / 60).toFixed(1).replace('.0', '')} minutes`
}

function reason(row) {
  const why = row.why ?? {}
  if (why.cause === 'low_traffic') {
    const now = `It gets only about ${why.requests_per_minute} requests a minute, too few to tell a failure from bad luck.`
    return why.needed_per_minute
      ? `${now} At about ${why.needed_per_minute} a minute it would be covered: a scheduled test request can make up the difference.`
      : `${now} A scheduled test request every few seconds is the usual fix.`
  }
  if (why.cause === 'recent_alerts') return 'It alerted recently, so for now it needs stronger evidence. This wears off by itself.'
  return 'Its healthy traffic already goes up and down by enough to hide a change this size. This can improve as Sentinel sees more of it. If it stays, look for two kinds of request sharing this route.'
}

const card = { background: 'var(--bg-025)', border: '1px solid var(--text-06)', borderRadius: 14 }
const small = { fontSize: 11, fontWeight: 600, color: 'var(--text-50)' }

function Headline({ totals }) {
  const judged = totals.blind + totals.covered
  if (!judged) {
    return totals.alerting
      ? 'An incident is open, so there is nothing to rehearse.'
      : 'Not known yet. Sentinel is still learning what normal looks like.'
  }
  if (!totals.blind) return `Yes, on all ${judged} endpoints checked.`
  return `On ${totals.covered} of ${judged} endpoints, yes. ${totals.blind} ${totals.blind === 1 ? 'has a blind spot' : 'have blind spots'}.`
}

function WhatIf({ coverage, rehearse }) {
  const names = coverage.endpoints.map(r => r.endpoint).sort()
  const [chosen, setChosen] = useState(null)
  const [fault, setFault] = useState('slowdown')
  const [step, setStep] = useState(3)
  const [state, setState] = useState({ phase: 'idle' })
  const endpoint = names.includes(chosen) ? chosen : names[0]
  const sizes = coverage.sizes[fault]
  const size = sizes[Math.min(step, sizes.length - 1)]
  const change = fn => value => { fn(value); setState({ phase: 'idle' }) }

  async function run() {
    setState({ phase: 'busy' })
    try {
      setState({ phase: 'done', answer: await rehearse(endpoint, fault, size) })
    } catch (e) {
      setState({ phase: 'failed', message: e.message })
    }
  }

  const { answer } = state
  let verdict = null
  if (state.phase === 'failed') verdict = { color: 'var(--text-70)', title: state.message }
  else if (answer?.status === 'alerting') verdict = { color: 'var(--alerting)', title: 'This endpoint already has an open incident.' }
  else if (answer?.status === 'learning') verdict = { color: 'var(--text-70)', title: 'Not enough traffic seen yet to answer this.' }
  else if (answer?.caught) verdict = { color: 'var(--covered)', title: `Yes, in about ${duration(answer.seconds)}.`, note: `Caught in ${Math.round(answer.share * 10)} of 10 rehearsals.` }
  else if (answer) verdict = answer.share > 0
    ? { color: 'var(--blind)', title: 'Not reliably.', note: `Caught in only ${Math.round(answer.share * 10)} of 10 rehearsals within ${coverage.within_seconds / 60} minutes.` }
    : { color: 'var(--blind)', title: 'No. This would go unnoticed.', note: `No alert within ${coverage.within_seconds / 60} minutes.` }

  return (
    <section style={{ ...card, padding: '22px 24px', marginBottom: 32 }}>
      <h2 style={{ fontSize: 17, fontWeight: 700, marginBottom: 4 }}>Ask about a failure</h2>
      <p style={{ fontSize: 13, color: 'var(--text-50)', marginBottom: 18, lineHeight: 1.6 }}>
        Sentinel plays it out on a private copy of this endpoint's detector, using its own recent traffic. Your service is not touched and no alert is sent.
      </p>
      <div className="whatif">
        <label>
          <span style={small}>Endpoint</span>
          <select value={endpoint} onChange={e => change(setChosen)(e.target.value)}>
            {names.map(n => <option key={n}>{n}</option>)}
          </select>
        </label>
        <label>
          <span style={small}>If</span>
          <select value={fault} onChange={e => change(setFault)(e.target.value)}>
            {Object.entries(FAULTS).map(([k, f]) => <option key={k} value={k}>{f.ask}</option>)}
          </select>
        </label>
        <label>
          <span style={small}>How bad: <strong style={{ color: 'var(--app-text)' }}>{FAULTS[fault].size(size)}</strong></span>
          <input type="range" min={0} max={sizes.length - 1} value={Math.min(step, sizes.length - 1)}
                 aria-valuetext={FAULTS[fault].size(size)} onChange={e => change(setStep)(+e.target.value)} />
        </label>
        <button onClick={run} disabled={state.phase === 'busy'}>{state.phase === 'busy' ? 'Rehearsing...' : 'Would we know?'}</button>
      </div>
      <div aria-live="polite" style={{ minHeight: 44, marginTop: 18 }}>
        {verdict && <>
          <div style={{ fontSize: 18, fontWeight: 700, color: verdict.color }}>{verdict.title}</div>
          {verdict.note && <div style={{ fontSize: 13, color: 'var(--text-50)', marginTop: 3 }}>{verdict.note}</div>}
        </>}
      </div>
    </section>
  )
}

function Row({ row, expected, within }) {
  const st = STATUS[row.status]
  return (
    <article style={{ ...card, padding: '18px 22px', borderColor: row.status === 'blind' ? `rgba(${st.rgb},0.35)` : 'var(--text-06)' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <span style={{ fontSize: 15, fontWeight: 700, fontFamily: 'monospace' }}>{row.endpoint}</span>
        <span style={{ fontSize: 11, fontWeight: 700, color: st.color, background: `rgba(${st.rgb},0.12)`, borderRadius: 20, padding: '3px 10px' }}>{st.label}</span>
        {row.requests_per_minute != null && (
          <span style={{ marginLeft: 'auto', fontSize: 12, color: 'var(--text-50)' }}>{row.requests_per_minute} requests a minute</span>
        )}
      </div>
      {row.smallest && (
        <div className="limits">
          {Object.entries(row.smallest).map(([fault, found]) => {
            const missed = row.gaps.includes(fault)
            return (
              <div key={fault}>
                <div style={small}>{FAULTS[fault].label}</div>
                <div style={{ fontSize: 15, fontWeight: 700, margin: '4px 0 2px', color: missed ? 'var(--blind)' : 'var(--app-text)' }}>
                  {found ? FAULTS[fault].size(found.size) : 'Not caught at all'}
                </div>
                <div style={{ fontSize: 12, color: 'var(--text-50)' }}>
                  {missed ? `should catch ${FAULTS[fault].size(expected[fault])}` : `caught in ${duration(found.seconds)}`}
                </div>
              </div>
            )
          })}
        </div>
      )}
      {row.status === 'blind' && <p style={{ fontSize: 13, lineHeight: 1.6, color: 'var(--text-70)', marginTop: 14 }}>{reason(row)}</p>}
      {row.status === 'learning' && <p style={{ fontSize: 13, color: 'var(--text-50)', marginTop: 10 }}>Needs about a minute of traffic before it can be judged.</p>}
      {row.status === 'alerting' && <p style={{ fontSize: 13, color: 'var(--text-50)', marginTop: 10 }}>An incident is open here. Checked again once it is over.</p>}
      {row.status === 'covered' && <span className="sr-only">Everything your team expects to hear about would be caught within {within / 60} minutes.</span>}
    </article>
  )
}

export default function BlindSpots({ coverage, rehearse }) {
  const ready = coverage?.endpoints?.length > 0
  return (
    <div className="blindspots" style={{ padding: '56px 60px', maxWidth: 980, width: '100%', boxSizing: 'border-box' }}>
      <h1 style={{ fontSize: 34, fontWeight: 800, letterSpacing: '-1px', lineHeight: 1.15, marginBottom: 10 }}>
        If something broke right now, would you know?
      </h1>
      <p style={{ fontSize: 19, fontWeight: 600, color: ready && coverage.totals.blind ? 'var(--blind)' : 'var(--text-70)', marginBottom: 10 }}>
        {ready ? <Headline totals={coverage.totals} /> : 'Waiting for the first traffic.'}
      </p>
      <p style={{ fontSize: 14, color: 'var(--text-50)', lineHeight: 1.7, marginBottom: 34, maxWidth: '68ch' }}>
        A quiet dashboard can mean that all is well, or that a problem is too small to see. Sentinel keeps testing itself to tell you which.
        Each figure below is the smallest failure it would report within {(coverage?.within_seconds ?? 300) / 60} minutes.
      </p>
      {ready && <>
        <WhatIf coverage={coverage} rehearse={rehearse} />
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          {coverage.endpoints.map(row => <Row key={row.endpoint} row={row} expected={coverage.expected} within={coverage.within_seconds} />)}
        </div>
      </>}
    </div>
  )
}
