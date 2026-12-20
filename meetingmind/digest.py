"""Weekly digest of open and overdue action items, grouped by owner.

`build_digest` reads still-open items from the store, buckets each one against `as_of`
and `window_days`, and attaches any tracker keys already recorded in the export ledger.
Formatters turn that dict into plain text, Markdown, a Slack Block Kit payload, or an
email draft. Sending is a separate, explicit step (`send_slack_digest`) that posts to
an incoming webhook and never logs the URL.

Bucket rules (only `status = 'open'` items):
  due_on < as_of                         -> overdue
  as_of <= due_on <= as_of + window_days -> due_this_week
  due_on > as_of + window_days           -> upcoming
  due_on is None                         -> unscheduled
"""

from __future__ import annotations

import os
import urllib.request
from collections import defaultdict
from datetime import date, timedelta

from .export import SLACK_SECTION_LIMIT, ExportError, _post, _slack_escape, nice_date
from .store import Store

FORMATS = ("text", "markdown", "slack", "email", "json")
BUCKETS = ("overdue", "due_this_week", "upcoming", "unscheduled")
_BUCKET_LABEL = {
    "overdue": "Overdue",
    "due_this_week": "Due this week",
    "upcoming": "Upcoming",
    "unscheduled": "Unscheduled",
}


def _as_date(value: date | str | None) -> date:
    if value is None:
        return date.today()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _days_delta(due_on: str | None, as_of: date) -> int | None:
    if not due_on:
        return None
    return (date.fromisoformat(due_on) - as_of).days


def _bucket(due_on: str | None, as_of: date, window_end: date) -> str:
    if not due_on:
        return "unscheduled"
    d = date.fromisoformat(due_on)
    if d < as_of:
        return "overdue"
    if d <= window_end:
        return "due_this_week"
    return "upcoming"


def _item_sort(bucket: str):
    if bucket == "overdue":
        return lambda i: (i["days_delta"], i["id"])  # most overdue first
    if bucket == "unscheduled":
        return lambda i: (i["id"],)
    return lambda i: (i["due_on"], i["id"])


def _refs_by_item(store: Store) -> dict[int, list[str]]:
    rows = store._rows("SELECT item_id, target, ref FROM exports ORDER BY item_id, target")
    out: dict[int, list[str]] = defaultdict(list)
    for r in rows:
        out[r["item_id"]].append(r["ref"])
    return out


def build_digest(store: Store, *, as_of: date | str | None = None, team: str | None = None,
                 owner: str | None = None, window_days: int = 7) -> dict:
    """Open items grouped by owner and bucketed against `as_of`.

    `window_days` is the inclusive length of the "due this week" window (default 7).
    `team` and `owner` restrict the digest; None means everyone.
    """
    if window_days < 0:
        raise ValueError("window_days must be >= 0")
    as_of_d = _as_date(as_of)
    window_end = as_of_d + timedelta(days=window_days)
    params = {"team": team, "owner": owner}
    rows = store._rows(
        """SELECT a.id, a.meeting_id, m.title AS meeting_title, m.held_on, m.team,
                  a.owner, a.task, a.due, a.due_on
           FROM action_items a JOIN meetings m ON m.id = a.meeting_id
           WHERE a.status = 'open'
             AND (:team IS NULL OR m.team = :team)
             AND (:owner IS NULL OR a.owner = :owner)
           ORDER BY a.id""",
        params,
    )
    refs = _refs_by_item(store)
    grouped: dict[str, dict[str, list[dict]]] = {}
    totals = {b: 0 for b in BUCKETS}
    for r in rows:
        item = {
            "id": r["id"],
            "meeting_id": r["meeting_id"],
            "meeting_title": r["meeting_title"],
            "held_on": r["held_on"],
            "team": r["team"],
            "owner": r["owner"],
            "task": r["task"],
            "due": r["due"],
            "due_on": r["due_on"],
            "days_delta": _days_delta(r["due_on"], as_of_d),
            "refs": list(refs.get(r["id"], [])),
        }
        bucket = _bucket(r["due_on"], as_of_d, window_end)
        grouped.setdefault(r["owner"], {b: [] for b in BUCKETS})[bucket].append(item)
        totals[bucket] += 1

    by_owner = []
    for name, buckets in grouped.items():
        for b in BUCKETS:
            buckets[b].sort(key=_item_sort(b))
        open_items = sum(len(buckets[b]) for b in BUCKETS)
        by_owner.append({
            "owner": name,
            "open_items": open_items,
            "overdue_count": len(buckets["overdue"]),
            "due_this_week_count": len(buckets["due_this_week"]),
            "upcoming_count": len(buckets["upcoming"]),
            "unscheduled_count": len(buckets["unscheduled"]),
            "overdue": buckets["overdue"],
            "due_this_week": buckets["due_this_week"],
            "upcoming": buckets["upcoming"],
            "unscheduled": buckets["unscheduled"],
        })
    by_owner.sort(key=lambda o: (-o["overdue_count"], -o["due_this_week_count"], -o["open_items"], o["owner"]))

    return {
        "as_of": as_of_d.isoformat(),
        "window_days": window_days,
        "team": team,
        "owner": owner,
        "summary": {
            "owners": len(by_owner),
            "open_items": sum(totals.values()),
            "overdue": totals["overdue"],
            "due_this_week": totals["due_this_week"],
            "upcoming": totals["upcoming"],
            "unscheduled": totals["unscheduled"],
        },
        "by_owner": by_owner,
    }


