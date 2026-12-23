import { useEffect, useState } from 'react'
import { condition, list, sentence, shortName } from '../lib/format'
import { CALLS, PLACES, needsOf, neededBy } from '../lib/shop'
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

/** Said in words, so the picture is never the only way to know. */
function Meaning({ pointed, health, troubled, origin }) {
  const names = eps => list(eps.map(shortName))
  if (pointed) {
    const hit = neededBy(pointed), needs = needsOf(pointed)
    return <>
      <strong>{hit.length ? `If ${shortName(pointed)} breaks, ${names(hit)} could go down with it.` : `Nothing else needs ${shortName(pointed)}, so a failure here stays here.`}</strong>
      {' '}{needs.length ? `It relies on ${names(needs)}.` : 'It relies on no other endpoint.'}
    </>
  }
  if (troubled.length) {
    const next = [...new Set(troubled.flatMap(neededBy))].filter(ep => health[ep] && !troubled.includes(ep))
    return <>
      <strong>{sentence(names(troubled))} {troubled.length === 1 ? 'is' : 'are'} in trouble{origin ? `, and it looks like it started in ${shortName(origin)}` : ''}.</strong>
      {' '}{next.length ? `Next in line: ${names(next)}.` : `Nothing else depends on ${troubled.length === 1 ? 'it' : 'them'}.`}
    </>
  }
  return 'Choose an endpoint to see what would go down with it.'
}

export default function DependencyMap({ health, origin }) {
  const [pointed, setPointed] = useState(null)
  const narrow = useNarrow()
  const [W, H] = narrow ? [380, 575] : [1000, 470]
  const spot = ep => {
    const [along, across] = PLACES[ep]
    return narrow ? [44 + across * 284, 56 + along * 150] : [80 + along * 280, 36 + across * 368]
  }
  // Area, not width, follows the number of requests in the last minute.
  const busiest = Math.max(1, ...Object.keys(PLACES).map(ep => health[ep]?.sample_size ?? 0))
  const size = ep => 9 + 12 * Math.sqrt((health[ep]?.sample_size ?? 0) / busiest)
  const troubled = Object.keys(PLACES).filter(ep => health[ep] && health[ep].status !== 'healthy')
  const together = pointed && new Set([pointed, ...neededBy(pointed), ...needsOf(pointed)])
  const falls = pointed ? new Set([pointed, ...neededBy(pointed)]) : new Set()

  return (
    <section className="map" aria-labelledby="map-title">
      <h2 id="map-title">What depends on what</h2>
      <figure>
        <svg viewBox={`0 0 ${W} ${H}`} role="group" aria-label="Which endpoint calls which">
          <defs>
            {['', 'bad', 'on'].map(kind => (
              <marker key={kind} id={`tip${kind}`} className={`tip ${kind}`} viewBox="0 0 10 10" refX="8" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto">
                <path d="M1 1L9 5L1 9Z" />
              </marker>
            ))}
          </defs>
          {CALLS.map(([from, to]) => {
            const [x1, y1] = spot(from), [x2, y2] = spot(to), a = size(from) + 5, b = size(to) + 6
            const d = narrow
              ? `M${x1} ${y1 + a}C${x1} ${(y1 + y2) / 2} ${x2} ${(y1 + y2) / 2} ${x2} ${y2 - b}`
              : `M${x1 + a} ${y1}C${(x1 + x2) / 2} ${y1} ${(x1 + x2) / 2} ${y2} ${x2 - b} ${y2}`
            const bad = troubled.includes(from) && troubled.includes(to)
            const on = falls.has(from) && falls.has(to)
            const kind = on ? 'on' : bad ? 'bad' : ''
            return (
              <g key={from + to} className={`route ${kind} ${together && !(together.has(from) && together.has(to)) ? 'faded' : ''}`}>
                <path className="way" d={d} markerEnd={`url(#tip${kind})`} />
                {health[from] && <path className="traffic" d={d} />}
              </g>
            )
          })}
          {Object.keys(PLACES).map(ep => {
            const h = health[ep], [x, y] = spot(ep), r = size(ep)
            const bad = troubled.includes(ep)
            const say = bad || !h || h.learning ? condition(h) : ''
            return (
              <g key={ep} role="link" tabIndex={0} aria-label={`${shortName(ep)}: ${condition(h)}. ${neededBy(ep).length ? `Needed by ${list(neededBy(ep).map(shortName))}` : 'Nothing needs it'}.`}
                 className={`port ${bad ? 'bad' : !h || h.learning ? 'unknown' : ''} ${pointed === ep ? 'lit' : ''} ${together && !together.has(ep) ? 'faded' : ''}`}
                 onClick={() => go('endpoints', ep)} onKeyDown={e => { if (e.key === 'Enter') go('endpoints', ep) }}
                 onPointerEnter={() => setPointed(ep)} onPointerLeave={() => setPointed(null)}
                 onFocus={() => setPointed(ep)} onBlur={() => setPointed(null)}>
                <circle className="grab" cx={x} cy={y} r="34" />
                {(pointed === ep || (origin === ep && bad)) && <circle className="halo" cx={x} cy={y} r={r + 6} />}
                <circle className="light" cx={x} cy={y} r={r} />
                <text x={x} y={y + r + (narrow ? 17 : 21)}>{shortName(ep)}</text>
                {say && <text className="say" x={x} y={y + r + (narrow ? 32 : 39)}>{say}</text>}
                {origin === ep && bad && <text className="say" x={x} y={y - r - 15}>Started here</text>}
              </g>
            )
          })}
        </svg>
        <figcaption>
          <p className="meaning"><Meaning pointed={pointed} health={health} troubled={troubled} origin={troubled.includes(origin) ? origin : null} /></p>
          <p className="small">Dots run from the endpoint that asks to the one that answers. A bigger light means more requests.</p>
        </figcaption>
      </figure>
    </section>
  )
}
