"""Carry-over for recurring meetings: still-open items from earlier meetings in the same series.

Meetings belong to a series through `meetings.series` (a slug of the title unless you set one).
Given a meeting, this module finds the previous meeting in that series and lists action items
from earlier meetings that are still open. Each item records how many later meetings it has
been carried through; three or more is flagged as stuck.

If a later meeting re-raises the same work, a token-overlap match links the new wording to the
original item so the open list does not count it twice.
"""

from __future__ import annotations

import json
import re
from importlib import resources

from .export import decision_sentences
from .store import Store
from .transcript import parse_transcript

STUCK_AFTER = 3
MATCH_THRESHOLD = 0.5
SAMPLE_SERIES = "weekly-product-sync"

_STOP = {
    "a", "an", "the", "to", "for", "of", "on", "in", "at", "by", "with", "and", "or", "our", "my",
    "your", "their", "this", "that", "these", "those", "it", "is", "are", "be", "will", "can",
    "could", "would", "please", "up", "out", "over", "all", "week", "today", "tomorrow",
}


def series_key(title: str, series: str | None = None) -> str:
    """Slug used to group meetings: explicit series if given, otherwise the title."""
    raw = (series if series is not None and str(series).strip() else title) or ""
    slug = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    return slug or "meeting"


def task_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {w.rstrip("s") if len(w) > 3 else w for w in words if w not in _STOP}


def token_overlap(a: str, b: str) -> float:
    """Jaccard overlap of content words. 1.0 means the two tasks use the same words."""
    ta, tb = task_tokens(a), task_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def load_sample(store: Store | None = None) -> Store:
    """Load the bundled fictional series and mark the items listed under `done` as done."""
    store = store or Store()
    data = json.loads(resources.files("meetingmind").joinpath("data/series_meetings.json").read_text(encoding="utf-8"))
    for m in data["meetings"]:
        mid = store.save_meeting(
            m["title"], m["held_on"], parse_transcript(m["transcript"]), team=m["team"], series=m.get("series")
        )
        items = store.items(mid)
        for i in m.get("done", []):
            store.update_item(items[i]["id"], status="done")
    return store


def series_meetings(store: Store, key: str) -> list[dict]:
    key = series_key(key)
    return store._rows(
        "SELECT id, title, held_on, team, series FROM meetings WHERE series = ? ORDER BY held_on, id",
        (key,),
    )


def _best_match(item: dict, candidates: list[dict]) -> dict | None:
    best, score = None, 0.0
    for cand in candidates:
        s = token_overlap(item["task"], cand["task"])
        if item.get("owner") and cand.get("owner") and item["owner"].lower() == cand["owner"].lower():
            s += 0.05
        if s > score:
            best, score = cand, s
    if best is None or token_overlap(item["task"], best["task"]) < MATCH_THRESHOLD:
        return None
    return best


def _open_items(store: Store, meeting_id: int) -> list[dict]:
    return store.items(meeting_id, status="open")


def _carried_count(meetings: list[dict], origin_id: int, as_of_id: int) -> int:
    ids = [m["id"] for m in meetings]
    try:
        return ids.index(as_of_id) - ids.index(origin_id)
    except ValueError:
        return 0


def _canonical_open(store: Store, meetings: list[dict]) -> tuple[list[dict], list[dict]]:
    """Walk the series in order. Later items that match an earlier open item are re-raises."""
    canonical: list[dict] = []
    reraised: list[dict] = []
    by_id = {m["id"]: m for m in meetings}
    for m in meetings:
        for item in _open_items(store, m["id"]):
            match = _best_match(item, canonical)
            if match is not None:
                match["reraised"] = True
                match.setdefault("reraised_as", []).append(
                    {"id": item["id"], "meeting_id": m["id"], "owner": item["owner"], "task": item["task"]}
                )
                reraised.append(
                    {
                        "id": item["id"],
                        "meeting_id": m["id"],
                        "owner": item["owner"],
                        "task": item["task"],
                        "matches_id": match["id"],
                        "overlap": round(token_overlap(item["task"], match["task"]), 3),
                    }
                )
                continue
            origin = by_id[item["meeting_id"]]
            canonical.append(
                {
                    "id": item["id"],
                    "meeting_id": item["meeting_id"],
                    "meeting": origin["title"],
                    "held_on": origin["held_on"],
                    "owner": item["owner"],
                    "task": item["task"],
                    "due": item["due"],
                    "due_on": item["due_on"],
                    "status": item["status"],
                    "reraised": False,
                    "reraised_as": [],
                }
            )
    return canonical, reraised


