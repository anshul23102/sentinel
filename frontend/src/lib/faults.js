// The four kinds of failure Sentinel rehearses, and how far it can see each.
import { percent } from './format'

export const FAULTS = {
  slowdown: { label: 'Slowdown',     ask: 'got slower',            size: s => `${s}x slower`,     by: s => `by ${s}x` },
  hanging:  { label: 'Hanging',      ask: 'started to hang',       size: s => `${percent(s)} of requests hanging`, by: s => s >= 1 ? 'on every request' : `on ${percent(s)} of requests` },
  errors:   { label: 'Errors',       ask: 'started to fail',       size: s => `${percent(s)} of requests failing`, by: s => s >= 1 ? 'on every request' : `on ${percent(s)} of requests` },
  silence:  { label: 'Going silent', ask: 'lost traffic', size: s => s >= 1 ? 'all traffic gone' : `${percent(s)} of traffic missing`, by: s => s >= 1 ? 'all of it' : `${percent(s)} of it` },
}

export const EXPECTED_REACH = 0.62  // where the "you expect to hear about this" ring sits

/** How far the light reaches for one kind of failure: 1 sees the smallest
 *  failure rehearsed, EXPECTED_REACH exactly what the team asked for. */
export function reach(row, fault, coverage) {
  const sizes = coverage.sizes?.[fault]
  if (!sizes || !(fault in (row.smallest ?? {}))) return null
  const found = row.smallest[fault]
  if (!found) return 0
  const at = sizes.indexOf(found.size), want = sizes.indexOf(coverage.expected[fault])
  if (at < 0 || want < 0) return null
  if (at <= want) return EXPECTED_REACH + (1 - EXPECTED_REACH) * (want ? (want - at) / want : 1)
  return EXPECTED_REACH * (1 - (at - want) / (sizes.length - want))
}

/** The weakest of the four decides how far an endpoint's light reaches. */
export function worstReach(row, coverage) {
  const all = Object.keys(FAULTS).map(f => reach(row, f, coverage)).filter(r => r != null)
  return all.length ? Math.min(...all) : null
}

export function reason(row) {
  const why = row.why ?? {}
  if (why.cause === 'low_traffic') {
    const now = `It gets about ${why.requests_per_minute} requests a minute, too few to tell a failure from bad luck.`
    return why.needed_per_minute
      ? `${now} At about ${why.needed_per_minute} a minute it would be covered. A scheduled test request can make up the difference.`
      : `${now} A scheduled test request every few seconds is the usual fix.`
  }
  if (why.cause === 'recent_alerts') return 'It alerted recently, so for now Sentinel wants stronger evidence. This wears off by itself.'
  return 'Its healthy traffic already goes up and down by enough to hide a change this size. This can improve as Sentinel sees more. If it stays, look for two kinds of request sharing this route.'
}
