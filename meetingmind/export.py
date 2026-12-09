"""Export action items to the tools a team already uses: CSV, Slack, Linear, Jira,
plus a follow-up email draft for the meeting owner.

Every exporter is a pure function from (meeting, items) to the exact payload the
target expects, so you can preview it, test it, and paste it anywhere. Sending is a
separate, explicit step (`send`, used by `meetingmind export --send`) that reads
credentials from the environment and never logs them. The follow-up email is only
ever a draft: you review it and send it yourself.

meeting: {"title", "held_on" (YYYY-MM-DD), "team"}
items:   [{"id", "owner", "task", "due", "due_on", "evidence", "status"}]
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import date

from .actions import extract_action_items
from .analytics import DECISION_WORDS
from .dues import resolve_due
from .transcript import Utterance

FORMATS = ("csv", "slack", "linear", "jira", "email")
SENDABLE = ("slack", "linear", "jira")
LINEAR_URL = "https://api.linear.app/graphql"
JIRA_BULK_LIMIT = 50  # Jira Cloud accepts at most 50 issues per bulk request
SLACK_SECTION_LIMIT = 3000
_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_SENT = re.compile(r"(?<=[.!?])\s+")


class ExportError(RuntimeError):
    """Export or send failed. Messages never contain tokens or webhook URLs."""


# --- shared helpers -----------------------------------------------------------
def items_from_utterances(utterances: list[Utterance], held_on: str) -> list[dict]:
    """Action items for a transcript that isn't stored yet, in the same shape as the store's rows."""
    return [
        {
            "id": n,
            "owner": i.owner,
            "task": i.task,
            "due": i.due,
            "due_on": (d.isoformat() if (d := resolve_due(i.due, held_on)) else None),
            "evidence": i.evidence,
            "status": "open",
        }
        for n, i in enumerate(extract_action_items(utterances), 1)
    ]


def decision_sentences(utterances: list[Utterance]) -> list[str]:
    """Sentences where the group decided something ("we decided...", "let's go with...")."""
    out: list[str] = []
    for u in utterances:
        for s in _SENT.split(u.text):
            s = s.strip()
            if s and any(w in s.lower() for w in DECISION_WORDS) and s not in out:
                out.append(s)
    return out


def nice_date(iso: str | None) -> str:
    """2026-10-30 -> 'Fri Oct 30' (locale independent, so the demo can match it exactly)."""
    if not iso:
        return ""
    d = date.fromisoformat(iso)
    return f"{_DAYS[d.weekday()]} {_MONTHS[d.month - 1]} {d.day}"


def _due_text(item: dict) -> str:
    """'due Fri Oct 30' when the phrase resolved to a date, else the spoken phrase, else 'no due date'."""
    if item.get("due_on"):
        return f"due {nice_date(item['due_on'])}"
    return f"due {item['due']}" if item.get("due") else "no due date"


def _by_owner(items: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list[dict]] = {}
    for i in items:
        groups.setdefault(i["owner"], []).append(i)
    return list(groups.items())  # owners in order of their first item


def _source(meeting: dict, item: dict) -> str:
    return f"From {meeting['title']} ({meeting['held_on']}, team {meeting.get('team') or 'default'}) · MeetingMind item #{item['id']}"


# --- CSV ----------------------------------------------------------------------
CSV_HEADER = ["meeting", "held_on", "team", "owner", "task", "due", "due_on", "status", "evidence"]


def _cell(value) -> str:
    s = "" if value is None else str(value)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r"):
        s = "'" + s  # stop spreadsheet formula injection from transcript text
    if any(c in s for c in ',"\r\n'):
        s = '"' + s.replace('"', '""') + '"'
    return s


def to_csv(meeting: dict, items: list[dict]) -> str:
    """RFC 4180 CSV (CRLF line endings) that opens cleanly in Excel, Sheets and Notion imports."""
    rows = [CSV_HEADER] + [
        [meeting["title"], meeting["held_on"], meeting.get("team") or "default",
         i["owner"], i["task"], i.get("due"), i.get("due_on"), i.get("status", "open"), i["evidence"]]
        for i in items
    ]
    return "".join(",".join(_cell(v) for v in r) + "\r\n" for r in rows)


# --- Slack (incoming webhook, Block Kit) ---------------------------------------
def _slack_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_message(meeting: dict, items: list[dict]) -> dict:
    """One message per meeting, items grouped by owner. Post it to an incoming webhook as-is."""
    title = f"Action items · {meeting['title']}"
    owners = _by_owner(items)
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": _slack_escape(
            f"{nice_date(meeting['held_on'])} · team {meeting.get('team') or 'default'} · "
            f"{len(items)} item{'' if len(items) == 1 else 's'}, {len(owners)} owner{'' if len(owners) == 1 else 's'}")}]},
    ]
    for owner, its in owners[:45]:  # Slack allows 50 blocks per message
        lines = [f"*{_slack_escape(owner)}*"]
        for i in its:
            done = "~" if i.get("status") == "done" else ""
            lines.append(f"• {done}{_slack_escape(i['task'])}{done} · _{_slack_escape(_due_text(i))}_")
        text = "\n".join(lines)
        if len(text) > SLACK_SECTION_LIMIT:
            text = text[: SLACK_SECTION_LIMIT - 1] + "…"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
    if not items:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "No action items in this meeting."}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "Sent from MeetingMind · each item links back to the sentence it came from"}]})
    return {"text": f"{title} ({len(items)} items)", "blocks": blocks}


# --- Linear (GraphQL issueCreate) ----------------------------------------------
LINEAR_MUTATION = (
    "mutation IssueCreate($input: IssueCreateInput!) "
    "{ issueCreate(input: $input) { success issue { id identifier url } } }"
)


def linear_issues(meeting: dict, items: list[dict], team_id: str = "YOUR_LINEAR_TEAM_ID") -> list[dict]:
    """One GraphQL request body per item for Linear's issueCreate mutation."""
    out = []
    for i in items:
        desc = (f"**Owner:** {i['owner']}  \n**Due:** {_due_text(i).removeprefix('due ')}\n\n"
                f"> {i['evidence']}\n\n{_source(meeting, i)}")
        inp = {"teamId": team_id, "title": i["task"][:255], "description": desc}
        if i.get("due_on"):
            inp["dueDate"] = i["due_on"]
        out.append({"query": LINEAR_MUTATION, "variables": {"input": inp}})
    return out


