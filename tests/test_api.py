import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from meetingmind.api import create_app  # noqa: E402

SAMPLE = (Path(__file__).parent.parent / "samples" / "weekly_sync.txt").read_text()


@pytest.fixture()
def client():
    return TestClient(create_app(":memory:"))


def post_sample(client, **over):
    body = {"title": "Weekly sync", "held_on": "2026-10-26", "team": "data", "transcript": SAMPLE, **over}
    r = client.post("/meetings", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_health_and_openapi(client):
    assert client.get("/health").json()["status"] == "ok"
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/meetings", "/meetings/{meeting_id}/items", "/items/{item_id}"} <= set(paths)


def test_create_meeting_returns_items_and_stats(client):
    m = post_sample(client)
    assert m["id"] == 1 and m["held_on"] == "2026-10-26"
    assert len(m["action_items"]) == 5
    assert {i["owner"] for i in m["action_items"]} == {"Dana", "Marcus", "Priya"}
    assert all(i["status"] == "open" and i["evidence"] in SAMPLE for i in m["action_items"])
    assert m["stats"]


def test_items_filter_and_patch_flow(client):
    m = post_sample(client)
    item = m["action_items"][0]
    r = client.patch(f"/items/{item['id']}", json={"status": "done"})
    assert r.status_code == 200 and r.json()["status"] == "done"
    assert r.json()["owner"] == item["owner"]  # untouched fields stay put
    open_items = client.get(f"/meetings/{m['id']}/items", params={"status": "open"}).json()
    assert len(open_items) == 4
    r = client.patch(f"/items/{item['id']}", json={"owner": "Priya", "due": None})
    assert r.json()["owner"] == "Priya" and r.json()["due"] is None


def test_kpis_reflect_updates(client):
    m = post_sample(client)
    client.patch(f"/items/{m['action_items'][0]['id']}", json={"status": "done"})
    rates = client.get("/kpis/completion_rate_by_team").json()
    assert rates == [{"team": "data", "items": 5, "done_pct": 20.0}]
    assert "open_items_by_owner" in client.get("/kpis").json()
    assert client.get("/kpis/drop_table").status_code == 404


def test_list_meetings_by_team(client):
    post_sample(client)
    post_sample(client, title="Standup", team="web", transcript="Ann: I'll fix the login bug today.\nBo: ok")
    assert [m["title"] for m in client.get("/meetings").json()] == ["Weekly sync", "Standup"]
    web = client.get("/meetings", params={"team": "web"}).json()
    assert web == [{"id": 2, "title": "Standup", "held_on": "2026-10-26", "team": "web", "items": 1, "open_items": 1}]


def test_validation_and_404s(client):
    assert client.post("/meetings", json={"title": "x", "held_on": "not-a-date", "transcript": "A: hi"}).status_code == 422
    assert client.post("/meetings", json={"title": "x", "held_on": "2026-10-26", "transcript": "   "}).status_code == 422
    assert client.get("/meetings/99").status_code == 404
    assert client.get("/meetings/99/items").status_code == 404
    assert client.patch("/items/99", json={"status": "done"}).status_code == 404
    post_sample(client)
    assert client.patch("/items/1", json={"status": "archived"}).status_code == 422
    assert client.patch("/items/1", json={"owner": None}).status_code == 422


def test_store_update_item_rejects_unknown_columns():
    from meetingmind.store import Store

    with pytest.raises(ValueError):
        Store().update_item(1, evidence="x")


def test_export_csv_download(client):
    m = post_sample(client)
    r = client.get(f"/meetings/{m['id']}/export", params={"format": "csv"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert 'filename="meeting-1-action-items.csv"' in r.headers["content-disposition"]
    lines = r.text.split("\r\n")
    assert lines[0].startswith("meeting,held_on,team,owner") and len([x for x in lines if x]) == 6


def test_export_json_formats_and_status_filter(client):
    m = post_sample(client)
    first = m["action_items"][0]["id"]
    client.patch(f"/items/{first}", json={"status": "done"})
    slack = client.get(f"/meetings/{m['id']}/export", params={"format": "slack"}).json()
    assert slack["blocks"][0]["text"]["text"] == "Action items · Weekly sync" and "~" in json.dumps(slack)
    jira = client.get(f"/meetings/{m['id']}/export", params={"format": "jira", "jira_project": "OPS", "status": "open"}).json()
    assert len(jira[0]["issueUpdates"]) == 4 and jira[0]["issueUpdates"][0]["fields"]["project"] == {"key": "OPS"}
    linear = client.get(f"/meetings/{m['id']}/export", params={"format": "linear", "linear_team_id": "t1"}).json()
    assert len(linear) == 5 and linear[0]["variables"]["input"]["teamId"] == "t1"
    mail = client.get(f"/meetings/{m['id']}/export", params={"format": "email", "to": "team@example.com"}).json()
    assert mail["subject"] == "Follow-ups from Weekly sync (Mon Oct 26)" and "Already done:" in mail["body"]
    assert "Decisions:" in mail["body"] and mail["mailto"].startswith("mailto:team@example.com?subject=")


def test_export_validation(client):
    post_sample(client)
    assert client.get("/meetings/9/export", params={"format": "csv"}).status_code == 404
    assert client.get("/meetings/1/export", params={"format": "pdf"}).status_code == 422
    assert client.get("/meetings/1/export").status_code == 422
    assert client.get("/meetings/1/export", params={"format": "jira", "jira_project": "ops; drop"}).status_code == 422


def test_export_ledger_endpoints_and_only_new(client):
    m = post_sample(client)
    mid, first = m["id"], m["action_items"][0]
    assert client.get(f"/meetings/{mid}/exports").json() == []
    assert client.get("/meetings/999/exports").status_code == 404
    client.app.state.store.record_export(first["id"], "jira", "OPS-1")
    ledger = client.get(f"/meetings/{mid}/exports").json()
    assert [(r["item_id"], r["target"], r["ref"]) for r in ledger] == [(first["id"], "jira", "OPS-1")]
    new = client.get(f"/meetings/{mid}/export", params={"format": "jira", "only_new": "true"}).json()
    assert len(new[0]["issueUpdates"]) == 4
    assert first["task"] not in {u["fields"]["summary"] for u in new[0]["issueUpdates"]}
    full = client.get(f"/meetings/{mid}/export", params={"format": "jira"}).json()
    assert len(full[0]["issueUpdates"]) == 5


def test_export_ledger_shows_tracker_state_after_sync(client):
    m = post_sample(client)
    store, first = client.app.state.store, m["action_items"][0]
    store.record_export(first["id"], "linear", "ENG-1")
    row = client.get(f"/meetings/{m['id']}/exports").json()[0]
    assert row["remote_state"] is None and row["synced_at"] is None
    store.record_remote_state(first["id"], "linear", "In Review")
    row = client.get(f"/meetings/{m['id']}/exports").json()[0]
    assert row["remote_state"] == "In Review" and row["synced_at"]
