import { createFlow } from './flow.js';
import { bindHistory, guide } from './workspace.js';
import { $, icon, escapeText, rowCount, displayValue, cell } from './ui.js';
import { createDataBrowser } from './browser.js';
import { renderComparison, totalUsage, usageText } from './comparison.js';

const canRun = () => !!dataBrowser && (catalog.configured || catalog.openai_configured);
const short = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });
const input = $('#question');
let catalog,
  dataBrowser,
  result,
  tab,
  pending = false;
let plotType = 'chart';
const recent = [];
const value = (n) => n.toLocaleString('en-US', { maximumSignificantDigits: 15 });

function fitInput() {
  input.style.height = '0';
  input.style.height = Math.max(27, input.scrollHeight) + 'px';
}
input.oninput = fitInput;
input.onkeydown = (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $('#ask').requestSubmit();
  }
};
$('#ask').onsubmit = (event) => {
  event.preventDefault();
  ask(input.value.trim());
};

let primary = 'jev', compare = false, flow, run;
const mode = () => compare ? 'compare' : primary;
const modes = {
  jev: 'Jev chooses a report plan. DuckDB runs it locally.',
  openai: 'OpenAI writes SQL from your question and schema.',
  auto: 'Try Jev first. OpenAI can recover a failed plan.',
  compare: 'Run both planners independently and compare their rows.',
};

function updateMode() {
  const both = canRun() && catalog.openai_configured && catalog.configured;
  for (const button of document.querySelectorAll('#modes button')) {
    const key = button.dataset.mode;
    button.setAttribute('aria-pressed', String(key === mode()));
    button.disabled = pending || !canRun() || !(key === 'auto' ? both
      : key === 'jev' ? catalog.configured : catalog.openai_configured);
    button.title = modes[key];
  }
  $('#compare').disabled = pending || !both;
  $('#compare').setAttribute('aria-checked', String(compare));
  $('#compare').title = both ? modes.compare : 'Configure both models to compare results.';
  $('#mode-help').textContent = modes[mode()];
  const jev = catalog.configured && mode() !== 'openai';
  const openai = catalog.openai_configured && mode() !== 'jev';
  $('#model').hidden = !jev;
  $('#openai-model').hidden = !openai;
  const audience = compare ? 'Jev and OpenAI receive' : jev ? 'TypeSafe (Jev) receives' : 'OpenAI receives';
  const labels = catalog.category_menu ? ' and candidate labels' : catalog.category_index ? ' and matched labels' : '';
  $('#disclosure').textContent = !canRun() ? 'DuckDB runs SQL locally.'
    : audience + ' your question, schema and choices.'
      + (jev ? ' Jev also receives candidate SQL' + labels + '.' : '')
      + (mode() === 'auto' ? ' OpenAI receives the question, schema and choices on recovery.' : '');
}
for (const button of document.querySelectorAll('#modes button')) {
  button.onclick = () => {
    if (!catalog) return;
    primary = button.dataset.mode;
    compare = false;
    updateMode();
  };
}
$('#compare').onclick = () => {
  if (!catalog) return;
  compare = !compare;
  updateMode();
};

function busy(value) {
  pending = value;
  input.readOnly = value;
  $('#history').disabled = $('#run').disabled = value;
  for (const button of document.querySelectorAll('#examples button, #notice button')) button.disabled = value;
  flow.lock(value);
  updateMode();
}

// Use one request for the whole run. A line may be split across network chunks.
async function stream(response, onEvent) {
  if (!response.headers.get('content-type')?.includes('ndjson')) return response.json();
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += value ?? '';
      const lines = buffer.split('\n');
      buffer = done ? '' : lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.type === 'done') return event.result;
        onEvent(event);
      }
      if (done) throw new Error('The query stream ended before the final result.');
    }
  } finally {
    reader.releaseLock();
  }
}

function route(message) {
  $('#route').hidden = !message;
  $('#route').innerHTML = message ? icon('recover') + `<span>${escapeText(message)}</span>` : '';
}

