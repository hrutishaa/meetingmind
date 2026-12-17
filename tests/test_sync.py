import functools
import json
import sqlite3

import pytest

import meetingmind.sync as ms
from meetingmind.__main__ import main
from meetingmind.export import ExportError
from meetingmind.store import Store
from meetingmind.sync import fetch_status, jira_status_bodies, linear_status_queries, plan_sync, sync_target
from test_export import FakeHTTP
from test_ledger import db_with_sample

JIRA_ENV = {"JIRA_BASE_URL": "https://acme.atlassian.net", "JIRA_EMAIL": "me@acme.com", "JIRA_API_TOKEN": "tok"}
LINEAR_ENV = {"LINEAR_API_KEY": "lin_secret"}


def linear_reply(states: dict):
    """Canned Linear response for a query whose variables are k0..kN, in the same order as `states`."""
    data, errors = {}, []
    for n, (key, st) in enumerate(states.items()):
        if st is None:
            data[f"i{n}"] = None
            errors.append({"message": "Entity not found", "path": [f"i{n}"]})
        else:
            name, typ = st
            data[f"i{n}"] = {"identifier": key, "state": {"name": name, "type": typ}}
    body = {"data": data}
    if errors:
        body["errors"] = errors
    return 200, json.dumps(body)


def jira_issue(key, name, category):
    return {"key": key, "fields": {"status": {"name": name, "statusCategory": {"key": category}}}}


# --- request bodies -----------------------------------------------------------------
def test_linear_query_reads_state_by_identifier_in_batches_of_50():
    keys = [f"ENG-{n}" for n in range(1, 121)]
    bodies = linear_status_queries(keys)
    assert [len(b["variables"]) for b in bodies] == [50, 50, 20]
    first = bodies[0]
    assert first["variables"]["k0"] == "ENG-1" and first["variables"]["k49"] == "ENG-50"
    assert "i0: issue(id: $k0) { identifier state { name type } }" in first["query"]
    assert first["query"].startswith("query IssueStates($k0: String!, $k1: String!")
    assert "mutation" not in first["query"]  # reading only


def test_jira_bodies_ask_only_for_status_100_keys_each():
    bodies = jira_status_bodies([f"OPS-{n}" for n in range(1, 251)])
    assert [len(b["issueIdsOrKeys"]) for b in bodies] == [100, 100, 50]
    assert all(b["fields"] == ["status"] for b in bodies)


# --- fetching (fake HTTP, no network) ---------------------------------------------------
def test_fetch_linear_maps_state_types_and_skips_missing():
    http = FakeHTTP(linear_reply({"ENG-1": ("Done", "completed"), "ENG-2": ("In Review", "started"),
                                  "ENG-3": ("Won't do", "canceled"), "ENG-4": None}))
    got = fetch_status("linear", ["ENG-1", "ENG-2", "ENG-3", "ENG-4", "ENG-1"], LINEAR_ENV, opener=http)
    assert got == {"ENG-1": {"state": "Done", "done": True}, "ENG-2": {"state": "In Review", "done": False},
                   "ENG-3": {"state": "Won't do", "done": True}}
    req = http.requests[0]
    assert req.full_url == "https://api.linear.app/graphql" and req.get_header("Authorization") == "lin_secret"
    assert list(json.loads(req.data)["variables"].values()) == ["ENG-1", "ENG-2", "ENG-3", "ENG-4"]  # deduped


def test_fetch_jira_uses_status_category_so_custom_names_work():
    reply = {"issues": [jira_issue("OPS-1", "Shipped", "done"), jira_issue("OPS-2", "In Progress", "indeterminate")],
             "issueErrors": [{"issueIdsOrKeys": ["OPS-3"], "errorMessages": ["Issue does not exist"]}]}
    http = FakeHTTP((200, json.dumps(reply)))
    got = fetch_status("jira", ["OPS-1", "OPS-2", "OPS-3"], JIRA_ENV, opener=http)
    assert got == {"OPS-1": {"state": "Shipped", "done": True}, "OPS-2": {"state": "In Progress", "done": False}}
    req = http.requests[0]
    assert req.full_url == "https://acme.atlassian.net/rest/api/3/issue/bulkfetch"
    assert req.get_header("Authorization").startswith("Basic ")


