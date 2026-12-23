import { useEffect, useState } from 'react'
import { Icon } from './Marks'
import { clock, duration } from '../lib/format'

/** Rewinds the page. `at` is the moment being shown, or null for now. */
export default function Replay({ history, at, setAt, now }) {
  const [playing, setPlaying] = useState(false)
  const last = history.length - 1
  const found = at == null ? last : history.findLastIndex(s => s.ts <= at)
  const index = found < 0 ? 0 : found
  const go = i => setAt(i >= last ? null : history[i].ts)

  useEffect(() => {
    if (!playing) return
    if (at == null) { setPlaying(false); return }
    const t = setTimeout(() => go(index + 1), 220)
    return () => clearTimeout(t)
  })

  if (history.length < 3) return null
  const troubled = history.map(s => Object.values(s.data).some(h => h.status !== 'healthy'))
  const play = () => {
    if (playing) return setPlaying(false)
    if (at == null) go(0)
    setPlaying(true)
  }
  const ago = at == null ? 0 : (now - history[index].ts) / 1000
  const span = duration((history[last].ts - history[0].ts) / 1000)
  return (
    <div className={`replay ${at == null ? '' : 'past'}`} role="group" aria-label="Rewind">
      <button className="btn small" onClick={play}><Icon name={playing ? 'pause' : 'play'} size={15} />{playing ? 'Pause' : 'Replay'}</button>
      <div className="reel">
        <div className="frames" aria-hidden="true">{history.map((s, i) => <i key={s.ts} className={`${troubled[i] ? 'bad' : ''} ${i === index ? 'here' : ''}`} />)}</div>
        <input type="range" min="0" max={last} value={index} aria-label="Moment shown" aria-valuetext={at == null ? 'Now' : `${duration(ago)} ago`}
               onChange={e => { setPlaying(false); go(+e.target.value) }} />
      </div>
      {at == null ? <p className="small soft">Live. Drag to rewind up to {span}.</p>
        : <p><strong>{clock(history[index].ts)}</strong>, {duration(ago)} ago <button className="link" onClick={() => { setPlaying(false); setAt(null) }}>Back to now</button></p>}
    </div>
  )
}
