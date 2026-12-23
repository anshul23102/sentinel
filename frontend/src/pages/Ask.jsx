import { useEffect, useRef, useState } from 'react'
import Markdown from '../components/Markdown'
import { byImportance, incidentTitle, isOpen, shortName } from '../lib/format'

/** Questions worth asking about what is true right now. */
function suggestions(anomalies, coverage) {
  const open = anomalies.filter(isOpen).sort(byImportance), last = anomalies.find(a => !isOpen(a))
  const blind = coverage?.endpoints?.find(r => r.status === 'blind')
  return [
    open[0] ? `${incidentTitle(open[0])}. What should I check first?` : 'Is everything really fine?',
    open.length > 1 && 'Which of these incidents started the others?',
    blind && `What could go wrong in ${shortName(blind.endpoint)} without us knowing?`,
    !open.length && last && 'What happened in the last incident?',
    anomalies.length > 0 && 'Write an incident report',
    'Which endpoint is closest to trouble?',
  ].filter(Boolean).slice(0, 4)
}

export default function Ask({ chat, anomalies, coverage }) {
  const { messages, busy, send, stop, clear } = chat
  const [text, setText] = useState('')
  const end = useRef(null), box = useRef(null)
  const length = messages.at(-1)?.content.length
  useEffect(() => { if (messages.length) end.current?.scrollIntoView({ block: 'end' }) }, [messages.length, length])
  useEffect(() => { box.current?.focus({ preventScroll: true }) }, [])
  const submit = e => { e?.preventDefault(); if (!busy && text.trim()) { send(text); setText('') } }
  const chips = <ul className="chips">{suggestions(anomalies, coverage).map(s => <li key={s}><button className="btn" onClick={() => send(s)} disabled={busy}>{s}</button></li>)}</ul>
  return (
    <div className="page ask">
      {!messages.length ? (
        <div className="headline"><h1>Ask what is going on.</h1>
          <p className="lede">Answers come from the live measurements, open incidents and known blind spots.</p>{chips}</div>
      ) : (
        <ol className="talk" aria-live="polite" aria-busy={busy}>{messages.map((m, i) => (
          <li key={i} className={m.role}>
            <span className="sr-only">{m.role === 'user' ? 'You asked' : 'Sentinel answered'}</span>
            {m.role === 'user' ? <p>{m.content}</p> : m.content ? <Markdown text={m.content} /> : <p className="soft">Looking at the measurements.</p>}
          </li>
        ))}</ol>
      )}
      <div ref={end} className="talk-end" />
      <form className="composer" onSubmit={submit}>
        <textarea ref={box} className="field" rows="1" value={text} onChange={e => setText(e.target.value)} placeholder="Ask about your endpoints" aria-label="Your question"
                  onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) submit(e) }} />
        {busy ? <button type="button" className="btn" onClick={stop}>Stop</button> : <button className="btn primary" disabled={!text.trim()}>Ask</button>}
        {messages.length > 0 && <button type="button" className="link small" onClick={clear}>Start over</button>}
      </form>
    </div>
  )
}
