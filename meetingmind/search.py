"""Cross-meeting full-text search over utterances, action items, and decisions.

Ranking uses SQLite FTS5 BM25 (stdlib sqlite3, no extra dependencies). User queries
are tokenized and quoted before MATCH so punctuation and FTS operators cannot raise
or inject. Decision hits reuse `analytics.DECISION_WORDS`, the same phrases the
single-meeting report counts.
"""

from __future__ import annotations

import html
import re
from datetime import date

from .analytics import DECISION_WORDS
from .store import Store

KINDS = ("all", "utterances", "items", "decisions")
STATUSES = ("open", "done")
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
_PHRASE = re.compile(r'"([^"]*)"')
_OPERATORS = {"and", "or", "not", "near"}
_STOP = {
    "a", "an", "the", "what", "did", "do", "does", "we", "our", "about", "of", "to",
    "in", "on", "for", "is", "are", "was", "were", "be", "been", "any", "all",
    "mention", "mentions", "mentioned", "please", "me", "my",
}
_MARK_L, _MARK_R = "\x02", "\x03"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_decision(text: str) -> bool:
    """True when the utterance contains a decision phrase from the analytics report."""
    low = text.lower()
    return any(w in low for w in DECISION_WORDS)


def tokenize(query: str) -> list[str]:
    """Unicode word tokens, lowercased, used by MATCH sanitizing and snippet highlights."""
    return [t.lower() for t in _TOKEN.findall(query or "")]


def fts_query(query: str) -> str | None:
    """Turn a user query into a safe FTS5 MATCH string, or None if nothing searchable remains.

    Quoted spans stay phrases. Remaining words are quoted so AND/OR/NOT/NEAR, colons,
    hyphens and unmatched quotes are treated as text. Stopwords are dropped when any
    content token is left, so a question like "what did we decide about export?" still
    searches for decide + export.
    """
    if not query or not str(query).strip():
        return None
    raw = str(query)
    phrases: list[str] = []

    def grab(m: re.Match) -> str:
        inner = " ".join(tokenize(m.group(1)))
        if inner:
            phrases.append(f'"{inner}"')
        return " "

    rest = _PHRASE.sub(grab, raw).replace('"', " ")
    tokens = [t for t in tokenize(rest) if t not in _OPERATORS]
    content = [t for t in tokens if t not in _STOP]
    use = content or tokens
    parts = phrases + [f'"{t}"' for t in use]
    return " ".join(parts) if parts else None


def _bound_limit(limit: int | None) -> int:
    try:
        n = int(limit) if limit is not None else DEFAULT_LIMIT
    except (TypeError, ValueError):
        n = DEFAULT_LIMIT
    return min(MAX_LIMIT, max(1, n))


