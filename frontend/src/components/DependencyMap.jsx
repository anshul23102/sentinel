import { useEffect, useMemo, useState } from 'react'
import { condition, list, sentence, shortName } from '../lib/format'
import { arrange, needsOf, neededBy } from '../lib/calls'
import { go } from '../lib/route'

// Which endpoint calls which, drawn as lights joined by sea routes. The
// question it answers: if this one breaks, what goes down with it?

function useNarrow() {
  const query = '(max-width: 44rem)'
  const [narrow, setNarrow] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const m = window.matchMedia(query), change = () => setNarrow(m.matches)
    m.addEventListener('change', change)
    return () => m.removeEventListener('change', change)
  }, [])
  return narrow
}

const names = eps => eps.length > 7 ? `${eps.slice(0, 6).map(shortName).join(', ')} and ${eps.length - 6} more` : list(eps.map(shortName))
const fit = (name, room) => name.length > room ? `\u2026${name.slice(1 - room)}` : name

/** Said in words, so the picture is never the only way to know. */
function Meaning({ calls, pointed, health, troubled, origin }) {
  if (pointed) {
    const hit = neededBy(calls, pointed), needs = needsOf(calls, pointed)
    return <>
      <strong>{hit.length ? `If ${shortName(pointed)} breaks, ${names(hit)} could go down with it.` : `Nothing else needs ${shortName(pointed)}, so a failure here stays here.`}</strong>
      {' '}{needs.length ? `It relies on ${names(needs)}.` : 'It relies on no other endpoint.'}
    </>
  }
  if (troubled.length) {
    const next = [...new Set(troubled.flatMap(ep => neededBy(calls, ep)))].filter(ep => health[ep] && !troubled.includes(ep))
    return <>
      <strong>{sentence(names(troubled))} {troubled.length === 1 ? 'is' : 'are'} in trouble{origin ? `, and it looks like it started in ${shortName(origin)}` : ''}.</strong>
      {' '}{next.length ? `Next in line: ${names(next)}.` : `Nothing else depends on ${troubled.length === 1 ? 'it' : 'them'}.`}
    </>
  }
  return 'Choose an endpoint to see what would go down with it.'
}

/** A line through its points, always leaving and arriving along the chain. */
function line(points, narrow) {
  return points.slice(1).reduce((d, [x2, y2], i) => {
    const [x1, y1] = points[i], mx = (x1 + x2) / 2, my = (y1 + y2) / 2
    // A call back to an earlier step bows out, clear of the one it answers.
    const back = narrow ? y2 < y1 : x2 < x1, bow = back ? 46 : 0
    return d + (narrow ? `C${x1 + bow} ${my} ${x2 + bow} ${my} ${x2} ${y2}` : `C${mx} ${y1 + bow} ${mx} ${y2 + bow} ${x2} ${y2}`)
  }, `M${points[0].join(' ')}`)
}

