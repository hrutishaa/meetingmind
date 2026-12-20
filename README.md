# MeetingMind

**[▶ Live demo](https://hrutishaa.github.io/meetingmind/)** · [![CI](https://github.com/hrutishaa/meetingmind/actions/workflows/ci.yml/badge.svg)](https://github.com/hrutishaa/meetingmind/actions/workflows/ci.yml) · MIT

MeetingMind turns a meeting transcript into **action items with owners and due dates** and **team analytics** (who talked, how balanced the meeting was, what got decided), then stores meetings in SQL so you can track KPIs across weeks.

It's a note-taking tool for meetings you run: paste a transcript, upload WebVTT from Zoom/Meet/Teams, or use live transcription in the browser.

## Try it

Open the [live demo](https://hrutishaa.github.io/meetingmind/), click **Load sample**, or press **🎙 Live transcribe** (Chrome/Edge) and talk. Under the action items, **Export & follow up** turns them into a follow-up email draft, a Slack message, a CSV, or Linear/Jira issues, and **Sync back from Linear** shows what happens when someone finishes an issue there. Scroll down for the **team dashboard** across a sample team's meetings, add your own transcript to it, and open the **weekly digest per owner**. Everything runs in your browser.

```bash
pip install -e ".[dev]"
python -m meetingmind analyze samples/weekly_sync.txt   # JSON: stats + action items
python -m meetingmind eval                              # precision/recall on 10 labeled meetings
python -m meetingmind dashboard --sample                # cross-meeting KPIs for a sample team
python -m meetingmind export samples/weekly_sync.txt --format email   # follow-up email draft
python -m meetingmind sync --db mm.db --dry-run         # what Linear/Jira say is done since you sent it
python -m meetingmind digest --sample                   # weekly digest of open and overdue items per owner
python -m pytest -q                                     # 170 tests
```

From the sample 75-second sync, it finds 5 action items across 3 owners, for example:

| Owner | Task | Due | Evidence |
|---|---|---|---|
| Marcus | Rerun the cohort query with the fixed timezone | friday | "I'll rerun the cohort query with the fixed timezone by Friday." |
| Dana | Send the customer the updated CSV export spec | — | "Dana, can you send the customer the updated CSV export spec?" |
| Priya | Book the room and send the invite | tomorrow | "I will book the room and send the invite tomorrow." |

## REST API

A FastAPI service wraps the same engine so other tools can push transcripts in and track action items to done.

```bash
pip install -e ".[api]"
uvicorn meetingmind.api:app --reload          # interactive docs at http://localhost:8000/docs
# or
docker build -t meetingmind . && docker run -p 8000:8000 -v mm:/data meetingmind
```

| Endpoint | What it does |
|---|---|
| `POST /meetings` | Body `{title, held_on, team, transcript}`. Parses the transcript, stores it, returns the meeting with its action items and talk stats. |
| `GET /meetings?team=` | Meetings with item and open-item counts. |
| `GET /meetings/{id}/items?status=open` | Action items for one meeting, optionally filtered by status. |
| `GET /meetings/{id}/stats` | Talk share, balance score, questions, interruptions, decisions. |
| `PATCH /items/{id}` | Partial update: mark done, reassign the owner, fix the task or due date. Only listed fields can change. |
| `GET /meetings/{id}/export?format=` | Action items as CSV, a Slack message, Linear or Jira issue payloads, or a follow-up email draft (see below). Add `&only_new=true` for Slack/Linear/Jira to leave out items already sent there. |
| `GET /meetings/{id}/exports` | Export ledger: which items already reached Slack, Linear or Jira, with the issue key and time, plus the Linear/Jira state seen at the last `meetingmind sync`. |
| `GET /dashboard?team=&as_of=` | Cross-meeting team dashboard: follow-through, owner load, overdue items, meeting load, talk balance trend (see below). |
| `GET /digest?as_of=&team=&owner=&window_days=&format=` | Weekly digest of open items per owner: overdue, due this week, upcoming, unscheduled. `format` is `json` (default), `text`, `markdown`, `slack` or `email`. |
| `GET /kpis`, `GET /kpis/{name}` | The named SQL KPIs (open items by owner, completion rate by team, and more). |

```bash
curl -X POST localhost:8000/meetings -H 'content-type: application/json' \
  -d '{"title":"Standup","held_on":"2026-10-31","team":"web","transcript":"Ann: I will fix the login bug today.\nBo: ok"}'
curl -X PATCH localhost:8000/items/1 -H 'content-type: application/json' -d '{"status":"done"}'
curl localhost:8000/kpis/completion_rate_by_team
```

Design notes: inputs are validated by Pydantic (bad dates, empty transcripts and unknown statuses return 422), SQL values are always bound parameters, `PATCH` only touches a fixed column allowlist, and CI builds the Docker image and smoke-tests it end to end.

## Team dashboard (cross-meeting KPIs)

One meeting's notes are useful; the pattern across meetings is what a lead or PM actually manages. `GET /dashboard`, `meetingmind dashboard`, and section 4 of the live demo answer: are action items getting done, who is overloaded or late, how much time each team spends in meetings, and whether meetings are getting more or less balanced week to week.

```bash
python -m meetingmind dashboard --sample                 # bundled fictional team, as of 2026-11-13
python -m meetingmind dashboard --sample --team web --json
MEETINGMIND_DB=mm.db uvicorn meetingmind.api:app          # meetings you POST are stored in mm.db
python -m meetingmind dashboard --db mm.db                # same KPIs over your own meetings, as of today
curl 'localhost:8000/dashboard?team=data&as_of=2026-11-13'
```

```text
MeetingMind dashboard as of 2026-11-13 · all teams
8 meetings · 28 action items · 10 open · 18 done (64.3%) · 3 overdue · 2 due in 7 days · 5 open with no due date

Owner           open  overdue  due soon  done  done %
Bo                 3        2         0     1   25.0%
Dana               2        1         0     3   60.0%
...
Overdue:
  Bo: Build the invoice table component (due 2026-11-06, 7d late, from Sprint planning)
```

(Numbers above are from the fictional sample team in [`meetingmind/data/team_meetings.json`](meetingmind/data/team_meetings.json), not real usage.)

| Panel | How it's computed |
|---|---|
| Summary | Meetings, action items, open/done, completion %, overdue, due in the next 7 days, open with no due date. |
| Owner load | Per owner: open, overdue, due soon, done, completion %; sorted by open, then overdue. |
| Meeting load by team | Meetings, total and average minutes (first to last utterance), items, overdue, completion %. |
| Talk balance trend | Per meeting and per ISO week (Monday start): the same balance score as the single-meeting report, averaged per week. |
| Overdue | Oldest first, with the original phrase and the date it resolved to. |

How "overdue" works: spoken due phrases ("by Friday", "tomorrow", "next week", "end of month", "Nov 20", "11/20") are resolved to a calendar date **relative to the day the meeting was held** and stored in `action_items.due_on` (`meetingmind/dues.py`). An item is overdue when it is still open and that date is before `as_of`. Phrases that can't be pinned to a date ("soon", "asap") stay undated and are counted as "open with no due date" instead of being guessed. `PATCH /items/{id}` with a new `due` re-resolves the date, and databases created by v0.4.0 get the new column and a backfill automatically on startup.

All KPIs are SQL over the SQLite store (`DASHBOARD_SQL` in `meetingmind/dashboard.py`, one CTE for the team filter, bound parameters only). The demo page recomputes them in JavaScript for the static site, and CI checks that the page and `meetingmind dashboard --sample --json` produce identical output for all teams and each team.

## Export and follow-up (CSV, Slack, Linear, Jira, email)

Notes only help if the action items end up where the team already works. `meetingmind export`, `GET /meetings/{id}/export`, and the **Export & follow up** panel in the live demo turn one meeting's items into:

| Format | What you get | Send it with |
|---|---|---|
| `email` | Follow-up email draft for the meeting owner: open items grouped by owner with due dates, what's already done, decisions, and a `mailto:` link | You review and send it yourself (never sent automatically) |
| `slack` | Block Kit message, one section per owner, done items struck through | `--send` with `MEETINGMIND_SLACK_WEBHOOK_URL` (incoming webhook) |
| `linear` | One GraphQL `issueCreate` body per item (title, markdown description with the quote, `dueDate`) | `--send --linear-team-id ID` with `LINEAR_API_KEY` |
| `jira` | Jira Cloud `POST /rest/api/3/issue/bulk` bodies (ADF description, `duedate`, label `meetingmind`), split into chunks of 50 | `--send --jira-project KEY` with `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN` |
| `csv` | RFC 4180 CSV for Excel, Sheets or a Notion import | Download or pipe it |

```bash
python -m meetingmind export samples/weekly_sync.txt --format email --title "Weekly sync" --held-on 2026-10-26 --to team@example.com
python -m meetingmind export --db mm.db --meeting 3 --format jira --jira-project OPS --status open        # preview the payload
python -m meetingmind export --db mm.db --meeting 3 --format slack --send                                # post it
curl -OJ 'localhost:8000/meetings/1/export?format=csv'
curl 'localhost:8000/meetings/1/export?format=email&to=team@example.com'
```

**Re-sending never duplicates issues.** For a stored meeting (`--db`), every item that reaches Slack, Linear or Jira is written to an export ledger (`exports` table: item, target, issue key, time) the moment it's created. Run the same command again after a new meeting or a fix and only the new items go out; if a send fails halfway (rate limit, bad field), the items that were already created are recorded, so re-running sends just the rest. `--resend` ignores the ledger on purpose, and `GET /meetings/{id}/exports` shows the history.

```text
$ python -m meetingmind export --db mm.db --meeting 3 --format linear --linear-team-id $TEAM --send
sent 5 item(s) to linear: ENG-41, ENG-42, ENG-43, ENG-44, ENG-45
$ python -m meetingmind export --db mm.db --meeting 3 --format linear --linear-team-id $TEAM --send
skipping 5 item(s) already sent to linear (ENG-41, ENG-42, ENG-43, ENG-44, ENG-45); use --resend to include them
nothing new to send to linear
```

**Done in Linear or Jira means done here.** People close issues in the tracker, not in the meeting notes, so the team dashboard used to drift. `meetingmind sync --db mm.db` reads the current state of every issue in the export ledger (one GraphQL query per 50 Linear issues, one Jira bulk fetch per 100 keys; read-only, same env vars as `--send`) and closes items whose issue is finished or canceled. It goes by Linear's state type and Jira's status category, so custom names like "Shipped" or "Won't do" work without setup. If an item is done here but its issue was reopened, it's reported instead of silently reopened; `--reopen` makes MeetingMind follow the tracker. Issues that were deleted or moved show up as not found. `--dry-run` shows the changes first, `--meeting` and `--target` narrow it down, and the state from the last sync is kept on the ledger row.

```text
$ python -m meetingmind sync --db mm.db
linear: 5 issue(s)
  ENG-41     Done         item #1 Marcus: Rerun the cohort query with the fixed timezone -> marked done here
  ENG-43     Canceled     item #3 Dana: Draft the FAQ for the support team -> marked done here
  ENG-45     Todo         item #5 Priya: Book the room and send the invite -> done here but still open there (--reopen to match)
2 item(s) marked done, 0 reopened, 1 differ, 0 not found, 2 unchanged
```

## Weekly digest (open and overdue items per owner)

Once a week someone still has to chase what's late. `meetingmind digest`, `GET /digest`, and section 5 of the live demo group every still-open item by owner into **overdue**, **due this week** (today through `as_of + window_days`, default 7), **upcoming**, and **unscheduled**. Done items are left out. Items already sent to Linear or Jira show the issue key from the export ledger.

```bash
python -m meetingmind digest --sample                              # bundled fictional team, as of 2026-11-13
python -m meetingmind digest --sample --team web --format markdown
python -m meetingmind digest --db mm.db --owner Bo --format slack
python -m meetingmind digest --db mm.db --format email --to team@example.com
python -m meetingmind digest --db mm.db --fail-on-overdue          # exit 1 if anything is overdue
MEETINGMIND_SLACK_WEBHOOK_URL=https://hooks.slack.com/... \
  python -m meetingmind digest --db mm.db --send                   # post the Slack digest
curl 'localhost:8000/digest?as_of=2026-11-13&format=markdown'
```

```text
MeetingMind weekly digest as of 2026-11-13 · 7-day window · all teams
5 owners · 10 open · 3 overdue · 2 due this week · 0 upcoming · 5 unscheduled

Bo · 3 open · 2 overdue · 0 due this week · 0 upcoming · 1 unscheduled
  Overdue:
    Build the invoice table component (due 2026-11-06, 7d late, Sprint planning)
    Finish the invoice table (due 2026-11-12, 1d late, Web standup)
```

Schedule it weekly with cron or GitHub Actions:

```cron
# Mondays 09:00: print the digest, fail the job if anything is overdue, post to Slack
0 9 * * 1  MEETINGMIND_SLACK_WEBHOOK_URL=https://hooks.slack.com/... \
  meetingmind digest --db /var/lib/meetingmind/mm.db --send --fail-on-overdue
```

```yaml
# .github/workflows/digest.yml
on:
  schedule:
    - cron: "0 9 * * 1"
jobs:
  digest:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: pip install .
      - run: meetingmind digest --db mm.db --format markdown --send --fail-on-overdue
        env:
          MEETINGMIND_SLACK_WEBHOOK_URL: ${{ secrets.MEETINGMIND_SLACK_WEBHOOK_URL }}
```

`--send` is opt-in and exits 2 with a clear message if the webhook env var is unset. The email format is a draft (`to`, `subject`, `body`); you send it yourself. The demo page builds the same JSON digest in JavaScript, and CI checks it matches `meetingmind digest --sample --format json` for all teams and each team.

```text
Subject: Follow-ups from Weekly sync (Mon Oct 26)

Hi all,

Thanks for joining Weekly sync on Mon Oct 26. Here are the action items we agreed on, by owner:

Marcus
  - Rerun the cohort query with the fixed timezone (due Fri Oct 30)
  - Add retry with backoff to the sync job (no due date)

Dana
  - Send the customer the updated CSV export spec (no due date)
  - Draft the FAQ for the support team (due Fri Nov 6)

Priya
  - Book the room and send the invite (due Tue Oct 27)

Decisions:
  - Okay, we decided to batch the sync into 500-record pages.
  - Let's go with Tuesday.
...
```

Design notes: every exporter is a pure function that returns the exact payload the target API expects, so it can be previewed, tested and pasted anywhere; sending is a separate opt-in step. Spoken due phrases are resolved against the meeting day ("by Friday" said on Mon Oct 26 becomes `2026-10-30`), and phrases that can't be pinned to a date are left out of `dueDate`/`duedate` instead of guessed. Every issue quotes the sentence it came from and links back to the meeting and item number. CSV cells that start with `=`, `+`, `-` or `@` are prefixed with `'` so transcript text can't run as a spreadsheet formula, and Slack text is escaped so `<`, `>` and `&` can't become mentions or links. Credentials come only from env vars, the server never sends anything itself, and error messages name the host but never include tokens or webhook URLs. Linear and Jira partial failures report how many issues were already created. The demo page builds the same payloads in JavaScript, and CI checks it matches the Python output for all five formats.

## Live streaming (WebSocket)

`/ws/live` takes transcript chunks while the meeting is happening and sends action items back as soon as the sentence that contains them is finished, so the notes build up during the call instead of after it.

```bash
uvicorn meetingmind.api:app                    # or the Docker image
pip install websockets
python scripts/live_client.py samples/weekly_sync.txt --save "Weekly sync" --team data
```

```text
ITEM: Marcus: Rerun the cohort query with the fixed timezone [due friday]
ITEM: Dana: Draft the FAQ for the support team [due next week]
ITEM: Marcus: Add retry with backoff to the sync job
ITEM: Priya: Book the room and send the invite [due tomorrow]
ITEM (late): Dana: Send the customer the updated CSV export spec
SUMMARY: 10 turns, 5 items, meeting_id=1
```

| You send | You get back |
|---|---|
| `{"type":"chunk","text":"I'll send the","speaker":"Ana","t":12.5}` (speaker and `t` optional; `Name: text` lines and plain-text frames also work) | `action_item` events as sentences complete, and a `turn` event each time a speaker turn ends |
| `{"type":"end","save":{"title":"...","held_on":"2026-11-03","team":"data"}}` (`save` optional) | Any `late` items, a `summary` with stats and the final item list (plus `meeting_id` if saved), then the socket closes |

How turns are detected: a different speaker closes the open turn, a pause of `pause_s` seconds (default 2, set with `/ws/live?pause_s=`) closes it too, and a chunk without a speaker continues the current one, like speech-to-text partials. Some items need context that only arrives later, such as "Dana, can you send the spec?" said before Dana has spoken, so when the stream ends MeetingMind runs the full extractor once more and sends those as `late` (and retracts any live guess that changed). The tests check that the final list always equals the batch result for the same transcript, even when it is streamed three words at a time. Bad frames get an `error` event and the stream stays open; chunk and session sizes are capped.

## LLM mode (bring your own key) and evals

MeetingMind works offline with rules, and can also use your own LLM through any OpenAI-compatible API: OpenAI, Groq, Together, OpenRouter, or a local Ollama or vLLM server. No SDK is needed; the adapter uses the standard library.

```bash
export MEETINGMIND_LLM_API_KEY=sk-...                     # optional for local servers
export MEETINGMIND_LLM_BASE_URL=https://api.openai.com/v1 # or http://localhost:11434/v1 for Ollama
export MEETINGMIND_LLM_MODEL=gpt-4o-mini
python -m meetingmind analyze samples/weekly_sync.txt --llm
python -m meetingmind eval --llm                          # rules vs. your model, same golden set
```

The LLM only proposes items. Each one is kept only if its owner is a real participant and its evidence quote appears word for word in the transcript, so a made-up task or owner never reaches the team. Rate limits and 5xx errors are retried with exponential backoff and jitter (honoring `Retry-After`); auth errors fail fast; any provider failure falls back to the rule engine so a meeting is never lost. The key is read from the environment and never logged or included in errors.

**Evaluation.** [`evals/golden.jsonl`](evals/golden.jsonl) holds 10 hand-labeled meetings (standups, a customer kickoff, a WebVTT design review, a data review, and meetings with no action items, hedges like "I'll be honest", and questions that are not assignments). A predicted item counts as correct when the owner matches and the task has at least 50% content-word overlap with the label; matching is one-to-one, so duplicates count as false positives, and empty cases score cleanly instead of dividing by zero.

Rule baseline today:

| Extractor | Precision | Recall | F1 | Due accuracy | TP | FP | FN |
|---|---|---|---|---|---|---|---|
| rules | 0.74 | 0.77 | 0.76 | 0.94 | 17 | 6 | 5 |

The misses are what rules can't do: pronouns and implicit volunteering ("I can take that", "Leave that with me"), follow-ups without a trigger phrase ("Ben, also write tests..."), and polite phrases that look like commitments ("Let me know if anything changes"). That's the gap LLM mode is meant to close, and `eval --llm` measures whether it does on your model. CI runs the eval on every push and fails if the rule baseline drops below F1 0.75 or precision 0.70.

## How it works

| Module | What it does |
|---|---|
| `meetingmind/transcript.py` | Parses `[00:01:23] Name: text`, `Name: text` and WebVTT `<v Name>` cues into timed utterances; estimates timing when there are no timestamps. |
| `meetingmind/actions.py` | Finds commitments ("I'll…"), assignments ("Dana, can you…", "Marcus to…") and explicit "Action item:" lines, plus due dates. Never invents an owner who wasn't in the meeting, and keeps the verbatim sentence as evidence. |
| `meetingmind/analytics.py` | Talk time and share per speaker, a balance score (1 − normalized Gini), questions, interruptions (overlapping turns), decisions. |
| `meetingmind/store.py` | SQLite schema (meetings, utterances, action_items with `due_on`, the resolved due date, and the `exports` ledger) and named KPI queries: open items by owner, completion rate by team, average meeting length, talk share, items per meeting. |
| `meetingmind/dashboard.py` | Cross-meeting dashboard: named SQL queries (summary, owner load, team meeting load, per-meeting trend, overdue), weekly talk-balance trend, text report, bundled sample team. |
| `meetingmind/digest.py` | Weekly digest of open items per owner (overdue / due this week / upcoming / unscheduled), text, Markdown, Slack and email renderers, opt-in Slack send. |
| `meetingmind/export.py` | Exporters (CSV, Slack Block Kit, Linear GraphQL, Jira bulk create, follow-up email draft) as pure functions, plus opt-in sending with credentials from env vars. |
| `meetingmind/dues.py` | Resolves spoken due phrases to calendar dates relative to the meeting day; unknown phrases stay undated. |
| `meetingmind/api.py` | FastAPI app: create meetings, list and update action items, read KPIs; OpenAPI docs at `/docs`; `/ws/live` WebSocket. |
| `meetingmind/stream.py` | Live session: speaker turn detection, incremental action items, late items and retractions at the end of the stream. |
| `meetingmind/providers.py` | Bring-your-own-key adapter for OpenAI-compatible chat APIs with retries, backoff and safe errors. |
| `meetingmind/evaluate.py` | Golden-set scoring: one-to-one matching, precision, recall, F1, due-date accuracy, markdown report. |
| `meetingmind/llm.py` | Optional LLM extraction with any `complete(prompt) -> str` client. Output is **grounded**: an item is kept only if its owner is a real participant and its evidence quote appears in the transcript; otherwise it falls back to the rule engine. |

### Why rules first, LLM second?
Rules are free, instant, deterministic and easy to test, so they're the baseline and the fallback. The LLM path adds recall on messy speech, but model output is checked against the transcript before anyone sees it, which catches hallucinated tasks and owners.

### Demo parity
The browser demo (`docs/index.html`) is a JavaScript port of the same logic. CI runs `scripts/demo_parity.js` to check that the demo and the Python package extract identical action items from the sample, produce an identical team dashboard and weekly digest for the sample team, and identical export payloads in all five formats.

## Roadmap
Done: M1 core, M2 API, M3 live streaming, M4 LLM mode with evals, M5 team dashboard, M6 integrations (v0.6.0), M7a export ledger so re-sending never duplicates issues (v0.7.0), M7b status sync back from Linear/Jira (v0.8.0), M7c weekly digest of open and overdue items per owner (v0.9.0). See [CHANGELOG.md](CHANGELOG.md) for what changed in each version and [ROADMAP.md](ROADMAP.md) for the plan.
