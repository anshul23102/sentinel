import Mute from '../components/Mute'
import { useEffect, useState } from 'react'
import { Strips } from '../components/Charts'
import Markdown from '../components/Markdown'
import { useNow } from './Now'
import { sessionHeaders } from '../hooks/useWebSocket'
import { href } from '../lib/route'
import { KINDS, byImportance, clock, duration, incidentTitle, isOpen, lasted, list, median, percent, plural, releaseMark, releaseName, sentence, shortName, toDate } from '../lib/format'

const API = import.meta.env.VITE_BACKEND_URL || 'http://localhost:8000'

async function download(format) {
  const r = await fetch(`${API}/api/incidents/export?format=${format}`, { headers: sessionHeaders() })
  if (!r.ok) throw new Error()
  const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(await r.blob()), download: `sentinel_incidents.${format}` })
  link.click()
  URL.revokeObjectURL(link.href)
}

/** When each incident began and ended, one line per endpoint. */
function Timeline({ incidents, releases, chosen, now }) {
  const start = Math.max(now - 3600_000, Math.min(...incidents.map(a => +toDate(a.release?.released_at ?? a.detected_at)))) - 5000
  const at = t => Math.min(100, Math.max(0, (t - start) / (now - start) * 100))
  const out = releases.filter(r => +toDate(r.released_at) >= start)
  const lanes = [...new Set(incidents.map(a => a.endpoint))]
  return (
    <div className="lanes" aria-hidden="true">
      {lanes.map(ep => (
        <div key={ep}><span className="small">{ep === 'multiple' ? 'several' : shortName(ep)}</span>
          <div>{incidents.filter(a => a.endpoint === ep && (isOpen(a) || +toDate(a.resolved_at) > start)).map(a => {
            const from = at(+toDate(a.detected_at)), to = at(isOpen(a) ? now : +toDate(a.resolved_at))
            return <a key={a.id} tabIndex={-1} href={href('incidents', a.id)} title={incidentTitle(a)} className={`${isOpen(a) ? 'open' : ''} ${a.id === chosen ? 'chosen' : ''}`} style={{ left: `${from}%`, width: `max(6px, ${to - from}%)` }} />
          })}</div>
        </div>
      ))}
      {out.length > 0 && <div className="releases"><span className="small">releases</span>
        <div>{out.map(r => <i key={r.id} title={`${releaseName(r)}, ${clock(r.released_at)}`} style={{ left: `${at(+toDate(r.released_at))}%` }} />)}</div></div>}
      <p className="small soft"><span>{clock(start)}</span><span>now</span></p>
    </div>
  )
}

function Copy({ text }) {
  const [done, setDone] = useState(false)
  return <button className="btn small" onClick={() => navigator.clipboard.writeText(text).then(() => { setDone(true); setTimeout(() => setDone(false), 1800) })}>{done ? 'Copied' : 'Copy'}</button>
}

/** Before, during and after, from the requests themselves. */
function Measured({ a, getTrace }) {
  const [trace, setTrace] = useState(undefined)
  const [picked, setPicked] = useState(null)
  const open = isOpen(a)
  useEffect(() => {
    let gone = false
    const load = () => getTrace(a.id).then(t => { if (!gone) setTrace(t) }).catch(() => { if (!gone) setTrace(t => t ?? null) })
    // The end of an incident is written a moment after it is announced.
    const first = setTimeout(load, open ? 0 : 600), again = open && setInterval(load, 5000)
    return () => { gone = true; clearTimeout(first); clearInterval(again) }
  }, [a.id, open, getTrace])
  const names = Object.keys(trace?.series ?? {}).sort((x, y) => (y === a.origin) - (x === a.origin))
  if (!names.length) return trace === undefined ? <p className="empty-note" role="status">Loading the measurements.</p> : null
  const shown = names.includes(picked) ? picked : names[0]
  const noticed = +toDate(a.detected_at)
  const marks = [
    a.release && releaseMark(a.release),
    a.started_seconds_ago ? { t: noticed - a.started_seconds_ago * 1000, label: 'Began', kind: 'broke' } : null,
    { t: noticed, label: 'Noticed', kind: 'noticed' },
    a.resolved_at && { t: +toDate(a.resolved_at), label: 'Recovered', kind: 'over' },
  ].filter(Boolean)
  return (
    <>
      {names.length > 1 && <div className="choice" role="group" aria-label="Endpoint shown">{names.map(n => <button key={n} aria-pressed={n === shown} onClick={() => setPicked(n)}>{shortName(n)}</button>)}</div>}
      <Strips key={shown} series={trace.series[shown]} marks={marks} seconds={Infinity} per={trace.seconds} />
    </>
  )
}