function renderReport(report, name) {
  const { rows, columns, sql, query_ms, plan_ms, usage } = report;
  const scalar = columns.length === 1 && rows.length === 1 && Number.isFinite(rows[0][0]);
  const series = columns.length === 2 && rows.length > 0 && rows.length <= 100
    && rows.every(([key, n]) => typeof key !== 'object' && Number.isFinite(n));
  const keepTab = pending && !$('#workspace').hidden && result?.name === name;
  result = { ...report, name };
  $('#waiting').hidden = true;
  $('#workspace').hidden = false;
  $('#report').setAttribute('aria-label', name + ' report');
  $('#usage').textContent = usageText(usage);
  const ms = (n) => n >= 1000 ? (n / 1000).toFixed(2) + ' s' : n.toFixed(2) + ' ms';
  $('#stats').innerHTML = `${icon('table')}${name} · ${rowCount(rows.length)}
    ${plan_ms == null ? '' : icon('clock') + ms(plan_ms) + ' planning'}
    ${query_ms == null ? '' : ' · ' + ms(query_ms) + ' in DuckDB'}`;
  $('[data-tab=chart]').hidden = !scalar && !series;
  $('[data-tab=sql]').hidden = !sql;
  showTab(keepTab && !$('[data-tab=' + tab + ']').hidden ? tab : scalar ? 'chart' : 'table');
}

function notice() {
  const { jev, openai, question, choices } = run;
  const hasResult = jev.status === 'ok' || openai.status === 'ok';
  const clarify = [jev, openai].find((r) => r.status === 'clarify');
  const box = $('#notice');
  box.replaceChildren();
  if (!clarify && hasResult) return;
  const name = clarify === jev ? 'Jev' : 'OpenAI';
  const error = [jev, openai].filter((r) => r.status !== 'skipped' && r.message)
    .map((r) => escapeText(r.message)).join(' ');
  box.innerHTML = clarify
    ? `<div class="notice"><h2>${escapeText(clarify.message)}</h2>
        <p>${name} needs a choice. Your reply runs the question again.</p></div>`
    : `<div class="notice"><h2>No query ran successfully</h2>
        ${run.mode !== 'compare' && error ? `<p>${error}</p>` : ''}</div>`;
  const options = clarify?.options ?? { catalog: 'Open data browser', guide: 'Open query guide' };
  for (const [key, label] of Object.entries(options)) {
    const button = document.createElement('button');
    button.textContent = label;
    button.onclick = clarify
      ? () => ask(question, { ...choices, [clarify.key]: key }, run)
      : key === 'catalog' ? openCatalog : guide;
    box.firstChild.append(button);
  }
}

function complete() {
  const { question, choices, jev, openai } = run;
  $('#connection').classList.remove('off');
  $('#waiting').hidden = true;
  if (jev.status !== 'skipped' && !run.treeComplete) flow.finish(jev);
  const jevOK = jev.status === 'ok';
  if (jevOK || openai.status === 'ok') {
    renderReport(jevOK ? jev : openai, jevOK ? 'Jev' : 'OpenAI');
    if (recent[0]?.question !== question || JSON.stringify(recent[0].choices) !== JSON.stringify(choices)) {
      recent.unshift({ question, choices });
      if (recent.length > 30) recent.pop();
    }
  } else {
    $('#workspace').hidden = true;
  }
  if (run.mode === 'compare') renderComparison(jev, openai, catalog);
  if (run.mode === 'auto' && openai.status !== 'skipped' && jev.usage) {
    const note = document.createElement('span');
    note.textContent = 'Jev · ' + usageText(jev.usage);
    $('#route').append(note);
    $('#route').hidden = false;
  }
  notice();
  if (run.mode !== 'compare' && !jevOK && openai.status !== 'ok') {
    for (const report of [jev, openai]) {
      if (report.usage && report.status !== 'skipped') {
        const usage = document.createElement('p');
        usage.className = 'usage';
        usage.textContent = report.usage.model + ' · ' + usageText(report.usage);
        $('#notice').append(usage);
      }
    }
  }
}

