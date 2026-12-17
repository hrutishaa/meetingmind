"""Pull issue status back from Linear and Jira, so an item closed there is closed here too.

The export ledger (store.exports) remembers which issue each action item became. Syncing
asks the tracker for the current state of exactly those keys and then applies a simple rule:

  open here, done there   -> mark the item done here
  done here, open there   -> left alone and reported (someone may have reopened the issue on
                             purpose; pass reopen=True / --reopen to match the tracker)
  key not found           -> reported, nothing changes (deleted, moved, or no access)

"Done" means Linear state type completed or canceled, or Jira status category "done", so
custom workflow names ("Shipped", "Won't do") work without configuration.

Fetching is read-only and uses the same env vars as `meetingmind export --send`. Like send(),
it takes an `opener` so tests replay canned responses and never touch the network.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.request

from .export import LINEAR_URL, ExportError, _need, _post

TARGETS = ("linear", "jira")
LINEAR_DONE_TYPES = ("completed", "canceled")
LINEAR_BATCH = 50   # issues per GraphQL query (aliases), well under Linear's complexity limit
JIRA_BATCH = 100    # Jira's bulkfetch accepts at most 100 keys per request


# --- request bodies (pure, so they can be previewed and tested) ----------------------
def linear_status_queries(keys: list[str]) -> list[dict]:
    """GraphQL bodies that read the state of each issue by identifier (ENG-12), 50 per query."""
    out = []
    for k in range(0, len(keys), LINEAR_BATCH):
        chunk = keys[k:k + LINEAR_BATCH]
        params = ", ".join(f"$k{n}: String!" for n in range(len(chunk)))
        fields = " ".join(f"i{n}: issue(id: $k{n}) {{ identifier state {{ name type }} }}" for n in range(len(chunk)))
        out.append({"query": f"query IssueStates({params}) {{ {fields} }}",
                    "variables": {f"k{n}": key for n, key in enumerate(chunk)}})
    return out


def jira_status_bodies(keys: list[str]) -> list[dict]:
    """Bodies for POST /rest/api/3/issue/bulkfetch asking only for the status field, 100 keys each."""
    return [{"issueIdsOrKeys": keys[k:k + JIRA_BATCH], "fields": ["status"]} for k in range(0, len(keys), JIRA_BATCH)]


# --- fetching -------------------------------------------------------------------------
def fetch_status(target: str, keys: list[str], env: dict | None = None, opener=urllib.request.urlopen,
                 timeout: float = 15.0) -> dict[str, dict]:
    """{key: {"state": "In Progress", "done": False}} for every key the tracker returned.

    Keys the tracker doesn't know (deleted, moved, no access) are simply missing from the result.
    """
    env = os.environ if env is None else env
    keys = list(dict.fromkeys(keys))  # unique, order kept
    if not keys:
        return {}
    found: dict[str, dict] = {}
    if target == "linear":
        (api_key,) = _need(env, "LINEAR_API_KEY")
        for body in linear_status_queries(keys):
            status, text = _post(LINEAR_URL, body, {"Authorization": api_key}, opener, timeout)
            try:
                data = json.loads(text)["data"]
            except (ValueError, KeyError, TypeError):
                data = None
            if status != 200 or not isinstance(data, dict):
                raise ExportError(f"Linear returned HTTP {status} while reading issue states")
            for issue in data.values():  # a missing issue comes back as null next to an error
                if issue and issue.get("state"):
                    st = issue["state"]
                    found[issue["identifier"]] = {"state": st.get("name") or st.get("type"),
                                                  "done": st.get("type") in LINEAR_DONE_TYPES}
        return found
    if target == "jira":
        base, email, token = _need(env, "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")
        if not base.startswith("https://"):
            raise ExportError("JIRA_BASE_URL must be an https URL, e.g. https://acme.atlassian.net")
        auth = base64.b64encode(f"{email}:{token}".encode()).decode()
        for body in jira_status_bodies(keys):
            status, text = _post(base.rstrip("/") + "/rest/api/3/issue/bulkfetch", body,
                                 {"Authorization": f"Basic {auth}", "Accept": "application/json"}, opener, timeout)
            try:
                data = json.loads(text) if text else {}
            except ValueError:
                data = {}
            if status != 200:
                raise ExportError(f"Jira returned HTTP {status} while reading issue states")
            for issue in data.get("issues", []):
                st = (issue.get("fields") or {}).get("status") or {}
                found[issue["key"]] = {"state": st.get("name", "?"),
                                       "done": (st.get("statusCategory") or {}).get("key") == "done"}
        return found
    raise ExportError(f"can't sync from '{target}'; only {', '.join(TARGETS)} have issues to read back")


# --- deciding what changes (pure; the demo page mirrors this and CI checks they agree) ----
def plan_sync(rows: list[dict], remote: dict[str, dict], reopen: bool = False) -> list[dict]:
    """rows: [{"item_id", "ref", "status"}] from the ledger. Returns one entry per row:
    {"item_id", "ref", "state", "change"} with change one of
    close (mark done here), reopen, differs (done here, open there), same, missing."""
    plan = []
    for r in rows:
        got = remote.get(r["ref"])
        if got is None:
            change, state = "missing", None
        elif got["done"] and r["status"] == "open":
            change, state = "close", got["state"]
        elif not got["done"] and r["status"] == "done":
            change, state = ("reopen" if reopen else "differs"), got["state"]
        else:
            change, state = "same", got["state"]
        plan.append({"item_id": r["item_id"], "ref": r["ref"], "state": state, "change": change})
    return plan


def sync_target(store, target: str, meeting_id: int | None = None, *, reopen: bool = False, dry_run: bool = False,
                env: dict | None = None, opener=urllib.request.urlopen) -> list[dict]:
    """Read the tracker state for every ledger entry of `target`, apply the plan, and return it.

    The tracker's state is saved on the ledger row either way, so GET /meetings/{id}/exports
    shows what Linear or Jira said at the last sync. dry_run changes nothing.
    """
    rows = store.ledger_rows(target, meeting_id)
    remote = fetch_status(target, [r["ref"] for r in rows], env, opener)
    plan = plan_sync(rows, remote, reopen)
    if not dry_run:
        for p, r in zip(plan, rows):
            if p["change"] == "close":
                store.update_item(p["item_id"], status="done")
            elif p["change"] == "reopen":
                store.update_item(p["item_id"], status="open")
            store.record_remote_state(p["item_id"], target, p["state"] or "not found")
    for p, r in zip(plan, rows):
        p.update(owner=r["owner"], task=r["task"], meeting_id=r["meeting_id"])
    return plan
