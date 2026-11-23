import base64
import csv
import io
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from meetingmind.__main__ import main
from meetingmind.export import (
    JIRA_BULK_LIMIT,
    ExportError,
    decision_sentences,
    export,
    followup_email,
    items_from_utterances,
    jira_bulk,
    linear_issues,
    nice_date,
    send,
    slack_message,
    to_csv,
)
from meetingmind.store import Store
from meetingmind.transcript import parse_transcript

SAMPLE_PATH = Path(__file__).parent.parent / "samples" / "weekly_sync.txt"
SAMPLE = SAMPLE_PATH.read_text()
MEETING = {"title": "Weekly sync", "held_on": "2026-10-26", "team": "data"}


def sample_items():
    return items_from_utterances(parse_transcript(SAMPLE), MEETING["held_on"])


def item(n=1, **over):
    base = {"id": n, "owner": "Ann", "task": f"Task number {n}", "due": None, "due_on": None,
            "evidence": f"I will do task number {n}.", "status": "open"}
    return {**base, **over}


# --- shaping -------------------------------------------------------------------
def test_items_from_transcript_have_store_shape_and_resolved_dates():
    items = sample_items()
    assert [i["id"] for i in items] == [1, 2, 3, 4, 5]
    by_task = {i["task"]: i for i in items}
    assert by_task["Rerun the cohort query with the fixed timezone"]["due_on"] == "2026-10-30"  # Friday after Mon Oct 26
    assert by_task["Book the room and send the invite"]["due_on"] == "2026-10-27"
    assert by_task["Add retry with backoff to the sync job"]["due_on"] is None
    assert all(i["status"] == "open" and i["evidence"] in SAMPLE for i in items)


def test_nice_date_and_decisions():
    assert nice_date("2026-10-30") == "Fri Oct 30" and nice_date(None) == ""
    assert decision_sentences(parse_transcript(SAMPLE)) == [
        "Okay, we decided to batch the sync into 500-record pages.", "Let's go with Tuesday."]


# --- CSV -----------------------------------------------------------------------
def test_csv_round_trips_with_quotes_commas_and_newlines():
    tricky = item(task='Ship "v2", then\nannounce', evidence="Ann: yes, I'll ship it.")
    out = to_csv(MEETING, [tricky])
    assert out.endswith("\r\n") and out.count("\r\n") == 2  # header + row; the newline stays inside a quoted cell
    rows = list(csv.reader(io.StringIO(out, newline="")))
    assert rows[0][:5] == ["meeting", "held_on", "team", "owner", "task"]
    assert rows[1][4] == 'Ship "v2", then\nannounce' and rows[1][8] == "Ann: yes, I'll ship it."


def test_csv_neutralizes_spreadsheet_formulas():
    out = to_csv(MEETING, [item(task="=HYPERLINK(\"http://x\")", owner="@Ann", evidence="+1 from me")])
    row = list(csv.reader(io.StringIO(out, newline="")))[1]
    assert row[3] == "'@Ann" and row[4].startswith("'=") and row[8] == "'+1 from me"


def test_csv_of_sample_has_every_item():
    rows = list(csv.reader(io.StringIO(to_csv(MEETING, sample_items()), newline="")))
    assert len(rows) == 6 and {r[3] for r in rows[1:]} == {"Marcus", "Dana", "Priya"}


# --- Slack ---------------------------------------------------------------------
def test_slack_groups_by_owner_and_escapes_markup():
    items = [item(1, owner="Ann", task="Fix <script> & stuff"), item(2, owner="Bo"), item(3, owner="Ann", status="done")]
    msg = slack_message(MEETING, items)
    sections = [b["text"]["text"] for b in msg["blocks"] if b["type"] == "section"]
    assert len(sections) == 2 and sections[0].startswith("*Ann*")
    assert "Fix &lt;script&gt; &amp; stuff" in sections[0] and "<script>" not in json.dumps(msg)
    assert "~Task number 3~" in sections[0]  # done items are struck through
    assert msg["blocks"][1]["elements"][0]["text"] == "Mon Oct 26 · team data · 3 items, 2 owners"


def test_slack_respects_block_kit_limits():
    long_title = {**MEETING, "title": "x" * 300}
    many = [item(n, task="word " * 200) for n in range(1, 40)]  # one owner, a very long section
    msg = slack_message(long_title, many)
    assert len(msg["blocks"][0]["text"]["text"]) == 150
    assert all(len(b["text"]["text"]) <= 3000 for b in msg["blocks"] if b["type"] == "section")
    owners = [item(n, owner=f"P{n}") for n in range(1, 100)]
    assert len(slack_message(MEETING, owners)["blocks"]) <= 50
    empty = slack_message(MEETING, [])
    assert "No action items" in empty["blocks"][2]["text"]["text"]


