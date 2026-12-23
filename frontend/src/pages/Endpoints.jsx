import { useState } from 'react'
import { Spark } from '../components/Charts'
import Requests from '../components/Requests'
import DependencyMap from '../components/DependencyMap'
import Mute from '../components/Mute'
import { Icon } from '../components/Marks'
import { FAULTS, reason } from '../lib/faults'
import { ABOUT } from '../lib/shop'
import { go, href } from '../lib/route'
import { byImportance, condition, incidentTitle, isOpen, ms, percent, plural, sentence, shortName } from '../lib/format'

// Every endpoint on one scale: how its speed now compares with its own usual.
// 1x is the same place in every row, so the odd one out is out of line.
const SCALE = [0.5, 1, 2, 4, 8, 16, 32]
const along = ratio => Math.min(1, Math.max(0, Math.log2(ratio / 0.5) / 6)) * 100

function Speed({ h }) {
  if (!h.normal_p50_ms) return <span className="soft small">Still learning its usual speed</span>
  const now = h.avg_latency_ms / h.normal_p50_ms, usual = h.normal_p95_ms / h.normal_p50_ms
  return (
    <span className="speed" role="img" aria-label={`${ms(h.avg_latency_ms)}, usually ${ms(h.normal_p50_ms)}`}>
      <i className="range" style={{ left: `${along(0.7)}%`, width: `${along(usual) - along(0.7)}%` }} />
      <i className="dot" style={{ left: `${along(now)}%` }} />
    </span>
  )
}

function Detail({ ep, h, coverage, anomalies, healthHistory, recentLogs, external, ask, calls, mutes, setMute }) {
  const row = coverage?.endpoints?.find(r => r.endpoint === ep)
  const incidents = anomalies.filter(a => a.endpoint === ep || a.affected_endpoints?.includes(ep)).sort(byImportance)
  const needs = calls.filter(c => c[0] === ep), feeds = calls.filter(c => c[1] === ep)
  const links = pairs => pairs.map((e, i) => <span key={e}>{i > 0 && ', '}<a href={href('endpoints', e)}>{shortName(e)}</a></span>)
  const bad = h.status !== 'healthy'
  return (
    <div className="page">
      <a className="backlink" href={href('endpoints')}><Icon name="back" size={16} />All endpoints</a>
      <div className="headline">
        <h1 className={bad ? 'alarm' : ''}>{sentence(shortName(ep))}: {condition(h).toLowerCase()}</h1>
        <p className="lede">{(!external && ABOUT[ep]) ? `${ABOUT[ep]}. ` : ''}Answers in {ms(h.avg_latency_ms)}{h.normal_p50_ms ? `, usually ${ms(h.normal_p50_ms)}` : ''}.</p>
        <p className="actions"><button className="btn" onClick={() => ask(bad ? `Why is ${ep} in trouble?` : `How healthy is ${ep}, and what could we miss there?`)}>Ask about it</button><Mute mutes={mutes} setMute={setMute} endpoints={[ep]} /></p>
      </div>
      <div className="two">
        <section>
          <h2>Response time</h2>
          <div className="bigspark"><Spark width={600} height={150} values={healthHistory.map(s => s.data[ep]?.avg_latency_ms)} low={h.normal_p50_ms * 0.7} high={h.normal_p95_ms} trouble={bad} /></div>
          <p className="small soft">The shaded band is its usual range.</p>
          <dl className="facts">
            <div><dt>Slowest 1 in 20</dt><dd>{ms(h.p95_latency_ms)}</dd></div>
            <div><dt>Failing</dt><dd>{percent(h.error_rate)}</dd></div>
            <div><dt>Error budget</dt><dd>{h.burn_rate <= 1 ? 'Within limits' : `Spent ${h.burn_rate.toFixed(1)}x too fast`}</dd></div>
            <div><dt>Measured on</dt><dd>{plural(h.sample_size, 'request')}</dd></div>
          </dl>
          {(needs.length > 0 || feeds.length > 0) && <p>
            {needs.length > 0 && <>Needs {links(needs.map(c => c[1]))}. </>}{feeds.length > 0 && <>Needed by {links(feeds.map(c => c[0]))}.</>}
          </p>}
        </section>
        <section>
          <h2>What Sentinel would notice here</h2>
          {row?.smallest ? <>
            <ul className="limits">{Object.entries(row.smallest).map(([fault, found]) => (
              <li key={fault} className={row.gaps.includes(fault) ? 'missed' : ''}>
                <span>{FAULTS[fault].label}</span>
                <strong>{found ? `from ${FAULTS[fault].size(found.size)}` : 'not at any size'}</strong>
                <span className="small soft">{row.gaps.includes(fault) ? `You expect ${FAULTS[fault].size(coverage.expected[fault])}` : `In about ${Math.round(found.seconds)} s`}</span>
              </li>
            ))}</ul>
            {row.status === 'blind' && <p>{reason(row)}</p>}
            <a href={href('blind-spots', ep)}>Try a failure on {shortName(ep)}</a>
          </> : <p className="empty-note">{row?.status === 'alerting' ? 'An incident is open here. This is worked out again once it is over.' : 'Needs about a minute of traffic first.'}</p>}
          {incidents.length > 0 && <>
            <h2>Incidents here</h2>
            <ul className="plain">{incidents.slice(0, 5).map(a => <li key={a.id}><a href={href('incidents', a.id)} className={isOpen(a) ? 'alarm' : ''}>{incidentTitle(a)}</a> <span className="soft small">{isOpen(a) ? 'open' : 'over'}</span></li>)}</ul>
          </>}
        </section>
      </div>
      <Requests logs={recentLogs} only={ep} />
    </div>
  )
}