/** The same thing happening again is worth knowing before you fix it again. */
function Before({ a, all, now }) {
  const same = all.filter(b => b.id !== a.id && b.endpoint === a.endpoint && b.anomaly_type === a.anomaly_type && toDate(b.detected_at) < toDate(a.detected_at))
    .sort((x, y) => toDate(y.detected_at) - toDate(x.detected_at))
  if (!same.length) return null
  return (
    <section><h2>It has happened before</h2>
      <p>{plural(same.length, 'time')} in the incidents listed here. Last at <a href={href('incidents', same[0].id)}>{clock(same[0].detected_at)}</a>, for {duration(lasted(same[0], now))}.</p>
    </section>
  )
}

function Detail({ a, all, analysis, now, ask, getTrace, mutes, setMute }) {
  const open = isOpen(a), group = a.anomaly_type === 'cascade_failure'
  const fresh = now - toDate(a.detected_at) < 60_000
  const question = `What caused this incident, and what should I check first? ${incidentTitle(a)}, noticed at ${clock(a.detected_at)}. ${a.description}`
  return (
    <article className="incident">
      <h1 className={open ? 'alarm' : ''}>{incidentTitle(a)}.</h1>
      <p className="lede">{open ? `Going on for ${duration(lasted(a, now))}.` : `Over. It lasted ${duration(lasted(a, now))}.`} {a.severity === 'critical' ? 'Critical.' : 'A warning.'}{a.muted != null && ' Noticed while alerts were muted.'}</p>
      {open && <Mute mutes={mutes} setMute={setMute} endpoints={a.affected_endpoints ?? [a.endpoint]} />}
      <dl className="moments">
        {a.release && <div><dt>{sentence(releaseName(a.release))} released</dt><dd>{clock(a.release.released_at)}</dd></div>}
        {a.started_seconds_ago != null && <div><dt>Began about</dt><dd>{clock(toDate(a.detected_at) - a.started_seconds_ago * 1000)}</dd></div>}
        <div><dt>Noticed</dt><dd>{clock(a.detected_at)}</dd></div>
        <div><dt>Recovered</dt><dd>{open ? 'Not yet' : clock(a.resolved_at)}</dd></div>
      </dl>

      {group && a.affected_endpoints && <section><h2>Where it spread</h2>
        <p>{a.origin && <>Most likely started in <a href={href('endpoints', a.origin)}>{shortName(a.origin)}</a>, {a.accounts_for?.length ? `which ${list(a.accounts_for.map(shortName))} ${a.accounts_for.length === 1 ? 'relies' : 'rely'} on` : 'which changed the most compared with its own normal'}. </>}
          Also affected: {a.affected_endpoints.filter(e => e !== a.origin).map((e, i) => <span key={e}>{i > 0 && ', '}<a href={href('endpoints', e)}>{shortName(e)}</a></span>)}.</p></section>}

      <section><h2>What Sentinel measured</h2>
        <p>{a.description}</p>
        <Measured a={a} getTrace={getTrace} />
        {a.root_cause_chain?.length > 0 && <ul className="evidence">{a.root_cause_chain.map((s, i) => (
          <li key={i}><strong>{s.component}</strong><span>{s.signal}</span>{!group && <span className="small soft">{percent(s.confidence)} sure</span>}</li>
        ))}</ul>}
      </section>

      <Before a={a} all={all} now={now} />

      <section><h2>What the AI makes of it</h2>
        {analysis ? <>
          <p className="small soft">Written from the measurements above by {analysis.model?.split('/').pop() ?? 'the assistant'}. Check it before you act on it.</p>
          <Markdown text={analysis.analysis} />
          <p className="actions"><button className="btn" onClick={() => ask(question)}>Ask a follow-up</button><Copy text={analysis.analysis} /></p>
        </> : fresh ? <p className="soft" role="status">Reading the measurements. This takes a few seconds.</p>
          : <><p className="soft">No written explanation was kept for this one.</p><p className="actions"><button className="btn" onClick={() => ask(question)}>Ask for one</button></p></>}
      </section>
    </article>
  )
}

