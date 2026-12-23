// Sentinel's mark is the sea-chart symbol for a light: a point and the flare
// that leaves it. It happens to look like an exclamation mark, which is right.
export function Mark({ size = 26 }) {
  return (
    <svg className="mark" width={size} height={size} viewBox="0 0 32 32" aria-hidden="true">
      <path d="M11.6 18.2C12.6 11.4 17.6 3.6 23.9 2.1c3-.7 5.3 1.6 4.6 4.6C27 13 19.6 18.8 13.2 20.3c-1.1.2-1.8-.7-1.6-2.1Z" />
      <circle cx="6.7" cy="25.3" r="4.2" />
    </svg>
  )
}

const PATHS = {
  day:    <><circle cx="10" cy="10" r="3.6" /><path d="M10 2v2.2M10 15.8V18M2 10h2.2M15.8 10H18M4.3 4.3l1.6 1.6M14.1 14.1l1.6 1.6M15.7 4.3l-1.6 1.6M5.9 14.1l-1.6 1.6" /></>,
  dusk:   <><path d="M2 14.5h16M5.5 18h9M6 14.5a4 4 0 0 1 8 0M10 4v3M3.6 8.2l1.7 1.5M16.4 8.2l-1.7 1.5" /></>,
  night:  <path d="M16.5 12.2A7 7 0 0 1 7.8 3.5a7 7 0 1 0 8.7 8.7Z" />,
  search: <><circle cx="9" cy="9" r="5.5" /><path d="m13.2 13.2 4 4" /></>,
  down:   <path d="m5 8 5 5 5-5" />,
  play:   <path d="M6 4.2v11.6l9.5-5.8Z" />,
  pause:  <path d="M7 4.5v11M13 4.5v11" />,
  close:  <path d="m5 5 10 10M15 5 5 15" />,
  back:   <path d="m12.5 4-6 6 6 6" />,
}
export function Icon({ name, size = 18 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7"
         strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{PATHS[name]}</svg>
  )
}

/** The browser tab shows trouble too, so it is noticed from another tab. */
export function setTab(title, trouble) {
  document.title = title
  const fill = trouble ? '%23e2482d' : '%236a35d9'
  const svg = `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32' fill='${fill}'><path d='M11.6 18.2C12.6 11.4 17.6 3.6 23.9 2.1c3-.7 5.3 1.6 4.6 4.6C27 13 19.6 18.8 13.2 20.3c-1.1.2-1.8-.7-1.6-2.1Z'/><circle cx='6.7' cy='25.3' r='4.2'/></svg>`
  document.querySelector("link[rel='icon']")?.setAttribute('href', `data:image/svg+xml,${svg}`)
}
