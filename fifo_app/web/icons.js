// A single stroke weight keeps the navigation and compact controls legible at 16–18 px.
const paths = {
  products: 'M3 7 12 2l9 5v10l-9 5-9-5ZM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5',
  inventory: 'M2 21V7l10-5 10 5v14H2Zm4 0V10h12v11M6 14h12M6 17.5h12',
  sales: 'M4 3h16v19l-4-3-4 3-4-3-4 3ZM8 8h8M8 12h6',
  reports: 'M3 3v18h18M8 16v-5m5 5V5m5 11V8',
  settings: 'M3 6h3m5 0h10M3 17h10m5 0h3M6 6a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0m7 11a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0',
  user: 'M8 7.5a4 4 0 1 0 8 0 4 4 0 1 0-8 0M4.5 21v-1a7.5 6 0 0 1 15 0v1',
  lock: 'M7 10h10q3 0 3 3v5q0 3-3 3H7q-3 0-3-3v-5q0-3 3-3ZM7.5 10V7a4.5 4.5 0 1 1 9 0v3M12 14v3',
  down: 'm6 9 6 6 6-6',
  plus: 'M5 12h14M12 5v14',
  refresh: 'M20 6v5h-5M4 18v-5h5M20 11A8 8 0 0 0 5.5 7M4 13a8 8 0 0 0 14.5 4',
  search: 'M3 10a7 7 0 1 0 14 0 7 7 0 1 0-14 0m12 5 6 6',
  logout: 'M11 3H4v18h7M10 12h11l-5-5m5 5-5 5',
  info: 'M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0m9 4v-5m0-3v.1',
};

export function icon(name) {
  return `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
}

export const brandMark = `<svg class="brand-mark" viewBox="0 0 28 28" fill="currentColor" aria-hidden="true">
  <path d="M2 6 14 0l12 6-12 6Z"/><path d="m2 10 12 6 12-6v5l-12 6-12-6Z" opacity=".78"/>
  <path d="m2 18 12 6 12-6v4l-12 6-12-6Z" opacity=".52"/></svg>`;
