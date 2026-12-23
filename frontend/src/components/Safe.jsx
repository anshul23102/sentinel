import { Component } from 'react'

/** If a screen breaks, say so. A blank page looks like good news. */
export default class Safe extends Component {
  state = { broken: false }
  static getDerivedStateFromError() { return { broken: true } }
  render() {
    if (!this.state.broken) return this.props.children
    return (
      <main className="page"><div className="headline" role="alert">
        <h1>This screen stopped working.</h1>
        <p className="lede">Sentinel is still watching and alerts are still sent. Only this page failed.</p>
        <p className="actions"><button className="btn primary" onClick={() => window.location.reload()}>Load it again</button></p>
      </div></main>
    )
  }
}