async function ask(question, choices = {}, previous = {}, requested = mode()) {
  if (!question || pending || !canRun()) return;
  input.value = question;
  fitInput();
  dataBrowser.collapse();
  busy(true);
  $('#notice').replaceChildren();
  route('');
  $('#comparison').hidden = $('#workspace').hidden = true;
  flow.start(question, requested !== 'openai');
  const loading = { status: 'pending' };
  run = { question, choices, mode: requested, jev: loading, openai: loading };
  $('#waiting').hidden = false;
  $('#waiting').textContent = requested === 'openai' ? 'Generating SQL with OpenAI…' : 'Waiting for the first result…';
  function progress() {
    if (requested === 'compare') {
      renderComparison({ ...run.jev, comparison: { status: 'pending' } }, run.openai, catalog);
    }
  }
  progress();
  // Streamed and final results carry the same turn's usage. Count it once per model.
  const aggregate = (model, report) => ({
    ...report, usage: totalUsage(report.usage, previous[model]?.usage),
  });
  try {
    const response = await fetch('/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question, choices, mode: requested, stream: true }),
    });
    const answer = await stream(response, (event) => {
      if (event.type === 'step') flow.add(event.step);
      if (event.type === 'route') route(event.message);
      if (event.type === 'result' && ['jev', 'openai'].includes(event.model)) {
        const { model } = event;
        run[model] = aggregate(model, event.result);
        if (model === 'jev' && event.result.status !== 'skipped') {
          flow.finish(run.jev);
          run.treeComplete = true;
        }
        if (run[model].status === 'ok' && (model === 'jev' || run.jev.status !== 'ok')) {
          renderReport(run[model], model === 'jev' ? 'Jev' : 'OpenAI');
        }
        progress();
      }
    });
    run.jev = aggregate('jev', { ...answer, overrides: answer.overrides ?? choices });
    run.openai = aggregate('openai', answer.openai ?? { status: 'skipped' });
    run.choices = answer.overrides ?? choices;
    if (requested === 'auto' && typeof answer.route === 'string') {
      if (run.openai.status === 'ok' && answer.message) {
        route('OpenAI recovered this report. ' + answer.message);
      } else {
        route(answer.route);
      }
    }
    complete();
  } catch (error) {
    console.error(error);
    offline();
  } finally {
    busy(false);
  }
}

function changeSource(table) {
  if (!pending && run) ask(run.question, { ...run.choices, dataset: table });
}

function offline() {
  $('#connection').classList.add('off');
  $('#thinking').hidden = $('#waiting').hidden = true;
  if (run?.mode === 'compare') {
    const stopped = { status: 'error', message: 'Connection interrupted.' };
    renderComparison(
      run.jev.status === 'pending' ? stopped : run.jev,
      run.openai.status === 'pending' ? stopped : run.openai,
      catalog,
    );
  }
  if (!$('#trace').hidden && !run?.treeComplete) $('#validation').textContent = 'Interrupted';
  $('#notice').innerHTML =
    '<div class="notice">Beak could not load the report. Check the local server and try again.</div>';
}

function showTab(name) {
  tab = name;
  document
    .querySelectorAll('[data-tab]')
    .forEach((button) => button.setAttribute('aria-pressed', button.dataset.tab === name));
  const view = $('#view'),
    output = $('#export');
  output.innerHTML =
    name === 'sql' ? icon('copy') + '<span>Copy SQL</span>' : icon('download') + '<span>Export CSV</span>';
  output.setAttribute('aria-label', output.textContent);
  const { sql, rows, columns } = result;
  if (name === 'sql') {
    const code = escapeText(sql.replace(/;?\s*$/, ';')).replace(
      /'(?:''|[^'])*'|\b(SELECT|AS|FROM|JOIN|ON|WHERE|AND|DATE|GROUP BY|ORDER BY|LIMIT|DESC|ASC)\b/g,
      (part) => (part.startsWith("'") ? `<em>${part}</em>` : `<b>${part}</b>`),
    );
    view.innerHTML = `<pre>${code}</pre>`;
  } else if (name === 'table') {
    view.innerHTML = `<div class="scroll"><table aria-label="${result.name} report"><thead>
      <tr>${columns.map((name) => `<th>${escapeText(name)}</th>`).join('')}</tr></thead>
      <tbody>${rows.map((row) =>
        `<tr>${row.map((item) => `<td class="${typeof item === 'number' ? 'numeric' : ''}">${cell(item)}</td>`).join('')}</tr>`
      ).join('')}</tbody></table>${rows.length ? '' : '<p class="empty">No matching records</p>'}</div>`;
  } else {
    renderChart(view);
  }
}
document
  .querySelectorAll('[data-tab]')
  .forEach((button) => (button.onclick = () => showTab(button.dataset.tab)));
$('#export').onclick = async (event) => {
  const button = event.currentTarget;
  if (tab === 'sql') {
    try {
      await navigator.clipboard.writeText(result.sql.replace(/;?\s*$/, ';'));
      button.innerHTML = icon('check') + '<span>Copied</span>';
    } catch {
      const range = document.createRange();
      range.selectNodeContents($('#view pre'));
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      button.innerHTML = icon('copy') + '<span>Selected</span>';
    }
    return;
  }
  const { rows, columns } = result;
  const csvCell = (item) => {
    let s = displayValue(item ?? '');
    if (typeof item === 'string' && /^[\s]*[=+@-]/.test(s)) s = "'" + s;
    return '"' + s.replaceAll('"', '""') + '"';
  };
  const csv = [columns, ...rows]
    .map((row) => row.map(csvCell).join(','))
    .join('\r\n');
  const link = document.createElement('a');
  link.download = 'beak-' + result.name.toLowerCase() + '.csv';
  link.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
};

