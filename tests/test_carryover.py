import json
import sqlite3
from importlib import resources
from pathlib import Path

import pytest

from meetingmind.__main__ import main
from meetingmind.carryover import (
    SAMPLE_SERIES,
    STUCK_AFTER,
    build_brief,
    build_carryover,
    load_sample,
    render_brief_markdown,
    render_brief_text,
    series_key,
    token_overlap,
)
from meetingmind.store import Store
from meetingmind.transcript import parse_transcript


def _save(store, title, held, text, series=None, done=()):
    mid = store.save_meeting(title, held, parse_transcript(text), series=series)
    items = store.items(mid)
    for i in done:
        store.update_item(items[i]["id"], status="done")
    return mid


def test_series_key_slugs_title_or_explicit_value():
    assert series_key("Weekly product sync") == "weekly-product-sync"
    assert series_key("Weekly product sync", "Standup A") == "standup-a"
    assert series_key("!!!") == "meeting"


def test_token_overlap_matches_reworded_tasks_and_ignores_unrelated_ones():
    assert token_overlap("Finish the onboarding checklist this week", "Finish the onboarding checklist") >= 0.5
    assert token_overlap("Send the customer a recap today", "Send the customer the checklist draft") < 0.5


def test_first_meeting_in_series_has_nothing_to_carry():
    st = Store()
    mid = _save(st, "Weekly product sync", "2026-11-16", "Dana: I'll finish the onboarding checklist by Friday.\nPriya: ok")
    report = build_carryover(st, "weekly-product-sync", meeting_id=mid)
    assert report["previous"] is None
    assert report["carried"] == report["stuck"] == report["reraised"] == []
    assert report["new_items"][0]["task"] == "Finish the onboarding checklist"
    brief = build_brief(st, "Weekly product sync", meeting_id=mid)
    assert brief["open"] == 1 and brief["stuck"] == []
    assert "from last meeting" in render_brief_text(brief)


def test_items_done_in_between_are_not_carried():
    st = Store()
    _save(st, "Weekly product sync", "2026-11-16",
          "Dana: I'll finish the onboarding checklist by Friday.\nMarcus: I'll add the retry dashboard by Wednesday.\nPriya: ok",
          done=(1,))
    mid = _save(st, "Weekly product sync", "2026-11-23", "Priya: Marcus, the dashboard shipped. Thanks.")
    report = build_carryover(st, "weekly-product-sync", meeting_id=mid)
    assert [i["task"] for i in report["carried"]] == ["Finish the onboarding checklist"]
    assert report["carried"][0]["carried"] == 1 and report["carried"][0]["stuck"] is False
    assert report["previous"]["held_on"] == "2026-11-16"


def test_reraised_items_are_not_double_counted():
    st = Store()
    _save(st, "Weekly product sync", "2026-11-16", "Dana: I'll finish the onboarding checklist by Friday.\nPriya: ok")
    mid = _save(st, "Weekly product sync", "2026-11-23",
                "Dana: I'll finish the onboarding checklist this week.\nPriya: I'll book the customer demo by Friday.")
    report = build_carryover(st, "weekly-product-sync", meeting_id=mid)
    assert len(report["carried"]) == 1
    assert report["carried"][0]["reraised"] is True
    assert report["reraised"][0]["matches_id"] == report["carried"][0]["id"]
    assert [i["task"] for i in report["new_items"]] == ["Book the customer demo"]
    brief = build_brief(st, "weekly-product-sync")
    tasks = [i["task"] for g in brief["open_by_owner"] for i in g["items"]]
    assert tasks.count("Finish the onboarding checklist") == 1
    assert "Book the customer demo" in tasks


def test_items_carried_three_times_are_stuck():
    report = build_carryover(load_sample(), SAMPLE_SERIES)
    stuck = {i["task"] for i in report["stuck"]}
    assert stuck == {"Finish the onboarding checklist", "Send the customer the checklist draft"}
    assert all(i["carried"] >= STUCK_AFTER for i in report["stuck"])
    notes = next(i for i in report["carried"] if i["task"] == "Write the release notes")
    assert notes["carried"] == 1 and notes["stuck"] is False
    assert {i["task"] for i in report["reraised"]} == {
        "Finish the onboarding checklist", "Write the release notes today"
    }
    assert [i["task"] for i in report["new_items"]] == ["Send the customer a recap today"]
    assert "Add the retry dashboard" not in {i["task"] for i in report["carried"]}
    assert "Book the customer demo" not in {i["task"] for i in report["carried"]}


def test_brief_groups_open_items_and_keeps_last_decisions():
    brief = build_brief(load_sample(), SAMPLE_SERIES)
    assert [g["owner"] for g in brief["open_by_owner"]] == ["Dana", "Marcus", "Priya"]
    assert brief["decisions"] == ["We decided to keep the checklist as the launch blocker."]
    text, md = render_brief_text(brief), render_brief_markdown(brief)
    assert "Since last time" in text and "Stuck:" in text
    assert md.startswith("# Since last time") and "## Decisions from the last meeting" in md
    assert "Finish the onboarding checklist" in text and "Finish the onboarding checklist" in md


