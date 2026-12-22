// The one place that says what each kind of incident is called and looks like.
const kind = (label, short, icon, rgb, color) => ({
  label, short, icon, color,
  bg: `rgba(${rgb},0.1)`, border: `rgba(${rgb},0.25)`, glow: `rgba(${rgb},0.15)`,
})

export const ANOMALY_TYPES = {
  latency_spike:   kind('Latency Spike', 'Latency', '⏱', '34,211,238', '#22d3ee'),
  error_surge:     kind('Error Surge', 'Errors', '🔴', '248,113,113', '#f87171'),
  cascade_failure: kind('Cascade', 'Cascade', '⚡', '192,132,252', '#c084fc'),
  traffic_drop:    kind('Traffic Drop', 'Traffic', '📉', '251,191,36', '#fbbf24'),
  traffic_surge:   kind('Traffic Surge', 'Traffic', '📈', '96,165,250', '#60a5fa'),
}

const UNKNOWN = kind('Anomaly', 'Anomaly', '⚠️', '167,139,250', '#a78bfa')

export const anomalyType = (name) => ANOMALY_TYPES[name] || UNKNOWN

export const isOpen = (anomaly) => !anomaly.resolved_at
