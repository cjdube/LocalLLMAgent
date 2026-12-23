"""Fill the week's newsletter list for the /newsletter page. Non-interactive, run
by launchd on Monday morning. It suggests; Craig picks, edits and sends.

The pipeline, with Python owning the structure (docs/newsletter.md):

1. Gather - tickets finished Monday to Sunday, and the Accomplished and Learned
   lines of the AI-chat log for the same days.
2. Privacy - agent/newsletter.py's rules. The model is never asked whether
   something is private, and never sees an item a rule held.
3. Score - one tool-free call per item, thinking OFF.
4. Merge - one story is often a ticket and several chat lines.
5. Draft - a headline and two sentences for the best MAX_DRAFTS.
6. Store, then one push that says the list is ready.

Every model call is pinned to the local model, so the global cloud switch
(WREN_LLM_BACKEND) cannot send these notes off the Mac. The log gets ids, scores
and counts, never an item's words.

Usage:
    python -m tasks.newsletter
"""

import hashlib
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config, newsletter, prefs
from agent.activity_log import prior_day
from agent.loop import complete_text, warm_model
from agent.newsletter import has_never, hold_reasons, scrub
from agent.tools.clickup import finished_tickets
from agent.tools.learnings_file import read_entry
from agent.tools.notify import notify
from tasks._common import notify_failure, setup_logger
from tasks.blog_spotter import _cosine, parse_sessions
from tasks.daily_synthesis import embed, project_spaces

LOCAL = "ollama"

# Lower than the prompt's own idea of good: at 6 it missed 3 of Craig's 9 keeps on
# the held-back weeks, at 4 it missed 2 (docs/newsletter.md).
MIN_SCORE = 4

MAX_DRAFTS = 12
MAX_SCORE_CHARS = 700
MAX_DRAFT_CHARS = 900

# Chat lines below this are not stored; they stay in the chat log. Tickets always are.
MIN_STORED_CHAT_SCORE = 3

# Cosine at which two items count as one story. Real pairs measured 0.85-0.96, one
# of them just under 0.85; the closest different stories were 0.836.
SAME_STORY = 0.84

# How far back a story he already kept is not suggested again.
REPEAT_WEEKS = 8

# Chat sessions here can hold client contract details, so a good line shows on the
# page as Private with no draft, and he switches on the safe ones.
CHECK_FIRST = ("VibeFoundry",)

_NAME = prefs.user_name()

SCORE_PROMPT = """You sort one week of a solo founder's finished work for a short \
newsletter to other builders and founders they trust. Score how much a reader \
outside the project would care, 0 to 10.
High: a new feature people can use, a launch, a new tool others could copy, a new \
service offer, a new post, a lesson with a number in it.
Low: routine code reviews, bug fixes, security fixes, limits, test setup, settings, \
documentation, data entry, internal admin.
Reply with exactly one line: SCORE: <0-10>"""

DRAFT_PROMPT = f"""Write one short item for {_NAME}'s weekly newsletter, in first person \
as {_NAME}. The readers are other builders and founders. They do not use his products, \
so never call them "you" or "your".
The work is finished. Write in the past tense. Never write that something is coming, \
or that he is doing it now. A post is "drafted" unless the facts say it is published.
Sentence 1: what he made or changed, in plain words a stranger understands.
Sentence 2: one more fact from the details: what it does, what it replaced, or why he did it.
If the kind is "a lesson", start with "I learned that" and never say that he built or did it.
Only write what the facts say. Do not explain why it matters, do not add a benefit, \
and do not guess. If the details are empty, write sentence 1 only.
No hype, no em dashes, no ticket numbers, build numbers, file names or function names.
Reply in exactly two lines:
HEADLINE: <the news in 3 to 9 plain words>
TEXT: <the sentences, on one line>"""

_SCORE_RE = re.compile(r"SCORE:\s*(\d+)", re.I)
_DRAFT_RE = re.compile(r"HEADLINE:\s*(.+?)\s*\n+\s*TEXT:\s*(.+)", re.I | re.S)
# A ticket for an app release lists small fixes, so the model scores it 3. Craig
# kept every one, so the title decides.
_RELEASE_RE = re.compile(r"\brelease\b.*\b\d+\.\d+", re.I)
_VERSION_RE = re.compile(r"\b\d+(?:\.\d+)+\b")
_ROUTINE_RE = re.compile(r"\brepository review\b|\breview report\b|\bClickUp ticket\b"
                         r"|^(?:Committed|Pushed|Merged|Initiated|Started|Planned)\b", re.I)

_FLAGS = [
    ("Check this: it may describe a security problem.",
     re.compile(r"\b(?:security|vulnerab\w*|leak\w*|passwords?|attack\w*|exploit\w*)\b", re.I)),
    ("Check this: it may not be public yet.",
     re.compile(r"\bdraft(?:ed)?\b|\bnot (?:yet )?(?:live|public|published)\b", re.I)),
]


# ---- gather ----


