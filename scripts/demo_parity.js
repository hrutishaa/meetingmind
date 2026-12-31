// Runs the browser demo's logic on the sample and checks it matches the Python package:
// action items for samples/weekly_sync.txt, the team dashboard for the bundled sample team, every
// export format (CSV, Slack, Linear, Jira, follow-up email) for the sample meeting, the sync-back rule,
// and carry-over for the bundled recurring series.
// Usage: python -m meetingmind analyze samples/weekly_sync.txt > py.json && node scripts/demo_parity.js py.json
const fs = require("fs");
const html = fs.readFileSync(__dirname + "/../docs/index.html", "utf8");
const js = html.split("<script>")[1].split("</script>")[0];
const els = {};
global.localStorage = { getItem: () => null, setItem: () => {} };
global.window = {};
global.document = {
  getElementById: id => els[id] || (els[id] = { value: "", textContent: "", innerHTML: "", style: {} }),
  createElement: () => ({}),
};
eval(js + "\nglobal.__items = actions(parse(SAMPLE));\nglobal.__dash = (t) => dashboard(TEAM.as_of, t, TEAM.meetings);\nglobal.__TEAM = TEAM;\nglobal.__planSync = planSync;\nglobal.__export = (f, m, held, opt) => { const us = parse(SAMPLE); return exportAs(f, m, exportItems(us, held), decisions(us), opt); };\nglobal.__carry = (id) => buildCarryover(SERIES, id);\nglobal.__brief = (id) => buildBrief(SERIES, id);\nglobal.__SERIES = SERIES;");
const py = JSON.parse(fs.readFileSync(process.argv[2], "utf8")).action_items;
const pick = a => a.map(i => [i.owner, i.task, i.due]);
const ok = JSON.stringify(pick(global.__items)) === JSON.stringify(pick(py));
console.log(ok ? `demo parity OK (${py.length} items)` : "MISMATCH\n" + JSON.stringify(pick(global.__items)) + "\n" + JSON.stringify(pick(py)));

// Dashboard: the demo's JS KPIs vs. `meetingmind dashboard --sample --json` (SQL over SQLite).
const { execFileSync } = require("child_process");
const python = process.env.PYTHON || "python";
let dashOk = true;
for (const team of [null, ...new Set(global.__TEAM.meetings.map(m => m.team))]) {
  const args = ["-m", "meetingmind", "dashboard", "--sample", "--json", ...(team ? ["--team", team] : [])];
  const want = JSON.parse(execFileSync(python, args, { cwd: __dirname + "/..", encoding: "utf8" }));
  const got = global.__dash(team);
  const same = JSON.stringify(got) === JSON.stringify(want);
  console.log(same ? `dashboard parity OK (${team || "all teams"}: ${want.summary.action_items} items, ${want.summary.overdue} overdue)`
                   : `DASHBOARD MISMATCH (${team || "all teams"})\n${JSON.stringify(got)}\n${JSON.stringify(want)}`);
  dashOk = dashOk && same;
}
// Export: the demo's payloads vs. `meetingmind export samples/weekly_sync.txt --format F`.
let exportOk = true;
const meeting = { title: "Weekly sync", held_on: "2026-10-26", team: "default" };
const opt = { linear_team_id: "team-uuid", jira_project: "OPS", to: "team@example.com" };
for (const fmt of ["csv", "slack", "linear", "jira", "email"]) {
  const args = ["-m", "meetingmind", "export", "samples/weekly_sync.txt", "--format", fmt, "--title", meeting.title,
    "--held-on", meeting.held_on, "--linear-team-id", opt.linear_team_id, "--jira-project", opt.jira_project, "--to", opt.to,
    ...(fmt === "email" ? ["--json"] : [])];
  const raw = execFileSync(python, args, { cwd: __dirname + "/..", encoding: "utf8" });
  const want = fmt === "csv" ? raw : JSON.stringify(JSON.parse(raw));
  const gotRaw = global.__export(fmt, meeting, meeting.held_on, opt);
  const got = fmt === "csv" ? gotRaw : JSON.stringify(gotRaw);
  const same = got === want;
  console.log(same ? `export parity OK (${fmt}, ${got.length} chars)` : `EXPORT MISMATCH (${fmt})\n${got}\n${want}`);
  exportOk = exportOk && same;
}
// Sync back: the demo's planSync vs. meetingmind.sync.plan_sync on a scenario that hits every outcome.
const rows = [["ENG-1", "open"], ["ENG-2", "open"], ["ENG-3", "done"], ["ENG-4", "done"], ["ENG-5", "open"], ["ENG-6", "open"]]
  .map(([ref, status], k) => ({ item_id: k + 1, ref, status }));
const remote = { "ENG-1": { state: "Done", done: true }, "ENG-2": { state: "In Progress", done: false },
  "ENG-3": { state: "Todo", done: false }, "ENG-4": { state: "Canceled", done: true }, "ENG-5": { state: "Canceled", done: true } };
let syncOk = true;
for (const reopen of [false, true]) {
  const code = "import json,sys; from meetingmind.sync import plan_sync; a=json.load(sys.stdin); print(json.dumps(plan_sync(a['rows'], a['remote'], a['reopen'])))";
  const want = execFileSync(python, ["-c", code], { cwd: __dirname + "/..", encoding: "utf8", input: JSON.stringify({ rows, remote, reopen }) }).trim();
  const got = JSON.stringify(global.__planSync(rows, remote, reopen));
  const same = JSON.stringify(JSON.parse(want)) === got;
  console.log(same ? `sync parity OK (reopen=${reopen}: ${JSON.parse(got).map(p => p.change).join(", ")})` : `SYNC MISMATCH (reopen=${reopen})\n${got}\n${want}`);
  syncOk = syncOk && same;
}
// Carry-over: the demo's series report vs. `meetingmind carryover --sample --json`.
let carryOk = true;
for (const meeting of [null, 1, 2, 3, 4]) {
  const args = ["-m", "meetingmind", "carryover", "--sample", "--json", ...(meeting ? ["--meeting", String(meeting)] : [])];
  const want = JSON.parse(execFileSync(python, args, { cwd: __dirname + "/..", encoding: "utf8" }));
  const got = global.__carry(meeting);
  const same = JSON.stringify(got) === JSON.stringify(want);
  console.log(same ? `carryover parity OK (${meeting ? "meeting " + meeting : "latest"}: ${want.carried.length} carried, ${want.stuck.length} stuck)`
                   : `CARRYOVER MISMATCH (${meeting || "latest"})\n${JSON.stringify(got)}\n${JSON.stringify(want)}`);
  carryOk = carryOk && same;
}
const briefWant = JSON.parse(execFileSync(python, ["-m", "meetingmind", "carryover", "--sample", "--brief", "--json"], { cwd: __dirname + "/..", encoding: "utf8" }));
const briefGot = global.__brief(null);
const briefSame = JSON.stringify(briefGot) === JSON.stringify(briefWant);
console.log(briefSame ? `brief parity OK (${briefWant.open} open, ${briefWant.stuck.length} stuck)` : `BRIEF MISMATCH\n${JSON.stringify(briefGot)}\n${JSON.stringify(briefWant)}`);
carryOk = carryOk && briefSame;
process.exit(ok && dashOk && exportOk && syncOk && carryOk ? 0 : 1);
