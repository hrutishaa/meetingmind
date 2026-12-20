"""CLI: python -m meetingmind analyze transcript.txt [--llm] | eval [--llm] | dashboard (--db FILE | --sample)
                         | export (transcript.txt | --db FILE --meeting ID) --format csv|slack|linear|jira|email [--send [--resend]]
                         | sync --db FILE [--meeting ID] [--target linear|jira] [--dry-run] [--reopen]
                         | digest (--db FILE | --sample) [--as-of YYYY-MM-DD] [--team TEAM] [--owner OWNER]
                           [--window-days N] [--format text|markdown|slack|email|json] [--to EMAIL] [--send] [--fail-on-overdue]"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from .actions import extract_action_items
from .analytics import analyze
from .llm import extract_with_llm
from .providers import from_env
from .transcript import parse_transcript

NO_LLM = (
    "LLM mode needs MEETINGMIND_LLM_API_KEY (and optionally MEETINGMIND_LLM_BASE_URL, "
    "MEETINGMIND_LLM_MODEL) for any OpenAI-compatible API."
)


def _analyze(args) -> int:
    raw = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
    utts = parse_transcript(raw)
    out = {"stats": analyze(utts).to_dict()}
    if args.llm:
        provider = from_env()
        if provider is None:
            print(NO_LLM, file=sys.stderr)
            return 2
        items, notes = extract_with_llm(utts, provider)
        out["action_items"] = [i.to_dict() for i in items]
        out["llm_notes"] = notes
    else:
        out["action_items"] = [i.to_dict() for i in extract_action_items(utts)]
    print(json.dumps(out, indent=2))
    return 0


def _eval(args) -> int:
    from .evaluate import evaluate, report

    results = {"rules": evaluate(extract_action_items)}
    if args.llm:
        provider = from_env()
        if provider is None:
            print(NO_LLM, file=sys.stderr)
            return 2
        notes: list[str] = []

        def llm(utts):
            items, n = extract_with_llm(utts, provider)
            notes.extend(n)
            return items

        results[f"llm ({provider.model})"] = evaluate(llm)
        print(f"LLM requests: {provider.calls}, rule fallbacks: {sum('used rules' in n for n in notes)}", file=sys.stderr)
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print(report(results))
        for name, r in results.items():
            for c in r["per_case"]:
                for m in c["misses"]:
                    print(f"  [{name}] {c['id']}: missed {m}")
                for x in c["extras"]:
                    print(f"  [{name}] {c['id']}: extra {x}")
    rules = results["rules"]["overall"]
    if rules["f1"] < args.min_f1 or rules["precision"] < args.min_precision:
        print(f"FAIL: rule baseline below gate (f1 {rules['f1']} < {args.min_f1} "
              f"or precision {rules['precision']} < {args.min_precision})", file=sys.stderr)
        return 1
    return 0


def _dashboard(args) -> int:
    from .dashboard import SAMPLE_AS_OF, build_dashboard, load_sample, render_text
    from .store import Store

    if args.sample:
        store, as_of = load_sample(), args.as_of or SAMPLE_AS_OF
    else:
        if not Path(args.db).is_file():
            print(f"no database at {args.db} (the API writes one when MEETINGMIND_DB is set)", file=sys.stderr)
            return 2
        store, as_of = Store(args.db), args.as_of
    d = build_dashboard(store, as_of=as_of, team=args.team)
    print(json.dumps(d, indent=2) if args.json else render_text(d))
    return 0


def _export(args) -> int:
    from .export import ExportError, SENDABLE, decision_sentences, export, items_from_utterances, send
    from .store import Store

    if args.db:
        if not Path(args.db).is_file():
            print(f"no database at {args.db} (the API writes one when MEETINGMIND_DB is set)", file=sys.stderr)
            return 2
        store = Store(args.db)
        meeting = store.get_meeting(args.meeting) if args.meeting else None
        if meeting is None:
            print("--db needs --meeting ID of a stored meeting (see GET /meetings)", file=sys.stderr)
            return 2
        items, utts = store.items(meeting["id"]), store.utterances(meeting["id"])
    else:
        raw = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
        utts = parse_transcript(raw)
        held = (args.held_on or date.today()).isoformat()
        title = args.title or (Path(args.path).stem.replace("_", " ").capitalize() if args.path != "-" else "Meeting")
        meeting = {"title": title, "held_on": held, "team": args.team}
        items = items_from_utterances(utts, held)
    if args.status != "all":
        items = [i for i in items if i["status"] == args.status]
    sent_before: dict[int, str] = {}
    if args.db and args.format in SENDABLE and not args.resend:
        # Export ledger: items that already reached this target are left out, so re-running never duplicates.
        ledger = store.exported_refs(meeting["id"], args.format)
        sent_before = {i["id"]: ledger[i["id"]] for i in items if i["id"] in ledger}
        items = [i for i in items if i["id"] not in sent_before]
        if sent_before:
            print(f"skipping {len(sent_before)} item(s) already sent to {args.format} "
                  f"({', '.join(sorted(set(sent_before.values())))}); use --resend to include them", file=sys.stderr)
    if args.send and args.db and args.format in SENDABLE and not items:
        print(f"nothing new to send to {args.format}")
        return 0
    payload = export(args.format, meeting, items, decisions=decision_sentences(utts),
                     linear_team_id=args.linear_team_id, jira_project=args.jira_project, to=args.to)
    if args.send:
        if args.format not in SENDABLE:
            print(f"--send works for {', '.join(SENDABLE)}; the {args.format} output is printed for you to use", file=sys.stderr)
            return 2
        recorded = 0

        def remember(index: int, ref: str) -> None:
            nonlocal recorded
            if args.db:
                store.record_export(items[index]["id"], args.format, ref)
                recorded += 1

        try:
            refs = send(args.format, payload, on_created=remember)
        except ExportError as exc:
            print(f"send failed: {exc}", file=sys.stderr)
            if recorded:
                print(f"{recorded} item(s) were created and recorded; re-run to send only the rest", file=sys.stderr)
            return 1
        if args.format == "slack":
            for n in range(len(items)):
                remember(n, "posted")
        print(f"sent {len(items)} item(s) to {args.format}: {', '.join(refs)}")
        return 0
    if args.format == "csv":
        sys.stdout.write(payload)
    elif args.format == "email" and not args.json:
        print(f"To: {payload['to']}\nSubject: {payload['subject']}\n\n{payload['body']}", end="")
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


_SYNC_NOTE = {
    "close": "marked done here",
    "reopen": "reopened here",
    "differs": "done here but still open there (--reopen to match)",
    "same": "no change",
    "missing": "not found (deleted, moved, or no access)",
}


def _sync(args) -> int:
    from .export import ExportError
    from .store import Store
    from .sync import TARGETS, sync_target

    if not Path(args.db).is_file():
        print(f"no database at {args.db} (the API writes one when MEETINGMIND_DB is set)", file=sys.stderr)
        return 2
    store = Store(args.db)
    if args.meeting is not None and store.get_meeting(args.meeting) is None:
        print(f"no meeting {args.meeting} in {args.db}", file=sys.stderr)
        return 2
    targets = [args.target] if args.target else [t for t in TARGETS if store.ledger_rows(t, args.meeting)]
    if not targets:
        print("nothing to sync: no items have been sent to Linear or Jira yet (see meetingmind export --send)")
        return 0
    counts: dict[str, int] = {}
    report = []
    for target in targets:
        try:
            plan = sync_target(store, target, args.meeting, reopen=args.reopen, dry_run=args.dry_run)
        except ExportError as exc:
            print(f"sync from {target} failed: {exc}", file=sys.stderr)
            return 1
        for p in plan:
            counts[p["change"]] = counts.get(p["change"], 0) + 1
        report.append({"target": target, "items": plan})
        if not args.json:
            print(f"{target}: {len(plan)} issue(s)")
            for p in plan:
                if p["change"] == "same" and not args.verbose:
                    continue
                state = f"{p['state']:<12}" if p["state"] else f"{'?':<12}"
                print(f"  {p['ref']:<10} {state} item #{p['item_id']} {p['owner']}: {p['task'][:50]} -> {_SYNC_NOTE[p['change']]}")
    if args.json:
        print(json.dumps({"dry_run": args.dry_run, "targets": report}, indent=2))
    else:
        closed = counts.get("close", 0)
        verb = "would be marked" if args.dry_run else "marked"
        print(f"{closed} item(s) {verb} done, {counts.get('reopen', 0)} reopened, {counts.get('differs', 0)} differ, "
              f"{counts.get('missing', 0)} not found, {counts.get('same', 0)} unchanged")
    return 0


def _digest(args) -> int:
    from .dashboard import SAMPLE_AS_OF, load_sample
    from .digest import build_digest, render, render_slack, send_slack_digest, slack_webhook_from_env
    from .export import ExportError
    from .store import Store

    if args.window_days < 0:
        print("--window-days must be >= 0", file=sys.stderr)
        return 2
    if args.sample:
        store, as_of = load_sample(), args.as_of or SAMPLE_AS_OF
    else:
        if not Path(args.db).is_file():
            print(f"no database at {args.db} (the API writes one when MEETINGMIND_DB is set)", file=sys.stderr)
            return 2
        store, as_of = Store(args.db), args.as_of
    digest = build_digest(store, as_of=as_of, team=args.team, owner=args.owner, window_days=args.window_days)
    payload = render(args.format, digest, to=args.to)
    if args.format == "json" or args.format == "slack":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif args.format == "email":
        print(f"To: {payload['to']}\nSubject: {payload['subject']}\n\n{payload['body']}", end="")
    else:
        print(payload)
    if args.send:
        url = slack_webhook_from_env()
        if not url:
            print("set MEETINGMIND_SLACK_WEBHOOK_URL to send the digest", file=sys.stderr)
            return 2
        try:
            send_slack_digest(render_slack(digest), url)
        except ExportError as exc:
            print(f"send failed: {exc}", file=sys.stderr)
            return 1
        print(f"sent weekly digest to slack ({digest['summary']['open_items']} open, "
              f"{digest['summary']['overdue']} overdue)", file=sys.stderr)
    if args.fail_on_overdue and digest["summary"]["overdue"] > 0:
        print(f"{digest['summary']['overdue']} overdue item(s)", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="meetingmind")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyze", help="action items + team analytics as JSON")
    a.add_argument("path", help="transcript file, or - for stdin")
    a.add_argument("--llm", action="store_true", help="use your own OpenAI-compatible LLM (grounded, falls back to rules)")
    e = sub.add_parser("eval", help="precision/recall/F1 on the labeled golden set")
    e.add_argument("--llm", action="store_true", help="also score LLM mode with your own key")
    e.add_argument("--json", action="store_true")
    e.add_argument("--min-f1", type=float, default=0.0, help="exit 1 if the rule baseline F1 is lower")
    e.add_argument("--min-precision", type=float, default=0.0)
    d = sub.add_parser("dashboard", help="cross-meeting KPIs: owner load, overdue items, team meeting load, talk balance trend")
    src = d.add_mutually_exclusive_group(required=True)
    src.add_argument("--db", help="SQLite file written by the API (MEETINGMIND_DB)")
    src.add_argument("--sample", action="store_true", help="use the bundled fictional sample team")
    d.add_argument("--team", help="only this team")
    d.add_argument("--as-of", type=date.fromisoformat, help="YYYY-MM-DD used for overdue/due-soon (default today)")
    d.add_argument("--json", action="store_true")
    x = sub.add_parser("export", help="action items as CSV, a Slack message, Linear/Jira issues, or a follow-up email draft")
    x.add_argument("path", nargs="?", help="transcript file, or - for stdin (or use --db/--meeting)")
    x.add_argument("--db", help="SQLite file written by the API (MEETINGMIND_DB)")
    x.add_argument("--meeting", type=int, help="meeting id in --db")
    x.add_argument("--format", required=True, choices=["csv", "slack", "linear", "jira", "email"])
    x.add_argument("--title", help="meeting title (transcript mode; default from the file name)")
    x.add_argument("--held-on", type=date.fromisoformat, help="YYYY-MM-DD the meeting was held (default today)")
    x.add_argument("--team", default="default")
    x.add_argument("--status", choices=["open", "done", "all"], default="all", help="which items to export")
    x.add_argument("--linear-team-id", help="Linear team UUID for issueCreate")
    x.add_argument("--jira-project", help="Jira project key, e.g. OPS")
    x.add_argument("--to", default="", help="recipients for the email draft (comma separated)")
    x.add_argument("--json", action="store_true", help="email as JSON (subject, body, mailto link)")
    x.add_argument("--resend", action="store_true",
                   help="with --db: include items the export ledger says were already sent to this target")
    x.add_argument("--send", action="store_true",
                   help="post to Slack/Linear/Jira using MEETINGMIND_SLACK_WEBHOOK_URL, LINEAR_API_KEY or JIRA_* env vars")
    y = sub.add_parser("sync", help="pull status back from Linear/Jira for items sent there, so done there is done here")
    y.add_argument("--db", required=True, help="SQLite file written by the API (MEETINGMIND_DB)")
    y.add_argument("--meeting", type=int, help="only this meeting (default: every meeting with sent items)")
    y.add_argument("--target", choices=["linear", "jira"], help="default: every target in the export ledger")
    y.add_argument("--dry-run", action="store_true", help="show what would change without writing anything")
    y.add_argument("--reopen", action="store_true", help="also reopen items that are done here but open in the tracker")
    y.add_argument("--verbose", "-v", action="store_true", help="also list issues with no change")
    y.add_argument("--json", action="store_true")
    g = sub.add_parser("digest", help="weekly digest of open and overdue items per owner")
    gsrc = g.add_mutually_exclusive_group(required=True)
    gsrc.add_argument("--db", help="SQLite file written by the API (MEETINGMIND_DB)")
    gsrc.add_argument("--sample", action="store_true", help="use the bundled fictional sample team")
    g.add_argument("--as-of", type=date.fromisoformat, help="YYYY-MM-DD used for overdue/due-this-week (default today; sample default 2026-11-13)")
    g.add_argument("--team", help="only this team")
    g.add_argument("--owner", help="only this owner")
    g.add_argument("--window-days", type=int, default=7, help="inclusive due-this-week window (default 7)")
    g.add_argument("--format", choices=["text", "markdown", "slack", "email", "json"], default="text")
    g.add_argument("--to", default="", help="recipients for the email draft (comma separated)")
    g.add_argument("--send", action="store_true",
                   help="post the Slack digest to MEETINGMIND_SLACK_WEBHOOK_URL")
    g.add_argument("--fail-on-overdue", action="store_true",
                   help="exit 1 if any open item is overdue (for cron / CI alerts)")
    args = p.parse_args(argv)
    if args.cmd == "export" and bool(args.path) == bool(args.db):
        p.error("export needs a transcript path or --db FILE --meeting ID (not both)")
    return {"analyze": _analyze, "eval": _eval, "dashboard": _dashboard, "export": _export, "sync": _sync,
            "digest": _digest}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
