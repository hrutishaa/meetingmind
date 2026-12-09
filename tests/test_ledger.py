import functools
import json
import sqlite3

import pytest

import meetingmind.export as mx
from meetingmind.__main__ import main
from meetingmind.export import ExportError, jira_bulk, send
from meetingmind.store import Store
from meetingmind.transcript import parse_transcript
from test_export import SAMPLE, FakeHTTP, item, ok_linear, MEETING


def db_with_sample(tmp_path):
    path = tmp_path / "mm.db"
    store = Store(path)
    mid = store.save_meeting("Weekly sync", "2026-10-26", parse_transcript(SAMPLE), team="data")
    return str(path), store, mid


def use_fake_http(monkeypatch, http):
    monkeypatch.setattr(mx, "send", functools.partial(send, opener=http))


# --- store ledger -------------------------------------------------------------------
def test_ledger_records_and_lists_per_target(tmp_path):
    _, store, mid = db_with_sample(tmp_path)
    ids = [i["id"] for i in store.items(mid)]
    store.record_export(ids[0], "linear", "ENG-1")
    store.record_export(ids[0], "jira", "OPS-7")
    store.record_export(ids[0], "linear", "ENG-9")  # re-recording updates, never duplicates
    assert store.exported_refs(mid, "linear") == {ids[0]: "ENG-9"}
    assert store.exported_refs(mid, "jira") == {ids[0]: "OPS-7"}
    assert store.exported_refs(mid, "slack") == {}
    rows = store.exports(mid)
    assert len(rows) == 2 and {r["target"] for r in rows} == {"linear", "jira"}
    with pytest.raises(sqlite3.IntegrityError):
        store.record_export(ids[0], "email", "x")  # email is a draft, never "sent"


def test_ledger_table_is_added_to_older_databases(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE meetings (id INTEGER PRIMARY KEY, title TEXT NOT NULL, held_on TEXT NOT NULL,
                        team TEXT NOT NULL DEFAULT 'default');
                        CREATE TABLE action_items (id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, owner TEXT NOT NULL,
                        task TEXT NOT NULL, due TEXT, due_on TEXT, evidence TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open');""")
    db.close()
    assert Store(path).exported_refs(1, "jira") == {}


# --- send progress callback -------------------------------------------------------
def test_jira_callback_maps_keys_to_items_around_failures():
    body = {"issues": [{"key": "OPS-1"}, {"key": "OPS-2"}],
            "errors": [{"status": 400, "failedElementNumber": 1, "elementErrors": {"errors": {"summary": "bad"}}}]}
    env = {"JIRA_BASE_URL": "https://acme.atlassian.net", "JIRA_EMAIL": "me@acme.com", "JIRA_API_TOKEN": "tok"}
    seen = []
    with pytest.raises(ExportError):
        send("jira", jira_bulk(MEETING, [item(n) for n in range(1, 4)], "OPS"), env,
             opener=FakeHTTP((400, json.dumps(body))), on_created=lambda i, ref: seen.append((i, ref)))
    assert seen == [(0, "OPS-1"), (2, "OPS-2")]  # element 1 failed, so OPS-2 belongs to the third item


# --- CLI: re-sending never duplicates ------------------------------------------------
def test_cli_linear_resend_skips_items_already_created(tmp_path, monkeypatch, capsys):
    path, store, mid = db_with_sample(tmp_path)
    monkeypatch.setenv("LINEAR_API_KEY", "lin_k")
    args = ["export", "--db", path, "--meeting", str(mid), "--format", "linear", "--linear-team-id", "t", "--send"]
    first = FakeHTTP(*[ok_linear(f"ENG-{n}") for n in range(1, 6)])
    use_fake_http(monkeypatch, first)
    assert main(args) == 0 and len(first.requests) == 5
    assert "ENG-1, ENG-2, ENG-3, ENG-4, ENG-5" in capsys.readouterr().out
    second = FakeHTTP()
    use_fake_http(monkeypatch, second)
    assert main(args) == 0 and second.requests == []
    out = capsys.readouterr()
    assert "nothing new to send to linear" in out.out and "skipping 5 item(s)" in out.err
    assert len(Store(path).exports(mid)) == 5


def test_cli_partial_failure_then_retry_sends_only_the_rest(tmp_path, monkeypatch, capsys):
    path, store, mid = db_with_sample(tmp_path)
    monkeypatch.setenv("LINEAR_API_KEY", "lin_k")
    args = ["export", "--db", path, "--meeting", str(mid), "--format", "linear", "--linear-team-id", "t", "--send"]
    flaky = FakeHTTP(ok_linear("ENG-1"), ok_linear("ENG-2"),
                     (200, json.dumps({"data": {"issueCreate": None}, "errors": [{"message": "rate limited"}]})))
    use_fake_http(monkeypatch, flaky)
    assert main(args) == 1
    assert "2 item(s) were created and recorded" in capsys.readouterr().err
    retry = FakeHTTP(*[ok_linear(f"ENG-{n}") for n in range(3, 6)])
    use_fake_http(monkeypatch, retry)
    assert main(args) == 0 and len(retry.requests) == 3
    titles = [json.loads(r.data)["variables"]["input"]["title"] for r in retry.requests]
    first_two = {i["task"] for i in store.items(mid)[:2]}
    assert not first_two & set(titles)
    assert sorted(Store(path).exported_refs(mid, "linear").values()) == [f"ENG-{n}" for n in range(1, 6)]


def test_cli_slack_new_items_only_and_resend_flag(tmp_path, monkeypatch, capsys):
    path, store, mid = db_with_sample(tmp_path)
    monkeypatch.setenv("MEETINGMIND_SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/x")
    store.record_export(store.items(mid)[0]["id"], "slack", "posted")
    http = FakeHTTP((200, "ok"))
    use_fake_http(monkeypatch, http)
    assert main(["export", "--db", path, "--meeting", str(mid), "--format", "slack", "--send"]) == 0
    assert "4 items" in json.loads(http.requests[0].data)["text"]
    again = FakeHTTP((200, "ok"))
    use_fake_http(monkeypatch, again)
    assert main(["export", "--db", path, "--meeting", str(mid), "--format", "slack", "--send", "--resend"]) == 0
    assert "5 items" in json.loads(again.requests[0].data)["text"]