def _check_date(value: str | None, name: str) -> str | None:
    if value is None or value == "":
        return None
    if not _DATE.match(value):
        raise ValueError(f"{name} must be YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def _safe_snippet(raw: str | None) -> str:
    """Escape snippet text, then restore highlight markers as <mark> tags."""
    text = html.escape(raw or "", quote=False)
    return text.replace(_MARK_L, "<mark>").replace(_MARK_R, "</mark>")


def _highlight_fallback(text: str, tokens: list[str]) -> str:
    """Mark query tokens in `text` when FTS snippet is empty; output is HTML-escaped."""
    if not text:
        return ""
    escaped = html.escape(text, quote=False)
    if not tokens:
        return escaped
    # Match tokens on the original text so we wrap the same spans after escaping.
    pattern = re.compile(r"[^\W_]+", re.UNICODE)

    # Walk the original so we don't mark inside already-escaped entities.
    out, last = [], 0
    for m in pattern.finditer(text):
        word = m.group(0)
        marked = f"<mark>{html.escape(word, quote=False)}</mark>" if word.lower() in tokens else html.escape(word, quote=False)
        out.append(html.escape(text[last:m.start()], quote=False))
        out.append(marked)
        last = m.end()
    out.append(html.escape(text[last:], quote=False))
    snippet = "".join(out)
    return snippet if "<mark>" in snippet else escaped


def search(
    store: Store,
    query: str,
    *,
    kind: str = "all",
    speaker: str | None = None,
    team: str | None = None,
    since: str | None = None,
    until: str | None = None,
    status: str | None = None,
    limit: int | None = DEFAULT_LIMIT,
) -> dict:
    """Search stored meetings. Empty/whitespace queries return no hits."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if status is not None and status not in STATUSES:
        raise ValueError("status must be 'open' or 'done'")
    since, until = _check_date(since, "since"), _check_date(until, "until")
    limit = _bound_limit(limit)
    match = fts_query(query)
    empty = {"query": query, "total": 0, "hits": []}
    if match is None:
        return empty

    tokens = tokenize(match.replace('"', " "))
    speaker_l = speaker.strip().lower() if speaker and speaker.strip() else None
    hits: list[dict] = []
    if kind in ("all", "utterances", "decisions"):
        hits.extend(_search_utterances(store, match, tokens, kind, speaker_l, team, since, until))
    if kind in ("all", "items"):
        hits.extend(_search_items(store, match, tokens, speaker_l, team, since, until, status))

    hits.sort(key=lambda h: (-h["score"], _neg_date(h["held_on"]), h.get("item_id") or h.get("_rowid") or 0, h["kind"]))
    for h in hits:
        h.pop("_rowid", None)
    total = len(hits)
    return {"query": query, "total": total, "hits": hits[:limit]}


def _neg_date(iso: str) -> str:
    """Sort key so later dates come first when the outer sort is ascending on this value."""
    # Invert YYYY-MM-DD by complementing digits so string sort matches date desc.
    return "".join(chr(ord("9") - (ord(c) - ord("0"))) if c.isdigit() else c for c in iso)


def _filters(speaker_col: str, speaker: str | None, team: str | None, since: str | None, until: str | None) -> tuple[str, list]:
    sql, params = "", []
    if speaker:
        sql += f" AND lower({speaker_col}) = ?"
        params.append(speaker)
    if team:
        sql += " AND m.team = ?"
        params.append(team)
    if since:
        sql += " AND m.held_on >= ?"
        params.append(since)
    if until:
        sql += " AND m.held_on <= ?"
        params.append(until)
    return sql, params


def _search_utterances(store, match, tokens, kind, speaker, team, since, until) -> list[dict]:
    extra, params = _filters("u.speaker", speaker, team, since, until)
    sql = f"""
        SELECT u.id, u.meeting_id, m.title AS meeting_title, m.held_on, m.team, u.speaker, u.text,
               u.start_s, u.end_s, bm25(utterances_fts) AS rank,
               snippet(utterances_fts, 0, ?, ?, '…', 24) AS snip
        FROM utterances_fts
        JOIN utterances u ON u.id = utterances_fts.rowid
        JOIN meetings m ON m.id = u.meeting_id
        WHERE utterances_fts MATCH ? {extra}
    """
    rows = store._rows(sql, (_MARK_L, _MARK_R, match, *params))
    out = []
    for r in rows:
        decision = is_decision(r["text"])
        if kind == "utterances" and decision:
            hit_kind = "utterance"
        elif kind == "decisions":
            if not decision:
                continue
            hit_kind = "decision"
        elif kind == "all":
            hit_kind = "decision" if decision else "utterance"
        else:
            hit_kind = "utterance"
        snippet = _safe_snippet(r["snip"]) if r["snip"] else _highlight_fallback(r["text"], tokens)
        if "<mark>" not in snippet:
            snippet = _highlight_fallback(r["text"], tokens)
        out.append({
            "kind": hit_kind,
            "meeting_id": r["meeting_id"],
            "meeting_title": r["meeting_title"],
            "held_on": r["held_on"],
            "team": r["team"],
            "speaker": r["speaker"],
            "text": r["text"],
            "snippet": snippet,
            "score": round(-float(r["rank"]), 6),
            "start_s": r["start_s"],
            "end_s": r["end_s"],
            "_rowid": r["id"],
        })
    return out


def _search_items(store, match, tokens, speaker, team, since, until, status) -> list[dict]:
    extra, params = _filters("a.owner", speaker, team, since, until)
    if status:
        extra += " AND a.status = ?"
        params.append(status)
    sql = f"""
        SELECT a.id, a.meeting_id, m.title AS meeting_title, m.held_on, m.team, a.owner, a.task,
               a.due, a.due_on, a.status, a.evidence, bm25(action_items_fts) AS rank,
               snippet(action_items_fts, 0, ?, ?, '…', 24) AS snip
        FROM action_items_fts
        JOIN action_items a ON a.id = action_items_fts.rowid
        JOIN meetings m ON m.id = a.meeting_id
        WHERE action_items_fts MATCH ? {extra}
    """
    rows = store._rows(sql, (_MARK_L, _MARK_R, match, *params))
    out = []
    for r in rows:
        snippet = _safe_snippet(r["snip"]) if r["snip"] else _highlight_fallback(r["task"], tokens)
        if "<mark>" not in snippet:
            snippet = _highlight_fallback(r["task"] if any(t in r["task"].lower() for t in tokens) else r["evidence"], tokens)
        out.append({
            "kind": "item",
            "meeting_id": r["meeting_id"],
            "meeting_title": r["meeting_title"],
            "held_on": r["held_on"],
            "team": r["team"],
            "speaker": r["owner"],
            "owner": r["owner"],
            "text": r["task"],
            "snippet": snippet,
            "score": round(-float(r["rank"]), 6),
            "item_id": r["id"],
            "due": r["due"],
            "due_on": r["due_on"],
            "status": r["status"],
            "_rowid": r["id"],
        })
    return out


def render_text(result: dict) -> str:
    """Human-readable CLI listing: meeting, date, speaker/owner, snippet."""
    q, hits = result["query"], result["hits"]
    if not (q or "").strip():
        return "No query."
    if not hits:
        return f'No matches for "{q}".'
    lines = [f'Search "{q}" · {result["total"]} hit{"s" if result["total"] != 1 else ""}', ""]
    for h in hits:
        who = h.get("owner") or h.get("speaker") or ""
        label = {"utterance": "said", "decision": "decision", "item": h.get("status", "item")}[h["kind"]]
        snippet = html.unescape(re.sub(r"</?mark>", "", h["snippet"]))
        lines.append(f"{h['meeting_title']} · {h['held_on']} · {h['team']} · {h['kind']} ({label})")
        lines.append(f"  {who}: {snippet}")
    return "\n".join(lines)
