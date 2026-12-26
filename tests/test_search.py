import json
import sqlite3
from pathlib import Path

import pytest

from meetingmind.__main__ import main
from meetingmind.dashboard import load_sample
from meetingmind.search import fts_query, is_decision, search
from meetingmind.store import Store
from meetingmind.transcript import parse_transcript

SAMPLE = (Path(__file__).parent.parent / "samples" / "weekly_sync.txt").read_text()


def seeded():
    st = Store()
    st.save_meeting("Weekly sync", "2026-10-26", parse_transcript(SAMPLE), team="data")
    st.save_meeting("Standup", "2026-10-27", parse_transcript("Ann: I'll fix the login bug today.\nBo: ok"), team="web")
    return st


def test_fts_tables_and_triggers_stay_in_sync():
    st = seeded()
    names = {r[0] for r in st.db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')")}
    assert {"utterances_fts", "action_items_fts", "utterances_fts_ai", "action_items_fts_au"} <= names
    n_utt = st.db.execute("SELECT COUNT(*) FROM utterances").fetchone()[0]
    n_items = st.db.execute("SELECT COUNT(*) FROM action_items").fetchone()[0]
    assert st.db.execute("SELECT COUNT(*) FROM utterances_fts").fetchone()[0] == n_utt
    assert st.db.execute("SELECT COUNT(*) FROM action_items_fts").fetchone()[0] == n_items

    item = st.items(1)[0]
    st.update_item(item["id"], task="Rewrite the billing exporter")
    assert search(st, "billing exporter", kind="items")["hits"][0]["text"] == "Rewrite the billing exporter"
    body = st.db.execute("SELECT body FROM action_items_fts WHERE rowid = ?", (item["id"],)).fetchone()[0]
    assert "billing exporter" in body and item["task"] not in body

    with st.lock, st.db:
        st.db.execute("UPDATE utterances SET text = ? WHERE id = 1", ("Priya: unique-xyzzy token here.",))
    assert search(st, "xyzzy", kind="utterances")["total"] == 1
    with st.lock, st.db:
        st.db.execute("DELETE FROM utterances WHERE id = 1")
        st.db.execute("DELETE FROM action_items WHERE id = ?", (item["id"],))
    assert search(st, "xyzzy")["total"] == 0
    assert st.db.execute("SELECT COUNT(*) FROM utterances_fts").fetchone()[0] == n_utt - 1
    assert st.db.execute("SELECT COUNT(*) FROM action_items_fts").fetchone()[0] == n_items - 1


def test_migrate_backfills_database_created_without_fts(tmp_path):
    path = tmp_path / "pre_fts.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE meetings (id INTEGER PRIMARY KEY, title TEXT NOT NULL, held_on TEXT NOT NULL, team TEXT NOT NULL DEFAULT 'default');
        CREATE TABLE utterances (id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, speaker TEXT NOT NULL, text TEXT NOT NULL,
                                 start_s REAL NOT NULL, end_s REAL NOT NULL);
        CREATE TABLE action_items (id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL, owner TEXT NOT NULL, task TEXT NOT NULL,
                                   due TEXT, due_on TEXT, evidence TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open');
        CREATE TABLE exports (item_id INTEGER NOT NULL, target TEXT NOT NULL, ref TEXT NOT NULL,
                              exported_at TEXT NOT NULL DEFAULT '', remote_state TEXT, synced_at TEXT,
                              PRIMARY KEY (item_id, target));
        INSERT INTO meetings VALUES (1, 'Sync', '2026-11-09', 'data');
        INSERT INTO utterances VALUES (1, 1, 'Ann', 'We decided to ship the OAuth login.', 0, 4);
        INSERT INTO action_items VALUES (1, 1, 'Ann', 'Ship the OAuth login', NULL, NULL, 'I will ship the OAuth login.', 'open');
    """)
    db.commit()
    db.close()
    st = Store(path)
    hits = search(st, "OAuth")["hits"]
    assert {h["kind"] for h in hits} == {"decision", "item"}
    assert all("OAuth" in h["text"] or "oauth" in h["text"].lower() for h in hits)


def test_bm25_ranks_denser_match_first_and_breaks_ties_by_date_then_id():
    st = Store()
    st.save_meeting("Filler", "2026-09-01", parse_transcript("Ann: status is green across the board."), team="data")
    st.save_meeting("Old", "2026-10-01", parse_transcript("Ann: retry once."), team="data")
    st.save_meeting("New", "2026-11-01", parse_transcript("Ann: retry retry retry the job."), team="data")
    hits = search(st, "retry", kind="utterances")["hits"]
    assert [h["meeting_title"] for h in hits] == ["New", "Old"]
    assert hits[0]["score"] > hits[1]["score"]

    st = Store()
    st.save_meeting("A", "2026-11-02", parse_transcript("Ann: the widget landed."), team="data")
    st.save_meeting("B", "2026-11-03", parse_transcript("Bo: the widget landed."), team="data")
    tied = search(st, "widget", kind="utterances")["hits"]
    assert [h["held_on"] for h in tied] == ["2026-11-03", "2026-11-02"]


def test_query_sanitization_never_raises_and_empty_is_clean():
    st = seeded()
    nasty = [
        'foo:bar', 'foo-bar', '"unclosed', "AND OR NOT NEAR(retry, job)", "OAuth?",
        "retry*", "a OR", "*", "'; DROP TABLE meetings; --", "café", "   ", "",
        "what did we decide about pricing?",
    ]
    for q in nasty:
        result = search(st, q)
        assert result["query"] == q and isinstance(result["hits"], list)
    assert search(st, "   ") == {"query": "   ", "total": 0, "hits": []}
    assert fts_query("") is None and fts_query("AND OR NOT") is None
    assert search(st, "retry")["total"] >= 1
    # unicode letters are searchable
    st.save_meeting("Intl", "2026-11-04", parse_transcript("Ann: the café menu is ready."), team="web")
    assert search(st, "café", kind="utterances")["hits"][0]["text"].startswith("the café")


def test_snippet_escapes_html_and_marks_matches():
    st = Store()
    st.save_meeting("X", "2026-11-01", parse_transcript("Ann: We decided to ship <script>alert(1)</script> retry."))
    hit = search(st, "retry")["hits"][0]
    assert "<script>" not in hit["snippet"]
    assert "&lt;script&gt;" in hit["snippet"]
    assert "<mark>retry</mark>" in hit["snippet"]


def test_kind_speaker_team_date_and_status_filters():
    st = load_sample()
    decided = search(st, "decided", kind="decisions")["hits"]
    assert decided and all(h["kind"] == "decision" and is_decision(h["text"]) for h in decided)
    utt = search(st, "decided", kind="utterances")["hits"]
    assert utt and all(h["kind"] == "utterance" for h in utt)
    items = search(st, "invoice", kind="items")["hits"]
    assert items and all(h["kind"] == "item" and "item_id" in h and "status" in h for h in items)
    mixed = search(st, "export", kind="all")["hits"]
    assert {h["kind"] for h in mixed} <= {"utterance", "item", "decision"}
    assert any(h["kind"] == "item" for h in mixed) and any(h["kind"] in ("utterance", "decision") for h in mixed)

    dana = search(st, "export", speaker="dana")["hits"]
    assert dana and all(h["speaker"].lower() == "dana" for h in dana)
    web = search(st, "invoice", team="web")["hits"]
    assert web and all(h["team"] == "web" for h in web)
    late = search(st, "export", since="2026-11-05")["hits"]
    assert late and all(h["held_on"] >= "2026-11-05" for h in late)
    early = search(st, "retry", until="2026-10-26")["hits"]
    assert early and all(h["held_on"] <= "2026-10-26" for h in early)
    opened = search(st, "export", kind="items", status="open")["hits"]
    assert opened and all(h["status"] == "open" for h in opened)
    done = search(st, "retry", kind="items", status="done")["hits"]
    assert done and all(h["status"] == "done" for h in done)
    assert search(st, "export", limit=1)["hits"] == search(st, "export", limit=1)["hits"][:1]
    assert len(search(st, "export", limit=1)["hits"]) == 1
    assert search(st, "export", limit=1000)["total"] == search(st, "export", limit=100)["total"]


def test_hit_shape_includes_kind_metadata():
    st = seeded()
    u = search(st, "cohort", kind="utterances")["hits"][0]
    assert {"kind", "meeting_id", "meeting_title", "held_on", "team", "speaker", "text", "snippet", "score",
            "start_s", "end_s"} <= set(u)
    d = search(st, "batch", kind="decisions")["hits"][0]
    assert d["kind"] == "decision" and "start_s" in d
    i = search(st, "cohort", kind="items")["hits"][0]
    assert {"item_id", "due", "due_on", "status", "owner"} <= set(i)


def test_cli_search_sample_db_and_json(capsys, tmp_path):
    assert main(["search", "weekly export", "--sample", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["query"] == "weekly export" and data["total"] >= 1
    assert data["hits"][0]["snippet"]
    assert main(["search", "invoice", "--sample", "--kind", "items", "--team", "web"]) == 0
    out = capsys.readouterr().out
    assert "invoice" in out.lower() and "web" in out
    assert main(["search", "retry", "--sample", "--json", "--speaker", "Marcus"]) == 0
    marcus = json.loads(capsys.readouterr().out)
    assert marcus["hits"] and all(h["speaker"] == "Marcus" for h in marcus["hits"])

    path = tmp_path / "mm.db"
    st = Store(path)
    st.save_meeting("Weekly sync", "2026-10-26", parse_transcript(SAMPLE), team="data")
    assert main(["search", "backoff", "--db", str(path), "--json"]) == 0
    db_hits = json.loads(capsys.readouterr().out)
    assert db_hits["total"] >= 1
    assert main(["search", "backoff", "--db", str(tmp_path / "missing.db")]) == 2
    assert main(["search", "   ", "--sample"]) == 0
    assert "No query" in capsys.readouterr().out


def test_api_search_and_validation():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from meetingmind.api import create_app

    app = create_app(":memory:")
    load_sample(app.state.store)
    client = TestClient(app)
    r = client.get("/search", params={"q": "weekly export"})
    assert r.status_code == 200
    body = r.json()
    assert body["query"] == "weekly export" and body["total"] == len(body["hits"]) >= 1
    assert client.get("/search", params={"q": "invoice", "kind": "items", "team": "web"}).json()["hits"]
    assert client.get("/search", params={"q": "retry", "kind": "items", "status": "done"}).json()["hits"]
    assert client.get("/search").status_code == 422
    assert client.get("/search", params={"q": ""}).status_code == 422
    assert client.get("/search", params={"q": "   "}).status_code == 422
    assert client.get("/search", params={"q": "export", "kind": "nope"}).status_code == 422
    assert client.get("/search", params={"q": "export", "limit": 0}).status_code == 422
    assert client.get("/search", params={"q": "export", "limit": 101}).status_code == 422
    assert client.get("/search", params={"q": "export", "since": "not-a-date"}).status_code == 422
    assert client.get("/search", params={"q": "export", "status": "archived"}).status_code == 422
    nasty = client.get("/search", params={"q": 'foo:bar "unclosed AND'})
    assert nasty.status_code == 200 and nasty.json()["hits"] == []
