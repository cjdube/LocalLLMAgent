"""What would the newsletter job pick for a past week?

    .venv/bin/python -m evals.newsletter_eval 2026-12-14 2026-12-20 --runs 2

Prints the stories and their drafts for Craig to judge, and stores nothing. The
output is private notes: read it here, never save it in this repo. See
docs/newsletter.md.
"""

import argparse
import sys
import time
from datetime import date

from agent import newsletter as store
from evals import run_eval
from tasks import newsletter


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("--runs", type=int, default=1)
    args = parser.parse_args(argv)
    log, _ = run_eval._logger_for("newsletter")
    names = store.words("WREN_NEWSLETTER_HOLD")
    items, _ = newsletter.gather(args.start, args.end, store.never_words(), names, log)
    for n in range(1, args.runs + 1):
        began = time.monotonic()
        built = newsletter.build([dict(i) for i in items], [], [], set(), names, log)
        stories = [i for i in built if i["group"] == "suggested"]
        print(f"\n== run {n}: {len(stories)} stories from {len(items)} lines, "
              f"{time.monotonic() - began:.0f}s")
        for i in stories:
            print(f"[{i['section']}] {i['headline']}\n    {i['text']}\n    {len(i['lines'])} line(s) "
                  f"from {i['project']}. {' '.join(i['flags'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