def test_old_database_gets_series_from_the_title(tmp_path):
    path = tmp_path / "v08.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE meetings (id INTEGER PRIMARY KEY, title TEXT NOT NULL, held_on TEXT NOT NULL,
                               team TEXT NOT NULL DEFAULT 'default');
        CREATE TABLE utterances (id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, speaker TEXT NOT NULL,
                                 text TEXT NOT NULL, start_s REAL NOT NULL, end_s REAL NOT NULL);
        CREATE TABLE action_items (id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, owner TEXT NOT NULL,
                                   task TEXT NOT NULL, due TEXT, due_on TEXT, evidence TEXT NOT NULL,
                                   status TEXT NOT NULL DEFAULT 'open');
        CREATE TABLE exports (item_id INTEGER NOT NULL, target TEXT NOT NULL, ref TEXT NOT NULL,
                              exported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                              remote_state TEXT, synced_at TEXT, PRIMARY KEY (item_id, target));
        INSERT INTO meetings VALUES (1, 'Weekly product sync', '2026-11-16', 'product');
        INSERT INTO meetings VALUES (2, 'Weekly product sync', '2026-11-23', 'product');
        INSERT INTO utterances VALUES (1, 1, 'Dana', 'I will finish the onboarding checklist by Friday.', 0, 4);
        INSERT INTO utterances VALUES (2, 2, 'Priya', 'Thanks.', 0, 2);
        INSERT INTO action_items VALUES (1, 1, 'Dana', 'Finish the onboarding checklist', 'friday', '2026-11-20',
                                         'I will finish the onboarding checklist by Friday.', 'open');
    """)
    db.commit()
    db.close()
    st = Store(path)
    rows = st._rows("SELECT id, series FROM meetings ORDER BY id")
    assert [r["series"] for r in rows] == ["weekly-product-sync", "weekly-product-sync"]
    report = build_carryover(st, "Weekly product sync")
    assert report["previous"]["id"] == 1
    assert report["carried"][0]["task"] == "Finish the onboarding checklist"
    assert report["carried"][0]["carried"] == 1


def test_unknown_series_and_meeting_raise():
    st = load_sample()
    with pytest.raises(KeyError):
        build_carryover(st, "no-such-series")
    with pytest.raises(KeyError):
        build_carryover(st, SAMPLE_SERIES, meeting_id=99)


def test_cli_sample_json_and_brief(capsys, tmp_path):
    assert main(["carryover", "--sample", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["series"] == SAMPLE_SERIES and report["stuck"]
    assert main(["carryover", "--sample", "--brief"]) == 0
    assert "Since last time" in capsys.readouterr().out
    assert main(["carryover", "--sample", "--brief", "--markdown"]) == 0
    assert capsys.readouterr().out.startswith("# Since last time")
    assert main(["carryover", "--db", str(tmp_path / "missing.db"), "--series", "weekly-sync"]) == 2
    db = tmp_path / "mm.db"
    load_sample(Store(db))
    assert main(["carryover", "--db", str(db)]) == 2
    assert main(["carryover", "--db", str(db), "--series", SAMPLE_SERIES, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["meetings_in_series"] == 4
    assert main(["carryover", "--db", str(db), "--series", "nope"]) == 2


def test_api_carryover_and_brief_formats():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from meetingmind.api import create_app

    app = create_app(":memory:")
    load_sample(app.state.store)
    client = TestClient(app)
    r = client.get(f"/series/{SAMPLE_SERIES}/carryover")
    assert r.status_code == 200
    body = r.json()
    assert body["previous"]["held_on"] == "2026-11-30" and body["stuck"]
    brief = client.get(f"/series/{SAMPLE_SERIES}/carryover", params={"format": "brief"}).json()
    assert brief["open"] >= 3 and brief["decisions"]
    text = client.get(f"/series/{SAMPLE_SERIES}/carryover", params={"format": "text"})
    assert text.status_code == 200 and "Since last time" in text.text
    md = client.get(f"/series/{SAMPLE_SERIES}/carryover", params={"format": "markdown"})
    assert md.status_code == 200 and md.text.startswith("# Since last time")
    first = client.get(f"/series/{SAMPLE_SERIES}/carryover", params={"meeting": 1}).json()
    assert first["previous"] is None and first["carried"] == []
    assert client.get("/series/no-such/carryover").status_code == 404
    assert client.get(f"/series/{SAMPLE_SERIES}/carryover", params={"meeting": 99}).status_code == 404
    created = client.post("/meetings", json={
        "title": "Design review", "held_on": "2026-12-08", "team": "web", "series": "Design Review",
        "transcript": "Ann: I'll send the mockups tomorrow.\nBo: ok",
    })
    assert created.status_code == 201
    assert client.get("/series/design-review/carryover").json()["meeting"]["series"] == "design-review"


def test_live_demo_embeds_the_same_sample_series():
    html = (Path(__file__).parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
    embedded = json.loads(html.split("const SERIES = ", 1)[1].split(";\n", 1)[0])
    bundled = json.loads(resources.files("meetingmind").joinpath("data/series_meetings.json").read_text(encoding="utf-8"))
    assert embedded == bundled
    assert "Since last time" in html
