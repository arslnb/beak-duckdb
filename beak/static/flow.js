import { $, cap, escapeText as esc, icon } from './ui.js';

const percent = (n) => Number.isFinite(n) ? (n * 100).toFixed(1) + '%' : '';
const names = new Map([
  ['root', 'Source table'], ['width', 'Output columns'], ['filters', 'Filters'],
  ['sorts', 'Sort keys'], ['verify', 'Intent check'], ['ambiguity', 'Clarification'],
]);
const label = (name) => names.get(name) ?? cap(name.replaceAll('_', ' '));
const glyph = (name) => ({ root: 'db', width: 'columns', filters: 'filter', sorts: 'sort',
  verify: 'check', join: 'layers', aggregate: 'sigma' })[name] ?? 'branch';

// Jev can repeat a decision with revised options. Keep each vote in sequence.
function choices({ options, probabilities, choice }) {
  return Object.entries(options).map(([id, title]) => ({
    id, title, score: probabilities?.[id], selected: id === choice,
  })).sort((a, b) => (b.score ?? -1) - (a.score ?? -1));
}

function decision(step) {
  const { name, prompt, options, choice, probabilities, confidence } = step;
  const selected = options[choice] ?? choice;
  const score = percent(probabilities?.[choice] ?? confidence);
  const others = choices(step).filter((item) => !item.selected);
  const alternatives = others.slice(0, 2).map(({ title, score }) =>
    `<span class="flow-option"><span>${esc(title)}</span><b>${percent(score)}</b></span>`
  ).join('');
  return `<div class="flow-node">
      <details>
        <summary>
          <span class="flow-icon">${icon(glyph(name))}</span>
          <span class="choice"><span>${esc(label(name))}</span>
            <strong>${esc(selected)}</strong></span>
          <span class="confidence">${score}</span>${icon('down')}
        </summary>
        <div class="detail"><p>${esc(prompt)}</p></div>
      </details>
    </div>
    <div class="alternatives">${alternatives}
      ${others.length > 2 ? `<button class="more-options">+${others.length - 2} more</button>` : ''}
    </div>`;
}

// Some decisions have hundreds of options. Build the full list only on demand.
function probabilities(step) {
  const rows = choices(step).map(({ title, score, selected }) =>
    `<div class="score${selected ? ' selected' : ''}">
      <span>${esc(title)}</span>
      ${Number.isFinite(score) ? `<meter min="0" max="1" value="${score}"></meter>` : ''}
      <span>${percent(score)}</span>
    </div>`
  );
  return '<div class="probabilities">Jev options</div>' + rows.join('');
}

// Connect the actual rendered boxes, so wrapping, disclosure and edits preserve the paths.
function drawPaths() {
  const base = $('#steps').getBoundingClientRect();
  if (!base.width) return;
  let lines = '';
  let last = 7;
  for (const row of document.querySelectorAll('#steps .flow-stage:not([hidden])')) {
    const node = row.querySelector('.flow-node').getBoundingClientRect();
    const x = node.x - base.x + node.width / 2;
    const top = node.top - base.top;
    const split = top - 10;
    for (const branch of row.querySelectorAll('.flow-option')) {
      const option = branch.getBoundingClientRect();
      const end = option.left - base.left;
      const y = option.top - base.top + option.height / 2;
      lines += `<path class="flow-branch" d="M${x} ${split}H${end - 19}q7 0 7 7V${y - 7}q0 7 7 7H${end}"/>`;
    }
    lines += `<path class="flow-path" d="M${x} ${last}V${top}"/>
      <path class="arrow" d="M${x - 4} ${top - 6}l4 6 4 -6Z"/>`;
    last = node.bottom - base.top;
  }
  $('#wires').innerHTML = lines;
}

// The source override changes the compiled plan. Leave the original model vote intact.
function planTables(report, catalog, onChange, explore) {
  const panel = $('#join-map');
  const { root, tables = [] } = report.decisions ?? {};
  const available = Object.keys(catalog.datasets);
  const source = report.overrides?.dataset ?? root;
  const selected = [...new Set([source, ...tables])].filter((name) => Object.hasOwn(catalog.datasets, name));
  panel.hidden = !selected.length;
  if (panel.hidden) return;
  const editable = source && available.length > 1 && available.includes(source);
  panel.innerHTML = `<div class="toolbar"><h2>${icon('branch')}Tables in plan</h2>
      ${editable ? '<button id="change-source" aria-expanded="false">Change source</button>' : ''}</div>
    <ul>${selected.map((table, i) => `<li><button data-table="${i}">${icon('table')}${esc(table)}${icon('right')}</button>
      ${table === source ? '<span>Source</span>' : ''}</li>`).join('')}</ul>`;
  for (const button of panel.querySelectorAll('[data-table]')) {
    button.onclick = () => explore(selected[button.dataset.table]);
  }
  if (!editable) return;
  const toggle = $('#change-source');
  toggle.onclick = () => {
    const close = () => {
      $('#step-editor')?.remove();
      toggle.setAttribute('aria-expanded', 'false');
      toggle.focus();
    };
    if ($('#step-editor')) return close();
    panel.insertAdjacentHTML('beforeend', `<form id="step-editor">
      <label>Source table<select>${available.map((table, i) =>
        `<option value="${i}" ${table === source ? 'selected' : ''}>${esc(table)}</option>`
      ).join('')}</select></label>
      <button type="submit">Run again</button><button type="button">Cancel</button>
      <p>This sends the question and your source choice to the selected planner.</p>
    </form>`);
    toggle.setAttribute('aria-expanded', 'true');
    const form = $('#step-editor');
    const control = form.querySelector('select');
    control.focus();
    form.querySelector('[type=button]').onclick = close;
    form.onkeydown = (event) => { if (event.key === 'Escape') close(); };
    form.onsubmit = (event) => {
      event.preventDefault();
      close();
      onChange(available[control.value]);
    };
  };
}

