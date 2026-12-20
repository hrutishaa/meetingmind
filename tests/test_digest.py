import json
from datetime import date
from pathlib import Path

import pytest

from meetingmind.__main__ import main
from meetingmind.dashboard import SAMPLE_AS_OF, load_sample
from meetingmind.digest import (
    build_digest,
    render_email,
    render_markdown,
    render_slack,
    render_text,
    send_slack_digest,
)
from meetingmind.export import ExportError
from meetingmind.store import Store
from meetingmind.transcript import parse_transcript
from test_export import FakeHTTP


AS_OF = date(2026, 11, 13)


def _store_with(items):
    """One meeting with action items inserted directly so due_on/status can be set exactly."""
    st = Store()
    mid = st.save_meeting("Sync", "2026-11-09", parse_transcript("Ann: I'll keep the notes.\nBo: ok"), team="data")
    st.db.execute("DELETE FROM action_items")
    for owner, task, due_on, status in items:
        st.db.execute(
            "INSERT INTO action_items (meeting_id, owner, task, due, due_on, evidence, status) VALUES (?,?,?,?,?,?,?)",
            (mid, owner, task, due_on, due_on, f"{owner}: I'll {task}.", status),
        )
    st.db.commit()
    return st, mid


def test_sample_digest_buckets_and_owner_order():
    d = build_digest(load_sample(), as_of=SAMPLE_AS_OF)
    assert d["as_of"] == "2026-11-13" and d["window_days"] == 7
    assert d["team"] is None and d["owner"] is None
    s = d["summary"]
    assert (s["owners"], s["open_items"], s["overdue"], s["due_this_week"], s["upcoming"], s["unscheduled"]) == (
        5, 10, 3, 2, 0, 5)
    assert [o["owner"] for o in d["by_owner"]] == ["Bo", "Dana", "Marcus", "Ann", "Cara"]
    bo = d["by_owner"][0]
    assert (bo["open_items"], bo["overdue_count"], bo["unscheduled_count"]) == (3, 2, 1)
    assert [i["due_on"] for i in bo["overdue"]] == ["2026-11-06", "2026-11-12"]
    assert bo["overdue"][0]["days_delta"] == -7
    assert all(i["refs"] == [] for o in d["by_owner"] for b in ("overdue", "due_this_week", "upcoming", "unscheduled")
               for i in o[b])
    assert s["open_items"] == s["overdue"] + s["due_this_week"] + s["upcoming"] + s["unscheduled"]


def test_bucketing_edges_due_today_window_boundary_upcoming_unscheduled_and_done():
    st, _ = _store_with([
        ("Ann", "late task", "2026-11-12", "open"),
        ("Ann", "due today", "2026-11-13", "open"),
        ("Bo", "window end", "2026-11-20", "open"),
        ("Bo", "just after", "2026-11-21", "open"),
        ("Cara", "no date", None, "open"),
        ("Cara", "already done", "2026-11-01", "done"),
    ])
    d = build_digest(st, as_of=AS_OF, window_days=7)
    by = {o["owner"]: o for o in d["by_owner"]}
    assert [i["task"] for i in by["Ann"]["overdue"]] == ["late task"]
    assert by["Ann"]["overdue"][0]["days_delta"] == -1
    assert [i["task"] for i in by["Ann"]["due_this_week"]] == ["due today"]
    assert by["Ann"]["due_this_week"][0]["days_delta"] == 0
    assert [i["task"] for i in by["Bo"]["due_this_week"]] == ["window end"]
    assert by["Bo"]["due_this_week"][0]["days_delta"] == 7
    assert [i["task"] for i in by["Bo"]["upcoming"]] == ["just after"]
    assert by["Bo"]["upcoming"][0]["days_delta"] == 8
    assert [i["task"] for i in by["Cara"]["unscheduled"]] == ["no date"]
    assert by["Cara"]["unscheduled"][0]["days_delta"] is None
    assert d["summary"]["open_items"] == 5  # done item excluded
    assert all(i["task"] != "already done" for o in d["by_owner"] for b in
               ("overdue", "due_this_week", "upcoming", "unscheduled") for i in o[b])


def test_window_days_zero_only_today_is_due_this_week():
    st, _ = _store_with([
        ("Ann", "due today", "2026-11-13", "open"),
        ("Ann", "due tomorrow", "2026-11-14", "open"),
    ])
    d = build_digest(st, as_of=AS_OF, window_days=0)
    assert d["summary"]["due_this_week"] == 1 and d["summary"]["upcoming"] == 1
    with pytest.raises(ValueError, match="window_days"):
        build_digest(st, as_of=AS_OF, window_days=-1)