# --- Linear ----------------------------------------------------------------------
def test_linear_issue_bodies():
    bodies = linear_issues(MEETING, sample_items(), team_id="team-uuid")
    assert len(bodies) == 5 and all("issueCreate" in b["query"] for b in bodies)
    first = bodies[0]["variables"]["input"]
    assert first["teamId"] == "team-uuid" and first["dueDate"] == "2026-10-30"
    assert "> I'll rerun the cohort query" in first["description"] and "item #1" in first["description"]
    assert "dueDate" not in bodies[1]["variables"]["input"]  # unresolved due -> no date guessed
    assert len(linear_issues(MEETING, [item(task="t" * 400)])[0]["variables"]["input"]["title"]) == 255


# --- Jira -------------------------------------------------------------------------
def test_jira_bulk_bodies_are_chunked_at_50():
    many = [item(n) for n in range(1, 121)]
    bodies = jira_bulk(MEETING, many, project_key="OPS")
    assert [len(b["issueUpdates"]) for b in bodies] == [JIRA_BULK_LIMIT, JIRA_BULK_LIMIT, 20]
    assert jira_bulk(MEETING, []) == [{"issueUpdates": []}]


def test_jira_fields_use_adf_and_due_date():
    f = jira_bulk(MEETING, sample_items(), project_key="OPS")[0]["issueUpdates"][0]["fields"]
    assert f["project"] == {"key": "OPS"} and f["issuetype"] == {"name": "Task"} and f["labels"] == ["meetingmind"]
    assert f["duedate"] == "2026-10-30" and f["description"]["type"] == "doc" and f["description"]["version"] == 1
    assert f["description"]["content"][1]["type"] == "blockquote"


# --- email -------------------------------------------------------------------------
def test_followup_email_draft():
    items = sample_items()
    items[2]["status"] = "done"
    mail = followup_email(MEETING, items, decisions=["Let's go with Tuesday."], to="team@example.com")
    assert mail["subject"] == "Follow-ups from Weekly sync (Mon Oct 26)"
    body = mail["body"]
    assert body.index("\nMarcus\n") < body.index("\nDana\n") < body.index("\nPriya\n")
    assert "  - Rerun the cohort query with the fixed timezone (due Fri Oct 30)" in body
    assert "Already done:\n  - " in body and "Decisions:\n  - Let's go with Tuesday." in body
    url = urllib.parse.urlsplit(mail["mailto"])
    q = urllib.parse.parse_qs(url.query)
    assert url.scheme == "mailto" and url.path == "team@example.com"
    assert q["subject"] == [mail["subject"]] and q["body"] == [body]


def test_followup_email_with_nothing_open():
    mail = followup_email(MEETING, [item(status="done")])
    assert "no open action items" in mail["body"] and "Already done:" in mail["body"]


def test_unknown_format():
    with pytest.raises(ExportError):
        export("pdf", MEETING, [])


