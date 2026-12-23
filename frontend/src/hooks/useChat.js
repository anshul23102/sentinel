import { useCallback, useEffect, useRef, useState } from 'react'
import { sessionHeaders } from './useWebSocket'

const API = import.meta.env.VITE_BACKEND_URL || 'http://localhost:8000'
const UNREACHABLE = 'The server did not answer. Check that it is running, then ask again.'

/** The conversation, kept while you move between pages. */
export function useChat({ demoMode, sendChat, getIncidentReport }) {
  const [messages, setMessages] = useState([])
  const [busy, setBusy] = useState(false)
  const abort = useRef(null), history = useRef([])
  history.current = messages
  useEffect(() => () => abort.current?.abort(), [])

  const finish = text => setMessages(all => {
    const last = all.at(-1)
    return last?.pending ? [...all.slice(0, -1), { ...last, content: text ?? last.content, pending: false }] : all
  })

  const send = useCallback(async text => {
    text = text.trim()
    if (!text || abort.current) return
    const ctrl = abort.current = new AbortController()
    const earlier = history.current.filter(m => m.content).slice(-16).map(m => ({ role: m.role, content: m.content }))
    setMessages(all => [...all, { role: 'user', content: text, at: Date.now() }, { role: 'assistant', content: '', at: Date.now(), pending: true }])
    setBusy(true)
    let got = ''
    try {
      if (/incident report/i.test(text)) finish((await getIncidentReport()).report ?? UNREACHABLE)
      else if (demoMode) finish(`Sentinel is offline, so this is a prepared answer.\n\n${(await sendChat(text, [])).response}`)
      else {
        const r = await fetch(`${API}/api/chat/stream`, {
          method: 'POST', headers: sessionHeaders({ 'Content-Type': 'application/json' }),
          body: JSON.stringify({ message: text, history: earlier }), signal: ctrl.signal,
        })
        if (r.status === 429) { finish('That was a lot of questions at once. Try again in a minute.'); return }
        if (!r.ok) throw new Error()
        const reader = r.body.getReader(), decoder = new TextDecoder()
        let rest = ''
        for (;;) {
          const { done, value } = await reader.read()
          if (done) break
          const lines = (rest + decoder.decode(value, { stream: true })).split('\n')
          rest = lines.pop()
          for (const line of lines) {
            if (!line.startsWith('data: ') || line.includes('[DONE]')) continue
            try { got += JSON.parse(line.slice(6)).token ?? '' } catch { /* a broken line is skipped */ }
          }
          const soFar = got
          setMessages(all => all.at(-1)?.pending ? [...all.slice(0, -1), { ...all.at(-1), content: soFar }] : all)
        }
        finish(got || UNREACHABLE)
      }
    } catch (e) {
      finish(got || (e.name === 'AbortError' ? 'Stopped.' : UNREACHABLE))
    } finally {
      abort.current = null
      setBusy(false)
    }
  }, [demoMode, sendChat, getIncidentReport])

  return { messages, busy, send, stop: () => abort.current?.abort(), clear: () => { abort.current?.abort(); setMessages([]) } }
}