def test_team_and_owner_filters():
    web = build_digest(load_sample(), as_of=SAMPLE_AS_OF, team="web")
    assert web["team"] == "web"
    assert {o["owner"] for o in web["by_owner"]} == {"Ann", "Bo", "Cara"}
    assert web["summary"]["open_items"] == 6
    bo = build_digest(load_sample(), as_of=SAMPLE_AS_OF, owner="Bo")
    assert bo["owner"] == "Bo" and [o["owner"] for o in bo["by_owner"]] == ["Bo"]
    assert bo["summary"]["owners"] == 1 and bo["summary"]["overdue"] == 2
    empty = build_digest(load_sample(), as_of=SAMPLE_AS_OF, team="nobody")
    assert empty["summary"]["open_items"] == 0 and empty["by_owner"] == []
    assert "No open action items." in render_text(empty)


def test_exported_tracker_refs_are_ordered_by_target():
    st, mid = _store_with([("Ann", "ship it", "2026-11-12", "open")])
    item_id = st.items(mid)[0]["id"]
    st.record_export(item_id, "linear", "ENG-12")
    st.record_export(item_id, "jira", "OPS-7")
    st.record_export(item_id, "slack", "posted")
    item = build_digest(st, as_of=AS_OF)["by_owner"][0]["overdue"][0]
    assert item["refs"] == ["OPS-7", "ENG-12", "posted"]  # jira, linear, slack


def test_item_fields_include_meeting_context():
    d = build_digest(load_sample(), as_of=SAMPLE_AS_OF, owner="Dana")
    item = d["by_owner"][0]["overdue"][0]
    assert set(item) == {"id", "meeting_id", "meeting_title", "held_on", "team", "owner",
                         "task", "due", "due_on", "days_delta", "refs"}
    assert item["meeting_title"] == "Customer review" and item["team"] == "data"
    json.dumps(d)  # JSON-serializable


def test_renderers_cover_owners_and_escape_slack():
    st, mid = _store_with([("Ann", "Fix <script> & stuff", "2026-11-12", "open")])
    st.record_export(st.items(mid)[0]["id"], "linear", "ENG-1")
    d = build_digest(st, as_of=AS_OF)
    text = render_text(d)
    assert text.startswith("MeetingMind weekly digest as of 2026-11-13")
    assert "Ann · 1 open · 1 overdue" in text and "Fix <script> & stuff" in text
    assert "[ENG-1]" in text and "1d late" in text
    md = render_markdown(d)
    assert md.startswith("# Weekly digest as of 2026-11-13\n")
    assert "## Ann" in md and "### Overdue" in md and "`ENG-1`" in md
    slack = render_slack(d)
    blob = json.dumps(slack)
    assert slack["blocks"][0]["type"] == "header"
    assert "Fix &lt;script&gt; &amp; stuff" in blob and "<script>" not in blob
    assert "ENG-1" in blob and slack["text"].startswith("Weekly digest")
    mail = render_email(d, to="team@example.com")
    assert mail["to"] == "team@example.com"
    assert mail["subject"] == "Weekly digest as of Fri Nov 13 · 1 overdue"
    assert mail["body"] == md
    empty = render_slack(build_digest(Store(), as_of=AS_OF))
    assert "No open action items." in empty["blocks"][2]["text"]["text"]
    assert len(slack["blocks"]) <= 50


def test_slack_respects_section_limit():
    long_task = "word " * 800
    st, _ = _store_with([("Ann", long_task, "2026-11-12", "open")])
    msg = render_slack(build_digest(st, as_of=AS_OF))
    assert all(len(b["text"]["text"]) <= 3000 for b in msg["blocks"] if b["type"] == "section")


def test_send_slack_digest_posts_and_hides_the_webhook():
    http = FakeHTTP((200, "ok"))
    payload = render_slack(build_digest(load_sample(), as_of=SAMPLE_AS_OF))
    url = "https://hooks.slack.com/services/T/B/secret"
    assert send_slack_digest(payload, url, opener=http) == "ok"
    assert http.requests[0].full_url == url and json.loads(http.requests[0].data) == payload
    with pytest.raises(ExportError) as e:
        send_slack_digest(payload, url, opener=FakeHTTP((404, "no_service")))
    assert "secret" not in str(e.value) and "404" in str(e.value)
    with pytest.raises(ExportError, match="https"):
        send_slack_digest(payload, "http://hooks.slack.com/x", opener=FakeHTTP())
    with pytest.raises(ExportError, match="MEETINGMIND_SLACK_WEBHOOK_URL"):
        send_slack_digest(payload, "", opener=FakeHTTP())


