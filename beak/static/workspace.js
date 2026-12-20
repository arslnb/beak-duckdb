import { $, icon, escapeText } from './ui.js';

const modal = $('dialog');
function dialog(title, content) {
  $('#dialog-title').textContent = title;
  $('#dialog-content').innerHTML = content;
  modal.showModal();
}

export function guide() {
  dialog(
    'Query guide',
    `<p>Choose a table in the data browser to see questions based on its columns. Select a column to draft your own question. Preview lets you search and sort rows in DuckDB without calling a model.</p>
    <h3>Ask a specific question</h3>
    <p>Name the tables and columns you want to use. Include the calculation, grouping, filters and sort order you need. Check related columns before asking for a join.</p>
    <h3>Choose a planner</h3>
    <p>Jev makes a series of choices that Beak compiles into SQL. OpenAI writes SQL directly. Jev + recovery starts with Jev and can ask OpenAI for help if planning fails. Compare runs both independently.</p>
    <h3>Check the answer</h3>
    <p>Expand a decision to see the prompt, options and available scores. Changing the source table runs the question again. Review the SQL and result rows, even when both planners agree.</p>
    <h3>Understand usage</h3>
    <p>Costs are estimates based on reported token counts. Usage includes clarification turns. Timings cover the latest turn. History stays in this tab until you reload or close it.</p>`,
  );
}
$('#help').onclick = guide;

export function bindHistory(recent, rerun) {
  $('#history').onclick = () => {
    dialog('Query history', recent.length
      ? '<p>Select a question to run it again with the current mode.</p>'
      : '<p>Completed queries will appear here until you reload or close this tab.</p>');
    for (const { question, choices } of recent) {
      const button = document.createElement('button');
      const suffix = Object.values(choices).join(' · ');
      button.innerHTML = `<span>${escapeText(question)}${suffix ? ' · ' + escapeText(suffix) : ''}</span>${icon('right')}`;
      button.onclick = () => {
        modal.close();
        rerun(question, choices);
      };
      $('#dialog-content').append(button);
    }
  };
}
$('#close').onclick = () => modal.close();
modal.onclick = (event) => {
  if (event.target === modal) modal.close();
};
