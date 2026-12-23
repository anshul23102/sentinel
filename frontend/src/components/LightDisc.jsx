import { useEffect, useRef, useState } from 'react'
import { EXPECTED_REACH, worstReach } from '../lib/faults'
import { condition, shortName } from '../lib/format'

// The light disc: one sector per endpoint, like the sectors of a lighthouse on
// a sea chart. Light reaching further from the centre means smaller failures
// would be noticed. It shows the shape of what Sentinel can see; the exact
// figures are on straight scales elsewhere, where they can be compared.
const INNER = 26, OUTER = 200, CX = 320, CY = 250

const point = (angle, r) => [CX + r * Math.sin(angle), CY - r * Math.cos(angle)]
function sector(a, b, from, to) {
  const wide = b - a > Math.PI ? 1 : 0
  const p = [point(a, from), point(a, to), point(b, to), point(b, from)].map(c => c.map(n => n.toFixed(2)).join(' '))
  return `M${p[0]}L${p[1]}A${to} ${to} 0 ${wide} 1 ${p[2]}L${p[3]}A${from} ${from} 0 ${wide} 0 ${p[0]}Z`
}
const radius = share => INNER + (OUTER - INNER) * share

/** Moves towards `target` a frame at a time, so a limit is seen to change. */
function useGlide(target) {
  const [value, setValue] = useState(target)
  const current = useRef(target)
  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) { current.current = target; setValue(target); return }
    const from = current.current, start = performance.now()
    let frame
    const tick = t => {
      const k = Math.min(1, (t - start) / 700), eased = 1 - (1 - k) ** 3
      current.current = from + (target - from) * eased
      setValue(current.current)
      if (k < 1) frame = requestAnimationFrame(tick)
    }
    frame = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(frame)
  }, [target])
  return value
}

function Sector({ row, a, b, light, state, checking, lit, faded, onPoint, onPick, label, plain }) {
  const edge = useGlide(light ?? 0)
  const gap = Math.min(0.012, (b - a) / 12)
  const mid = (a + b) / 2, [lx, ly] = point(mid, OUTER + 20)
  const side = Math.abs(Math.sin(mid)) < 0.25 ? 'middle' : Math.sin(mid) > 0 ? 'start' : 'end'
  const shape = (from, to) => sector(a + gap, b - gap, from, to)
  return (
    <g className={`sector ${state} ${checking ? 'checking' : ''} ${lit ? 'lit' : ''} ${faded ? 'faded' : ''}`}
       role={onPick ? 'link' : undefined} tabIndex={onPick ? 0 : undefined} aria-label={label}
       onClick={onPick} onKeyDown={e => { if (e.key === 'Enter') onPick?.() }}
       onPointerEnter={() => onPoint?.(row.endpoint)} onPointerLeave={() => onPoint?.(null)}
       onFocus={() => onPoint?.(row.endpoint)} onBlur={() => onPoint?.(null)}>
      <path className="dark" d={shape(INNER, OUTER)} />
      {state === 'trouble' && <path className="burn" d={shape(INNER, OUTER)} />}
      {state === 'seen' && <>
        {!plain && light < EXPECTED_REACH && <path className="gap" d={shape(radius(edge), radius(EXPECTED_REACH))} fill="url(#hatch)" />}
        <path className="ray" d={shape(INNER, Math.max(INNER + 1, radius(edge)))} fill="url(#ray)" />
      </>}
      {checking && state === 'seen' && <path key={row.at} className="probe" d={shape(radius(edge) - 1.5, radius(edge) + 1.5)} />}
      <text x={lx} y={ly} textAnchor={side} dominantBaseline="middle">{shortName(row.endpoint)}</text>
    </g>
  )
}

export default function LightDisc({ coverage, health = {}, calls = [], origin, pointed, onPoint, onPick, failure, past }) {
  const rows = [...(coverage?.endpoints ?? [])].sort((x, y) => x.endpoint.localeCompare(y.endpoint))
  const step = 2 * Math.PI / Math.max(rows.length, 1)
  const turn = -step / 2  // the first sector points straight up
  const newest = rows.reduce((best, r) => (r.at ?? 0) > (best?.at ?? 0) ? r : best, null)
  const middle = Object.fromEntries(rows.map((r, i) => [r.endpoint, turn + (i + 0.5) * step]))
  const troubled = ep => health[ep] && health[ep].status !== 'healthy'
  const shown = origin ? calls.filter(([a, b]) => troubled(a) && troubled(b)) : calls.filter(c => c.includes(pointed))

  return (
    <svg className="disc" viewBox="0 0 640 500" role="group" aria-label="How far Sentinel can see, for each endpoint">
      <defs>
        <radialGradient id="ray" gradientUnits="userSpaceOnUse" cx={CX} cy={CY} r={OUTER}>
          <stop offset="0" stopColor="var(--light)" /><stop offset="1" stopColor="var(--light)" stopOpacity="0.86" />
        </radialGradient>
        <pattern id="hatch" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
          <line x1="0" y1="0" x2="0" y2="7" stroke="var(--on-sea-soft)" strokeWidth="1.6" />
        </pattern>
      </defs>
      <circle className="sea" cx={CX} cy={CY} r={OUTER + 5} />
      {rows.map((row, i) => {
        const h = health[row.endpoint]
        const light = row.smallest ? worstReach(row, coverage) : null
        const state = troubled(row.endpoint) || (row.status === 'alerting' && !past) ? 'trouble' : light == null ? 'unknown' : 'seen'
        const what = state === 'trouble' ? condition(h) : state === 'unknown' ? 'still learning' : row.status === 'blind' ? 'has a blind spot' : 'covered'
        return (
          <Sector key={row.endpoint} plain={failure != null} row={row} light={light} state={state} a={turn + i * step} b={turn + (i + 1) * step}
                  checking={failure == null && !past && row === newest} lit={pointed === row.endpoint}
                  faded={failure != null ? light < failure - 0.001 : pointed && pointed !== row.endpoint && !shown.some(c => c.includes(row.endpoint))}
                  label={`${shortName(row.endpoint)}: ${what}`} onPoint={onPoint} onPick={onPick && (() => onPick(row.endpoint))} />
        )
      })}
      {failure == null ? <circle className="wanted" cx={CX} cy={CY} r={radius(EXPECTED_REACH)} />
        : <circle className="failure" cx={CX} cy={CY} r={radius(failure)} />}
      {shown.map(([from, to]) => {
        if (!(from in middle) || !(to in middle)) return null
        const [x1, y1] = point(middle[from], OUTER - 16), [x2, y2] = point(middle[to], OUTER - 16)
        return (
          <g key={from + to} className={`call ${origin ? 'spreading' : ''}`}>
            <path d={`M${x1} ${y1}Q${CX} ${CY} ${x2} ${y2}`} />
            <circle cx={x2} cy={y2} r="4.5" />
          </g>
        )
      })}
      <circle className="lamp" cx={CX} cy={CY} r="9" />
    </svg>
  )
}

export function DiscKey() {
  return (
    <ul className="disc-key">
      <li><i className="k-light" />A failure here would be noticed</li>
      <li><i className="k-gap" />A failure here would be missed</li>
      <li><i className="k-ring" />As far as you need it to see</li>
    </ul>
  )
}
