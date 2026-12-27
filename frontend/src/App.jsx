import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { SESSION_ID, leaveSession, useWebSocket } from './hooks/useWebSocket'
import { useChat } from './hooks/useChat'
import { useRoute, go, href } from './lib/route'
import { byImportance, condition, incidentTitle, isOpen, list, shortName } from './lib/format'
import { DRILLS } from './lib/shop'
import { Finder, Notice, PAGES, PALETTES, TopBar } from './components/Shell'
import { untilWhen } from './components/Mute'
import { setTab } from './components/Marks'
import Landing from './pages/Landing'
import Now from './pages/Now'
import Endpoints from './pages/Endpoints'
import BlindSpots from './pages/BlindSpots'
import Incidents from './pages/Incidents'
import Ask from './pages/Ask'

const VIEWS = { now: Now, endpoints: Endpoints, 'blind-spots': BlindSpots, incidents: Incidents, ask: Ask }
const TOUR = Object.keys(DRILLS), TOUR_SECONDS = 25

function usePalette() {
  const [palette, setPalette] = useState(() => {
    const saved = localStorage.getItem('sentinel-palette') ?? { light: 'day', dark: 'dusk' }[localStorage.getItem('sentinel-theme')]
    if (PALETTES.some(p => p[0] === saved)) return saved
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dusk' : 'day'
  })
  useEffect(() => { document.documentElement.dataset.palette = palette }, [palette])
  const choose = useCallback(p => { localStorage.setItem('sentinel-palette', p); setPalette(p) }, [])
  return [palette, choose]
}

/** Runs the drills one after another. Lives here so it survives a page change. */
function useTour(inject) {
  const timer = useRef(null)
  const [on, setOn] = useState(false)
  const stop = useCallback(() => { clearTimeout(timer.current); setOn(false) }, [])
  const start = useCallback(onError => {
    const step = i => {
      if (i < TOUR.length) timer.current = setTimeout(() => step(i + 1), TOUR_SECONDS * 1000)
      else setOn(false)
      inject(TOUR[i] ?? 'normal').catch(e => { stop(); onError?.(e.message) })
    }
    setOn(true)
    step(0)
  }, [inject, stop])
  useEffect(() => () => clearTimeout(timer.current), [])
  return { on, start, stop }
}

/** Muting must never be forgotten, so it is said on every page. */
function Muted({ mutes, setMute }) {
  const [failed, setFailed] = useState(false)
  if (!mutes.length) return null
  const all = mutes.find(m => !m.endpoint), named = mutes.filter(m => m.endpoint)
  const end = async () => {
    try { if (all) await setMute(null, 0); if (named.length) await setMute(named.map(m => m.endpoint), 0); setFailed(false) } catch { setFailed(true) }
  }
  return (
    <Notice action={mutes.length > 1 ? 'Unmute all' : 'Unmute'} onAction={end}>
      {all ? `All alerts are muted until ${untilWhen(all.until)}.`
        : named.length < 4 ? `Alerts are muted for ${named.every(m => untilWhen(m.until) === untilWhen(named[0].until)) ? `${list(named.map(m => shortName(m.endpoint)))} until ${untilWhen(named[0].until)}`
          : list(named.map(m => `${shortName(m.endpoint)} until ${untilWhen(m.until)}`))}.`
        : `Alerts are muted for ${named.length} endpoints, the first until ${untilWhen(named.map(m => m.until).sort()[0])}.`} {failed ? 'They could not be unmuted. Try again.' : 'Incidents still appear here.'}
    </Notice>
  )
}