def test_fetch_errors_never_leak_credentials():
    with pytest.raises(ExportError) as e:
        fetch_status("linear", ["ENG-1"], LINEAR_ENV, opener=FakeHTTP((401, '{"errors":[{"message":"auth"}]}')))
    assert "401" in str(e.value) and "lin_secret" not in str(e.value)
    with pytest.raises(ExportError) as e:
        fetch_status("jira", ["OPS-1"], JIRA_ENV, opener=FakeHTTP((403, "")))
    assert "403" in str(e.value) and "tok" not in str(e.value)
    with pytest.raises(ExportError, match="set LINEAR_API_KEY"):
        fetch_status("linear", ["ENG-1"], {}, opener=FakeHTTP())
    with pytest.raises(ExportError, match="https"):
        fetch_status("jira", ["OPS-1"], {**JIRA_ENV, "JIRA_BASE_URL": "http://acme"}, opener=FakeHTTP())
    with pytest.raises(ExportError, match="only linear, jira"):
        fetch_status("slack", ["posted"], {}, opener=FakeHTTP())
    assert fetch_status("linear", [], {}, opener=FakeHTTP()) == {}  # nothing to ask, no credentials needed


# --- the rule -----------------------------------------------------------------------
def test_plan_closes_open_items_but_never_silently_reopens():
    rows = [{"item_id": 1, "ref": "A", "status": "open"}, {"item_id": 2, "ref": "B", "status": "done"},
            {"item_id": 3, "ref": "C", "status": "open"}, {"item_id": 4, "ref": "D", "status": "open"}]
    remote = {"A": {"state": "Done", "done": True}, "B": {"state": "Todo", "done": False},
              "C": {"state": "Todo", "done": False}}
    assert [p["change"] for p in plan_sync(rows, remote)] == ["close", "differs", "same", "missing"]
    assert [p["change"] for p in plan_sync(rows, remote, reopen=True)] == ["close", "reopen", "same", "missing"]
    assert plan_sync(rows, remote)[3]["state"] is None


# --- end to end against the store ------------------------------------------------------
def sent_to_linear(store, mid):
    ids = [i["id"] for i in store.items(mid)]
    for n, i in enumerate(ids, 1):
        store.record_export(i, "linear", f"ENG-{n}")
    return ids


def test_sync_target_marks_done_and_records_tracker_state(tmp_path):
    _, store, mid = db_with_sample(tmp_path)
    ids = sent_to_linear(store, mid)
    store.complete(ids[4])
    http = FakeHTTP(linear_reply({"ENG-1": ("Done", "completed"), "ENG-2": ("Todo", "unstarted"),
                                  "ENG-3": ("Canceled", "canceled"), "ENG-4": None, "ENG-5": ("In Progress", "started")}))
    plan = sync_target(store, "linear", mid, env=LINEAR_ENV, opener=http)
    assert [p["change"] for p in plan] == ["close", "same", "close", "missing", "differs"]
    assert [i["status"] for i in store.items(mid)] == ["done", "open", "done", "open", "done"]
    ledger = {r["ref"]: r for r in store.exports(mid)}
    assert ledger["ENG-1"]["remote_state"] == "Done" and ledger["ENG-4"]["remote_state"] == "not found"
    assert ledger["ENG-1"]["synced_at"]
    store.record_export(ids[0], "linear", "ENG-99")  # re-sent as a new issue: old sync state no longer applies
    assert {r["ref"]: r for r in store.exports(mid)}["ENG-99"]["remote_state"] is None