function Drawing({ calls, health, origin, troubled, pointed, setPointed }) {
  const narrow = useNarrow()
  const shape = JSON.stringify(calls)
  const { steps, lanes, places, routes } = useMemo(() => arrange(JSON.parse(shape)), [shape])
  const base = narrow ? 380 : 1000
  const W = Math.max(base, narrow ? 96 + (lanes - 1) * 71 : 160 + (steps - 1) * 200)
  const H = narrow ? 125 + (steps - 1) * 150 : 130 + (lanes - 1) * 92
  // Few steps or lanes are drawn in the middle instead of being pulled apart.
  const stride = narrow ? 150 : steps > 1 ? Math.min(400, (W - 160) / (steps - 1)) : 0
  const lead = (W - stride * (steps - 1)) / 2
  const spread = lanes > 1 ? Math.min(110, (W - 96) / (lanes - 1)) : 0
  const side = (W - spread * (lanes - 1)) / 2
  const spot = ([step, lane]) => narrow ? [side + lane * spread, 56 + step * stride] : [lead + step * stride, 50 + lane * 92]

  const endpoints = Object.keys(places)
  // Area, not width, follows the number of requests in the last minute.
  const busiest = Math.max(1, ...endpoints.map(ep => health[ep]?.sample_size ?? 0))
  const size = ep => 9 + 12 * Math.sqrt((health[ep]?.sample_size ?? 0) / busiest)
  const falls = new Set(pointed ? [pointed, ...neededBy(calls, pointed)] : [])
  const together = pointed && new Set([...falls, ...needsOf(calls, pointed)])

  return (
    <div className="scroller">
      <svg viewBox={`0 0 ${W} ${H}`} style={W > base ? { minWidth: W } : undefined} role="group" aria-label="Which endpoint calls which">
        <defs>
          {['', 'bad', 'on'].map(kind => (
            <marker key={kind} id={`tip${kind}`} className={`tip ${kind}`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto">
              <path d="M1 1L9 5L1 9Z" />
            </marker>
          ))}
        </defs>
        {routes.map(({ from, to, via }) => {
          const start = spot(places[from]), end = spot(places[to]), way = Math.sign(places[to][0] - places[from][0]), axis = narrow ? 1 : 0
          start[axis] += way * (size(from) + 5); end[axis] -= way * (size(to) + 6)
          const d = line([start, ...via.map(spot), end], narrow)
          const bad = troubled.includes(from) && troubled.includes(to)
          const kind = falls.has(from) && falls.has(to) ? 'on' : bad ? 'bad' : ''
          return (
            <g key={`${from} ${to}`} className={`route ${kind} ${together && !(together.has(from) && together.has(to)) ? 'faded' : ''}`}>
              <path className="way" d={d} markerEnd={`url(#tip${kind})`} />
              {health[from] && <path className="traffic" d={d} />}
            </g>
          )
        })}
        {endpoints.map(ep => {
          const h = health[ep], [x, y] = spot(places[ep]), r = size(ep)
          const bad = troubled.includes(ep), needed = neededBy(calls, ep)
          const say = bad || !h || h.learning ? condition(h) : ''
          return (
            <g key={ep} role="link" tabIndex={0} aria-label={`${shortName(ep)}: ${condition(h)}. ${needed.length ? `Needed by ${names(needed)}` : 'Nothing needs it'}.`}
               className={`port ${bad ? 'bad' : !h || h.learning ? 'unknown' : ''} ${together && !together.has(ep) ? 'faded' : ''}`}
               onClick={() => go('endpoints', ep)} onKeyDown={e => { if (e.key === 'Enter') go('endpoints', ep) }}
               onPointerEnter={() => setPointed(ep)} onPointerLeave={() => setPointed(null)}
               onFocus={() => setPointed(ep)} onBlur={() => setPointed(null)}>
              <circle className="grab" cx={x} cy={y} r="34" />
              {(pointed === ep || (origin === ep && bad)) && <circle className="halo" cx={x} cy={y} r={r + 6} />}
              <circle className="light" cx={x} cy={y} r={r} />
              <text x={x} y={y + r + (narrow ? 17 : 21)}>{fit(shortName(ep), narrow ? 14 : 24)}</text>
              {say && <text className="say" x={x} y={y + r + (narrow ? 32 : 39)}>{say}</text>}
              {origin === ep && bad && <text className="say" x={x} y={y - r - 15}>Started here</text>}
            </g>
          )
        })}
      </svg>
    </div>
  )
}

export default function DependencyMap({ calls, health, origin, external }) {
  const [pointed, setPointed] = useState(null)
  const drawn = new Set(calls.flat())
  const troubled = [...drawn].filter(ep => health[ep] && health[ep].status !== 'healthy')
  const apart = Object.keys(health).filter(ep => !drawn.has(ep)).length
  if (!calls.length) return (
    <section className="map" aria-labelledby="map-title">
      <h2 id="map-title">What depends on what</h2>
      <p className="empty-note">No calls between endpoints seen yet. Sentinel draws this map by itself from OpenTelemetry traces, as soon as one service calls another. Request logs do not say who called whom.</p>
    </section>
  )
  return (
    <section className="map" aria-labelledby="map-title">
      <h2 id="map-title">What depends on what</h2>
      <figure>
        <Drawing calls={calls} health={health} origin={origin} troubled={troubled} pointed={pointed} setPointed={setPointed} />
        <figcaption>
          <p className="meaning"><Meaning calls={calls} pointed={pointed} health={health} troubled={troubled} origin={troubled.includes(origin) ? origin : null} /></p>
          <p className="small">Dots run from the endpoint that asks to the one that answers. A bigger light means more requests.{external && ' Drawn from your traces.'}{apart > 0 && ` ${apart === 1 ? 'One endpoint is' : `${apart} endpoints are`} not shown, because no call to or from ${apart === 1 ? 'it' : 'them'} has been seen.`}</p>
        </figcaption>
      </figure>
    </section>
  )
}