# --- sending -------------------------------------------------------------------------
class FakeHTTP:
    """Stands in for urllib.request.urlopen; records requests and replays canned responses."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, req, timeout):
        self.requests.append(req)
        status, body = self.responses.pop(0)
        if isinstance(status, Exception):
            raise status
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(body.encode()))
        resp = io.BytesIO(body.encode())
        resp.status = status
        return resp


def test_send_slack_posts_the_message():
    http = FakeHTTP((200, "ok"))
    msg = slack_message(MEETING, sample_items())
    url = "https://hooks.slack.com/services/T/B/secret"
    assert send("slack", msg, {"MEETINGMIND_SLACK_WEBHOOK_URL": url}, opener=http) == ["ok"]
    assert http.requests[0].full_url == url and json.loads(http.requests[0].data) == msg


def test_send_slack_errors_never_leak_the_webhook():
    url = "https://hooks.slack.com/services/T/B/secret"
    with pytest.raises(ExportError) as e:
        send("slack", {}, {"MEETINGMIND_SLACK_WEBHOOK_URL": url}, opener=FakeHTTP((404, "no_service")))
    assert "secret" not in str(e.value) and "404" in str(e.value)
    with pytest.raises(ExportError) as e:
        send("slack", {}, {"MEETINGMIND_SLACK_WEBHOOK_URL": url}, opener=FakeHTTP((urllib.error.URLError("x"), "")))
    assert "secret" not in str(e.value) and "hooks.slack.com" in str(e.value)
    with pytest.raises(ExportError, match="https"):
        send("slack", {}, {"MEETINGMIND_SLACK_WEBHOOK_URL": "http://hooks.slack.com/x"}, opener=FakeHTTP())
    with pytest.raises(ExportError, match="MEETINGMIND_SLACK_WEBHOOK_URL"):
        send("slack", {}, {}, opener=FakeHTTP())


def ok_linear(ident):
    return 200, json.dumps({"data": {"issueCreate": {"success": True, "issue": {"id": "x", "identifier": ident, "url": "u"}}}})


def test_send_linear_creates_one_issue_per_item():
    http = FakeHTTP(ok_linear("ENG-1"), ok_linear("ENG-2"))
    bodies = linear_issues(MEETING, sample_items()[:2], team_id="team-uuid")
    assert send("linear", bodies, {"LINEAR_API_KEY": "lin_api_k"}, opener=http) == ["ENG-1", "ENG-2"]
    assert http.requests[0].headers["Authorization"] == "lin_api_k"
    assert http.requests[0].full_url == "https://api.linear.app/graphql"


def test_send_linear_reports_partial_failure_and_needs_team():
    http = FakeHTTP(ok_linear("ENG-1"), (200, json.dumps({"data": {"issueCreate": None}, "errors": [{"message": "Entity not found: Team"}]})))
    bodies = linear_issues(MEETING, sample_items()[:3], team_id="team-uuid")
    with pytest.raises(ExportError, match="after 1 were created: Entity not found"):
        send("linear", bodies, {"LINEAR_API_KEY": "k"}, opener=http)
    with pytest.raises(ExportError, match="linear-team-id"):
        send("linear", linear_issues(MEETING, sample_items()), {"LINEAR_API_KEY": "k"}, opener=FakeHTTP())


def test_send_jira_bulk_with_basic_auth():
    http = FakeHTTP((201, json.dumps({"issues": [{"key": f"OPS-{n}"} for n in range(1, 51)], "errors": []})),
                    (201, json.dumps({"issues": [{"key": "OPS-51"}], "errors": []})))
    env = {"JIRA_BASE_URL": "https://acme.atlassian.net/", "JIRA_EMAIL": "me@acme.com", "JIRA_API_TOKEN": "tok"}
    keys = send("jira", jira_bulk(MEETING, [item(n) for n in range(1, 52)], "OPS"), env, opener=http)
    assert keys[0] == "OPS-1" and keys[-1] == "OPS-51" and len(http.requests) == 2
    req = http.requests[0]
    assert req.full_url == "https://acme.atlassian.net/rest/api/3/issue/bulk"
    assert req.headers["Authorization"] == "Basic " + base64.b64encode(b"me@acme.com:tok").decode()


def test_send_jira_surfaces_field_errors_without_the_token():
    body = {"issues": [], "errors": [{"status": 400, "elementErrors": {"errors": {"duedate": "Field 'duedate' cannot be set."}}}]}
    env = {"JIRA_BASE_URL": "https://acme.atlassian.net", "JIRA_EMAIL": "me@acme.com", "JIRA_API_TOKEN": "tok-secret"}
    with pytest.raises(ExportError) as e:
        send("jira", jira_bulk(MEETING, [item()], "OPS"), env, opener=FakeHTTP((400, json.dumps(body))))
    assert "duedate" in str(e.value) and "tok-secret" not in str(e.value)
    with pytest.raises(ExportError, match="JIRA_API_TOKEN"):
        send("jira", [], {"JIRA_BASE_URL": "https://a", "JIRA_EMAIL": "e"}, opener=FakeHTTP())


def test_email_and_csv_are_never_sent():
    for fmt in ("email", "csv"):
        with pytest.raises(ExportError, match="can't be sent"):
            send(fmt, {}, {}, opener=FakeHTTP())


# --- CLI -------------------------------------------------------------------------------
def test_cli_export_csv_and_email(capsys):
    assert main(["export", str(SAMPLE_PATH), "--format", "csv", "--held-on", "2026-10-26"]) == 0
    rows = list(csv.reader(io.StringIO(capsys.readouterr().out, newline="")))
    assert len(rows) == 6 and rows[1][0] == "Weekly sync"  # title from the file name
    assert main(["export", str(SAMPLE_PATH), "--format", "email", "--title", "Sync", "--held-on", "2026-10-26",
                 "--to", "a@b.co"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("To: a@b.co\nSubject: Follow-ups from Sync (Mon Oct 26)\n\nHi all,")


def test_cli_export_from_db_with_status_filter(tmp_path, capsys):
    db = tmp_path / "mm.db"
    store = Store(db)
    mid = store.save_meeting("Weekly sync", "2026-10-26", parse_transcript(SAMPLE), team="data")
    store.complete(store.items(mid)[0]["id"])
    store.db.close()
    assert main(["export", "--db", str(db), "--meeting", str(mid), "--format", "jira", "--jira-project", "OPS",
                 "--status", "open"]) == 0
    bodies = json.loads(capsys.readouterr().out)
    assert len(bodies[0]["issueUpdates"]) == 4
    assert main(["export", "--db", str(db), "--meeting", "99", "--format", "csv"]) == 2


def test_cli_send_rules(capsys, monkeypatch):
    monkeypatch.delenv("MEETINGMIND_SLACK_WEBHOOK_URL", raising=False)
    assert main(["export", str(SAMPLE_PATH), "--format", "slack", "--send"]) == 1
    assert "MEETINGMIND_SLACK_WEBHOOK_URL" in capsys.readouterr().err
    assert main(["export", str(SAMPLE_PATH), "--format", "email", "--send"]) == 2
    with pytest.raises(SystemExit):
        main(["export", "--format", "csv"])  # neither a transcript nor --db