function renderChart(view) {
  const { rows: series, columns, name } = result;
  const title = columns.length === 1 ? columns[0] : columns[1] + ' by ' + columns[0];
  const caption = `<div class="caption">${name} · ${escapeText(title)}</div>`;
  if (columns.length === 1) {
    view.innerHTML = `<div class="scalar">${caption}<div class="big">${value(series[0][0])}</div></div>`;
    return;
  }
  // Extreme finite doubles can overflow or underflow the axis calculations.
  const magnitude = Math.max(...series.map((row) => Math.abs(row[1]))) || 1;
  const time = magnitude > 1e-280 && magnitude < 1e280 && series.length > 1 && series.every(([key], i) =>
    /^\d{4}-\d\d-\d\d(?: 00:00:00)?$/.test(key) && (!i || key > series[i - 1][0]));
  const bars = time && series.length <= 40;
  const line = !bars || plotType === 'line';
  view.innerHTML = `<div class="summary">${caption}${bars ? `<div class="switcher"><button aria-label="Bar chart" aria-pressed="${!line}">${icon('chart')}</button><button aria-label="Line chart" aria-pressed="${line}">${icon('line')}</button></div>` : ''}</div>`;
  if (time) {
    view.querySelectorAll('.switcher button').forEach(
      (button, i) =>
        (button.onclick = () => {
          plotType = i ? 'line' : 'chart';
          renderChart(view);
        }),
    );
    const plot = document.createElement('div');
    plot.className = 'plot';
    view.append(plot);
    drawPlot(plot, series, line);
  } else {
    view.insertAdjacentHTML(
      'beforeend',
      `<div class="horizontal">${series
        .map(
          ([key, n]) =>
            `<div><span>${escapeText(key)}</span><i style="width:${100 * (Math.abs(n) / magnitude)}%;${n < 0 ? 'background:#bb624b' : ''}"></i><b>${value(n)}</b></div>`,
        )
        .join('')}</div>`,
    );
  }
}

function drawPlot(plot, rows, line) {
  const width = plot.clientWidth,
    height = plot.clientHeight;
  const nums = rows.map((r) => Number(r[1]));
  const low = Math.min(0, ...nums),
    high = Math.max(0, ...nums);
  const scale = (high - low || 1) / 4;
  const base = 10 ** Math.floor(Math.log10(scale));
  let step = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((n) => n * base >= scale) * base;
  if (nums.every(Number.isInteger)) step = Math.ceil(step);
  const min = Math.floor(low / step) * step,
    max = Math.ceil(high / step) * step || (low ? 0 : step);
  const left = width < 450 ? 45 : 55,
    right = width - 10,
    bottom = height - 26,
    top = 12;
  const interval = (right - left) / rows.length;
  const y = (num) => bottom - ((num - min) / (max - min)) * (bottom - top);
  const x = (i) => left + interval * (i + 0.5);
  const points = rows.map(([, n], i) => [x(i), y(n)]);
  const coords = points.map((p) => p.join(',')).join(' ');
  const labelGap = Math.max(1, Math.ceil(84 / interval));
  let svg = `<svg width="100%" height="100%" role="img" aria-label="Report by ${escapeText(result.columns[0])}"><defs>
    <linearGradient id="fade" x2="0" y2="1"><stop stop-color="#ffcc35" stop-opacity=".36"/><stop offset="1" stop-color="#ffcc35" stop-opacity=".025"/></linearGradient></defs>`;
  for (let i = 0; i <= Math.round((max - min) / step); i++) {
    const n = min + step * i;
    const tick = short.format(n);
    svg += `<path d="M${left} ${y(n)}H${right}" stroke="#e9ebe6" ${n ? 'stroke-dasharray="4 4"' : ''}/>
      <text x="${left - 10}" y="${y(n) + 4}" text-anchor="end">${tick}</text>`;
  }
  if (line)
    svg += `<polygon points="${x(0)},${bottom} ${coords} ${x(rows.length - 1)},${bottom}" fill="url(#fade)"/>
    <polyline points="${coords}" stroke="#efae06" fill="none" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>`;
  const barWidth = Math.min(65, interval * 0.67);
  points.forEach(([cx, cy], i) => {
    const tick = escapeText(rows[i][0].slice(0, 10));
    svg += `<g class="mark" tabindex="0" aria-label="${tick} ${value(rows[i][1])}" data-index="${i}">
      ${
        line
          ? `<circle class="point" cx="${cx}" cy="${cy}" r="5" fill="white" stroke="#efae06" stroke-width="3"/>`
          : `<rect class="bar" x="${cx - barWidth / 2}" y="${Math.min(cy, y(0))}" width="${barWidth}" height="${Math.abs(y(0) - cy)}" rx="4"/>`
      }
      ${i % labelGap === 0 ? `<text x="${cx}" y="${height - 2}" text-anchor="middle">${tick}</text>` : ''}
      <rect x="${cx - interval / 2}" y="0" width="${interval}" height="${bottom}" fill="transparent"/></g>`;
  });
  plot.innerHTML = svg + '</svg><div class="tooltip" hidden></div>';
  const tip = plot.querySelector('.tooltip');
  plot.querySelectorAll('.mark').forEach((mark) => {
    const i = Number(mark.dataset.index);
    mark.onmouseenter = mark.onfocus = () => {
      tip.innerHTML = `${escapeText(rows[i][0])}<br><strong>${value(rows[i][1])}</strong>`;
      tip.hidden = false;
      tip.style.left = Math.max(0, Math.min(width - tip.offsetWidth, x(i) - tip.offsetWidth / 2)) + 'px';
      tip.style.top = Math.max(-55, points[i][1] - tip.offsetHeight - 9) + 'px';
    };
    mark.onmouseleave = mark.onblur = () => (tip.hidden = true);
  });
}
window.addEventListener('resize', () => {
  fitInput();
  if (tab === 'chart' && !$('#workspace').hidden) renderChart($('#view'));
});

