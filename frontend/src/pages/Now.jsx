import { useEffect, useState } from 'react'
import LightDisc, { DiscKey } from '../components/LightDisc'
import { Spark, Strips } from '../components/Charts'
import Replay from '../components/Replay'
import Requests from '../components/Requests'
import { DRILLS, SHOP } from '../lib/shop'
import { FAULTS } from '../lib/faults'
import { go, href } from '../lib/route'
import { asOf, byImportance, condition, duration, incidentTitle, isOpen, lasted, list, ms, plural, releaseMark, releaseName, sentence, shortName, toDate } from '../lib/format'

export function useNow(every = 1000) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), every); return () => clearInterval(t) }, [every])
  return now
}

/** The state of everything, in a sentence you could say to a colleague. */
function Headline({ health, coverage, incidents, now, rewound }) {
  const names = Object.keys(health)
  const worst = incidents[0]
  const troubled = names.filter(n => health[n].status !== 'healthy')
  if (worst) {
    const from = worst.origin && `It looks like it started in ${shortName(worst.origin)}. `
    const release = incidents.find(a => a.release)?.release
    return (
      <>
        <h1 className="alarm">{worst.affected_endpoints && troubled.length > worst.affected_endpoints.length ? `${troubled.length} endpoints are failing together` : incidentTitle(worst)}.</h1>
        <p className="lede">{rewound ? 'By then it had been going on' : 'Going on'} for {duration(lasted(worst, now))}. {from}{incidents.length > 1 && `${incidents.length} incidents are open. `}
          {release && `${sentence(releaseName(release))} was released ${release.seconds_before < 5 ? 'about when' : `${duration(release.seconds_before)} before`} it began.`}</p>
        <p className="actions"><a className="btn primary" href={href('incidents', worst.id)}>See what happened</a><a className="btn" href={href('ask')}>Ask about it</a></p>
      </>
    )
  }
  if (!names.length) return <><h1>Waiting for traffic.</h1><p className="lede">Endpoints appear here as soon as their first requests arrive.</p></>
  const learning = names.filter(n => health[n].learning)
  if (learning.length > names.length / 2) {
    return <><h1>Learning what normal is.</h1><p className="lede">Sentinel watches each endpoint for about a minute before it judges anything.</p></>
  }
  if (troubled.length) return <><h1>{troubled.length === 1 ? `${sentence(shortName(troubled[0]))} looks off.` : `${troubled.length} endpoints look off.`}</h1><p className="lede">Not enough evidence for an incident yet, or it is just ending.</p></>
  const blind = coverage?.totals?.blind ?? 0
  const judged = blind + (coverage?.totals?.covered ?? 0)
  return (
    <>
      <h1>All quiet.</h1>
      <p className="lede">
        {plural(names.length, 'endpoint')} behaving as usual{rewound ? ' at this moment. ' : '. '}{rewound ? '' : !judged ? 'Sentinel is still working out what it could miss.'
          : blind ? <>But a failure could go unnoticed in <a href={href('blind-spots')}>{blind === 1 ? 'one of them' : `${blind} of them`}</a>.</>
          : 'And you can trust it: a failure in any of them would be noticed.'}
      </p>
    </>
  )
}

function Drill({ drill, records, inject, tour, now, busy }) {
  const [error, setError] = useState('')
  const start = async scenario => { setError(''); try { await inject(scenario) } catch (e) { setError(e.message) } }
  if (drill) {
    const running = drill.startedAt ? (now - drill.startedAt) / 1000 : null
    return (
      <section className="drill running" aria-label="Drill">
        <p className="display stopwatch" role="status">
          {drill.noticedAt ? <>Noticed in {duration((drill.noticedAt - drill.startedAt) / 1000)}</> : running == null ? 'Drill running' : <span aria-hidden="true">{duration(running)}</span>}
        </p>
        <div><h3>{DRILLS[drill.scenario]?.name ?? drill.scenario}</h3><p>{drill.noticedAt ? 'Counted from the moment it broke to the first alert.' : running == null ? 'It was already running when you arrived.' : 'Broken. Waiting for Sentinel to notice.'}</p></div>
        <button className="btn" onClick={() => { tour.stop(); start('normal') }}>{tour.on ? 'Stop the drills' : 'Fix it'}</button>
      </section>
    )
  }
  return (
    <section className="drill" aria-label="Drill">
      <div><h2>Break something</h2><p className="small soft">{SHOP} is a practice shop, so go ahead. Sentinel is timed until it notices.</p>
        <button className="link small" onClick={() => { setError(''); tour.start(setError) }}>Run them all in turn</button></div>
      <ul>{Object.entries(DRILLS).map(([id, d]) => (
        <li key={id}><button onClick={() => start(id)} disabled={busy}><strong>{d.name}</strong><span>{records[id] ? `Last noticed in ${duration(records[id])}` : d.hits}</span></button></li>
      ))}</ul>
      {error && <p className="alarm" role="alert">{error}</p>}
    </section>
  )
}

const SHOWN = 10

