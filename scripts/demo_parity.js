// Runs the browser demo's logic on the sample and checks it matches the Python package:
// action items for samples/weekly_sync.txt, the team dashboard for the bundled sample team, and every
// export format (CSV, Slack, Linear, Jira, follow-up email) for the sample meeting.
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
eval(js + "\nglobal.__items = actions(parse(SAMPLE));\nglobal.__dash = (t) => dashboard(TEAM.as_of, t, TEAM.meetings);\nglobal.__TEAM = TEAM;\nglobal.__export = (f, m, held, opt) => { const us = parse(SAMPLE); return exportAs(f, m, exportItems(us, held), decisions(us), opt); };");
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
process.exit(ok && dashOk && exportOk ? 0 : 1);
