"""Helpers for tasks that read the activity record: the prior day, and the
subjects kept out of every review (tasks/blog_spotter.py, tasks/newsletter.py).

ScribeJay's journaling tasks once shared this file.
They no longer do: journaling left for its own repo on 2026-08-30 and took a COPY
of these helpers with it (~/Projects/ScribeJay/scribejay/activity.py). The two are
separate repos now, not two callers of one module — nothing here may import that
checkout, and nothing there knows this repo exists (AGENTS.md, "One agent lives
here"). So a fix made here does not reach ScribeJay's copy, or the other way
round; that is the price of the split, and it was paid deliberately.

Where a comment elsewhere in agent/ says "ScribeJay's <file>.py", it points into
that sibling checkout for orientation. There is no scribejay/ directory here.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent import prefs
from agent.tools.calendar import _local_timezone


def prior_day(now: datetime | None = None) -> tuple[datetime, datetime, "datetime.date"]:
    """Return (start, end, day) for yesterday in local tz: start at 00:00:00 and
    end at 23:59:59 of the day before today, plus the date itself (for the output
    filename). `now` is injectable for tests. Anchored to "the calendar day before
    today", so a 5am launchd run covers all of yesterday."""
    tz = ZoneInfo(_local_timezone())
    today = (now or datetime.now(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=1)
    end = start.replace(hour=23, minute=59, second=59)
    return start, end, start.date()


# Subject matter the user doesn't want reviewed at all, from preferences.json.
_EXCLUDED_KEYWORDS = [
    k.lower() for k in prefs.section("learnings").get("excluded_keywords", [])
    if isinstance(k, str) and k
]


def is_excluded_text(text: str) -> bool:
    """True if `text` contains an excluded keyword. A plain case-insensitive
    substring test — deliberately blunt, because the point is to keep a subject
    out of the vault entirely rather than to classify it precisely."""
    blob = (text or "").lower()
    return any(k in blob for k in _EXCLUDED_KEYWORDS)