/** What the light means for one endpoint, in figures. */
function Reading({ row, coverage }) {
  if (!row?.smallest) return <p>{row?.status === 'alerting' ? 'An incident is open here. Its limits are worked out again once it is over.' : 'Sentinel is still learning what is normal here.'}</p>
  return (
    <dl>{Object.entries(row.smallest).map(([fault, found]) => {
      const gap = row.gaps.includes(fault)
      return <div key={fault} className={gap ? 'missed' : ''}><dt>{FAULTS[fault].label}</dt>
        <dd>{found ? `Noticed from ${FAULTS[fault].size(found.size)}` : 'Would not be noticed'}{gap && `. You need ${FAULTS[fault].size(coverage.expected[fault])}`}</dd></div>
    })}</dl>
  )
}

export default function Now({ health: latest, healthHistory, coverage: seen, anomalies, timeseries, recentLogs, drill, records, injectScenario, tour, externalSession, connected, calls, releases }) {
  const clockNow = useNow()
  const [pointed, setPointed] = useState(null)
  // Everything below describes one moment: now, or the one you rewound to.
  const [at, setAt] = useState(null)
  const moment = at == null ? null : healthHistory.findLast(s => s.ts <= at) ?? healthHistory[0]
  const now = moment?.ts ?? clockNow, health = moment?.data ?? latest, coverage = moment?.coverage ?? seen
  const past = moment ? healthHistory.filter(s => s.ts <= moment.ts) : healthHistory
  const incidents = (moment ? anomalies.map(a => asOf(a, now)).filter(Boolean) : anomalies).filter(isOpen).sort(byImportance)
  const origin = incidents.find(a => a.origin)?.origin
  const trouble = h => h.status === 'critical' ? 0 : h.status === 'degraded' ? 1 : 2
  const rows = Object.entries(health).sort((a, b) => trouble(a[1]) - trouble(b[1]) || a[0].localeCompare(b[0]))
  const pick = ep => go('endpoints', ep)
  const marks = [
    ...releases.map(releaseMark),
    drill?.startedAt && { t: drill.startedAt, label: 'Broke', kind: 'broke' },
    drill?.noticedAt && { t: drill.noticedAt, label: 'Noticed', kind: 'noticed' },
    !drill && incidents[0] && { t: +toDate(incidents[0].detected_at), label: 'Noticed', kind: 'noticed' },
  ].filter(Boolean)

  return (
    <div className="page now">
      <div className="watch">
        <div className="rows">
          <div className="headline"><Headline health={health} coverage={coverage} incidents={incidents} now={now} rewound={!!moment} /></div>
          <h2 className="sr-only">Endpoints</h2>
          <ul onPointerLeave={() => setPointed(null)}>
            {rows.slice(0, SHOWN).map(([ep, h]) => {
              const bad = h.status !== 'healthy'
              return (
                <li key={ep}>
                  <a href={href('endpoints', ep)} className={`${bad ? 'bad' : ''} ${pointed === ep ? 'lit' : ''}`} onPointerEnter={() => setPointed(ep)} onFocus={() => setPointed(ep)} onBlur={() => setPointed(null)}>
                    <strong>{shortName(ep)}</strong>
                    <Spark values={past.slice(-30).map(s => s.data[ep]?.avg_latency_ms)} low={h.normal_p50_ms * 0.7} high={h.normal_p95_ms} trouble={bad} />
                    <span className="took">{ms(h.avg_latency_ms)}</span>
                    <span className="state">{condition(h)}</span>
                  </a>
                </li>
              )
            })}
          </ul>
          {rows.length > SHOWN && <p className="relation"><a href={href('endpoints')}>See all {rows.length} endpoints</a></p>}
          {calls.length > 0 && rows.length > 0 && <p className={`small soft relation ${pointed ? '' : 'hover-only'}`}>{pointed ? relation(calls, pointed) : 'Point at an endpoint to see what it needs.'}</p>}
        </div>
        <figure>
          <LightDisc past={!!moment} coverage={coverage} health={health} calls={calls} origin={origin} pointed={pointed} onPoint={setPointed} onPick={pick} />
          <figcaption>{pointed
            ? <div className="reading"><h3>{sentence(shortName(pointed))}</h3><Reading row={coverage?.endpoints?.find(e => e.endpoint === pointed)} coverage={coverage} /></div>
            : <><DiscKey /><p className="small">The further the light reaches, the smaller the failure Sentinel would notice.</p></>}</figcaption>
        </figure>
      </div>
      <Replay history={healthHistory} at={at} setAt={setAt} now={clockNow} />
      {!externalSession && <Drill drill={drill} records={records} inject={injectScenario} tour={tour} now={clockNow} busy={!connected} />}

      <section>
        <h2>The last five minutes</h2>
        <p className="small soft">Select a moment to rewind the page to it.</p>
        <Strips series={timeseries} marks={marks} pinned={at} onPick={t => { setAt(t); window.scrollTo({ top: 0, behavior: 'smooth' }) }} />
      </section>
      <Requests logs={recentLogs} defaultFailed={false} />
    </div>
  )
}

function relation(calls, ep) {
  const needs = calls.filter(c => c[0] === ep).map(c => shortName(c[1])), feeds = calls.filter(c => c[1] === ep).map(c => shortName(c[0]))
  return [needs.length && `Needs ${list(needs)}.`, feeds.length && `Needed by ${list(feeds)}.`].filter(Boolean).join(' ') || 'Stands on its own.'
}
