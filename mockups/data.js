// ponytail: shared fake run for all 8 mockups; no backend, nothing here is live
const RUN = {
  name: 'recipe-box', path: 'D:\\Projects\\recipe-box', status: 'running', phase: 'Build',
  round: 4, max: 15, planner: 'Opus 5.5', executor: 'Sonnet 5.5', perm: 'Allow everything',
  tokens: { planner: { ctx: '64k', cache: '210k' }, executor: { ctx: '41k', cache: '96k' } },
};

const RUNS = [
  { name: 'recipe-box', status: 'running', sub: 'Round 4/15 · building' },
  { name: 'budget-cli', status: 'discussing', sub: 'Discussing · 2 min ago' },
  { name: 'supergroupchat', status: 'paused', sub: 'Paused · round 9' },
  { name: 'portfolio-site', status: 'done', sub: 'Done · 7 rounds' },
  { name: 'scraper-test', status: 'stopped', sub: 'Stopped · round 2' },
];

// role: aditya | planner | executor | system. round set once the loop starts.
const MSGS = [
  { id: 1, role: 'aditya', time: '14:02', text: 'I want a small recipe app: paste a URL, it pulls the ingredients and steps, saves to sqlite, and I can scale servings.' },
  { id: 2, role: 'planner', time: '14:03', text: 'The repo is empty, so we start clean. Proposal: FastAPI + sqlite, one-page frontend. Most recipe sites embed schema.org Recipe JSON-LD, so we read that first and fall back to readability. Scaling parses quantities into fractions.\n\nMilestones: scaffold → importer → quantity parser → frontend. Any need for auth?', status: 'NEED_ADITYA' },
  { id: 3, role: 'aditya', time: '14:05', text: 'No auth. Go with that, keep it one page.' },
  { id: 4, role: 'system', time: '14:05', text: 'Loop started · round cap 15' },
  { id: 5, role: 'planner', round: 1, time: '14:05', text: 'Scaffold `backend/main.py` (FastAPI) and `backend/db.py` with `recipes(id, url, title, servings, ingredients_json, steps_json)`. `GET /` serves `frontend/index.html`. Add pytest with one smoke test.', status: 'CONTINUE' },
  { id: 6, role: 'executor', round: 1, time: '14:09', text: 'Scaffolded the FastAPI app, the sqlite schema and a smoke test. `pytest -q` → 1 passed.',
    tools: [['Write', 'backend/main.py'], ['Write', 'backend/db.py'], ['Write', 'tests/test_smoke.py'], ['Bash', 'pytest -q']],
    diff: { files: 4, add: 142, del: 0 }, cache: '31k' },
  { id: 7, role: 'planner', round: 2, time: '14:09', text: 'Importer: fetch with httpx, pull every `<script type="application/ld+json">`, find `@type: Recipe` (also inside `@graph`). Save two HTML fixtures and test against them.', status: 'CONTINUE' },
  { id: 8, role: 'executor', round: 2, time: '14:16', text: 'Importer done, handles `@graph`-nested JSON-LD. 5 tests pass. One fixture uses `HowToSection` for steps; I flatten those into a single list.',
    tools: [['Read', 'backend/main.py'], ['Write', 'backend/importer.py'], ['Write', 'tests/fixtures/bbc.html'], ['Write', 'tests/test_importer.py'], ['Bash', 'pytest -q']],
    diff: { files: 5, add: 238, del: 9 }, cache: '12k', branch: 1 },
  { id: 9, role: 'planner', round: 3, time: '14:16', text: 'Quantity parser + scaling in `backend/qty.py`: handle `1 1/2`, `½`, ranges like `2-3`. Use `fractions.Fraction`, round scaled values to the nearest 1/8.', status: 'CONTINUE', branch: 2 },
  { id: 10, role: 'executor', round: 3, time: '14:22', text: 'Added `qty.py` with a Fraction-based parser; scaling rounds to the nearest 1/8 and keeps the unit. 14 tests pass.',
    tools: [['Write', 'backend/qty.py'], ['Write', 'tests/test_qty.py'], ['Bash', 'pytest -q']],
    diff: { files: 3, add: 176, del: 4 }, cache: '9k' },
  { id: 11, role: 'aditya', time: '14:23', text: 'make sure unicode fractions like ⅓ work too' },
  { id: 12, role: 'planner', round: 4, time: '14:23', text: 'Frontend: one page with a paste box, the recipe list, and a detail view with a servings stepper. Cover ⅓ ⅔ ⅛ in the qty tests (Aditya asked). Start the dev server as a service on :8000.', status: 'CONTINUE' },
  { id: 13, role: 'executor', round: 4, time: '14:24', live: true, text: 'Writing the page now; list and detail share one template, the stepper re-renders quantities client-side…',
    tools: [['Read', 'backend/main.py'], ['Write', 'frontend/index.html'], ['Edit', 'tests/test_qty.py'], ['Bash', 'pytest -q']] },
];

const BRANCHES = {
  1: { from: 8, status: 'closed', quote: 'Importer done, handles @graph-nested JSON-LD…', msgs: [
    { role: 'aditya', text: 'Why JSON-LD instead of just scraping the HTML?' },
    { role: 'planner', text: 'Most big recipe sites publish it for Google, so it is structured and stable. HTML layouts change weekly. We keep readability as the fallback.' },
  ], note: 'Keep the readability fallback for sites without JSON-LD.' },
  2: { from: 9, status: 'open', quote: 'round scaled values to the nearest 1/8', msgs: [
    { role: 'aditya', text: 'Is rounding to 1/8 OK for grams?' },
    { role: 'planner', text: 'No, 1/8 only makes sense for cups and spoons. For g/ml we should round to whole numbers. I can pass that to the main thread.' },
  ] },
};

const SERVICES = [
  { name: 'uvicorn', port: 8000, status: 'running' },
  { name: 'pytest --watch', status: 'stopped' },
];

const ACTIVITY = [
  ['Read', 'backend/main.py', 'done'],
  ['Write', 'frontend/index.html · 214 lines', 'done'],
  ['Edit', 'tests/test_qty.py · +6 −0', 'done'],
  ['Bash', 'pytest -q', 'running'],
];

const esc = s => s.replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
// backticks → <code>, blank line → paragraph. Enough markdown for a mockup.
const md = s => esc(s).split('\n\n').map(p => `<p>${p.replace(/`([^`]+)`/g, '<code>$1</code>')}</p>`).join('');
const NAMES = { aditya: 'Aditya', planner: 'Planner', executor: 'Executor', system: 'System' };
// rows for the lane layouts: Aditya/system rows span both lanes, each round pairs Planner (left) with Executor (right)
function laneRows() {
  const rows = [];
  for (let i = 0; i < MSGS.length; i++) {
    const m = MSGS[i], e = MSGS[i + 1]?.role === 'executor' ? MSGS[i + 1] : null;
    if (m.role === 'aditya' || m.role === 'system') rows.push({ kind: m.role, m });
    else if (!m.round) rows.push({ kind: 'plan', m });
    else { rows.push({ kind: 'round', m, e }); if (e) i++; }
  }
  return rows;
}
const rounds = () => [...new Set(MSGS.filter(m => m.round).map(m => m.round))];
