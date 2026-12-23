import { useState } from 'react'
import { clock, toDate } from '../lib/format'

const TIMES = [[60, '1 hour'], [240, '4 hours'], [1440, '1 day'], [10080, '1 week']]

/** "19:40", or "Thu, 24 Dec, 19:40" when that is not today. */
export function untilWhen(stamp) {
  const at = toDate(stamp), time = clock(stamp).slice(0, 5)
  return at.toDateString() === new Date().toDateString() ? time : `${at.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' })}, ${time}`
}

/** Hold back messages about these endpoints, or about everything. Only for a service that sends any. */
export default function Mute({ mutes, setMute, endpoints = null }) {
  const [choosing, setChoosing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  if (!mutes.alerts) return null
  const all = mutes.mutes.find(m => !m.endpoint)
  const own = endpoints?.map(e => mutes.mutes.find(m => m.endpoint === e))
  // Everything being muted is shown at the top of every page.
  if (all) return null
  const send = async minutes => {
    setBusy(true); setProblem('')
    try { await setMute(endpoints, minutes); setChoosing(false) } catch (e) { setProblem(e.message) }
    setBusy(false)
  }
  return (
    <span className="mute">
      {own?.every(Boolean) ? <><span className="soft">Alerts muted until {untilWhen(own.map(m => m.until).sort()[0])}</span><button className="btn" disabled={busy} onClick={() => send(0)}>Unmute</button></>
        : choosing ? <><span id="mute-for">{endpoints ? 'Mute for' : 'Mute everything for'}</span>
          <span className="choice" role="group" aria-labelledby="mute-for">{TIMES.map(([minutes, label], i) => <button key={minutes} autoFocus={!i} disabled={busy} onClick={() => send(minutes)}>{label}</button>)}</span>
          <button className="link" onClick={() => setChoosing(false)}>Cancel</button></>
        : <button className="btn" onClick={() => setChoosing(true)}>{endpoints ? 'Mute alerts' : 'Mute all alerts'}</button>}
      {problem && <span className="alarm" role="alert">{problem}</span>}
    </span>
  )
}