function openCatalog() {
  dataBrowser.open();
}
$('#catalog').onclick = openCatalog;
bindHistory(recent, ask);

function draft(question) {
  if (pending) return;
  input.value = question;
  fitInput();
  input.focus();
  input.scrollIntoView({ block: 'nearest' });
}

let suggestion;
function examples(samples) {
  const container = $('#examples');
  container.innerHTML = (catalog.configured || catalog.openai_configured) ? '<span>Run an example</span>' : '<span>Draft a question</span>';
  for (const [caption, question] of samples) {
    if (question.length > input.maxLength) continue;
    const button = document.createElement('button');
    button.textContent = caption;
    button.title = question;
    button.disabled = pending;
    button.onclick = () => canRun() ? ask(question) : draft(question);
    container.append(button);
  }
  if (!run && (!input.value || input.value === suggestion)) {
    suggestion = container.querySelector('button')?.title ?? '';
    input.value = suggestion;
    fitInput();
  }
}

async function init() {
  const response = await fetch('/catalog');
  if (!response.ok) throw new Error('Catalog unavailable');
  catalog = await response.json();
  $('#model').textContent = catalog.model ?? 'Jev';
  $('#openai-model').textContent = catalog.openai_model ?? 'OpenAI';
  $('#connection').title = 'DuckDB ' + (catalog.version ?? '');
  $('#about').innerHTML = icon('lock') + 'Read-only · ' + escapeText(catalog.database ?? 'DuckDB');
  primary = !catalog.configured && catalog.openai_configured ? 'openai' : 'jev';
  flow = createFlow(catalog, changeSource, (table) => dataBrowser.inspectTable(table));
  if (Object.keys(catalog.datasets).length) {
    dataBrowser = createDataBrowser(catalog, draft, examples);
    $('#catalog').disabled = false;
  }
  updateMode();
  $('#run').disabled = !canRun();
  if (!dataBrowser) {
    $('#ask').hidden = $('#run-options').hidden = $('#examples').hidden = $('#privacy').hidden = true;
    $('#question').disabled = true;
    $('#about').hidden = !catalog.database;
    $('h1').textContent = 'Open a DuckDB database';
    $('#notice').innerHTML = `<div class="card empty-db">
      <h2>${icon('db')}No tables available</h2>
      <p>Start Beak from your terminal with the path to a DuckDB file that contains tables or views.</p>
      <pre>beak --db /path/to/data.duckdb</pre>
      <p>Reload this page to browse the schema and preview rows locally.</p>
    </div>`;
  } else if (!canRun()) {
    $('#notice').innerHTML = `<p class="setup">${icon('info')}<span>
      Set <code>TYPESAFE_API_KEY</code> for Jev or <code>OPENAI_API_KEY</code> for OpenAI.
      Configure both to compare results, then restart Beak and reload this page.</span></p>`;
  }
  await document.fonts.ready;
  fitInput();
}
init().catch((error) => {
  console.error(error);
  offline();
});
