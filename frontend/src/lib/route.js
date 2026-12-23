import { useSyncExternalStore } from 'react'

// Pages live after the # so links, refresh and the back button work on any
// static host: #/incidents/12
const subscribe = fn => { window.addEventListener('hashchange', fn); return () => window.removeEventListener('hashchange', fn) }
const read = () => window.location.hash.startsWith('#/') ? window.location.hash.slice(2) : ''

export function useRoute() {
  const [page, ...rest] = useSyncExternalStore(subscribe, read).split('/')
  let item = rest.join('/')
  try { item = decodeURIComponent(item) } catch { /* keep it as typed */ }
  return { page, item }
}
export const href = (page, item) => `#/${page}${item == null ? '' : `/${encodeURIComponent(item)}`}`
export const go = (page, item) => { window.location.hash = href(page, item) }