def _decorate(items: list[dict], meetings: list[dict], as_of_id: int) -> list[dict]:
    out = []
    for item in items:
        carried = _carried_count(meetings, item["meeting_id"], as_of_id)
        row = {**item, "carried": carried, "stuck": carried >= STUCK_AFTER}
        out.append(row)
    out.sort(key=lambda r: (-r["carried"], r["owner"], r["id"]))
    return out


def build_carryover(store: Store, series: str, meeting_id: int | None = None) -> dict:
    """Open items from earlier meetings in `series`, as of `meeting_id` (default: the latest)."""
    key = series_key(series)
    meetings = series_meetings(store, key)
    if not meetings:
        raise KeyError(key)
    if meeting_id is None:
        current = meetings[-1]
    else:
        current = next((m for m in meetings if m["id"] == meeting_id), None)
        if current is None:
            raise KeyError(f"meeting {meeting_id} is not in series {key}")
    idx = next(i for i, m in enumerate(meetings) if m["id"] == current["id"])
    previous = meetings[idx - 1] if idx else None
    earlier = meetings[:idx]
    canonical, _ = _canonical_open(store, earlier)
    carried = _decorate(canonical, meetings, current["id"])
    current_items = store.items(current["id"])
    current_reraised = []
    new_items = []
    open_carried = [c for c in carried]
    for item in current_items:
        match = _best_match(item, open_carried)
        if match is not None:
            match["reraised"] = True
            already = {r["id"] for r in match["reraised_as"]}
            if item["id"] not in already:
                match["reraised_as"].append(
                    {"id": item["id"], "meeting_id": current["id"], "owner": item["owner"], "task": item["task"]}
                )
            current_reraised.append(
                {
                    "id": item["id"],
                    "meeting_id": current["id"],
                    "owner": item["owner"],
                    "task": item["task"],
                    "status": item["status"],
                    "matches_id": match["id"],
                    "overlap": round(token_overlap(item["task"], match["task"]), 3),
                }
            )
        else:
            new_items.append(
                {
                    "id": item["id"],
                    "meeting_id": current["id"],
                    "owner": item["owner"],
                    "task": item["task"],
                    "due": item["due"],
                    "due_on": item["due_on"],
                    "status": item["status"],
                }
            )
    decisions = decision_sentences(store.utterances(previous["id"])) if previous else []
    return {
        "series": key,
        "meeting": current,
        "previous": previous,
        "meetings_in_series": len(meetings),
        "stuck_after": STUCK_AFTER,
        "carried": carried,
        "stuck": [c for c in carried if c["stuck"]],
        "reraised": current_reraised,
        "new_items": new_items,
        "decisions": decisions,
    }


def build_brief(store: Store, series: str, meeting_id: int | None = None) -> dict:
    """Pre-read for the next meeting after `meeting_id` (default: the latest in the series)."""
    key = series_key(series)
    meetings = series_meetings(store, key)
    if not meetings:
        raise KeyError(key)
    if meeting_id is None:
        last = meetings[-1]
    else:
        last = next((m for m in meetings if m["id"] == meeting_id), None)
        if last is None:
            raise KeyError(f"meeting {meeting_id} is not in series {key}")
    upto = [m for m in meetings if (m["held_on"], m["id"]) <= (last["held_on"], last["id"])]
    canonical, _ = _canonical_open(store, upto)
    # Carry count as of the last meeting: later meetings after the origin, including this one
    # only when the item came from an earlier meeting.
    open_items = _decorate(canonical, meetings, last["id"])
    by_owner: dict[str, list[dict]] = {}
    for item in open_items:
        by_owner.setdefault(item["owner"], []).append(item)
    owners = [{"owner": owner, "items": items} for owner, items in sorted(by_owner.items())]
    return {
        "series": key,
        "title": last["title"],
        "last_meeting": last,
        "next_meeting": last["title"],
        "open_by_owner": owners,
        "stuck": [i for i in open_items if i["stuck"]],
        "decisions": decision_sentences(store.utterances(last["id"])),
        "open": len(open_items),
        "stuck_after": STUCK_AFTER,
    }


