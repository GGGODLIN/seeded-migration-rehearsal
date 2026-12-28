const PR_URL = /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/\d+$/;
const COMMIT_SHA = /^[0-9a-f]{40}$/;
const CASE_LABELS = { empty: 'no rows', clean: 'valid rows', dirty: 'NULLs or duplicates' };
const NOT_RECORDED = 'not recorded';

const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const asObject = (value) => (isObject(value) ? value : {});
const asObjects = (value) => (Array.isArray(value) ? value.filter(isObject) : []);
const asStrings = (value) => (Array.isArray(value) ? value.filter((v) => typeof v === 'string') : []);

const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  Object.entries(attrs).forEach(([name, value]) => node.setAttribute(name, value));
  node.append(...children.flat().filter((child) => child !== null));
  return node;
};

// An empty string is the CLI's way of saying "nothing to report"; a missing key is not.
const shown = (value) => (value === '' ? 'none' : String(value ?? NOT_RECORDED));

const countOf = (applied, expected) => (
  applied === undefined || applied === null || expected === undefined || expected === null
    ? NOT_RECORDED
    : `${applied}/${expected}`
);

const readOutcome = (stage) => {
  const receipt = asObject(stage.receipt);
  const status = stage.verdict ?? asObject(asObject(stage.scenarios)[stage.scenario]).status ?? receipt.verdict;
  const exit = stage.exitCode ?? receipt.exit;
  const failed = /^(FAIL|ERROR)/.test(status ?? '') || (typeof exit === 'number' && exit !== 0);
  const tone = failed ? 'fail' : status === 'PASS' ? 'pass' : 'unknown';
  return { status: status ?? 'UNKNOWN', exit, tone };
};

// Anything less than a complete receipt stays a replay, so the live label always has evidence behind it.
const readLiveReceipt = (value) => {
  const live = asObject(value);
  const valid = live.provenance === 'LIVE_CHECKS_RECEIPT' && COMMIT_SHA.test(live.commitSha) && PR_URL.test(live.prUrl);
  return valid ? live : null;
};

const renderLiveReceipt = (live) => el('p', { class: 'live-receipt' },
  el('span', { class: 'badge badge-live' }, 'LIVE_CHECKS_RECEIPT'),
  el('span', {}, 'Also captured on GitHub at commit ', el('code', {}, live.commitSha.slice(0, 12)), ' in ',
    el('a', { href: live.prUrl }, 'this pull request'), '.'));

const renderProvenance = (stage) => {
  const live = readLiveReceipt(stage.liveReceipt);
  return el('div', { class: 'provenance' },
    el('p', {},
      el('span', { class: 'badge badge-replay' }, 'DETERMINISTIC_REPLAY'),
      el('span', {}, `Recorded offline in a temporary Git repository.${live ? '' : ' No live pull request is linked.'}`)),
    live && renderLiveReceipt(live));
};

const renderVerdict = (stage, { status, exit }) => el('div', { class: 'verdict' },
  el('h2', {}, stage.title ?? 'Recorded result'),
  el('p', { class: 'verdict-status' }, el('strong', {}, status), typeof exit === 'number' ? el('span', {}, `exit ${exit}`) : null),
  stage.explanation ? el('p', { class: 'explanation' }, stage.explanation) : null);

const renderRows = (stage, seededRows) => {
  const { table, columns, rows } = asObject(seededRows);
  const heading = el('h3', {}, 'Rows before the migration');
  if (stage.scenario === 'empty') return el('section', { class: 'rows' }, heading, el('p', { class: 'no-rows' }, '0 rows'));
  // The recorded rows belong to the clean case only.
  if (stage.scenario !== 'clean' || !Array.isArray(columns) || !Array.isArray(rows)) {
    return el('section', { class: 'rows' }, heading, el('p', {}, 'The seeded rows were not recorded.'));
  }
  return el('section', { class: 'rows' }, heading,
    el('table', {},
      el('caption', {}, `${rows.length} rows in ${table ?? 'the table'}`),
      el('thead', {}, el('tr', {}, columns.map((name) => el('th', { scope: 'col' }, String(name))))),
      el('tbody', {}, rows.filter(Array.isArray).map((row) => el('tr', {}, row.map((cell) => el('td', {}, String(cell))))))));
};