# --- Jira Cloud (REST v3 bulk create) -------------------------------------------
def _adf_paragraph(text: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": text}]}


def jira_bulk(meeting: dict, items: list[dict], project_key: str = "PROJ", issue_type: str = "Task") -> list[dict]:
    """Bodies for POST /rest/api/3/issue/bulk, split into chunks of 50 issues."""
    updates = []
    for i in items:
        fields = {
            "project": {"key": project_key},
            "issuetype": {"name": issue_type},
            "summary": i["task"][:255],
            "description": {"type": "doc", "version": 1, "content": [
                _adf_paragraph(f"Owner: {i['owner']} · {_due_text(i)}"),
                {"type": "blockquote", "content": [_adf_paragraph(i["evidence"])]},
                _adf_paragraph(_source(meeting, i)),
            ]},
            "labels": ["meetingmind"],
        }
        if i.get("due_on"):
            fields["duedate"] = i["due_on"]
        updates.append({"fields": fields})
    return [{"issueUpdates": updates[k:k + JIRA_BULK_LIMIT]} for k in range(0, len(updates), JIRA_BULK_LIMIT)] or [{"issueUpdates": []}]


# --- follow-up email draft -------------------------------------------------------
def followup_email(meeting: dict, items: list[dict], decisions: list[str] | None = None, to: str = "") -> dict:
    """Draft recap email for the meeting owner: open items by owner, what's already done, decisions."""
    subject = f"Follow-ups from {meeting['title']} ({nice_date(meeting['held_on'])})"
    open_items = [i for i in items if i.get("status", "open") == "open"]
    done = [i for i in items if i.get("status") == "done"]
    lines = ["Hi all,", "", f"Thanks for joining {meeting['title']} on {nice_date(meeting['held_on'])}. "
             + ("Here are the action items we agreed on, by owner:" if open_items else "There are no open action items from it.")]
    for owner, its in _by_owner(open_items):
        lines += ["", owner] + [f"  - {i['task']} ({_due_text(i)})" for i in its]
    if done:
        lines += ["", "Already done:"] + [f"  - {i['owner']}: {i['task']}" for i in done]
    if decisions:
        lines += ["", "Decisions:"] + [f"  - {d}" for d in decisions]
    lines += ["", "If anything here is wrong or missing, reply and I'll update it.", "", "Thanks!"]
    body = "\n".join(lines) + "\n"
    q = urllib.parse.urlencode({"subject": subject, "body": body}, quote_via=urllib.parse.quote)
    return {"to": to, "subject": subject, "body": body, "mailto": f"mailto:{urllib.parse.quote(to, safe='@,')}?{q}"}


def export(fmt: str, meeting: dict, items: list[dict], *, decisions: list[str] | None = None,
           linear_team_id: str | None = None, jira_project: str | None = None, to: str = ""):
    if fmt == "csv":
        return to_csv(meeting, items)
    if fmt == "slack":
        return slack_message(meeting, items)
    if fmt == "linear":
        return linear_issues(meeting, items, linear_team_id or "YOUR_LINEAR_TEAM_ID")
    if fmt == "jira":
        return jira_bulk(meeting, items, jira_project or "PROJ")
    if fmt == "email":
        return followup_email(meeting, items, decisions, to)
    raise ExportError(f"unknown format '{fmt}'; choose one of {', '.join(FORMATS)}")


# --- sending (explicit, opt-in) ---------------------------------------------------
def _post(url: str, body: dict, headers: dict, opener, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers}, method="POST")
    try:
        with opener(req, timeout=timeout) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, (e.read().decode(errors="replace") if e.fp else "")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise ExportError(f"could not reach {urllib.parse.urlsplit(url).hostname}: {type(e).__name__}") from None


