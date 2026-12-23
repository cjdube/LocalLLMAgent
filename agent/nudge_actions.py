"""The one-tap actions on a nudge.

tasks/blog_spotter.py pushes a short list of post ideas each week. Each nudge
carries one ntfy button, and the tap does the action here, in Python, with no
model call:

- **blog** — a new ticket in the ClickUp Blog Space (tasks/blog_spotter.py), at
  that Space's opening status: the post idea's lesson as the title, and the
  session's own Learned lines, its project and day, and the spotter's reason as
  the description. Craig runs the blog from ClickUp; these nudges are only
  top-of-funnel ideas, and a tap is how one becomes a ticket.
- **ticket** — a ClickUp comment with a lesson from another project. The daily
  job that made these was removed on 2026-12-23, so no new ones appear; the old
  rows can still be tapped on /nudges until they age out (RETENTION_DAYS).

The tap is the approval — the user read the nudge and chose it — so there is no
second confirmation. Rows from before 2026-12-02 may carry the retired "wiki"
action; they stay readable on /nudges but can no longer be performed.

Each pushed nudge is a row in config/nudge_actions.json, kept RETENTION_DAYS.
That page is the second way to say yes: it lists every row and calls perform()
or dismiss() here, so a nudge not tapped on the day is not lost. A button's
token names one row and is signed with the Flask secret, like the background
approvals, and lives _TOKEN_MAX_AGE_S: an early-morning push read at lunch must still
work, and after a week the page is the way in. Single-use falls out of the
row's `done` stamp. The `done` and `dismissed` stamps are also the record of
which nudges were acted on.
"""

import secrets
from datetime import datetime, timedelta
from pathlib import Path

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from agent import config
from agent.store import atomic_write_json, load_json, locked
from agent.tools.clickup import (add_clickup_task, comment_on_clickup_task,
                                 comment_on_clickup_task_by_id)

_ROOT = Path(__file__).resolve().parent.parent
_STORE_PATH = _ROOT / "config" / "nudge_actions.json"

# Long enough to review a backlog on /nudges; a few rows a week keeps the file small.
RETENTION_DAYS = 90
_TOKEN_MAX_AGE_S = 7 * 86400
_TOKEN_SALT = "nudge-act"

# The button's label in the push.
LABELS = {"ticket": "ticket", "blog": "post idea"}

# Where a blog tap files its ticket. The Space has one List, so none is named.
BLOG_SPACE = "Blog"

# ntfy accepts at most three action buttons on one push.
_MAX_BUTTONS = 3


def _load() -> dict:
    return load_json(_STORE_PATH, {"nudges": []})


def _prune(data: dict) -> None:
    cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).isoformat()
    data["nudges"] = [n for n in data["nudges"] if n.get("created", "") >= cutoff]


def _store(rows: list) -> list:
    """Append finished rows (id, created and the open stamps added here)."""
    with locked(_STORE_PATH):
        data = _load()
        _prune(data)
        for row in rows:
            row.update(id=secrets.token_urlsafe(8),
                       created=datetime.now().isoformat(timespec="seconds"),
                       done=None, dismissed=None, result=None)
            data["nudges"].append(row)
        atomic_write_json(_STORE_PATH, data)
    return rows


def record_blog(ideas: list) -> list:
    """Store each tasks/blog_spotter.py idea (text, session, lesson, why, score);
    return one row per idea, same order. `source` names the session, so a re-run
    over the same week can skip what it already suggested."""
    return _store([{
        "day": idea["session"]["day"],
        "text": idea["text"],
        "action": "blog",
        "target": idea["lesson"],
        "target_kind": f"new post idea for the {BLOG_SPACE} Space",
        "evidence": [{"kind": f"learned in {idea['session']['project']}", "text": line, "urls": []}
                     for line in idea["session"]["learned"]],
        "why": idea["why"],
        "source": idea["session"]["key"],
        "match_score": None,
        "score": idea["score"],
    } for idea in ideas])


def _serializer() -> URLSafeTimedSerializer:
    secret = config.getenv("FLASK_SECRET_KEY")
    if not secret:
        raise RuntimeError("FLASK_SECRET_KEY must be set to sign nudge-action tokens")
    return URLSafeTimedSerializer(secret, salt=_TOKEN_SALT)


