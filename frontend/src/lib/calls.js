// Working with [caller, called] pairs: who is affected, and where to draw them.

/** Everything `ep` leans on, or everything that leans on it, near or far. */
function follow(calls, ep, from, to) {
  const found = new Set(), queue = [ep]
  while (queue.length) {
    const here = queue.shift()
    for (const call of calls) if (call[from] === here && call[to] !== ep && !found.has(call[to])) { found.add(call[to]); queue.push(call[to]) }
  }
  return [...found]
}
export const needsOf = (calls, ep) => follow(calls, ep, 0, 1)
export const neededBy = (calls, ep) => follow(calls, ep, 1, 0)

const mean = values => values.reduce((a, b) => a + b, 0) / values.length

/** Callers first, whatever is needed most at the end, with as few crossings as
 *  a few passes can manage. A call that skips a step gets an empty place there,
 *  so its line goes between the endpoints and not through them.
 *  -> { steps, lanes, places: {endpoint: [step, lane]}, routes: [{ from, to, via }] } */
export function arrange(calls) {
  const names = [...new Set(calls.flat())].sort()
  const out = Object.fromEntries(names.map(n => [n, []]))
  for (const [from, to] of calls) out[from].push(to)

  // How many calls follow at most. A call that closes a loop does not count.
  const depth = {}, open = new Set()
  const measure = n => {
    if (n in depth) return depth[n]
    open.add(n)
    let most = 0
    for (const to of out[n]) if (!open.has(to)) most = Math.max(most, 1 + measure(to))
    open.delete(n)
    return (depth[n] = most)
  }
  names.forEach(measure)
  const last = Math.max(0, ...Object.values(depth))
  const columns = Array.from({ length: last + 1 }, () => [])
  const near = {}  // the neighbours of every place, real or empty
  const put = (id, step) => { columns[step].push(id); near[id] = [] }
  names.forEach(n => put(n, last - depth[n]))

  const routes = calls.map(([from, to]) => {
    const a = last - depth[from], b = last - depth[to], way = Math.sign(b - a), via = []
    for (let step = a + way; way && step !== b; step += way) { const id = `${from} ${to} ${step}`; put(id, step); via.push([id, step]) }
    const chain = [from, ...via.map(v => v[0]), to]
    chain.slice(1).forEach((id, i) => { near[id].push(chain[i]); near[chain[i]].push(id) })
    return { from, to, via }
  })

  const lane = {}
  columns.forEach(column => column.forEach((id, i) => { lane[id] = i - (column.length - 1) / 2 }))
  for (let pass = 0; pass < 24; pass++) {
    for (const column of pass % 2 ? columns : [...columns].reverse()) {
      const wish = Object.fromEntries(column.map(id => [id, near[id].length ? mean(near[id].map(n => lane[n])) : lane[id]]))
      column.sort((a, b) => wish[a] - wish[b] || lane[a] - lane[b])
      column.forEach((id, i) => { lane[id] = i ? Math.max(wish[id], lane[column[i - 1]] + 1) : wish[id] })
      const shift = mean(column.map(id => wish[id] - lane[id]))
      column.forEach(id => { lane[id] += shift })
    }
  }
  const top = Math.min(...Object.values(lane)), step = Object.fromEntries(columns.flatMap((c, i) => c.map(id => [id, i])))
  const at = id => [step[id], lane[id] - top]
  return {
    steps: last + 1, lanes: Math.max(...Object.values(lane)) - top + 1,
    places: Object.fromEntries(names.map(n => [n, at(n)])),
    routes: routes.map(r => ({ from: r.from, to: r.to, via: r.via.map(v => at(v[0])) })),
  }
}