export default function Endpoints(props) {
  const { health, coverage, item, anomalies, externalSession, calls } = props
  const [find, setFind] = useState('')
  const [sort, setSort] = useState('trouble')
  if (item && health[item]) return <Detail {...props} ep={item} h={health[item]} external={props.externalSession} />
  const row = Object.fromEntries((coverage?.endpoints ?? []).map(r => [r.endpoint, r]))
  const trouble = h => (h.status === 'critical' ? 2 : h.status === 'degraded' ? 1 : 0) + h.error_rate
  const by = {
    trouble: (a, b) => trouble(b[1]) - trouble(a[1]),
    slowest: (a, b) => b[1].avg_latency_ms - a[1].avg_latency_ms,
    name: () => 0,
  }
  const all = Object.entries(health).sort((a, b) => a[0].localeCompare(b[0]))
  const rows = all.filter(([ep]) => ep.toLowerCase().includes(find.trim().toLowerCase())).sort(by[sort])
  const off = all.filter(([, h]) => h.status !== 'healthy').length
  return (
    <div className="page">
      <div className="headline">
        <h1>{off ? `${off} of ${plural(all.length, 'endpoint')} not normal.` : all.length ? `All ${all.length} endpoints steady.` : 'No endpoints yet.'}</h1>
        <p className="lede">Each one is judged against its own usual speed, never against a fixed limit. The dot should sit inside its band.</p>
      </div>
      {item && <p role="status">There is no traffic for {item} right now.</p>}
      {all.length > 0 && <DependencyMap calls={calls} external={externalSession} health={health} origin={anomalies.filter(isOpen).sort(byImportance).find(a => a.origin)?.origin} />}
      <div className="toolbar">
        <input className="field" type="search" value={find} onChange={e => setFind(e.target.value)} placeholder="Find an endpoint" aria-label="Find an endpoint" />
        <div className="choice" role="group" aria-label="Sort by">
          {[['trouble', 'Trouble first'], ['slowest', 'Slowest first'], ['name', 'By name']].map(([id, label]) => <button key={id} aria-pressed={sort === id} onClick={() => setSort(id)}>{label}</button>)}
        </div>
      </div>
      <div className="scroller">
        <table className="endpoints">
          <thead><tr>
            <th scope="col">Endpoint</th><th scope="col">State</th>
            <th scope="col" className="scale-head">Speed, compared with usual<span className="scale" aria-hidden="true">{SCALE.map(s => <i key={s} style={{ left: `${along(s)}%` }}>{s}x</i>)}</span></th>
            <th scope="col" className="num">Takes</th><th scope="col" className="num">Failing</th><th scope="col">Would we know?</th>
          </tr></thead>
          <tbody>{rows.map(([ep, h]) => {
            const watch = row[ep]?.status
            return (
              <tr key={ep} className={h.status !== 'healthy' ? 'bad' : ''} onClick={() => go('endpoints', ep)}>
                <th scope="row"><a href={href('endpoints', ep)} onClick={e => e.stopPropagation()}>{shortName(ep)}</a></th>
                <td className="state">{condition(h)}</td>
                <td><Speed h={h} /></td>
                <td className="num">{ms(h.avg_latency_ms)}</td>
                <td className="num">{percent(h.error_rate)}</td>
                <td>{watch === 'blind' ? <span className="has-gap">Blind spot</span> : watch === 'covered' ? 'Yes' : watch === 'alerting' ? 'Incident open' : 'Learning'}</td>
              </tr>
            )
          })}</tbody>
        </table>
      </div>
      {!rows.length && <p className="empty-note">{all.length ? `No endpoint contains "${find}".` : 'They appear as soon as their first requests arrive.'}</p>}
    </div>
  )
}