def _need(env, *names: str) -> list[str]:
    missing = [n for n in names if not env.get(n, "").strip()]
    if missing:
        raise ExportError(f"set {', '.join(missing)} to send")
    return [env[n].strip() for n in names]


def send(fmt: str, payload, env: dict | None = None, opener=urllib.request.urlopen, timeout: float = 15.0,
         on_created: Callable[[int, str], None] | None = None) -> list[str]:
    """Deliver a payload built by `export`. Returns created references (issue keys/URLs) or ['ok'].

    on_created(index, ref) runs as soon as each Linear/Jira issue exists (index = the item's
    position in the payload), so a caller can record progress even if a later request fails.

    slack   MEETINGMIND_SLACK_WEBHOOK_URL (https incoming webhook)
    linear  LINEAR_API_KEY
    jira    JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN
    """
    env = os.environ if env is None else env
    if fmt == "slack":
        (url,) = _need(env, "MEETINGMIND_SLACK_WEBHOOK_URL")
        if not url.startswith("https://"):
            raise ExportError("MEETINGMIND_SLACK_WEBHOOK_URL must be an https URL")
        status, text = _post(url, payload, {}, opener, timeout)
        if status != 200:
            raise ExportError(f"Slack returned HTTP {status}: {text[:200]}")
        return ["ok"]
    if fmt == "linear":
        (key,) = _need(env, "LINEAR_API_KEY")
        made = []
        for body in payload:
            if body["variables"]["input"]["teamId"] == "YOUR_LINEAR_TEAM_ID":
                raise ExportError("pass --linear-team-id (the team's UUID from Linear)")
            status, text = _post(LINEAR_URL, body, {"Authorization": key}, opener, timeout)
            try:
                data = json.loads(text)
                res = data["data"]["issueCreate"]
            except (ValueError, KeyError, TypeError):
                raise ExportError(f"Linear returned HTTP {status} after {len(made)} issue(s) were created") from None
            if status != 200 or not res or not res.get("success"):
                raise ExportError(f"Linear refused an issue after {len(made)} were created: "
                                  f"{(data.get('errors') or [{}])[0].get('message', 'unknown error')}")
            made.append(res["issue"]["identifier"])
            if on_created:
                on_created(len(made) - 1, made[-1])
        return made
    if fmt == "jira":
        base, email, token = _need(env, "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN")
        if not base.startswith("https://"):
            raise ExportError("JIRA_BASE_URL must be an https URL, e.g. https://acme.atlassian.net")
        auth = base64.b64encode(f"{email}:{token}".encode()).decode()
        made = []
        offset = 0
        for body in payload:
            n = len(body["issueUpdates"])
            offset += n
            if not n:
                continue
            status, text = _post(base.rstrip("/") + "/rest/api/3/issue/bulk", body,
                                 {"Authorization": f"Basic {auth}", "Accept": "application/json"}, opener, timeout)
            try:
                data = json.loads(text) if text else {}
            except ValueError:
                data = {}
            errors = data.get("errors") or []
            failed = {e.get("failedElementNumber") for e in errors}
            ok_idx = [k for k in range(n) if k not in failed]  # Jira lists created issues in request order
            for k, issue in zip(ok_idx, data.get("issues", [])):
                made.append(issue["key"])
                if on_created:
                    on_created(offset - n + k, issue["key"])
            if status not in (200, 201) or errors:
                ee = errors[0].get("elementErrors", {}) if errors else {}
                detail = ee.get("errorMessages") or ee.get("errors")
                raise ExportError(f"Jira returned HTTP {status} ({len(made)} created): {json.dumps(detail or data)[:300]}")
        return made
    raise ExportError(f"'{fmt}' can't be sent; only {', '.join(SENDABLE)} (the email is a draft you send yourself)")
