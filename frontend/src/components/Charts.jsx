import { useId, useState } from 'react'
import { clock, ms, percent, toDate } from '../lib/format'

/** A line of recent response times with the endpoint's own normal behind it. */
export function Spark({ values, low, high, trouble, width = 120, height = 30 }) {
  const seen = values.filter(v => v != null)
  if (seen.length < 2) return <svg className="spark" viewBox={`0 0 ${width} ${height}`} aria-hidden="true" />
  const top = Math.max(...seen, (high ?? 0) * 1.4) || 1
  const y = v => height - 2 - (v / top) * (height - 4)
  const d = seen.map((v, i) => `${i ? 'L' : 'M'}${(i / (seen.length - 1) * width).toFixed(1)} ${y(v).toFixed(1)}`).join('')
  return (
    <svg className={`spark ${trouble ? 'trouble' : ''}`} viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" aria-hidden="true">
      {high && <rect className="usual" x="0" width={width} y={y(high)} height={Math.max(2, y(low ?? 0) - y(high))} />}
      <path d={d} vectorEffect="non-scaling-stroke" />
    </svg>
  )
}

const W = 1000
/** Response time, failures and requests on one shared clock. */
export function Strips({ series, marks = [], seconds = 300, per = 1, pinned = null, onPick }) {
  const [at, setAt] = useState(null)
  const clip = useId()
  const points = series.map(p => ({ t: +toDate(p.second), slow: p.avg_latency, fail: p.req_count ? p.errors / p.req_count : 0, count: p.req_count / per }))
  if (points.length < 2) return <p className="empty-note">The chart starts after a few seconds of traffic.</p>
  const end = points.at(-1).t, start = Math.max(points[0].t, end - seconds * 1000)
  const shown = points.filter(p => p.t >= start)
  const seen = marks.filter(m => m.t >= start && m.t <= end), released = seen.filter(m => m.kind === 'release').sort((a, b) => b.t - a.t)
  const x = t => (t - start) / Math.max(1, end - start) * W
  const looked = at ?? pinned
  const near = looked == null || looked < start ? null : shown.reduce((a, b) => Math.abs(b.t - looked) < Math.abs(a.t - looked) ? b : a)
  const now = near ?? shown.at(-1)
  const rows = [
    { key: 'slow', name: 'Response time', text: ms(now.slow), max: Math.max(150, ...shown.map(p => p.slow)) * 1.1, h: 120, area: false },
    { key: 'fail', name: 'Failed requests', text: percent(now.fail), max: Math.max(0.1, ...shown.map(p => p.fail)) * 1.1, h: 64, area: true, bad: true },
    { key: 'count', name: 'Requests a second', text: now.count >= 10 ? String(Math.round(now.count)) : String(+now.count.toFixed(1)), max: Math.max(5, ...shown.map(p => p.count)) * 1.1, h: 64, area: true },
  ]
  return (
    <figure className={`strips ${onPick ? 'pickable' : ''}`} onClick={() => near && onPick?.(near.t)} onPointerLeave={() => setAt(null)}
            onPointerMove={e => {
              const box = e.currentTarget.querySelector('svg').getBoundingClientRect()
              setAt(start + Math.min(1, Math.max(0, (e.clientX - box.left) / box.width)) * (end - start))
            }}>
      {released.length > 0 && <p className="released"><span className="sr-only">Released: </span>
        {released.map((m, i) => {
          // Names that would run into the one after them are left to the line itself.
          const at = x(m.t) / W * 100, next = i ? x(released[i - 1].t) / W * 100 : 200
          return <span key={m.label + m.t} className={`${at > 60 ? 'late' : ''} ${next - at < 30 ? 'sr-only' : ''}`} style={{ left: `${at}%` }}>{m.label} released</span>
        })}</p>}
      {rows.map(r => {
        const y = v => r.h - v / r.max * r.h
// A pause in the traffic is left empty rather than drawn across.
        const runs = []
        shown.forEach((p, i) => {
          if (!i || p.t - shown[i - 1].t > Math.max(15, per * 4) * 1000) runs.push([])
          runs.at(-1).push(`${x(p.t).toFixed(1)} ${y(p[r.key]).toFixed(1)}`)
        })
        const line = runs.map(run => `M${run.join('L')}`).join('')
        const area = runs.map(run => `M${run[0].split(' ')[0]} ${r.h}L${run.join('L')}L${run.at(-1).split(' ')[0]} ${r.h}Z`).join('')
        return (
          <div key={r.key} className="strip">
            <div className="strip-name"><span>{r.name}</span><strong>{r.text}</strong></div>
            <svg viewBox={`0 0 ${W} ${r.h}`} height={r.h} preserveAspectRatio="none" aria-hidden="true">
              <clipPath id={`${clip}${r.key}`}><rect width={W} height={r.h} /></clipPath>
              <g clipPath={`url(#${clip}${r.key})`} className={r.bad ? 'bad' : ''}>
                {r.area && <path className="area" d={area} />}
                <path className="line" d={line} vectorEffect="non-scaling-stroke" />
              </g>
              {seen.map(m => <line key={m.label + m.t} className={`moment ${m.kind}`} x1={x(m.t)} x2={x(m.t)} y1="0" y2={r.h} vectorEffect="non-scaling-stroke" />)}
              {near && <line className="cross" x1={x(near.t)} x2={x(near.t)} y1="0" y2={r.h} vectorEffect="non-scaling-stroke" />}
            </svg>
          </div>
        )
      })}
      <figcaption>
        <span>{clock(start)}</span>
        {seen.filter(m => m.kind !== 'release').map(m => <span key={m.label} className={`moment-name ${m.kind} ${m.kind !== 'broke' && x(m.t) > W * 0.85 ? 'late' : ''}`} style={{ left: `${x(m.t) / W * 100}%` }}>{m.label}</span>)}
        <span>{near ? clock(near.t) : clock(end)}</span>
      </figcaption>
    </figure>
  )
}