function intent(report) {
  const { verification, attempts = [], candidates } = report.decisions ?? {};
  const pass = verification?.choice && verification.choice !== 'reject';
  const rejected = attempts.some(({ verdict, bound }) => verdict === 'reject' && bound > 0);
  $('#intent').hidden = !pass && !rejected;
  if ($('#intent').hidden) return;
  $('#intent').dataset.pass = !!pass;
  $('#intent-status').innerHTML = pass ? icon('check') + 'Jev accepted the plan' : icon('info') + 'Jev rejected the plan';
  const checks = Object.entries(verification?.checks ?? {}).map(([key, score]) => label(key) + ' ' + percent(score));
  const info = candidates ? [candidates + (candidates === 1 ? ' candidate' : ' candidates')] : [];
  if (attempts.length > 1) info.push(attempts.length + ' attempts');
  const score = percent(verification?.probabilities?.[verification.choice]);
  if (score) info.push(score + ' for the selected query');
  $('#intent-reason').textContent = [...info, ...checks].join(' · ');
}

export function createFlow(catalog, onChange, explore) {
  const trace = $('#trace');
  const scroll = $('#flow-scroll');
  const steps = $('#steps');
  const all = $('#all-steps');
  let rows = [], expanded = false, locked = false, frame;

  new ResizeObserver(drawPaths).observe(steps);

  function visibility() {
    let extra = 0;
    rows.forEach((row, i) => {
      const detail = i >= 8 && i < rows.length - 3 && !['root', 'verify'].includes(row.dataset.step);
      if (detail) extra++;
      row.hidden = !expanded && detail;
    });
    all.hidden = !extra;
    all.textContent = expanded ? 'Show key steps' : `Show ${extra} more`;
    all.setAttribute('aria-expanded', String(expanded));
  }
  all.onclick = () => {
    expanded = !expanded;
    visibility();
    drawPaths();
  };

  function start(question, active) {
    cancelAnimationFrame(frame);
    frame = null;
    rows = [];
    expanded = false;
    steps.replaceChildren($('#wires'));
    $('#wires').replaceChildren();
    $('#join-map').replaceChildren();
    trace.hidden = !active;
    all.hidden = $('#join-map').hidden = $('#intent').hidden = true;
    $('#thinking').hidden = false;
    $('#thinking').textContent = 'Reading the question…';
    $('#validation').textContent = 'Planning with Jev';
    $('#plan-model').textContent = catalog.model ?? 'Jev';
    $('#plan-time').textContent = '';
    $('#phrases').textContent = question;
  }

  function add(step) {
    const row = document.createElement('div');
    row.className = 'flow-stage';
    row.dataset.step = step.name;
    if (step.choice === 'reject') row.dataset.status = 'rejected';
    row.innerHTML = decision(step);
    const details = row.querySelector('details');
    details.ontoggle = () => {
      if (details.open && !details.querySelector('.probabilities')) {
        details.querySelector('.detail').insertAdjacentHTML('beforeend', probabilities(step));
      }
    };
    const more = row.querySelector('.more-options');
    if (more) more.onclick = () => { details.open = !details.open; };
    rows.push(row);
    steps.append(row);
    $('#thinking').textContent = label(step.name) + ' · Planning…';
    if (!frame) {
      frame = requestAnimationFrame(() => {
        frame = null;
        visibility();
        if (!$('#thinking').hidden && !expanded) scroll.scrollTop = scroll.scrollHeight;
      });
    }
  }

  function finish(report) {
    $('#thinking').hidden = true;
    for (const step of (report.steps ?? []).slice(rows.length)) add(step);
    trace.hidden = !rows.length;
    visibility();
    scroll.scrollTop = 0;
    intent(report);
    planTables(report, catalog, onChange, explore);
    lock(locked);
    $('#plan-time').textContent = report.plan_ms == null ? '' : report.plan_ms.toFixed(0) + ' ms';
    $('#plan-model').textContent = report.usage?.model ?? catalog.model ?? 'Jev';
    $('#validation').textContent = rows.length + (rows.length === 1 ? ' decision' : ' decisions');
    drawPaths();
  }

  function lock(value) {
    locked = value;
    if ($('#change-source')) $('#change-source').disabled = locked;
  }

  return { start, add, finish, lock };
}
