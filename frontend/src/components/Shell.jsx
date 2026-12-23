import { useEffect, useMemo, useRef, useState } from 'react'
import { Icon, Mark } from './Marks'
import { go, href } from '../lib/route'
import { SHOP } from '../lib/shop'
import { SESSION_ID, leaveSession, openSession } from '../hooks/useWebSocket'

export const PAGES = [
  ['now', 'Now'], ['endpoints', 'Endpoints'], ['blind-spots', 'Blind spots'], ['incidents', 'Incidents'], ['ask', 'Ask'],
]
export const PALETTES = [['day', 'Day'], ['dusk', 'Dusk'], ['night', 'Night']]

export function Brightness({ palette, setPalette }) {
  const move = e => {
    const by = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key]
    if (!by) return
    e.preventDefault()
    const next = (PALETTES.findIndex(p => p[0] === palette) + by + 3) % 3
    setPalette(PALETTES[next][0])
    e.currentTarget.children[next].focus()
  }
  return (
    <div className="choice brightness" role="radiogroup" aria-label="Screen brightness" onKeyDown={move}>
      {PALETTES.map(([id, label]) => (
        <button key={id} role="radio" aria-checked={palette === id} aria-label={label} title={id === 'night' ? 'Night, for a dark room' : label}
                tabIndex={palette === id ? 0 : -1} onClick={() => setPalette(id)}><Icon name={id} /></button>
      ))}
    </div>
  )
}

function ServiceMenu({ external, connected }) {
  const [name, setName] = useState('')
  const [key, setKey] = useState('')
  const [problem, setProblem] = useState('')
  const attach = e => {
    e.preventDefault()
    const full = name.trim().startsWith('live-') ? name.trim() : `live-${name.trim()}`
    if (!/^live-[A-Za-z0-9_-]{1,120}$/.test(full)) return setProblem('Use letters, numbers, - and _ in the name.')
    if (key && !/^[A-Za-z0-9_-]{16,200}$/.test(key.trim())) return setProblem('A key has at least 16 letters, numbers, - or _.')
    openSession(full, key.trim())
  }
  return (
    <>
      <button className="service" popoverTarget="service-menu">
        <i className={connected ? 'on' : ''} aria-hidden="true" />
        <span><strong>{external ? SESSION_ID.slice(5) : SHOP}</strong><span className="service-kind">{external ? 'Your service' : 'Practice shop'}</span></span>
        <Icon name="down" size={14} />
      </button>
      <div id="service-menu" popover="auto" className="menu">
        <h3>{external ? SESSION_ID.slice(5) : `${SHOP} is a practice shop`}</h3>
        <p className="small soft">{external
          ? 'You are watching traffic sent by your own service.'
          : 'Its customers are made up. The detection watching them is real, so you can break things here and see what happens.'}</p>
        <form onSubmit={attach}>
          <h3>{external ? 'Watch another service' : 'Watch your own service'}</h3>
          <label className="small">Session name<input className="field" value={name} onChange={e => setName(e.target.value)} placeholder="live-my-shop" autoComplete="off" required /></label>
          <label className="small">Key, if it has one<input className="field" type="password" value={key} onChange={e => setKey(e.target.value)} autoComplete="off" /></label>
          {problem && <p className="small alarm" role="alert">{problem}</p>}
          <button className="btn primary">Watch this service</button>
        </form>
        <div className="menu-foot">
          {external && <button className="link" onClick={leaveSession}>Go back to the practice shop</button>}
          <a href={href('about')} onClick={() => document.getElementById('service-menu').hidePopover()}>How to connect a service</a>
        </div>
      </div>
    </>
  )
}

export function TopBar({ page, palette, setPalette, open, blind, external, connected, onSearch }) {
  const nav = useRef(null)
  useEffect(() => { nav.current.querySelector('[aria-current]')?.scrollIntoView({ block: 'nearest', inline: 'center' }) }, [page])
  const counts = { incidents: open, 'blind-spots': blind }
  return (
    <header className="topbar">
      <a className="brand" href={href('now')} aria-label="Sentinel, go to Now"><Mark /><span className="display">Sentinel</span></a>
      <nav aria-label="Pages" ref={nav}>
        {PAGES.map(([id, label]) => (
          <a key={id} href={href(id)} aria-current={page === id ? 'page' : undefined}>
            {label}{counts[id] > 0 && <span className={`count ${id}`}>{counts[id]}<span className="sr-only">{id === 'incidents' ? ' open' : ' found'}</span></span>}
          </a>
        ))}
      </nav>
      <div className="tools">
        <ServiceMenu external={external} connected={connected} />
        <button className="btn small finder" onClick={onSearch} aria-label="Search and commands" title="Search and commands (press /)"><Icon name="search" /></button>
        <Brightness palette={palette} setPalette={setPalette} />
      </div>
    </header>
  )
}

/** Type to go anywhere or do anything. Opens with / or Ctrl/Cmd K. */
export function Finder({ open, onClose, commands }) {
  const box = useRef(null)
  const [text, setText] = useState('')
  const [index, setIndex] = useState(0)
  useEffect(() => {
    if (open && !box.current.open) { setText(''); setIndex(0); box.current.showModal() }
    if (!open && box.current.open) box.current.close()
  }, [open])
  const found = useMemo(() => {
    const words = text.toLowerCase().split(/\s+/).filter(Boolean)
    return commands.filter(c => words.every(w => `${c.name} ${c.hint}`.toLowerCase().includes(w))).slice(0, 9)
  }, [text, commands])
  const run = command => { if (command) { onClose(); command.run() } }
  const onKey = e => {
    const by = { ArrowDown: 1, ArrowUp: -1 }[e.key]
    if (by) { e.preventDefault(); setIndex(i => (i + by + found.length) % Math.max(1, found.length)) }
    if (e.key === 'Enter') { e.preventDefault(); run(found[index]) }
  }
  return (
    <dialog ref={box} className="finder-box" onClose={onClose} onClick={e => { if (e.target === box.current) onClose() }} aria-label="Search and commands">
      <div onKeyDown={onKey}>
        <input className="field" autoFocus value={text} onChange={e => { setText(e.target.value); setIndex(0) }} placeholder="Find an endpoint, a page or a command"
               role="combobox" aria-expanded="true" aria-controls="found" aria-activedescendant={found[index] ? `found-${index}` : undefined} />
        <ul id="found" role="listbox">
          {found.map((c, i) => (
            <li key={c.name + c.hint} id={`found-${i}`} role="option" aria-selected={i === index} onPointerMove={() => setIndex(i)} onClick={() => run(c)}>
              <span>{c.name}</span><span className="small">{c.hint}</span>
            </li>
          ))}
        </ul>
        {!found.length && <p className="soft">Nothing matches "{text}".</p>}
      </div>
    </dialog>
  )
}

/** One line under the menu for anything you must know, whatever page you are on. */
export function Notice({ kind = '', children, action, onAction }) {
  return <div className={`notice ${kind}`} role="status"><p>{children}</p>{action && <button className="btn small" onClick={onAction}>{action}</button>}</div>
}
export { go }
