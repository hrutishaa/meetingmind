# Changelog

## 0.9.0 (Dec 19, 2026)

Weekly digest of open and overdue items per owner (M7c).

- `meetingmind digest --db FILE` (or `--sample`) groups still-open items by owner into overdue, due this week, upcoming and unscheduled. `--as-of`, `--team`, `--owner`, `--window-days` (default 7). Each item carries Linear/Jira keys from the export ledger when it was sent there.
- `--format text|markdown|slack|email|json`. `--send` posts the Slack payload to `MEETINGMIND_SLACK_WEBHOOK_URL` (exit 2 if unset). `--fail-on-overdue` exits 1 when anything is overdue, for cron or CI.
- `GET /digest?as_of=&team=&owner=&window_days=&format=` returns the same digest; the server never sends it.
- Live demo: "Weekly digest per owner" panel with a team filter, format switcher and copy button. CI checks the page matches `meetingmind digest --sample --format json` for all teams and each team.

## 0.8.0 (Dec 16, 2026)

Status sync back from Linear and Jira (M7b).

- `meetingmind sync --db FILE` reads the current state of every issue recorded in the export ledger and marks items done here when they're finished or canceled in the tracker. Linear issues are read by identifier with one GraphQL query per 50; Jira uses `POST /rest/api/3/issue/bulkfetch` with up to 100 keys per request. Both are read-only.
- "Done" is decided by Linear's state type (`completed`, `canceled`) and Jira's status category (`done`), so custom workflow names work without configuration.
- An item that's done here but open in the tracker is reported and left alone; `--reopen` follows the tracker instead. Issues that no longer exist are reported as not found.
- `--dry-run`, `--meeting`, `--target linear|jira`, `--json`, `--verbose`.
- The `exports` table gets `remote_state` and `synced_at` (added automatically to v0.7.0 databases), and `GET /meetings/{id}/exports` returns them. Re-sending an item as a new issue clears the old sync state.
- Live demo: "Sync back from Linear" panel. CI checks that the page and `plan_sync` make the same decisions.

## 0.7.0 (Dec 8, 2026)

Export ledger (M7a): every item that reaches Slack, Linear or Jira is recorded as soon as it's created, so re-running an export sends only new items and a send that fails halfway can be retried without duplicates. `--resend`, `GET /meetings/{id}/exports`, `?only_new=true`.

## 0.6.0 (Nov 22, 2026)

Integrations (M6): export action items as CSV, a Slack message, Linear and Jira issues, or a follow-up email draft; opt-in `--send` to Slack, Linear or Jira.

## 0.5.0 (Nov 17, 2026)

Team dashboard (M5): cross-meeting KPIs backed by SQL, spoken due phrases resolved to dates, `GET /dashboard`, dashboard section in the live demo.

## 0.4.0 (Nov 9, 2026)

LLM mode (M4): bring-your-own-key provider for any OpenAI-compatible API, a labeled golden set, `meetingmind eval`, and a CI regression gate on the rule baseline.

## 0.3.0 (Nov 3, 2026)

Live streaming (M3): `/ws/live` WebSocket with turn detection and incremental action items.

## 0.2.0 (Oct 31, 2026)

REST API (M2): FastAPI service, Dockerfile, container smoke test in CI.

## 0.1.0 (Oct 29, 2026)

Core (M1): transcript parsing, rule-based action items with evidence, per-speaker analytics, SQLite store with KPI queries, CLI and browser demo.