def _item(source: str, item_id: str, project: str, title: str, facts: str, day: str,
          section: str) -> dict:
    return {"id": item_id, "source": source, "project": project, "title": scrub(title),
            "facts": scrub(facts), "day": day, "score": None, "headline": "", "text": "",
            "section": section, "flags": [], "held": None, "choice": None,
            "group": "skipped", "allowed": []}


def is_routine(title: str) -> bool:
    return bool(_ROUTINE_RE.search(title))


def drop_never(content: str, never: list) -> str:
    """The chat log without any session that mentions a `never` word. Runs on the
    raw text, before anything else sees it."""
    if not never:
        raise ValueError("the newsletter's never-read list is empty")
    parts = re.split(r"(?m)^(?=### )", content)
    return "".join(p for p in parts if not has_never(p, never))


def chat_items(content: str, day, never: list, projects: dict) -> list:
    """One item per Accomplished or Learned line of a day's chat log. `projects`
    maps the chat projects that may be read to their Space's name; a project that
    is not in it is left out."""
    items = []
    for s in parse_sessions(drop_never(content, never), day, need=("accomplished", "learned")):
        space = projects.get(s["project"])
        if space is None:
            continue
        for kind in ("accomplished", "learned"):
            section = ("Learned" if kind == "learned" else
                       "Business" if space in CHECK_FIRST else "Built")
            for line in s[kind]:
                if not is_routine(line):
                    digest = hashlib.sha256(f"{s['key']} {line}".encode()).hexdigest()[:12]
                    items.append(_item("chat", f"chat-{digest}", space, line, "", s["day"], section))
    return items


def ticket_items(tickets: list, never: list) -> list:
    return [_item("ticket", t["id"], t["space"], t["title"], t["description"], t["day"],
                  "Business" if t["space"] in CHECK_FIRST else "Built")
            for t in tickets
            if not is_routine(t["title"]) and not has_never(f"{t['title']}\n{t['description']}", never)]


def gather(start, end, never: list, logger) -> tuple:
    """(items, days with no chat log). ClickUp being down raises: a list without
    the tickets would look like a quiet week."""
    spaces = [s for s in newsletter.words("WREN_NEWSLETTER_SPACES") if not has_never(s, never)]
    result = finished_tickets(spaces, start, end)
    if "error" in result:
        raise RuntimeError(f"finished tickets unavailable: {result['error']}")
    items, missing = ticket_items(result["items"], never), []
    tickets = len(items)
    projects = {p: s for p, s in project_spaces().items() if s in spaces}
    for n in range((end - start).days + 1):
        day = start + timedelta(days=n)
        entry = read_entry("AI-Chat-Learnings", day)
        if "error" in entry:
            missing.append(day.isoformat())
            continue
        items += chat_items(entry["content"], day, never, projects)
    logger.info(f"{tickets} ticket(s) and {len(items) - tickets} chat line(s) from {start} to "
                f"{end}; no chat log for {len(missing)} day(s)")
    # The same line can be logged twice in one session.
    return list({i["id"]: i for i in items}.values()), missing


# ---- the model ----


def _facts(item: dict, limit: int) -> str:
    return (f"Project: {item['project']}\nTitle: {item['title']}\n"
            f"Details: {item['facts'][:limit]}")


def score(item: dict, logger=None, model=None) -> int | None:
    """0-10, or None when the reply had no SCORE line."""
    if item["source"] == "ticket" and _RELEASE_RE.search(item["title"]):
        return 10
    raw = complete_text(system_prompt=SCORE_PROMPT, user_prompt=_facts(item, MAX_SCORE_CHARS),
                        model=model, logger=logger, backend=LOCAL, think=False)
    found = _SCORE_RE.search(raw or "")
    return min(int(found.group(1)), 10) if found else None


def draft(item: dict, logger=None, model=None) -> tuple | None:
    """(headline, text), or None when the reply did not have both lines."""
    kind = "a lesson" if item["section"] == "Learned" else "finished work"
    raw = complete_text(system_prompt=DRAFT_PROMPT,
                        user_prompt=f"Kind: {kind}\n{_facts(item, MAX_DRAFT_CHARS)}",
                        model=model, logger=logger, backend=LOCAL, think=False)
    found = _DRAFT_RE.search(raw or "")
    return (found.group(1).strip(), " ".join(found.group(2).split())) if found else None


# ---- merge ----


def same_story(a: dict, b: dict, vec_a: list, vec_b: list) -> bool:
    """Two items about one thing. Release notes for 1.0.4 and 1.0.5 embed at
    0.97, so different version numbers are never the same story."""
    versions = [set(_VERSION_RE.findall(i["title"])) for i in (a, b)]
    if all(versions) and not versions[0] & versions[1]:
        return False
    return _cosine(vec_a, vec_b) >= SAME_STORY