export default function App() {
  const ws = useWebSocket()
  const chat = useChat(ws)
  const { page, item } = useRoute()
  const [palette, setPalette] = usePalette()
  const [finding, setFinding] = useState(false)
  const tour = useTour(ws.injectScenario)

  // The first visit gets the introduction; after that Sentinel opens on Now.
  const first = !localStorage.getItem('sentinel-visited') && !SESSION_ID.startsWith('live-')
  const landing = page === 'about' || (!page && first)
  const current = VIEWS[page] ? page : 'now'
  const View = VIEWS[current]
  useEffect(() => { if (!landing) localStorage.setItem('sentinel-visited', '1') }, [landing])

  const incidents = ws.anomalies.filter(isOpen).sort(byImportance)
  const worst = incidents[0]
  useEffect(() => {
    const name = landing ? 'Know what your monitoring would miss' : PAGES.find(p => p[0] === current)[1]
    setTab(!landing && worst ? `(${incidents.length}) ${incidentTitle(worst)}` : `${name} | Sentinel`, !landing && !!worst)
  }, [landing, current, worst, incidents.length])

  const main = useRef(null), arrived = useRef(false)
  useEffect(() => {
    window.scrollTo(0, 0)
    if (arrived.current) main.current?.focus({ preventScroll: true })
    arrived.current = true
  }, [current, landing])

  const { send } = chat
  const ask = useCallback(question => { go('ask'); send(question) }, [send])

  useEffect(() => {
    if (landing) return
    const onKey = e => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); setFinding(true); return }
      if (e.metaKey || e.ctrlKey || e.altKey || e.target.closest('input, textarea, select, dialog')) return
      if (e.key === '/') { e.preventDefault(); setFinding(true) }
      else if (PAGES[e.key - 1]) go(PAGES[e.key - 1][0])
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [landing])

  const { health, coverage, injectScenario, externalSession } = ws
  const commands = useMemo(() => finding ? [
    ...PAGES.map(([id, label], i) => ({ name: label, hint: `Page, press ${i + 1}`, run: () => go(id) })),
    ...Object.entries(health).map(([ep, h]) => ({ name: shortName(ep), hint: `Endpoint, ${condition(h).toLowerCase()}`, run: () => go('endpoints', ep) })),
    ...(externalSession ? [] : [
      ...Object.entries(DRILLS).map(([id, d]) => ({ name: d.name, hint: 'Break something', run: () => { tour.stop(); go('now'); injectScenario(id).catch(() => {}) } })),
      { name: 'Fix it', hint: 'End the drill', run: () => { tour.stop(); injectScenario('normal').catch(() => {}) } },
    ]),
    ...PALETTES.map(([id, label]) => ({ name: label, hint: 'Screen brightness', run: () => setPalette(id) })),
    { name: 'About Sentinel', hint: 'How it works', run: () => go('about') },
  ] : [], [finding, health, externalSession, injectScenario, setPalette, tour])

  if (landing) return <Landing palette={palette} setPalette={setPalette} />
  return (
    <>
      <a className="skip" href="#main" onClick={e => { e.preventDefault(); main.current.focus() }}>Skip to content</a>
      <TopBar page={current} palette={palette} setPalette={setPalette} open={incidents.length} blind={coverage?.totals?.blind ?? 0}
              external={externalSession} connected={ws.connected && !ws.demoMode} onSearch={() => setFinding(true)} />
      {ws.denied ? null : ws.demoMode ? <Notice>{ws.waking ? 'The Sentinel server is waking up. Until it answers, these are made-up readings.' : 'The Sentinel server is not answering, so these are made-up readings. It keeps trying to reconnect.'}</Notice>
        : !ws.connected && Object.keys(health).length > 0 ? <Notice>Connection lost. The page shows the last readings and is reconnecting.</Notice> : null}
      <Muted mutes={ws.mutes.mutes} setMute={ws.setMute} />
      {worst && current !== 'now' && current !== 'incidents' && (
        <Notice kind="bad" action="See what happened" onAction={() => go('incidents', worst.id)}>{incidentTitle(worst)}{incidents.length > 1 && `, and ${incidents.length - 1} more open`}.</Notice>
      )}
      <main id="main" ref={main} tabIndex={-1}>
        {ws.denied ? (
          <div className="page"><div className="headline" role="alert">
            <h1>This session is private.</h1>
            <p className="lede">The key was not accepted. Enter it again from the menu at the top, or go back to the practice shop.</p>
            <p className="actions"><button className="btn primary" onClick={leaveSession}>Go back to the practice shop</button></p>
          </div></div>
        ) : <View {...ws} item={item} chat={chat} ask={ask} tour={tour} />}
      </main>
      <footer className="foot small soft"><a href={href('about')}>About Sentinel</a><span>Press <kbd>/</kbd> to find anything, <kbd>1</kbd> to <kbd>5</kbd> to change page</span></footer>
      <Finder open={finding} onClose={() => setFinding(false)} commands={commands} />
    </>
  )
}
