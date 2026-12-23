"""Does the newsletter list hold what Craig would share?

    .venv/bin/python -m evals.newsletter_eval --key <key.json> --weeks 1,3
    .venv/bin/python -m evals.newsletter_eval --log 2026-12-09 2026-12-15 --never <word>

--key scores the items Craig marked: a list of {id, week, project, title, text,
chat, keep}. --log runs the real chat log for some days, to see what the job finds
by itself. Both hold private notes, so the key is a path, never a file in this
repo, and results land in the gitignored evals/results/. See docs/newsletter.md.
"""

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from agent.tools.learnings_file import read_entry
from evals import run_eval
from tasks import newsletter
from tasks.daily_synthesis import project_spaces


def load_key(path: Path, weeks: set) -> list:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    return [{**r, "facts": r.get("text", ""), "source": "chat" if r["chat"] else "ticket"}
            for r in rows if r["week"] in weeks]


def report(rows: list) -> dict:
    """Per week: how many keeps made the list in every run, which did not, and
    how long the list was at its longest. An unparsed reply counts as a miss."""
    out = {}
    for week in sorted({r["week"] for r in rows}):
        mine = [r for r in rows if r["week"] == week]
        listed = [[(s or 0) >= newsletter.MIN_SCORE for s in r["scores"]] for r in mine]
        out[week] = {
            "keeps": sum(r["keep"] for r in mine),
            "found": sum(r["keep"] and all(hit) for r, hit in zip(mine, listed)),
            "missed": [r["title"] for r, hit in zip(mine, listed) if r["keep"] and not all(hit)],
            "listed": max(sum(run) for run in zip(*listed)),
            "items": len(mine),
            "unparsed": sum(s is None for r in mine for s in r["scores"]),
        }
    return out


def log_items(start: date, end: date, never: list) -> list:
    items = []
    for n in range((end - start).days + 1):
        day = start + timedelta(days=n)
        entry = read_entry("AI-Chat-Learnings", day)
        if "error" in entry:
            print(f"no chat log for {day}")
            continue
        items += newsletter.chat_items(entry["content"], day, never, project_spaces())
    return items


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key", type=Path)
    parser.add_argument("--weeks", default="0,1,2,3")
    parser.add_argument("--log", nargs=2, type=date.fromisoformat, metavar=("START", "END"))
    parser.add_argument("--never", action="append", default=[])
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--model")
    args = parser.parse_args(argv)
    if bool(args.key) == bool(args.log):
        parser.error("give --key or --log")

    rows = (load_key(args.key, {int(w) for w in args.weeks.split(",")}) if args.key
            else log_items(*args.log, args.never))
    log, _ = run_eval._logger_for("newsletter")
    began = time.monotonic()
    for row in rows:
        row["scores"] = [newsletter.score(row, log, args.model)
                         for _ in range(args.reps if args.key else 1)]
    out = run_eval.RESULTS_DIR / f"newsletter_{datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    if args.key:
        for week, r in report(rows).items():
            print(f"week {week}: {r['found']}/{r['keeps']} keeps found, {r['listed']} of "
                  f"{r['items']} listed, {r['unparsed']} unparsed")
            for title in r["missed"]:
                print(f"  missed: {title}")
    else:
        listed = [r for r in rows if (r["scores"][0] or 0) >= newsletter.MIN_SCORE]
        print(f"{len(listed)} of {len(rows)} chat lines listed, "
              f"{sum(r['scores'][0] is None for r in rows)} unparsed")
    print(f"{time.monotonic() - began:.0f}s, saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