const parseDiff = (diff) => {
  let oldLine = 0;
  let newLine = 0;
  let inHunk = false;
  return diff.split('\n').flatMap((text) => {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(text);
    if (hunk) {
      [oldLine, newLine, inHunk] = [Number(hunk[1]), Number(hunk[2]), true];
      return [];
    }
    if (!inHunk || !/^[ +-]/.test(text)) return [];
    const kind = { '+': 'added', '-': 'removed', ' ': 'same' }[text[0]];
    const number = kind === 'removed' ? oldLine : newLine;
    if (kind !== 'added') oldLine += 1;
    if (kind !== 'removed') newLine += 1;
    return [{ kind, number, text: text.slice(1) }];
  });
};

const sqlLines = (stage) => {
  if (typeof stage.diff === 'string') return parseDiff(stage.diff);
  if (typeof stage.sql !== 'string') return [];
  return stage.sql.replace(/\n$/, '').split('\n').map((text, i) => ({ kind: 'same', number: i + 1, text }));
};

const lineNumberNote = ({ message, line }) => {
  const reported = Number(/near line (\d+)/.exec(message ?? '')?.[1]);
  return reported === line + 1
    ? el('p', { class: 'line-note' }, `SQLite says line ${reported} because the rehearsal adds one PRAGMA line above your SQL. In your file it is line ${line}.`)
    : null;
};

const renderAnnotation = (stage) => {
  const findings = asObjects(stage.findings);
  const raw = asStrings(stage.annotations);
  if (findings.length === 0 && raw.length === 0) return null;
  return el('div', { class: 'annotation' },
    findings.map((finding) => el('div', {},
      el('p', { class: 'annotation-message' }, shown(finding.message)),
      lineNumberNote(finding),
      finding.fix ? el('p', { class: 'fix' }, el('strong', {}, 'How to fix it: '), finding.fix) : null)),
    raw.length > 0 ? el('p', { class: 'raw-label' }, 'Annotation the Check prints') : null,
    raw.map((line) => el('pre', { 'data-raw': 'annotation' }, line)));
};

const renderSql = (stage) => {
  const receipt = asObject(stage.receipt);
  const errorLine = asObjects(stage.findings)[0]?.line ?? receipt.line;
  const annotation = renderAnnotation(stage);
  const signs = { added: '+', removed: '−', same: '' };
  const rows = sqlLines(stage).flatMap(({ kind, number, text }) => {
    const isError = kind !== 'removed' && number === errorLine;
    const row = el('div', { class: `line line-${kind}${isError ? ' is-error-line' : ''}`, 'data-line': number },
      el('span', { class: 'line-number' }, String(number)),
      el('span', { class: 'line-sign' }, signs[kind]),
      el('code', {}, text));
    return isError && annotation ? [row, annotation] : [row];
  });
  if (annotation && !rows.includes(annotation)) rows.push(annotation);
  return el('section', { class: 'sql' },
    el('h3', {}, stage.sqlPath ?? 'Migration SQL'),
    el('div', { class: 'code' }, rows.length > 0 ? rows : el('p', {}, 'The SQL was not recorded.')));
};

const renderFacts = (stage) => {
  const cases = Object.entries(asObject(stage.scenarios)).map(([name, result]) => [
    `Case: ${name}${CASE_LABELS[name] ? ` (${CASE_LABELS[name]})` : ''}`, shown(asObject(result).status),
  ]);
  const receipt = isObject(stage.receipt) ? stage.receipt : null;
  const skipped = receipt?.skipped_checks;
  const facts = receipt === null ? cases : [
    ['First failure', receipt.first_failed_file ? `${receipt.first_failed_file}:${receipt.line ?? '?'}` : shown(receipt.first_failed_file)],
    ['Database code', shown(receipt.db_code)],
    ['PR files replayed', countOf(receipt.pr_applied, receipt.pr_expected)],
    ['Base files replayed', countOf(receipt.base_applied, receipt.base_expected)],
    ['Skipped checks', Array.isArray(skipped) ? shown(skipped.join(', ')) : NOT_RECORDED],
    ...cases,
  ];
  return facts.length === 0 ? null : el('section', { class: 'facts' },
    el('h3', {}, 'Recorded facts'),
    el('dl', {}, facts.map(([name, value]) => el('div', {}, el('dt', {}, name), el('dd', {}, value)))));
};

