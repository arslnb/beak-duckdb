import { $, icon, escapeText as esc, rowCount, cell } from './ui.js';

const number = (n) => n.toLocaleString('en-US');
const identifier = (name) => /^[A-Za-z_]\w*$/.test(name) ? name : '"' + name.replaceAll('"', '""') + '"';

function kind({ name, type, role }) {
  if (/key|identifier/i.test(role) || /(^|_)id$/i.test(name)) return 'key';
  if (/\]$|^(STRUCT|MAP|UNION|JSON|BLOB)\b/i.test(type)) return 'nested';
  if (/^(DATE|TIMESTAMP\w*)\b/i.test(type)) return 'date';
  if (/^(U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|DOUBLE|REAL|FLOAT|DECIMAL|NUMERIC)\b/i.test(type)) return 'number';
  return 'category';
}

function promptFor(table, column) {
  const source = identifier(table);
  const field = identifier(column.name);
  switch (kind(column)) {
    case 'key': return `How many distinct values of ${field} are there in ${source}?`;
    case 'date': return `Count rows in ${source} by month of ${field}`;
    case 'number': return `What is the average ${field} in ${source}?`;
    case 'nested': return `Show 10 values of ${field} from ${source}`;
    default: return `Show the 10 most common values of ${field} in ${source} and their row counts`;
  }
}

function examplesFor(table, columns) {
  const source = identifier(table);
  const samples = [['Count rows', `How many rows are in ${source}?`]];
  for (const [type, prefix] of [['category', 'Top'], ['number', 'Average'], ['date', 'Monthly by'], ['key', 'Distinct']]) {
    const column = columns.find((c) => kind(c) === type);
    if (column) samples.push([prefix + ' ' + column.name, promptFor(table, column)]);
  }
  samples.push(['List rows', `Show the first 10 rows of ${source}`]);
  return samples;
}

// Keep table and column names separate. Both can contain dots, quotes or spaces.
function relatedColumns(table, links) {
  const related = new Map();
  for (const { left, right, pairs } of links) {
    if (left !== table && right !== table) continue;
    for (const [a, b] of pairs) {
      const [name, target, field] = left === table ? [a, right, b] : [b, left, a];
      if (!related.has(name)) related.set(name, []);
      related.get(name).push({ target, field });
    }
  }
  return related;
}

function schemaRow(table, column, index, related, endpoints) {
  const { name, type, nullable, role } = column;
  const glyph = { date: 'calendar', number: 'hash', key: 'branch', nested: 'layers' }[kind(column)] ?? 'text';
  const links = (related.get(name) ?? []).map((endpoint) => {
    const label = esc(identifier(endpoint.target) + '.' + identifier(endpoint.field));
    const id = endpoints.push(endpoint) - 1;
    return `<button data-link="${id}" title="Inspect ${label}">${icon('right')}${label}</button>`;
  });
  return `<tr>
    <td><button data-column="${index}" title="Draft · ${esc(promptFor(table, column))}">
      ${icon(glyph)}${esc(name)}</button></td>
    <td><code>${esc(type)}</code></td>
    <td><span class="${/key/i.test(role) ? 'key-role' : ''}">${esc(role || '—')}</span></td>
    <td>${nullable == null ? '—' : nullable ? 'Yes' : 'No'}</td>
    <td ${related.size ? '' : 'hidden'}><div class="key-links">${links.join('') || '—'}</div></td>
  </tr>`;
}

