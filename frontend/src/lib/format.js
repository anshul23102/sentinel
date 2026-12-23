// How Sentinel puts things into words. Every page uses these, so the same
// thing is never called by two names.

export const shortName = endpoint => endpoint?.replace(/^\/api\//, '') ?? ''
export const sentence = text => text ? text[0].toUpperCase() + text.slice(1) : ''

export function list(items) {
  if (items.length < 2) return items[0] ?? ''
  return `${items.slice(0, -1).join(', ')} and ${items.at(-1)}`
}
export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

/** The server sends UTC, sometimes without saying so. */
export function toDate(stamp) {
  if (!stamp) return null
  if (typeof stamp === 'number') return new Date(stamp)
  return new Date(/Z|[+-]\d\d:?\d\d$/.test(stamp) ? stamp : `${stamp}Z`)
}
export const clock = stamp => toDate(stamp)?.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }) ?? ''

export function duration(seconds) {
  const s = Math.max(0, Math.round(seconds))
  if (s < 90) return `${s} s`
  if (s < 5400) return `${Math.round(s / 60)} min`
  if (s < 172800) return `${Math.round(s / 3600)} h`
  return `${Math.round(s / 86400)} days`
}

export const ms = value => value == null ? '' : value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${Math.round(value)} ms`
export function percent(share) {
  const p = share * 100
  return `${p === 0 || p >= 10 ? Math.round(p) : p.toFixed(1)}%`
}
/** "cart-service 2.4.0" */
export const releaseName = r => r.service ? `${r.service} ${r.version}` : `Version ${r.version}`
export const releaseMark = r => ({ t: +toDate(r.released_at), label: releaseName(r), kind: 'release' })
const times = n => `${n >= 10 ? Math.round(n) : n.toFixed(1)}x`

/** What one endpoint is doing, in a few words. */
export function condition(h) {
  if (!h) return 'No requests'
  if (h.status !== 'healthy') {
    if (h.error_rate > 0.08) return `${percent(h.error_rate)} failing`
    const slower = h.normal_p50_ms ? h.avg_latency_ms / h.normal_p50_ms : 0
    if (slower > 1.2) return `${times(slower)} slower`
    return h.status === 'critical' ? 'In trouble' : 'Not normal'
  }
  if (h.normal_p50_ms && h.avg_latency_ms > 2 * h.normal_p95_ms) return 'Recovering'
  return h.learning ? 'Learning' : 'Steady'
}

export const isOpen = incident => !incident.resolved_at

export const KINDS = {
  latency_spike:   { label: 'Slow',            now: 'is slow',                 then: 'was slow' },
  error_surge:     { label: 'Failing',         now: 'is failing',              then: 'was failing' },
  cascade_failure: { label: 'Several at once', now: 'are failing together',    then: 'failed together' },
  traffic_drop:    { label: 'Gone quiet',      now: 'has gone quiet',          then: 'went quiet' },
  traffic_surge:   { label: 'Flooded',         now: 'is flooded with requests', then: 'was flooded with requests' },
}

export function incidentTitle(a) {
  const words = (KINDS[a.anomaly_type] ?? { now: 'is behaving oddly', then: 'behaved oddly' })[isOpen(a) ? 'now' : 'then']
  if (a.endpoint === 'multiple') return `${plural(a.affected_endpoints?.length ?? 0, 'endpoint') .replace(/^0 endpoints$/, 'Several endpoints')} ${words}`
  return `${sentence(shortName(a.endpoint))} ${words}`
}

/** An incident as it stood at an earlier moment; nothing if it had not been noticed yet. */
export function asOf(a, at) {
  if (+toDate(a.detected_at) > at) return null
  return a.resolved_at && +toDate(a.resolved_at) > at ? { ...a, resolved_at: null } : a
}
export const median = values => values.length ? [...values].sort((x, y) => x - y)[Math.floor((values.length - 1) / 2)] : null

/** Open incidents first, the one that explains the others at the top. */
export function byImportance(a, b) {
  const rank = x => (isOpen(x) ? 0 : 10) + (x.anomaly_type === 'cascade_failure' ? 0 : x.severity === 'critical' ? 1 : 2)
  return rank(a) - rank(b) || (toDate(b.detected_at) - toDate(a.detected_at))
}
export const lasted = (a, now) => ((toDate(a.resolved_at) ?? now) - toDate(a.detected_at)) / 1000 + (a.started_seconds_ago ?? 0)