def _scope_line(d: dict) -> str:
    bits = [f"as of {d['as_of']}", f"{d['window_days']}-day window"]
    bits.append(f"team {d['team']}" if d["team"] else "all teams")
    if d["owner"]:
        bits.append(f"owner {d['owner']}")
    return " · ".join(bits)


def _summary_line(d: dict) -> str:
    s = d["summary"]
    n = s["owners"]
    return (
        f"{n} owner{'' if n == 1 else 's'} · {s['open_items']} open · {s['overdue']} overdue · "
        f"{s['due_this_week']} due this week · {s['upcoming']} upcoming · {s['unscheduled']} unscheduled"
    )


def _due_note(item: dict) -> str:
    delta = item["days_delta"]
    if delta is None:
        return f"due {item['due']}" if item.get("due") else "no due date"
    if delta < 0:
        n = -delta
        return f"due {item['due_on']}, {n}d late"
    if delta == 0:
        return f"due {item['due_on']}, today"
    return f"due {item['due_on']}, in {delta}d"


def _ref_note(item: dict) -> str:
    return f" [{', '.join(item['refs'])}]" if item.get("refs") else ""


def _item_line(item: dict) -> str:
    return f"{item['task']} ({_due_note(item)}, {item['meeting_title']}){_ref_note(item)}"


def _owner_counts(o: dict) -> str:
    return (
        f"{o['open_items']} open · {o['overdue_count']} overdue · {o['due_this_week_count']} due this week · "
        f"{o['upcoming_count']} upcoming · {o['unscheduled_count']} unscheduled"
    )


def render_text(digest: dict) -> str:
    """Plain-text digest for a terminal, cron mail, or a CI log."""
    lines = [f"MeetingMind weekly digest {_scope_line(digest)}", _summary_line(digest)]
    if not digest["by_owner"]:
        lines += ["", "No open action items."]
        return "\n".join(lines)
    for o in digest["by_owner"]:
        lines += ["", f"{o['owner']} · {_owner_counts(o)}"]
        for b in BUCKETS:
            items = o[b]
            if not items:
                continue
            lines.append(f"  {_BUCKET_LABEL[b]}:")
            lines += [f"    {_item_line(i)}" for i in items]
    return "\n".join(lines)


