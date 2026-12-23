import { useState } from 'react'
import LightDisc from '../components/LightDisc'
import { Brightness } from '../components/Shell'
import { Mark } from '../components/Marks'
import { reach } from '../lib/faults'
import { href } from '../lib/route'

// A worked example, so the first page explains itself without a server.
const SIZES = [0.01, 0.02, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 1]
const LIMITS = { login: 0.1, cart: 0.05, checkout: 0.1, inventory: 0.15, orders: 0.05, products: 0.02, profile: 0.3, search: 0.05 }
const EXAMPLE = {
  sizes: { errors: SIZES }, expected: { errors: 0.1 },
  endpoints: Object.entries(LIMITS).map(([endpoint, size]) => ({ endpoint, status: size > 0.1 ? 'blind' : 'covered', smallest: { errors: { size } }, gaps: [] })),
}
const WORDS = { 1: 'Every request fails', 0.5: 'Half of requests fail', 0.3: '3 in 10 requests fail', 0.2: '1 in 5 requests fails', 0.15: '15 in 100 requests fail', 0.1: '1 in 10 requests fails', 0.05: '1 in 20 requests fails', 0.02: '1 in 50 requests fails', 0.01: '1 in 100 requests fails' }
const GROWING = [...SIZES].reverse()

function Hero() {
  const [i, setI] = useState(5)
  const size = GROWING[i]
  const unaware = Object.entries(LIMITS).filter(([, limit]) => limit > size).map(([name]) => name)
  return (
    <section className="hero">
      <div className="hero-words">
        <h1>Your dashboard is quiet. Is that good news?</h1>
        <p className="lede">Sentinel watches your endpoints and raises the alarm when one breaks. It also shows you the failures it would not notice, so you know when quiet really means fine.</p>
        <p className="actions"><a className="btn primary" href={href('now')}>Open the practice shop</a><a className="btn" href="#connect" onClick={e => { e.preventDefault(); document.getElementById('connect').scrollIntoView({ behavior: 'smooth' }) }}>Watch your own service</a></p>
      </div>
      <div className="hero-disc">
        <LightDisc coverage={EXAMPLE} failure={reach({ smallest: { errors: { size } } }, 'errors', EXAMPLE)} />
        <div className="hero-ask">
          <label htmlFor="severity"><strong>{WORDS[size]}.</strong> <span aria-live="polite">{!unaware.length ? 'All 8 endpoints would raise the alarm.' : unaware.length === 8 ? 'Nobody would know.' : `${8 - unaware.length} of 8 would raise the alarm.`}</span></label>
          <input id="severity" type="range" min="0" max={GROWING.length - 1} value={i} onChange={e => setI(+e.target.value)} aria-valuetext={WORDS[size]} />
          <p className="small"><span>Total failure</span><span>Barely noticeable</span></p>
        </div>
      </div>
    </section>
  )
}

const STEPS = [[50, 'Noticed in 3 s'], [20, 'Noticed in 9 s'], [10, 'Noticed in 25 s'], [5, 'Missed']]
// The same scattered requests fail at every size, so each picture contains the next.
const ORDER = Array.from({ length: 100 }, (_, i) => (i * 37 + 11) % 100)
const Dots = ({ failing }) => (
  <svg viewBox="0 0 100 100" aria-hidden="true">{ORDER.map((spot, i) => <circle key={i} className={i < failing ? 'failed' : ''} cx={spot % 10 * 10 + 5} cy={Math.floor(spot / 10) * 10 + 5} r="3" />)}</svg>
)

export default function Landing({ palette, setPalette }) {
  return (
    <div className="landing">
      <header><a className="brand" href={href('about')}><Mark size={30} /><span className="display">Sentinel</span></a>
        <Brightness palette={palette} setPalette={setPalette} /></header>
      <main>
        <Hero />

        <section className="how">
          <h2 className="display big">It rehearses failures until it finds one it would miss.</h2>
          <p className="lede">For every endpoint, Sentinel makes a private copy of its own detector, replays that endpoint's recent traffic into it, and makes some of the requests fail. Then fewer. Then fewer again. Your real service is never touched.</p>
          <ol>{STEPS.map(([failing, result]) => (
            <li key={failing} className={result === 'Missed' ? 'missed' : ''}><Dots failing={failing} /><strong>{result}</strong><span>{failing} in 100 requests failing</span></li>
          ))}</ol>
          <p className="small soft">An illustration. The real figures depend on each endpoint's own traffic.</p>
        </section>

        <section className="proof">
          <div>
            <p className="display figure">99%</p>
            <p>When Sentinel said it would notice a failure, it did 99% of the time.</p>
          </div>
          <div>
            <p>We checked by adding 16,902 failures to recorded traffic from two test applications, and comparing what Sentinel had predicted with what its detector did.</p>
            <p>It is less sure about the failures it says it would miss: it caught 7% and 15% of those anyway. One of the two applications is very noisy, and there it alerted 9% of the time with nothing added.</p>
          </div>
        </section>

        <section className="also">
          <h2 className="display big">And when something does break</h2>
          <dl>
            <div><dt>It knows what is normal for each endpoint</dt><dd>A search that always takes 300 ms is fine. A login that suddenly does is not.</dd></div>
            <div><dt>It says where it started</dt><dd>When several endpoints fail together, it ranks them by how far each moved from its own normal.</dd></div>
            <div><dt>It shows its working</dt><dd>Every incident lists what was measured. The AI explanation comes after that, and is labelled as one.</dd></div>
            <div><dt>It tells you where you already are</dt><dd>Alerts go to Slack, Discord or any address you choose.</dd></div>
          </dl>
        </section>

        <section id="connect" className="connect">
          <div>
            <h2 className="display big">Watch your own service</h2>
            <p>If your service already sends OpenTelemetry traces, add one exporter to its collector. If not, post your request logs as JSON.</p>
            <p>Register the session on your Sentinel server first, so it is private and watched around the clock. Then choose it from the menu at the top of the app.</p>
            <p className="actions"><a className="btn primary" href={href('now')}>Open Sentinel</a><a className="btn" href="https://github.com/anshul23102/sentinel#monitoring-your-own-api">Read the guide</a></p>
          </div>
          <pre tabIndex="0" aria-label="Collector settings">{`exporters:
  otlphttp/sentinel:
    endpoint: https://your-sentinel-host
    encoding: json
    headers:
      X-Session-Id: live-my-shop
      X-Session-Key: your-key`}</pre>
        </section>
      </main>
      <footer className="small"><Mark size={18} /><span>The mark is the sea-chart symbol for a light.</span><a href="https://github.com/anshul23102/sentinel">Source code</a></footer>
    </div>
  )
}
