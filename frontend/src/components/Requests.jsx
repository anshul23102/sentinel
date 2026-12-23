import { useEffect, useState } from 'react'
import { clock, ms, shortName } from '../lib/format'

/** Requests as they arrive. Pointing at the list holds it still to be read. */
export default function Requests({ logs, only, limit = 8, defaultFailed = false }) {
  const [failed, setFailed] = useState(defaultFailed)
  const [held, setHeld] = useState(null)
  const wanted = logs.filter(l => (!only || l.endpoint === only) && (!failed || l.status_code >= 400)).slice(0, limit)
  const rows = held ?? wanted
  useEffect(() => setHeld(null), [failed, only])
  return (
    <section className="requests" onPointerEnter={() => setHeld(wanted)} onPointerLeave={() => setHeld(null)}>
      <header>
        <h2>Requests</h2>
        <div className="choice" role="group" aria-label="Which requests">
          <button aria-pressed={!failed} onClick={() => setFailed(false)}>All</button>
          <button aria-pressed={failed} onClick={() => setFailed(true)}>Failed</button>
        </div>
        <span className="small soft">{held ? 'Held still while you read' : ''}</span>
      </header>
      {rows.length ? (
        <table>
          <thead className="sr-only"><tr><th>Time</th><th>Request</th><th>Result</th><th>Took</th></tr></thead>
          <tbody>{rows.map((l, i) => (
            <tr key={l.id ?? `${l.timestamp}${i}`}>
              <td className="soft">{clock(l.timestamp)}</td>
              <td>{l.method} <strong>{shortName(l.endpoint)}</strong>{l.error_message && <span className="soft why">{l.error_message}</span>}</td>
              <td className={l.status_code >= 400 ? 'alarm' : 'soft'}>{l.status_code}</td>
              <td>{ms(l.latency_ms)}</td>
            </tr>
          ))}</tbody>
        </table>
      ) : <p className="empty-note">{failed ? 'No failed requests among the latest.' : 'Waiting for requests.'}</p>}
    </section>
  )
}
