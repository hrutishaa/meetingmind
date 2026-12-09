"""CLI: python -m meetingmind analyze transcript.txt [--llm] | eval [--llm] | dashboard (--db FILE | --sample)
                         | export (transcript.txt | --db FILE --meeting ID) --format csv|slack|linear|jira|email [--send [--resend]]"""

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
    args = p.parse_args(argv)
    if args.cmd == "export" and bool(args.path) == bool(args.db):
        p.error("export needs a transcript path or --db FILE --meeting ID (not both)")
    return {"analyze": _analyze, "eval": _eval, "dashboard": _dashboard, "export": _export}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
