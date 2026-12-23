// Draws the small set of Markdown the assistant uses: headings, lists, tables,
// bold, italics and code. Text only ever becomes text, never HTML.
export default function Markdown({ text }) {
  if (!text) return null
  return (
    <div className="prose">
      {text.split(/```/).map((part, i) => i % 2
        ? <pre key={i}>{part.replace(/^\w*\n/, '').trim()}</pre>
        : blocks(part).map((b, j) => <Block key={`${i}-${j}`} {...b} />))}
    </div>
  )
}

function blocks(text) {
  const out = []
  const add = (kind, line) => out.at(-1)?.kind === kind && kind !== 'h' ? out.at(-1).lines.push(line) : out.push({ kind, lines: [line] })
  for (const raw of text.split('\n')) {
    const line = raw.trim()
    if (!line) { out.push({ kind: 'gap', lines: [] }); continue }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) continue
    if (/^#{1,6}\s/.test(line)) add('h', line.replace(/^#+\s+/, ''))
    else if (/^[*\-\u2022]\s/.test(line)) add('ul', line.slice(2))
    else if (/^\d+[.)]\s/.test(line)) add('ol', line)
    else if (/^\|.*\|$/.test(line)) add('table', line)
    else add('p', line)
  }
  return out.filter(b => b.kind !== 'gap')
}

function Block({ kind, lines }) {
  if (kind === 'h') return <h3>{inline(lines[0])}</h3>
  if (kind === 'ul') return <ul>{lines.map((l, i) => <li key={i}>{inline(l)}</li>)}</ul>
  if (kind === 'ol') return <ol start={parseInt(lines[0], 10)}>{lines.map((l, i) => <li key={i}>{inline(l.replace(/^\d+[.)]\s+/, ''))}</li>)}</ol>
  if (kind === 'table') {
    const rows = lines.filter(l => !/^[|\s:-]+$/.test(l)).map(l => l.slice(1, -1).split('|').map(c => c.trim()))
    return <div className="scroller"><table><thead><tr>{rows[0]?.map((c, i) => <th key={i}>{inline(c)}</th>)}</tr></thead>
      <tbody>{rows.slice(1).map((r, i) => <tr key={i}>{r.map((c, j) => <td key={j}>{inline(c)}</td>)}</tr>)}</tbody></table></div>
  }
  return <p>{lines.map((l, i) => <span key={i}>{i > 0 && <br />}{inline(l)}</span>)}</p>
}

function inline(text) {
  return text.split(/(\*\*.+?\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g).map((t, i) => {
    if (!(i % 2)) return t
    if (t.startsWith('**')) return <strong key={i}>{t.slice(2, -2)}</strong>
    if (t.startsWith('`')) return <code key={i}>{t.slice(1, -1)}</code>
    return <em key={i}>{t.slice(1, -1)}</em>
  })
}