def test_cli_sample_formats_and_filters(capsys):
    assert main(["digest", "--sample", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["as_of"] == "2026-11-13" and d["summary"]["overdue"] == 3
    assert main(["digest", "--sample", "--format", "text"]) == 0
    assert "MeetingMind weekly digest" in capsys.readouterr().out
    assert main(["digest", "--sample", "--format", "markdown", "--team", "web"]) == 0
    md = capsys.readouterr().out
    assert md.startswith("# Weekly digest") and "team web" in md
    assert main(["digest", "--sample", "--format", "slack"]) == 0
    slack = json.loads(capsys.readouterr().out)
    assert slack["blocks"][0]["type"] == "header"
    assert main(["digest", "--sample", "--format", "email", "--to", "a@b.co", "--owner", "Bo"]) == 0
    mail = capsys.readouterr().out
    assert mail.startswith("To: a@b.co\nSubject: Weekly digest as of Fri Nov 13")
    assert "## Bo" in mail and "## Dana" not in mail
    assert main(["digest", "--sample", "--as-of", "2026-11-01", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["overdue"] == 0


def test_cli_db_missing_and_window(capsys, tmp_path):
    assert main(["digest", "--db", str(tmp_path / "missing.db")]) == 2
    db = tmp_path / "mm.db"
    load_sample(Store(db)).db.close()
    assert main(["digest", "--db", str(db), "--as-of", "2026-11-13", "--window-days", "0", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["window_days"] == 0 and d["summary"]["due_this_week"] == 2  # both due on as_of
    assert main(["digest", "--sample", "--window-days", "-1"]) == 2
    assert "--window-days" in capsys.readouterr().err


def test_cli_fail_on_overdue_and_missing_webhook(capsys, monkeypatch):
    monkeypatch.delenv("MEETINGMIND_SLACK_WEBHOOK_URL", raising=False)
    assert main(["digest", "--sample", "--fail-on-overdue"]) == 1
    assert "overdue" in capsys.readouterr().err
    assert main(["digest", "--sample", "--as-of", "2026-11-01", "--fail-on-overdue"]) == 0
    capsys.readouterr()
    assert main(["digest", "--sample", "--send"]) == 2
    assert "MEETINGMIND_SLACK_WEBHOOK_URL" in capsys.readouterr().err


def test_cli_send_posts_when_webhook_is_set(monkeypatch, capsys):
    posted = {}

    def fake_send(payload, webhook_url, opener=None, timeout=15.0):
        posted["url"] = webhook_url
        posted["payload"] = payload
        return "ok"

    monkeypatch.setenv("MEETINGMIND_SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/x")
    monkeypatch.setattr("meetingmind.digest.send_slack_digest", fake_send)
    assert main(["digest", "--sample", "--format", "json", "--send"]) == 0
    assert posted["url"].startswith("https://") and posted["payload"]["blocks"]
    capsys.readouterr()


def test_api_digest():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from meetingmind.api import create_app

    app = create_app(":memory:")
    load_sample(app.state.store)
    client = TestClient(app)
    d = client.get("/digest", params={"as_of": "2026-11-13"}).json()
    assert d["summary"]["overdue"] == 3 and d["by_owner"][0]["owner"] == "Bo"
    web = client.get("/digest", params={"as_of": "2026-11-13", "team": "web"}).json()
    assert web["summary"]["open_items"] == 6
    text = client.get("/digest", params={"as_of": "2026-11-13", "format": "text"})
    assert text.status_code == 200 and text.headers["content-type"].startswith("text/plain")
    assert "MeetingMind weekly digest" in text.text
    md = client.get("/digest", params={"as_of": "2026-11-13", "format": "markdown"})
    assert md.headers["content-type"].startswith("text/markdown") and md.text.startswith("# Weekly digest")
    slack = client.get("/digest", params={"as_of": "2026-11-13", "format": "slack"}).json()
    assert slack["blocks"][0]["type"] == "header"
    mail = client.get("/digest", params={"as_of": "2026-11-13", "format": "email", "to": "a@b.co"}).json()
    assert mail["to"] == "a@b.co" and "overdue" in mail["subject"]
    assert client.get("/digest", params={"as_of": "nope"}).status_code == 422
    assert client.get("/digest", params={"window_days": -1}).status_code == 422
    assert client.get("/digest", params={"format": "pdf"}).status_code == 422
    assert "/digest" in client.get("/openapi.json").json()["paths"]


def test_live_demo_has_digest_panel():
    html = (Path(__file__).parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
    assert "Weekly digest per owner" in html and "function buildDigest" in html