def merge(items: list, vectors: list) -> list:
    """One item per story, as (item, vector). `items` must be in the order to
    prefer. The kept one gets the others' titles as facts, their best score, and
    the strictest of their rules."""
    kept = []
    for item, vec in zip(items, vectors):
        into = next((k for k, v in kept if same_story(k, item, v, vec)), None)
        if into is None:
            kept.append((item, vec))
            continue
        into["facts"] = f"{into['facts']}\nAlso: {item['title']}".strip()
        into["score"] = max(into["score"] or 0, item["score"] or 0)
        into["held"] = into["held"] or item["held"]
        into["check_first"] = into.get("check_first") or item.get("check_first")
    return kept


def _vectors(items: list) -> list:
    # An update he added himself has no title, only his headline.
    return embed([f"clustering: {i['title'] or i['headline']}" for i in items]) if items else []


def build(items: list, earlier: list, logger) -> list:
    """Hold, score, merge and draft. Returns the week's items: suggested first,
    then held, then skipped with the near misses on top. `earlier` is what he
    kept in recent weeks."""
    names = newsletter.words("WREN_NEWSLETTER_HOLD")
    for item in items:
        item["held"] = "; ".join(hold_reasons(f"{item['title']}\n{item['facts']}", names)) or None
        item["check_first"] = item["source"] == "chat" and item["project"] in CHECK_FIRST
        if not item["held"]:
            item["score"] = score(item, logger)
    unread = [i for i in items if i["score"] is None and not i["held"]]
    if unread:
        logger.warning(f"{len(unread)} of {len(items)} score repl(ies) had no SCORE line; "
                       "those items went to the skipped list")

    good = [i for i in items if i["held"] or (i["score"] or 0) >= MIN_SCORE]
    # A ticket says more than a chat line, so it is the one a story is kept under.
    good.sort(key=lambda i: (i["source"] != "ticket", -(i["score"] or 0)))
    old = _vectors(earlier)
    stories = [i for i, vec in merge(good, _vectors(good))
               if not any(same_story(i, e, vec, v) for e, v in zip(earlier, old))]
    stories.sort(key=lambda i: -(i["score"] or 0))

    suggested = [i for i in stories if not i["held"]][:MAX_DRAFTS]
    no_draft = 0
    for item in suggested:
        item["group"] = "suggested"
        item["flags"] = [why for why, pattern in _FLAGS
                         if pattern.search(f"{item['title']}\n{item['facts']}")]
        if item["check_first"]:
            item["choice"] = "private"
            continue
        written = draft(item, logger)
        no_draft += written is None
        item["headline"], item["text"] = written or (item["title"], "")
    if no_draft:
        logger.warning(f"{no_draft} of {len(suggested)} draft(s) had no HEADLINE and TEXT lines")

    held = [i for i in stories if i["held"]]
    for item in held:
        item["group"] = "held"
    listed = {i["id"] for i in good}
    skipped = [i for i in stories if i["group"] == "skipped"] + sorted(
        (i for i in items if i["id"] not in listed
         and (i["source"] == "ticket" or i["score"] is None or i["score"] >= MIN_STORED_CHAT_SCORE)),
        key=lambda i: -(i["score"] or 0))
    out = suggested + held + skipped
    for item in out:
        item.pop("check_first", None)
        logger.info(f"{item['id']}: score {item['score']}, {item['group']}")
    return out


def main() -> int:
    logger = setup_logger("newsletter")
    logger.info("Starting newsletter run")
    try:
        never = newsletter.never_words()
        # Back to Sunday, so a run on a later day (startup_recovery) covers the same week.
        _, _, end = prior_day()
        end -= timedelta(days=(end.weekday() + 1) % 7)
        start = end - timedelta(days=6)
        items, missing = gather(start, end, never, logger)

        since = (end - timedelta(weeks=REPEAT_WEEKS)).isoformat()
        earlier = [i for key, week in newsletter.weeks().items() if since <= key < end.isoformat()
                   for i in week["items"] if i["choice"] == "keep"]
        warm_model(logger=logger, backend=LOCAL)
        built = build(items, earlier, logger)
        newsletter.save_week(start, end, built, missing)
        count = sum(i["group"] == "suggested" for i in built)
        logger.info(f"{count} suggested, {sum(i['group'] == 'held' for i in built)} held")

        base = config.getenv("WREN_PUBLIC_URL", "").rstrip("/")
        pushed = notify(message=f"{count} item(s) to look at: {base}/newsletter",
                        title="Wren: the newsletter list is ready",
                        priority="default", email_fallback=True)
        if pushed.get("error"):
            fallback = pushed.get("email_fallback") or {"error": "no fallback"}
            if "error" in fallback:
                logger.error(f"Push and email both failed: {pushed['error']}; {fallback['error']}")
                return 1
            logger.warning(f"newsletter push did not send, emailed instead: {pushed['error']}")
        logger.info("Newsletter run complete")
        return 0
    except Exception as e:
        logger.exception(f"Newsletter run failed: {e}")
        notify_failure("newsletter", e, logger)
        return 1


if __name__ == "__main__":
    sys.exit(main())
