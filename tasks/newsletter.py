"""Fill the week's newsletter list for the /newsletter page. Non-interactive, run
by launchd on Monday morning for the week that ended, or by the page for the week
so far. It suggests; Craig picks, edits and sends.

The pipeline, with Python owning the structure (docs/newsletter.md):

1. Gather - tickets finished Monday to Sunday, and the Accomplished and Learned
   lines of the AI-chat log for the same days.
2. Privacy - agent/newsletter.py's rules. The model is never asked whether
   something is private, and never sees an item a rule held.
3. Pick - the model reads the whole week at once and names the stories, one call
   for each kind. Scoring each line alone could not see that ten small lines were
   one launch, and it found 2 of Craig's 5 stories.
4. Draft - a headline and two sentences for each story, from its own lines.
5. Store, then one push that says the list is ready.

Every model call is pinned to the local model, so the global cloud switch
(WREN_LLM_BACKEND) cannot send these notes off the Mac. The log gets ids and
counts, never an item's words.

Usage:
    python -m tasks.newsletter
    python -m tasks.newsletter --this-week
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
from agent.newsletter import BUSINESS_WORD, has_never, hold_reasons, names_in, scrub
from agent.tools.clickup import finished_tickets
from agent.tools.learnings_file import read_entry
from agent.tools.notify import notify
from tasks._common import embed, notify_failure, project_spaces, setup_logger
from tasks.blog_spotter import _cosine, parse_sessions

LOCAL = "ollama"

# At most this many of Wren's stories are kept or undecided at one time.
MAX_STORIES = 8
MAX_STORY_LINES = 8
VOTES = 5
MAX_LINE_CHARS = 300
MAX_NOTE_CHARS = 200
MAX_DRAFT_CHARS = 1500
# About 27,000 tokens. The busiest real week was 42,000 characters.
MAX_WEEK_CHARS = 100_000

# Cosine at which two items count as one story. Real pairs measured 0.85-0.96, one
# of them just under 0.85; the closest different stories were 0.836.
SAME_STORY = 0.84

# How far back a story he already kept is not suggested again.
REPEAT_WEEKS = 8

# Chat sessions here can hold client contract details, so a story from one gets a warning.
CHECK_FIRST = ("VibeFoundry",)

_NAME = prefs.user_name()

PICK_PROMPT = f"""You are the editor of {_NAME}'s short weekly newsletter. {_NAME} is a solo founder \
of a small AI business. The readers are other AI builders and founders he trusts. The newsletter shows \
how his business, his products and his thinking grow, and makes the readers want to do the same.
You get everything he finished in one week, as numbered lines: tickets and notes. Every line is \
finished work. Many lines are small steps of one bigger thing. Find the bigger thing, and name that.
These are never stories, however many lines they have: tests, code reviews, audits, security work, \
limits, bug fixes, settings, documentation, changes of a model name, clean-up.
Never name a person or a client. Do not invent anything."""

# (section, how many, tickets only, what to look for). One call each: asked for all
# kinds at once, the model filled the list with the kind that had the most lines.
# New reads the tickets alone, because each one names a finished thing. Its answers
# still change from run to run (one real story came in 6 of 8), so it is asked VOTES
# times and the most frequent win. The other kinds found the same stories 8 of 8 times.
# Business goes first: a release picks up every line near it, and it took the notes
# of a post. build() sorts the stories for the page.
KINDS = (
    ("Business", 2, False,
     "the business itself: a new offer or service and its price, market research and what it means for the "
     "business, slides or a talk he made, growth in readers or customers. Not an article or a post."),
    ("Business", 1, False,
     "something he wrote for the public: an article, a blog post or a social media post, drafted or published."),
    ("Release", 1, False,
     "an official release of an app or product that customers use. Several versions of one app are one "
     "story. Put the newest version number in the headline. Choose the lines that say what customers can do now."),
    ("New", 3, True,
     "something a person can now use that did not exist before: a new feature in a product, a new AI helper, "
     "or a new automation that does a job for him every day or week. Prefer what it does for a person over "
     "how it was made. Read each ticket title by itself: one ticket can be the biggest news of the week."),
    ("Learned", 1, False,
     "a lesson about building or selling with AI that changes what a reader does next week. Not a fact about "
     "how one tool works, and not a definition."),
)

DRAFT_PROMPT = f"""Write one short item for {_NAME}'s weekly newsletter, in first person \
as {_NAME}. The readers are other builders and founders. They do not use his products, \
so never call them "you" or "your".
The work is finished. Write in the past tense. Never write that something is coming, \
or that he is doing it now. A post is "drafted" unless the facts say it is published.
Sentence 1: what he made or changed, in plain words a stranger understands.
Sentence 2: one more fact from the details: what it does, what it replaced, or why he did it.
If the kind is "a release", give its version number and say what users can do now. Leave out tests and builds.
If the kind is "a lesson", start with "I learned that" and never say that he built or did it.
Never name a person or a client, and never write "[removed]".
Only write what the facts say. Do not explain why it matters, do not add a benefit, \
and do not guess. If the details are empty, write sentence 1 only.
No hype, no em dashes, no ticket numbers, build numbers, file names or function names.
Reply in exactly two lines:
HEADLINE: <the news in 3 to 9 plain words>
TEXT: <the sentences, on one line>"""

# The headline is the field before the numbers; the model sometimes adds one in front.
_PICK_RE = re.compile(r"^(?:.*\|)?\s*([^|\n]*[^\W\d][^|\n]*)\|[ \t]*(\d[\d, \t]*)$", re.M)
_DRAFT_RE = re.compile(r"HEADLINE:\s*(.+?)\s*\n+\s*TEXT:\s*(.+)", re.I | re.S)
_VERSION_RE = re.compile(r"\b\d+(?:\.\d+)+\b")
_ROUTINE_RE = re.compile(r"\brepository review\b|\breview report\b|\bClickUp ticket\b"
                         r"|^Tests?\b|^(?:Committed|Pushed|Merged|Initiated|Started|Planned)\b", re.I)

# A ticket often keeps the line it was filed with ("Status: outline only").
_OLD_STATUS_RE = re.compile(r"\A\s*status:.*\n?", re.I)

CLIENT_FLAG = "Check this: it may hold client details."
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
            "facts": scrub(facts), "day": day, "headline": "", "text": "",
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


def chat_items(content: str, day, never: list, names: list, projects: dict) -> list:
    """One item per Accomplished or Learned line of a day's chat log. `projects`
    maps the chat projects that may be read to their Space's name; a project that
    is not in it is left out. A session that has one of the `names` is about that
    person or client, also where a line says only a first name, so of such a
    session only the lines with the name come back, and those are held."""
    items = []
    for part in re.split(r"(?m)^(?=### )", drop_never(content, never)):
        private = names_in(part, names)
        for s in parse_sessions(part, day, need=("accomplished", "learned")):
            space = projects.get(s["project"])
            if space is None:
                continue
            for kind in ("accomplished", "learned"):
                for line in s[kind]:
                    if not is_routine(line) and (not private or names_in(line, names)):
                        digest = hashlib.sha256(f"{s['key']} {line}".encode()).hexdigest()[:12]
                        items.append(_item("chat", f"chat-{digest}", space, line, "", s["day"],
                                           "Learned" if kind == "learned" else "New"))
    return items


def ticket_items(tickets: list, never: list) -> list:
    return [_item("ticket", t["id"], t["space"], t["title"], _OLD_STATUS_RE.sub("", t["description"]),
                  t["day"], "New")
            for t in tickets
            if not is_routine(t["title"]) and not has_never(f"{t['title']}\n{t['description']}", never)]


def gather(start, end, never: list, names: list, logger) -> tuple:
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
        items += chat_items(entry["content"], day, never, names, projects)
    logger.info(f"{tickets} ticket(s) and {len(items) - tickets} chat line(s) from {start} to "
                f"{end}; no chat log for {len(missing)} day(s)")
    # The same line can be logged twice in one session.
    return list({i["id"]: i for i in items}.values()), missing


# ---- the model ----


def _week_text(lines: list, logger) -> str:
    out, size = [], 0
    for n, i in enumerate(lines, 1):
        note = " ".join(i["facts"].split())[:MAX_NOTE_CHARS]
        out.append(f"{n}. [{i['project']}, {i['source']}] {i['title'][:MAX_LINE_CHARS]}" + (f" :: {note}" if note else ""))
        size += len(out[-1]) + 1
        if size > MAX_WEEK_CHARS:
            logger.warning(f"the week is too long: the model reads {n - 1} of {len(lines)} lines")
            return "\n".join(out[:-1])
    return "\n".join(out)


def pick(lines: list, logger=None, model=None) -> list:
    """The week's stories as (section, headline, [lines]). Python maps the numbers
    back to the lines. The model is not told what is on the list already: build()
    drops repeats, and that note cost a real story in 5 of 6 runs."""
    found, asked, unread, week = [], 0, 0, lines
    for section, most, tickets_only, what in KINDS:
        lines = [i for i in week if i["source"] == "ticket"] if tickets_only else week
        if not lines:
            continue
        prompt = (f"{_week_text(lines, logger)}\n\nNow pick only this kind of story: {what}\n"
                  f"Give at most {most}, the best first. Fewer is better than a weak one.\n"
                  "Reply with one line for each story, and nothing else:\n"
                  "<headline in 3 to 10 plain words> | <the 1 to 8 line numbers that say the most, with commas>\n"
                  "If the week has none, reply NONE.")
        votes = {}  # {first line of the story: [every pick of it]}
        for _ in range(VOTES if tickets_only else 1):
            raw = complete_text(system_prompt=PICK_PROMPT, user_prompt=prompt, model=model,
                                logger=logger, backend=LOCAL, think=False) or ""
            rows = _PICK_RE.findall(raw)
            asked += 1
            unread += not rows and "NONE" not in raw.upper()
            for headline, numbers in rows[:most]:
                mine = [lines[n - 1] for n in dict.fromkeys(map(int, re.findall(r"\d+", numbers)))
                        if 0 < n <= len(lines)][:MAX_STORY_LINES]
                if mine:
                    votes.setdefault(mine[0]["id"], []).append((section, headline.strip(" -*"), mine))
        found += [same[0] for same in sorted(votes.values(), key=len, reverse=True)[:most]]
    if unread and not found:
        raise RuntimeError("the model's picks could not be read")
    if unread:
        logger.warning(f"{unread} of {asked} pick repl(ies) had no story line and no NONE")
    return found


def draft(item: dict, logger=None, model=None) -> tuple | None:
    """(headline, text), or None when the reply did not have both lines."""
    kind = {"Learned": "a lesson", "Release": "a release"}.get(item["section"], "finished work")
    raw = complete_text(system_prompt=DRAFT_PROMPT,
                        user_prompt=f"Kind: {kind}\nProject: {item['project']}\nTitle: {item['title']}\n"
                                    f"Details: {item['facts'][:MAX_DRAFT_CHARS]}",
                        model=model, logger=logger, backend=LOCAL, think=False)
    found = _DRAFT_RE.search(raw or "")
    return (found.group(1).strip(), " ".join(found.group(2).split())) if found else None


# ---- stories ----


def same_story(a: dict, b: dict, vec_a: list, vec_b: list) -> bool:
    """Two items about one thing. Release notes for 1.0.4 and 1.0.5 embed at
    0.97, so different version numbers are never the same story."""
    versions = [set(_VERSION_RE.findall(i["title"])) for i in (a, b)]
    if all(versions) and not versions[0] & versions[1]:
        return False
    return _cosine(vec_a, vec_b) >= SAME_STORY


def _vectors(items: list) -> list:
    # An update he added himself has no title, only his headline.
    return embed([f"clustering: {i['title'] or i['headline']}" for i in items]) if items else []


def _story(section: str, headline: str, lines: list) -> dict:
    """One item made of several lines. The titles come first, so a cut takes notes."""
    digest = hashlib.sha256(" ".join(sorted(i["id"] for i in lines)).encode()).hexdigest()[:12]
    facts = [f"- {i['title']}" for i in lines] + [i["facts"] for i in lines if i["facts"]]
    story = _item("story", f"story-{digest}", ", ".join(dict.fromkeys(i["project"] for i in lines)),
                  headline, "\n".join(facts), max(i["day"] for i in lines), section)
    story.update(group="suggested", lines=[i["id"] for i in lines])
    words = f"{headline}\n{story['facts']}"
    story["flags"] = [why for why, pattern in _FLAGS if pattern.search(words)]
    if (BUSINESS_WORD in hold_reasons(words, [])
            or any(i["source"] == "chat" and i["project"] in CHECK_FIRST for i in lines)):
        story["flags"].append(CLIENT_FLAG)
    return story


def room_for(listed: list) -> int:
    return MAX_STORIES - sum(i["group"] == "suggested" and i["source"] != "you" and i["choice"] in ("keep", None)
                             for i in listed)


def build(items: list, listed: list, earlier: list, seen: set, names: list, logger) -> list:
    """The items to add to a week: new stories, then held ones, then the tickets no
    story used. `items` is everything gathered, `listed` what the week has already,
    `earlier` what he kept in recent weeks, `seen` the ids an earlier look read."""
    for item in items:
        why = [r for r in hold_reasons(f"{item['title']}\n{item['facts']}", names) if r != BUSINESS_WORD]
        if why:
            item["held"], item["group"] = "; ".join(why), "held"
    old = [i for i in listed if i["group"] == "suggested" and (i["title"] or i["headline"])]
    used = {line for i in old for line in i.get("lines", [])}
    lines = [i for i in items if not i["held"] and i["id"] not in used]
    room = room_for(listed)

    stories = []
    # Nothing new, or no room: do not make the model dig for weaker stories.
    if room > 0 and any(i["id"] not in seen for i in lines):
        known = old + earlier
        vectors = _vectors(known)
        for section, headline, mine in pick(lines, logger):
            fresh = [i for i in mine if i["id"] not in used]
            if len(stories) == room or len(fresh) * 2 <= len(mine) or all(i["id"] in seen for i in mine):
                continue
            story = _story(section, headline, mine)
            [vec] = _vectors([story])
            if any(same_story(story, k, vec, v) for k, v in zip(known, vectors)):
                continue
            used |= {i["id"] for i in mine}
            known, vectors = known + [story], vectors + [vec]
            stories.append(story)
    stories.sort(key=lambda i: newsletter.SECTIONS.index(i["section"]))
    no_draft = 0
    for story in stories:
        written = draft(story, logger)
        no_draft += written is None
        story["headline"], story["text"] = written or (story["title"], "")
    if no_draft:
        logger.warning(f"{no_draft} of {len(stories)} draft(s) had no HEADLINE and TEXT lines")
    have = {i["id"] for i in listed}
    rest = [i for i in items if i["id"] not in have and (i["held"] or (i["source"] == "ticket" and i["id"] not in used))]
    return stories + sorted(rest, key=lambda i: not i["held"])


def main(this_week: bool = False) -> int:
    logger = setup_logger("newsletter")
    logger.info("Starting newsletter run")
    try:
        never = newsletter.never_words()
        # Back to Sunday, so a run on a later day (startup_recovery) covers the same week.
        _, _, yesterday = prior_day()
        if this_week:
            start, end = newsletter.this_week()
        else:
            end = yesterday - timedelta(days=(yesterday.weekday() + 1) % 7)
            start = end - timedelta(days=6)
        names = newsletter.words("WREN_NEWSLETTER_HOLD")
        items, missing = gather(start, min(end, yesterday + timedelta(days=1)), never, names, logger)
        # Today's chat log is written tonight, so it is not missing yet.
        missing = [day for day in missing if day <= yesterday.isoformat()]

        weeks = newsletter.weeks()
        this = weeks.get(end.isoformat(), {"items": []})
        since = (end - timedelta(weeks=REPEAT_WEEKS)).isoformat()
        earlier = [i for key, week in weeks.items() if since <= key < end.isoformat()
                   for i in week["items"] if i["choice"] == "keep" and (i["title"] or i["headline"])]
        warm_model(logger=logger, backend=LOCAL)
        built = build(items, this["items"], earlier, set(this.get("seen", [])), names, logger)
        count = sum(i["group"] == "suggested" for i in built)
        # A full list can have cut a good story, so its lines still count as new later.
        seen = [i["id"] for i in items] if count < room_for(this["items"]) else []
        week = newsletter.save_week(start, end, built, missing, seen)
        logger.info(f"{count} suggested, {sum(i['group'] == 'held' for i in built)} held")
        if this_week:  # he is on the page, which shows the result
            logger.info("Newsletter run complete")
            return 0

        total = sum(i["group"] == "suggested" and i["choice"] != "skip" for i in week["items"])
        base = config.getenv("WREN_PUBLIC_URL", "").rstrip("/")
        pushed = notify(message=f"{count} new item(s), {total} on the list: {base}/newsletter",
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
    sys.exit(main(this_week="--this-week" in sys.argv[1:]))