def _due_bit(item: dict) -> str:
    if item.get("due_on"):
        return f"due {item['due_on']}"
    if item.get("due"):
        return f"due {item['due']}"
    return "no due date"


def _carry_bit(item: dict) -> str:
    n = item["carried"]
    if n <= 0:
        return "from last meeting"
    times = "once" if n == 1 else f"{n} times"
    stuck = ", stuck" if item.get("stuck") else ""
    reraised = ", re-raised" if item.get("reraised") else ""
    return f"carried {times}{stuck}{reraised}"


def render_text(report: dict) -> str:
    m, prev = report["meeting"], report["previous"]
    lines = [
        f"Carry-over · {report['series']}",
        f"Meeting: {m['title']} ({m['held_on']})"
        + (f" · previous: {prev['title']} ({prev['held_on']})" if prev else " · first meeting in the series"),
    ]
    if not report["carried"]:
        lines.append("No open items carried from earlier meetings.")
    else:
        lines += ["", "Carried over:"]
        for i in report["carried"]:
            lines.append(f"  {i['owner']}: {i['task']} ({_due_bit(i)}, {_carry_bit(i)}, from {i['held_on']})")
    if report["stuck"]:
        lines += ["", "Stuck (carried 3+ times):"]
        lines += [f"  {i['owner']}: {i['task']}" for i in report["stuck"]]
    if report["reraised"]:
        lines += ["", "Re-raised in this meeting (not counted twice):"]
        lines += [f"  {i['owner']}: {i['task']} -> item #{i['matches_id']}" for i in report["reraised"]]
    if report["decisions"]:
        lines += ["", "Decisions from last meeting:"]
        lines += [f"  - {d}" for d in report["decisions"]]
    return "\n".join(lines)


def render_brief_text(brief: dict) -> str:
    last = brief["last_meeting"]
    lines = [
        f"Since last time · {brief['title']}",
        f"Last meeting: {last['held_on']}",
        "",
        "Open carried items:",
    ]
    if not brief["open_by_owner"]:
        lines.append("  none")
    for group in brief["open_by_owner"]:
        lines.append(group["owner"])
        for i in group["items"]:
            lines.append(f"  - {i['task']} ({_due_bit(i)}, {_carry_bit(i)})")
    lines += ["", "Stuck:"]
    if brief["stuck"]:
        lines += [f"  - {i['owner']}: {i['task']} (carried {i['carried']} times)" for i in brief["stuck"]]
    else:
        lines.append("  none")
    lines += ["", "Decisions from the last meeting:"]
    if brief["decisions"]:
        lines += [f"  - {d}" for d in brief["decisions"]]
    else:
        lines.append("  none")
    return "\n".join(lines)


def render_brief_markdown(brief: dict) -> str:
    last = brief["last_meeting"]
    lines = [
        f"# Since last time · {brief['title']}",
        "",
        f"Last meeting: {last['held_on']}",
        "",
        "## Open carried items",
        "",
    ]
    if not brief["open_by_owner"]:
        lines.append("None.")
    for group in brief["open_by_owner"]:
        lines.append(f"**{group['owner']}**")
        for i in group["items"]:
            lines.append(f"- {i['task']} ({_due_bit(i)}, {_carry_bit(i)})")
        lines.append("")
    lines += ["## Stuck", ""]
    if brief["stuck"]:
        lines += [f"- {i['owner']}: {i['task']} (carried {i['carried']} times)" for i in brief["stuck"]]
    else:
        lines.append("None.")
    lines += ["", "## Decisions from the last meeting", ""]
    if brief["decisions"]:
        lines += [f"- {d}" for d in brief["decisions"]]
    else:
        lines.append("None.")
    return "\n".join(lines).rstrip() + "\n"