def render_markdown(digest: dict) -> str:
    """Markdown digest suitable for email, Notion, or weekly notes."""
    lines = [
        f"# Weekly digest as of {digest['as_of']}",
        "",
        _scope_line(digest).replace("as of " + digest["as_of"] + " · ", ""),
        "",
        _summary_line(digest),
    ]
    if not digest["by_owner"]:
        lines += ["", "No open action items."]
        return "\n".join(lines) + "\n"
    for o in digest["by_owner"]:
        lines += ["", f"## {o['owner']}", "", _owner_counts(o)]
        for b in BUCKETS:
            items = o[b]
            if not items:
                continue
            lines += ["", f"### {_BUCKET_LABEL[b]}"]
            for i in items:
                due = _due_note(i)
                refs = f" `{', '.join(i['refs'])}`" if i.get("refs") else ""
                lines.append(f"- {i['task']} — {due} · {i['meeting_title']}{refs}")
    return "\n".join(lines) + "\n"


def render_slack(digest: dict) -> dict:
    """Slack Block Kit payload (`text` + `blocks`), one section per owner."""
    title = f"Weekly digest · as of {nice_date(digest['as_of'])}"
    scope = []
    scope.append(f"team {digest['team']}" if digest["team"] else "all teams")
    if digest["owner"]:
        scope.append(f"owner {digest['owner']}")
    scope.append(f"{digest['window_days']}-day window")
    blocks: list[dict] = [
        {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": _slack_escape(
            f"{' · '.join(scope)} · {_summary_line(digest)}")}]},
    ]
    if not digest["by_owner"]:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "No open action items."}})
    for o in digest["by_owner"][:45]:  # Slack allows 50 blocks per message
        lines = [f"*{_slack_escape(o['owner'])}* · {_slack_escape(_owner_counts(o))}"]
        for b in BUCKETS:
            items = o[b]
            if not items:
                continue
            lines.append(f"*{_BUCKET_LABEL[b]}*")
            for i in items:
                due = _due_note(i)
                refs = f" `{_slack_escape(', '.join(i['refs']))}`" if i.get("refs") else ""
                lines.append(
                    f"• {_slack_escape(i['task'])} · _{_slack_escape(due)}_ · "
                    f"{_slack_escape(i['meeting_title'])}{refs}"
                )
        text = "\n".join(lines)
        if len(text) > SLACK_SECTION_LIMIT:
            text = text[: SLACK_SECTION_LIMIT - 1] + "…"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                   "text": "Sent from MeetingMind · open items only, grouped by owner"}]})
    s = digest["summary"]
    fallback = f"{title} ({s['open_items']} open, {s['overdue']} overdue)"
    return {"text": fallback, "blocks": blocks}


def render_email(digest: dict, *, to: str = "") -> dict:
    """Digest email draft: you review it and send it yourself."""
    s = digest["summary"]
    subject = f"Weekly digest as of {nice_date(digest['as_of'])}"
    if s["overdue"]:
        subject += f" · {s['overdue']} overdue"
    if digest["team"]:
        subject += f" · {digest['team']}"
    body = render_markdown(digest)
    return {"to": to, "subject": subject, "body": body}


def render(fmt: str, digest: dict, *, to: str = ""):
    if fmt == "text":
        return render_text(digest)
    if fmt == "markdown":
        return render_markdown(digest)
    if fmt == "slack":
        return render_slack(digest)
    if fmt == "email":
        return render_email(digest, to=to)
    if fmt == "json":
        return digest
    raise ValueError(f"unknown format '{fmt}'; choose one of {', '.join(FORMATS)}")


def send_slack_digest(payload: dict, webhook_url: str, opener=urllib.request.urlopen,
                      timeout: float = 15.0) -> str:
    """POST a Slack digest payload to an incoming webhook. Returns 'ok'. Never logs the URL."""
    url = (webhook_url or "").strip()
    if not url:
        raise ExportError("set MEETINGMIND_SLACK_WEBHOOK_URL to send")
    if not url.startswith("https://"):
        raise ExportError("MEETINGMIND_SLACK_WEBHOOK_URL must be an https URL")
    status, text = _post(url, payload, {}, opener, timeout)
    if status != 200:
        raise ExportError(f"Slack returned HTTP {status}: {text[:200]}")
    return "ok"


def slack_webhook_from_env(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    return (env.get("MEETINGMIND_SLACK_WEBHOOK_URL") or "").strip()