export function createDataBrowser(catalog, draft, onSelect) {
  const panel = $('#browser-panel');
  const search = $('#row-search');
  const find = $('#find-table');
  const previous = $('#prev-page');
  const next = $('#next-page');
  const message = $('#preview-message');
  const keys = Object.keys(catalog.datasets);
  const links = catalog.links ?? [];
  let dataset, data, sort, direction, timer, request, endpoints;
  let mode = 'schema';
  let pageOffset = 0;

  function display(expanded) {
    panel.hidden = !expanded;
    $('#show-data').hidden = expanded;
    $('#catalog').setAttribute('aria-expanded', expanded);
    if (!expanded) cancelPreview();
    else if (mode === 'preview') loadPage(pageOffset);
  }

  function open() {
    if (panel.hidden) display(true);
    find.value = '';
    find.oninput();
    const selected = $('#datasets [aria-pressed=true]');
    selected?.focus({ preventScroll: true });
    selected?.scrollIntoView({ block: 'nearest' });
  }

  function selectDataset(key, focusField) {
    if (!Object.hasOwn(catalog.datasets, key)) return;
    dataset = key;
    data = catalog.datasets[key];
    search.value = '';
    pageOffset = 0;
    $('#preview tbody').replaceChildren();
    message.hidden = true;
    sort = data.columns[0]?.name ?? '';
    direction = 'asc';
    for (const b of panel.querySelectorAll('[data-dataset]')) {
      b.setAttribute('aria-pressed', keys[b.dataset.dataset] === key);
    }
    $('#table-name').textContent = key;
    const count = data.columns.length;
    const rows = data.rows == null ? '' : (data.rows_estimated ? '≈' : '') + rowCount(data.rows) + ' · ';
    $('#table-meta').textContent = rows + count + (count === 1 ? ' column' : ' columns');
    const related = relatedColumns(key, links);
    endpoints = [];
    $('#schema th:last-child').hidden = !related.size;
    $('#schema tbody').innerHTML = data.columns.map((c, i) =>
      schemaRow(key, c, i, related, endpoints)
    ).join('');
    $('#preview thead').innerHTML = '<tr>' + data.columns.map(({ name }, i) =>
      `<th scope="col"><button data-sort="${i}">${esc(name)}<span></span></button></th>`
    ).join('') + '</tr>';
    $('#preview .scroll').scrollLeft = $('#schema').scrollLeft = 0;
    onSelect(examplesFor(key, data.columns));
    showMode(mode);
    if (focusField !== undefined) {
      const index = data.columns.findIndex((column) => column.name === focusField);
      const target = panel.querySelector(`[data-column="${index}"]`);
      if (target) {
        target.closest('tr').classList.add('linked-column');
        target.focus({ preventScroll: true });
        target.scrollIntoView({ block: 'nearest' });
      }
    }
  }

  function showMode(view) {
    mode = view;
    for (const b of panel.querySelectorAll('[data-mode]')) {
      b.setAttribute('aria-pressed', view === b.dataset.mode);
    }
    $('#schema').hidden = view !== 'schema';
    $('#preview').hidden = view !== 'preview';
    if (view === 'preview') loadPage(pageOffset);
    else cancelPreview();
  }

  function cancelPreview() {
    clearTimeout(timer);
    request?.abort();
  }

  function loadPage(offset = 0, wait = 0) {
    cancelPreview();
    pageOffset = offset;
    previous.disabled = next.disabled = true;
    $('#page-info').textContent = 'Loading…';
    $('#preview').setAttribute('aria-busy', 'true');
    for (const button of panel.querySelectorAll('[data-sort]')) {
      const selected = data.columns[button.dataset.sort].name === sort;
      const up = direction === 'asc';
      button.parentElement.setAttribute('aria-sort', selected ? (up ? 'ascending' : 'descending') : 'none');
      button.querySelector('span').innerHTML = icon(selected ? (up ? 'up' : 'down') : 'sort');
    }
    timer = setTimeout(async () => {
      request = new AbortController();
      const { signal } = request;
      const params = new URLSearchParams({ dataset, offset, sort, direction, q: search.value });
      try {
        const response = await fetch('/preview?' + params, { signal });
        if (!response.ok) throw new Error('Preview failed');
        const { rows, total, limit } = await response.json();
        if (signal.aborted) return;
        $('#preview tbody').innerHTML = rows.map((row) =>
          '<tr>' + row.map((v) =>
            `<td class="${typeof v === 'number' ? 'numeric' : ''}">${cell(v)}</td>`
          ).join('') + '</tr>'
        ).join('');
        $('#page-info').textContent = total
          ? `${number(offset + 1)}–${number(offset + rows.length)} of ${number(total)}`
          : '0 rows';
        previous.disabled = offset === 0;
        next.disabled = offset + rows.length >= total;
        previous.onclick = () => loadPage(Math.max(0, offset - limit));
        next.onclick = () => loadPage(offset + limit);
        message.hidden = rows.length > 0;
        message.textContent = search.value ? 'No matching rows.' : 'This table is empty.';
        if (search.value && !rows.length) {
          const clear = document.createElement('button');
          clear.textContent = 'Clear search';
          clear.onclick = () => {
            search.value = '';
            search.focus();
            loadPage();
          };
          message.append(clear);
        }
      } catch {
        if (signal.aborted) return;
        $('#preview tbody').replaceChildren();
        $('#page-info').textContent = '';
        message.hidden = false;
        message.innerHTML = 'Couldn’t load these rows. <button>Retry</button>';
        message.querySelector('button').onclick = () => loadPage(offset);
      } finally {
        if (!signal.aborted) $('#preview').setAttribute('aria-busy', 'false');
      }
    }, wait);
  }

  $('#catalog').setAttribute('aria-expanded', 'true');
  $('#source').textContent = $('#source').title = catalog.database;
  $('#local-only span').textContent = `Read-only · DuckDB ${catalog.version}`;
  $('#data-summary').textContent = catalog.database + ' · ' + keys.length + (keys.length === 1 ? ' table' : ' tables');
  $('#datasets').innerHTML = keys.map((key, index) => {
    const entry = catalog.datasets[key];
    return `<button data-dataset="${index}" title="${esc(key)}">${icon('table')}<span>${esc(key)}</span><small>${esc(entry.kind ?? 'table')}</small></button>`;
  }).join('') + '<p hidden>No matching tables</p>';
  find.hidden = keys.length < 8;
  find.oninput = () => {
    const term = find.value.toLowerCase();
    const buttons = panel.querySelectorAll('[data-dataset]');
    buttons.forEach((button, index) => { button.hidden = !keys[index].toLowerCase().includes(term); });
    $('#datasets p').hidden = !!$('#datasets button:not([hidden])');
  };
  $('#show-data').onclick = open;
  $('#hide-data').hidden = false;
  $('#hide-data').onclick = () => {
    display(false);
    $('#show-data').focus();
  };
  search.oninput = () => loadPage(0, 200);
  panel.onclick = (event) => {
    const button = event.target.closest('button');
    if (!button) return;
    const { dataset: index, mode: view, column, link, sort: sortIndex } = button.dataset;
    if (index !== undefined && keys[index] !== dataset) selectDataset(keys[index]);
    if (view && view !== mode) showMode(view);
    if (column !== undefined) draft(promptFor(dataset, data.columns[column]));
    if (link !== undefined) {
      const { target, field } = endpoints[link];
      find.value = '';
      find.oninput();
      selectDataset(target, field);
    }
    if (sortIndex !== undefined) {
      const field = data.columns[sortIndex].name;
      direction = sort === field && direction === 'asc' ? 'desc' : 'asc';
      sort = field;
      loadPage();
    }
  };
  selectDataset(keys[0]);
  $('#data-browser').hidden = false;
  function inspectTable(table) {
    mode = 'schema';
    selectDataset(table);
    open();
  }
  return { open, inspectTable, collapse: () => display(false) };
}