def test_dry_run_changes_nothing(tmp_path):
    _, store, mid = db_with_sample(tmp_path)
    sent_to_linear(store, mid)
    http = FakeHTTP(linear_reply({f"ENG-{n}": ("Done", "completed") for n in range(1, 6)}))
    plan = sync_target(store, "linear", mid, dry_run=True, env=LINEAR_ENV, opener=http)
    assert [p["change"] for p in plan] == ["close"] * 5
    assert all(i["status"] == "open" for i in store.items(mid))
    assert all(r["remote_state"] is None for r in store.exports(mid))


def test_sync_columns_are_added_to_v07_databases(tmp_path):
    path = tmp_path / "v07.db"
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE exports (item_id INTEGER NOT NULL, target TEXT NOT NULL, ref TEXT NOT NULL,
                        exported_at TEXT NOT NULL DEFAULT 'x', PRIMARY KEY (item_id, target));""")
    db.close()
    Store(path)
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(exports)")}
    assert {"remote_state", "synced_at"} <= cols


# --- CLI ------------------------------------------------------------------------------
def use_fake(monkeypatch, http):
    monkeypatch.setattr(ms, "sync_target", functools.partial(sync_target, opener=http))


def test_cli_sync_pulls_jira_and_linear_and_updates_the_dashboard_numbers(tmp_path, monkeypatch, capsys):
    path, store, mid = db_with_sample(tmp_path)
    ids = [i["id"] for i in store.items(mid)]
    store.record_export(ids[0], "linear", "ENG-1")
    store.record_export(ids[1], "jira", "OPS-7")
    store.record_export(ids[2], "slack", "posted")  # Slack has no status to read back
    monkeypatch.setenv("LINEAR_API_KEY", "lin_k")
    for k, v in JIRA_ENV.items():
        monkeypatch.setenv(k, v)
    use_fake(monkeypatch, FakeHTTP(linear_reply({"ENG-1": ("Done", "completed")}),
                                   (200, json.dumps({"issues": [jira_issue("OPS-7", "Done", "done")]}))))
    assert main(["sync", "--db", path]) == 0
    out = capsys.readouterr().out
    assert "linear: 1 issue(s)" in out and "jira: 1 issue(s)" in out
    assert "ENG-1" in out and "marked done here" in out
    assert "2 item(s) marked done" in out
    assert Store(path).kpi("completion_rate_by_team") == [{"team": "data", "items": 5, "done_pct": 40.0}]


def test_cli_sync_dry_run_json_and_nothing_to_sync(tmp_path, monkeypatch, capsys):
    path, store, mid = db_with_sample(tmp_path)
    assert main(["sync", "--db", path]) == 0
    assert "nothing to sync" in capsys.readouterr().out
    sent_to_linear(store, mid)
    monkeypatch.setenv("LINEAR_API_KEY", "lin_k")
    use_fake(monkeypatch, FakeHTTP(linear_reply({f"ENG-{n}": ("Done", "completed") for n in range(1, 6)})))
    assert main(["sync", "--db", path, "--meeting", str(mid), "--dry-run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] and [p["change"] for p in report["targets"][0]["items"]] == ["close"] * 5
    assert all(i["status"] == "open" for i in Store(path).items(mid))


def test_cli_sync_failure_and_bad_args(tmp_path, monkeypatch, capsys):
    path, store, mid = db_with_sample(tmp_path)
    sent_to_linear(store, mid)
    monkeypatch.setenv("LINEAR_API_KEY", "lin_k")
    use_fake(monkeypatch, FakeHTTP((500, "boom")))
    assert main(["sync", "--db", path]) == 1
    assert "sync from linear failed: Linear returned HTTP 500" in capsys.readouterr().err
    assert main(["sync", "--db", str(tmp_path / "nope.db")]) == 2
    assert main(["sync", "--db", path, "--meeting", "999"]) == 2