export default function Incidents({ anomalies, aiAnalyses, item, ask, getTrace, demoMode, externalSession, releases, mutes, setMute }) {
  const now = useNow()
  const [state, setState] = useState('all')
  const [kind, setKind] = useState('')
  const [problem, setProblem] = useState('')
  const all = [...anomalies].sort(byImportance)
  const shown = all.filter(a => (state === 'all' || (state === 'open' ? isOpen(a) : a.severity === 'critical')) && (!kind || a.anomaly_type === kind))
  const chosen = all.find(a => String(a.id) === item) ?? shown[0]
  const save = format => { setProblem(''); download(format).catch(() => setProblem('The file could not be made. Check the connection and try again.')) }

  const over = all.filter(a => !isOpen(a)), waits = all.map(a => a.started_seconds_ago).filter(s => s != null)
  const facts = [
    waits.length > 1 && `usually noticed within ${duration(median(waits))}`,
    over.length > 1 && `${waits.length > 1 ? '' : 'usually '}over in ${duration(median(over.map(a => lasted(a, now))))}`,
  ].filter(Boolean)

  if (!all.length) return (
    <div className="page"><div className="headline"><h1>No incidents.</h1>
      <p className="lede">When something breaks, it appears here with when it began, what was measured and what to check.</p>
      {!externalSession && <p className="actions"><a className="btn primary" href={href('now')}>Break something to see one</a></p>}
      <Mute mutes={mutes} setMute={setMute} /></div></div>
  )
  return (
    <div className="page incidents">
      <p className="lede">{plural(all.length, 'incident')} since {clock(Math.min(...all.map(a => +toDate(a.detected_at))))}{facts.length ? `, ${facts.join(' and ')}` : ''}.</p>
      <div className="toolbar">
        <div className="choice" role="group" aria-label="Show">
          {[['all', 'All'], ['open', 'Open'], ['critical', 'Critical']].map(([id, label]) => <button key={id} aria-pressed={state === id} onClick={() => setState(id)}>{label}</button>)}
        </div>
        <select className="field" aria-label="Kind of incident" value={kind} onChange={e => setKind(e.target.value)}>
          <option value="">Every kind</option>{Object.entries(KINDS).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
        </select>
        <Mute mutes={mutes} setMute={setMute} />
        {!demoMode && <div className="exports"><button className="btn small" onClick={() => save('csv')}>Download CSV</button><button className="btn small" onClick={() => save('json')}>Download JSON</button></div>}
      </div>
      {problem && <p className="alarm" role="alert">{problem}</p>}
      <Timeline incidents={all} releases={releases} chosen={chosen?.id} now={now} />
      <div className="split">
        <div>
          <h2>{plural(shown.length, 'incident')}</h2>
          <ul className="incident-list">{shown.map(a => (
            <li key={a.id}><a href={href('incidents', a.id)} aria-current={a.id === chosen?.id ? 'true' : undefined} className={isOpen(a) ? 'open' : ''}>
              <strong>{incidentTitle(a)}</strong><span className="small">{clock(a.detected_at)}, {isOpen(a) ? 'still open' : `over after ${duration(lasted(a, now))}`}</span>
            </a></li>
          ))}</ul>
          {!shown.length && <p className="empty-note">None match these filters.</p>}
        </div>
        {chosen && <Detail key={chosen.id} a={chosen} all={all} getTrace={getTrace} analysis={aiAnalyses?.[chosen.id]} now={now} ask={ask} mutes={mutes} setMute={setMute} />}
      </div>
    </div>
  )
}
