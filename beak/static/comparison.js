import { $, icon, escapeText, rowCount, cell } from './ui.js';

const cost = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 6,
  maximumFractionDigits: 10,
});

// A reply to a clarification is another request. Count every call for this report.
export function totalUsage(current, previous) {
  if (!current || !previous) return current ?? previous;
  const total = { model: current.model };
  for (const key of ['calls', 'input_tokens', 'output_tokens', 'cost_usd']) {
    total[key] = current[key] == null || previous[key] == null ? null : current[key] + previous[key];
  }
  return total;
}
export function usageText(usage) {
  if (!usage) return '';
  const { calls, input_tokens, output_tokens, cost_usd } = usage;
  return [
    calls == null ? 'Calls unavailable' : calls === 1 ? '1 call' : `${calls} calls`,
    input_tokens != null && output_tokens != null
      ? `${input_tokens.toLocaleString('en-US')} tokens in / ${output_tokens.toLocaleString('en-US')} out`
      : 'Token count unavailable',
    cost_usd == null ? 'Cost unavailable' : cost.format(cost_usd) + '\u00a0est.',
  ].join(' · ');
}

const duration = (ms) => (ms < 1000 ? ms.toFixed(2) + ' ms' : (ms / 1000).toFixed(2) + ' s');

function summary(name, report, model) {
  const { status, rows, plan_ms, query_ms, usage, message } = report;
  const ok = status === 'ok';
  const label = ok
    ? rowCount(rows.length)
    : { pending: 'Planning…', error: 'Error', clarify: 'Needs input', unsupported: 'Unsupported' }[status] ?? 'Unavailable';
  const timings = [];
  if (plan_ms != null) timings.push(duration(plan_ms) + ' planning');
  if (query_ms != null) timings.push(duration(query_ms) + ' in DuckDB');
  return `<div class="model-line">
      <h2>${name}</h2><code>${escapeText(usage?.model ?? model ?? '')}</code>
      <span class="outcome" data-ok="${ok}">${escapeText(label)}</span>
    </div>
    ${message && !ok && status !== 'clarify' ? `<p class="model-error">${escapeText(message)}</p>` : ''}
    ${timings.length ? `<p>${timings.join(' · ')}</p>` : ''}
    ${usage ? `<p class="usage">${escapeText(usageText(usage))}</p>` : ''}`;
}

function equal(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b)) return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every((k) => Object.hasOwn(b, k) && equal(a[k], b[k]));
}

function table(name, report, otherRows) {
  if (report.status !== 'ok') return '<p>No result set</p>';
  if (!report.rows.length) return '<p>Empty result set</p>';
  const headers = report.columns;
  function compareCell(item, row, col) {
    const other = otherRows?.[row]?.[col];
    const changed = otherRows && !equal(item, other);
    const mark = changed ? ` class="diff" title="Different value in row ${row + 1}, column ${col + 1}"` : '';
    return `<td${mark}>${cell(item)}</td>`;
  }
  return `<div class="scroll"><table aria-label="${name} results">
    <thead><tr>${headers.map((key) => `<th>${escapeText(key)}</th>`).join('')}</tr></thead>
    <tbody>${report.rows.map((row, i) =>
      `<tr>${row.map((v, j) => compareCell(v, i, j)).join('')}</tr>`
    ).join('')}</tbody>
  </table></div>`;
}

export function renderComparison(jev, openai, catalog) {
  const { status, message } = jev.comparison ?? {};
  const match = status === 'match';
  const differs = status === 'different';
  const heading = status === 'pending' ? 'Comparing results'
    : match ? 'Results match' : differs ? 'Results differ' : 'Comparison unavailable';
  const title = $('#comparison-status');
  title.dataset.status = status ?? 'unavailable';
  title.innerHTML = icon(match ? 'check' : 'info') + heading;
  $('#comparison-message').textContent = message ?? '';
  $('#jev-result').innerHTML = summary('Jev', jev, catalog.model);
  $('#openai-result').innerHTML = summary('OpenAI', openai, catalog.openai_model);

  const models = [['Jev', jev], ['OpenAI', openai]];
  for (const kind of ['rows', 'sql']) {
    const button = $('#compare-' + kind);
    const panel = $('#comparison-' + kind);
    const rows = kind === 'rows';
    const expanded = !$('#comparison').hidden && !panel.hidden;
    button.disabled = !models.some(([, report]) => rows ? report.status === 'ok' : report.sql);
    panel.replaceChildren();
    function show(expanded) {
      if (expanded && !panel.childElementCount) {
        panel.innerHTML = models.map(([name, report]) => {
          const other = report === jev ? openai : jev;
          const content = rows ? table(name, report, differs ? other.rows : null)
            : report.sql ? `<pre>${escapeText(report.sql)}</pre>` : '<p>No SQL generated</p>';
          return `<div><h3>${name} ${rows ? 'rows' : 'SQL'}</h3>${content}</div>`;
        }).join('');
      }
      panel.hidden = !expanded;
      button.setAttribute('aria-expanded', String(expanded));
    }
    button.onclick = () => show(panel.hidden);
    show(expanded || (rows && (differs || (!['ok', 'pending'].includes(jev.status) && openai.status === 'ok'))));
  }
  $('#comparison').hidden = false;
}
