const $ = (selector) => document.querySelector(selector);
const paths = {
  recover: 'M4 4v6h6M4 10a8.5 8.5 0 1 1 1.7 7M9 12l2.5 2.5L16 10',
  edit: 'm14 6 4 4M4 20l5-1L21 7l-4-4L5 15 4 20Z',
  search: 'M17 10a7 7 0 1 1-14 0a7 7 0 1 1 14 0M15 15l6 6',
  columns: 'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2M9 4v16M15 4v16',
  up: 'M6 15l6-6 6 6',
  left: 'M15 6l-6 6 6 6',
  lock: 'M7 10V7a5 5 0 0 1 10 0v3M6 10h12q2 0 2 2v7q0 2-2 2H6q-2 0-2-2v-7q0-2 2-2M12 14v3',
  hash: 'M10 3 6 21M18 3l-4 18M4 9h17M3 15h17',
  text: 'M4 8V5h16v3M12 5v14M9 19h6',
  sort: 'M8 4v16M4 8l4-4 4 4M16 4v16M12 16l4 4 4-4',
  db: 'M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0M4 6v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0',
  down: 'M6 9l6 6 6-6',
  right: 'M9 6l6 6-6 6',
  close: 'M6 6l12 12M18 6 6 18',
  history: 'M3 4v6h6M3.3 10a9 9 0 1 1 1.1 7M12 7v5l3.5 2',
  book: 'M12 6c-3-2-6-2-10-1v14c4-1 7-1 10 1 3-2 6-2 10-1V5c-4-1-7-1-10 1v14',
  terminal: 'M4 5l7 7-7 7M13 19h7',
  enter: 'M20 5v10H4m6-6-6 6 6 6',
  chart: 'M4 19v-7h3v7zM10.5 19V4h3v15zM17 19V8h3v11z',
  table: 'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2M3 9h18M3 14.5h18M10 9v11',
  code: 'M6.5 7l-5 5 5 5M17.5 7l5 5-5 5M14 4l-4 16',
  download: 'M12 3v12M7 10l5 5 5-5M4 15v4q0 1 1 1h14q1 0 1-1v-4',
  copy: 'M9 9h12v12H9zM5 15H3V3h12v2',
  branch:
    'M4 5a2 2 0 1 0 4 0 2 2 0 1 0-4 0M16 6a2 2 0 1 0 4 0 2 2 0 1 0-4 0M4 19a2 2 0 1 0 4 0 2 2 0 1 0-4 0M6 7v10m0-2c2-5 12 1 12-7',
  check: 'M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M8 12l3 3 5-6',
  sigma: 'M19 7V4H5l7 8-7 8h14v-3',
  layers: 'M2 8l10-5 10 5-10 5zM2 12l10 5 10-5M2 16l10 5 10-5',
  calendar: 'M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M3 10h18M8 3v4m8-4v4',
  filter: 'M3 5h18M6 12h12M9 19h6',
  line: 'M3 18l6-8 5 4 7-10',
  clock: 'M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 7v5l3.5 2',
  info: 'M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 11v5M12 7.5v.5',
};
const icon = (name) =>
  `<svg aria-hidden="true" class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="${paths[name]}"/></svg>`;
document.querySelectorAll('i[data-icon]').forEach((i) => (i.outerHTML = icon(i.dataset.icon)));
const escapeText = (value) =>
  String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
const rowCount = (n) => `${n.toLocaleString('en-US')} ${n === 1 ? 'row' : 'rows'}`;
const displayValue = (value) => typeof value === 'object' ? JSON.stringify(value) : String(value);
const cell = (value) => value == null
  ? '<span class="null">NULL</span>'
  : escapeText(displayValue(value));

export { $, icon, escapeText, cap, rowCount, displayValue, cell };