def make_token(nudge_id: str) -> str:
    return _serializer().dumps({"nudge": nudge_id})


def read_token(token: str) -> str | None:
    """The nudge id a token names, or None if it is bad or expired."""
    try:
        return _serializer().loads(token, max_age=_TOKEN_MAX_AGE_S).get("nudge")
    except (BadSignature, SignatureExpired):
        return None


def buttons(rows: list) -> list | None:
    """ntfy action buttons, one per nudge that has an action, labelled with the
    nudge's number in the push, at most _MAX_BUTTONS. None when WREN_PUBLIC_URL is unset (the push
    still goes, without buttons) or nothing has an action."""
    base = config.getenv("WREN_PUBLIC_URL", "").rstrip("/")
    if not base:
        return None
    actions = [
        {"action": "http", "label": f"{i} → {LABELS[row['action']]}",
         "url": f"{base}/api/nudges/act?token={make_token(row['id'])}",
         "method": "POST", "clear": False}
        for i, row in enumerate(rows, 1) if row and row["action"]
    ][:_MAX_BUTTONS]  # rows come best-scored first; the rest are tapped on /nudges
    return actions or None


def _do(row: dict) -> dict:
    """The ticket comment. Facts only: the lesson, where, and when."""
    if row["action"] == "blog":
        return _file_post_idea(row)
    facts = "\n".join(f"- {e['kind']}: {e['text']}" for e in row["evidence"])
    comment = (f"A lesson from other work on {row['day']} that may help here "
               f"(from Wren's daily synthesis):\n{facts}")
    if row.get("task_id"):
        return comment_on_clickup_task_by_id(row["task_id"], comment)
    # Rows from before 2026-12-09 carry no id.
    return comment_on_clickup_task(row["target"], comment)


def _file_post_idea(row: dict) -> dict:
    """The Blog ticket. The title is the spotter's lesson line; the facts are the
    session's own Learned lines, so the ticket says what really happened."""
    facts = "\n".join(f"- {e['text']}" for e in row["evidence"])
    description = (f"A post idea from Wren's blog spotter, from the {row['source']} session.\n\n"
                   f"Why it may be a good post: {row['why']}\n\n"
                   f"What the session learned:\n{facts}")
    return add_clickup_task(row["target"], BLOG_SPACE, description=description)


def perform(nudge_id: str) -> dict:
    """Run a nudge's action once. Returns {"done": True, "row": ...}, {"already":
    True} for a repeat tap, or {"error": ...}. A failed action leaves the row
    open, so a second tap can retry it."""
    with locked(_STORE_PATH):
        data = _load()
        row = next((n for n in data["nudges"] if n["id"] == nudge_id), None)
        if row is None:
            return {"error": "that nudge has expired"}
        if row["done"]:
            return {"already": True, "row": row}
        if row["action"] not in LABELS:
            # A retired kind (wiki, or a company with none) from before 2026-12-02.
            return {"error": "this kind of nudge is retired", "row": row}
        # Under the lock on purpose: a double tap must not write two notes.
        result = _do(row)
        if "error" in result:
            return {"error": result["error"], "row": row}
        row["done"] = datetime.now().isoformat(timespec="seconds")
        row["result"] = result
        atomic_write_json(_STORE_PATH, data)
    return {"done": True, "row": row}


def dismiss(nudge_id: str) -> dict:
    """Mark a nudge as not wanted, so /nudges moves it out of the open list.
    A done nudge cannot be dismissed: the note or comment already exists."""
    with locked(_STORE_PATH):
        data = _load()
        row = next((n for n in data["nudges"] if n["id"] == nudge_id), None)
        if row is None:
            return {"error": "that nudge has expired"}
        if row["done"]:
            return {"error": "that nudge was already acted on", "row": row}
        row["dismissed"] = datetime.now().isoformat(timespec="seconds")
        atomic_write_json(_STORE_PATH, data)
    return {"dismissed": True, "row": row}


def all_rows() -> list:
    """Every stored nudge, newest first, for the /nudges page."""
    return sorted(_load()["nudges"], key=lambda n: n.get("created", ""), reverse=True)