const renderRaw = (label, name, text) => (typeof text === 'string'
  ? [el('h4', {}, label), el('pre', { 'data-raw': name }, text)]
  : []);

const renderOutput = (stage) => {
  const log = asStrings(stage.phaseLog).join('\n');
  const blocks = [
    ...renderRaw('Summary (::sandbox-summary::)', 'summary', stage.summary),
    ...renderRaw('Receipt (SMR_RECEIPT)', 'receipt', stage.receiptLine),
    ...(log ? renderRaw('Database steps', 'log', log) : []),
  ];
  return el('section', { class: 'output' },
    el('h3', {}, 'Output, word for word'),
    stage.scenario === 'empty'
      ? el('p', {}, 'The tool prints one summary, receipt and exit code per run. This case is part of the run shown under the next result, so it has none of its own.')
      : null,
    blocks.length > 0 ? blocks : el('p', {}, 'No output was recorded.'));
};

const start = (data) => {
  const tablist = document.getElementById('stage-tabs');
  const panel = document.getElementById('stage-panel');
  const stages = asObjects(data.stages);

  const select = (index) => {
    const stage = stages[index];
    const outcome = readOutcome(stage);
    tabs.forEach((tab, i) => {
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
    });
    // The whole panel is rebuilt on each switch, so nothing from the previous stage can remain.
    panel.replaceChildren(...[
      renderProvenance(stage),
      renderVerdict(stage, outcome),
      el('div', { class: 'inputs' }, renderRows(stage, data.seededRows), renderSql(stage)),
      renderFacts(stage),
      renderOutput(stage),
    ].filter((node) => node !== null));
    panel.dataset.stage = stage.id ?? `stage-${index + 1}`;
    panel.dataset.tone = outcome.tone;
    panel.setAttribute('aria-labelledby', tabs[index].id);
    panel.hidden = false;
  };

  const tabs = stages.map((stage, index) => {
    const { status, tone } = readOutcome(stage);
    const tab = el('button', {
      type: 'button', role: 'tab', id: `stage-tab-${index + 1}`, 'aria-controls': 'stage-panel', 'data-tone': tone,
    },
    el('span', { class: 'tab-title' }, `${index + 1}. ${stage.title ?? 'Recorded result'}`),
    el('span', { class: 'tab-status' }, status));
    tab.addEventListener('click', () => select(index));
    return tab;
  });

  tablist.addEventListener('keydown', (event) => {
    const current = tabs.indexOf(document.activeElement);
    const target = {
      ArrowRight: (current + 1) % tabs.length,
      ArrowLeft: (current - 1 + tabs.length) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    }[event.key];
    if (current === -1 || target === undefined) return;
    event.preventDefault();
    select(target);
    tabs[target].focus();
  });

  const live = readLiveReceipt(data.liveReceipt);
  if (live) document.getElementById('package-live').replaceChildren(renderLiveReceipt(live));
  tablist.replaceChildren(...tabs);
  select(0);
};

const showLoadError = () => {
  const box = document.getElementById('load-error');
  box.textContent = 'The recorded results could not be read from replay-data.json. Reload the page, or serve the docs folder over HTTP if you opened this file directly.';
  box.hidden = false;
};

const load = async () => {
  const response = await fetch('./replay-data.json');
  if (!response.ok) return null;
  return response.json();
};

const data = await load().catch(() => null);
if (asObjects(asObject(data).stages).length > 0) start(data);
else showLoadError();
