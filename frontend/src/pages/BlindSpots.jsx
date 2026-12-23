import { useEffect, useRef, useState } from 'react'
import { FAULTS, reason } from '../lib/faults'
import { duration, plural, shortName } from '../lib/format'

function answerFor(state, minutes) {
  const { answer } = state
  if (state.phase === 'failed') return { title: 'No answer.', note: state.message }
  if (!answer) return null
  if (answer.status === 'alerting') return { title: 'It is already in trouble.', note: 'There is an open incident on this endpoint, so there is nothing to rehearse.' }
  if (answer.status === 'learning') return { title: 'Too early to say.', note: 'Sentinel has not seen enough traffic on this endpoint yet.' }
  const hits = Math.round(answer.share * 10)
  if (answer.caught) return { kind: 'yes', title: `Yes, in about ${duration(answer.seconds)}.`, note: `Noticed in ${hits} of 10 rehearsals.` }
  if (answer.share > 0) return { kind: 'no', title: 'Not reliably.', note: `Noticed in only ${hits} of 10 rehearsals within ${minutes} minutes.` }
  return { kind: 'no', title: 'No. Nobody would know.', note: `No alert within ${minutes} minutes, in any of 10 rehearsals.` }
}

function Beam({ row, fault, coverage, asked, onAsk }) {
  const sizes = coverage.sizes[fault], found = row.smallest[fault]
  const from = found ? sizes.indexOf(found.size) : sizes.length, want = sizes.indexOf(coverage.expected[fault])
  const label = found ? FAULTS[fault].size(found.size) : 'Not at any size'
  return (
    <div className={`beam ${from > want ? 'missed' : ''}`}>
      <span className="beam-name small">{FAULTS[fault].label}</span>
      <strong>{label}</strong>
      <div className="steps" aria-hidden="true">
        {sizes.map((s, i) => (
          <button key={s} tabIndex={-1} title={`Try ${FAULTS[fault].size(s)}`} onClick={() => onAsk(row.endpoint, fault, i)}
                  className={`${i >= from ? 'on' : i >= want ? 'gap' : ''} ${asked === i ? 'asked' : ''}`} />
        ))}
        <i className="want" style={{ left: `${want / sizes.length * 100}%` }} />
      </div>
    </div>
  )
}

export default function BlindSpots({ coverage, rehearse, item }) {
  const names = (coverage?.endpoints ?? []).map(r => r.endpoint).sort()
  const [chosen, setChosen] = useState(item)
  const [fault, setFault] = useState('slowdown')
  const [step, setStep] = useState(5)
  const [state, setState] = useState({ phase: 'idle' })
  const asker = useRef(null), turn = useRef(0)
  useEffect(() => { if (item) setChosen(item) }, [item])
  const endpoint = names.includes(chosen) ? chosen : names[0]

  if (!names.length) return (
    <div className="page"><div className="headline"><h1>If something broke, would you know?</h1><p className="lede">Sentinel can answer once the first traffic arrives.</p></div></div>
  )
  const sizes = coverage.sizes[fault], at = Math.min(step, sizes.length - 1), minutes = coverage.within_seconds / 60
  const change = fn => value => { turn.current++; fn(value); setState({ phase: 'idle' }) }
  async function run(ep, f, i) {
    const mine = ++turn.current
    setChosen(ep); setFault(f); setStep(i); setState({ phase: 'busy' })
    try {
      const answer = await rehearse(ep, f, coverage.sizes[f][i])
      if (mine === turn.current) setState({ phase: 'done', answer })
    } catch (e) {
      if (mine === turn.current) setState({ phase: 'failed', message: e.message })
    }
  }
  const fromTable = (ep, f, i) => { asker.current.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); run(ep, f, i) }
  const verdict = answerFor(state, minutes)
  const { totals } = coverage, judged = totals.blind + totals.covered
  const shown = coverage.endpoints.filter(r => r.smallest), waiting = coverage.endpoints.filter(r => !r.smallest)
  const faults = Object.keys(FAULTS).filter(f => shown.some(r => f in r.smallest))

  return (
    <div className="page blind">
      <section className="asker" ref={asker} aria-label="Ask about a failure">
        <form className="display" onSubmit={e => { e.preventDefault(); run(endpoint, fault, at) }}>
          If <select aria-label="Endpoint" value={endpoint} onChange={e => change(setChosen)(e.target.value)}>{names.map(n => <option key={n} value={n}>{shortName(n)}</option>)}</select>{' '}
          <select aria-label="What goes wrong" value={fault} onChange={e => change(setFault)(e.target.value)}>{Object.entries(FAULTS).map(([k, f]) => <option key={k} value={k}>{f.ask}</option>)}</select>{' '}
          <select aria-label="How bad" value={at} onChange={e => change(setStep)(+e.target.value)}>{sizes.map((s, i) => <option key={s} value={i}>{FAULTS[fault].by(s)}</option>)}</select>,{' '}
          <button className="asker-go" disabled={state.phase === 'busy'}>would we know?</button>
        </form>
        <div className={`verdict ${verdict?.kind ?? ''}`} aria-live="polite">
          {state.phase === 'busy' ? <p>Rehearsing it ten times on a private copy.</p>
            : verdict ? <><p className="display">{verdict.title}</p><p>{verdict.note}</p></>
            : <p>Sentinel plays the failure out on a private copy of its own detector, using this endpoint's recent traffic. Your service is not touched and no alert is sent.</p>}
        </div>
      </section>

      <section>
        <h2>{!judged ? 'Still learning what normal looks like' : totals.blind ? `${plural(totals.blind, 'endpoint')} with a blind spot` : `No blind spots in ${plural(judged, 'endpoint')}`}</h2>
        <p className="soft">Each bar runs from a small failure on the left to a total one on the right. Where it is lit, Sentinel would notice within {minutes} minutes. The marker is what you expect to hear about. Select any step to try it.</p>
        <div className="matrix" style={{ '--faults': faults.length }}>
          {shown.map(row => (
            <article key={row.endpoint} className={row.endpoint === item ? 'here' : ''}>
              <header><h3>{shortName(row.endpoint)}</h3><p className="small soft">{row.requests_per_minute} requests a minute</p></header>
              {faults.map(f => f in row.smallest
                ? <Beam key={f} row={row} fault={f} coverage={coverage} asked={state.phase !== 'idle' && endpoint === row.endpoint && fault === f ? at : null} onAsk={fromTable} />
                : <span key={f} className="beam small soft">{FAULTS[f].label}: needs more history</span>)}
              {row.status === 'blind' && <p className="reason">{reason(row)}</p>}
            </article>
          ))}
        </div>
        {waiting.length > 0 && <p className="soft">Not judged yet: {waiting.map(r => `${shortName(r.endpoint)} (${r.status === 'alerting' ? 'incident open' : 'learning'})`).join(', ')}.</p>}
      </section>
    </div>
  )
}
