"""Spot work sessions from the last week that might make a good blog post, and
push a short list of them as nudges. Non-interactive, run by launchd once a week.

Craig runs his blog from the ClickUp Blog Space. This task is only the top of
that funnel: it suggests, he taps. A tap files the idea as a Blog ticket
(agent/nudge_actions.py); a dismiss on /nudges is his "no". Both stamps are kept,
and they are the answer key for tuning this later (docs/blog-spotter.md).

Why it is a filter and not a ranking (dry runs 2026-12-02, docs/blog-spotter.md):
against Craig's own yes/no labels, four judge designs ordered his ideas no better
than a coin flip (0.31-0.46). What the score does do is drop routine work: a cut
of 6 kept 13 of 14 of his yes rows. So the nudge says "a shortlist", not "the best".

The pipeline, with Python owning the structure (AGENTS.md):

1. Sessions - each `### Claude · <Project> · <time>` block of the last
   WINDOW_DAYS days of the AI-chat log that has Learned lines.
2. Judge - one tool-free call per session, thinking OFF: SCORE, LESSON, HOOK, WHY.
   Keep MIN_SCORE or more.
3. Dedupe - the same story is often logged by two sessions (one per repo); keep
   the higher-scored of any pair at DEDUPE_SIMILARITY or more.
4. Already a post? - every Blog ticket, numbered, in one call, REPS times; Python
   maps the number back. Dropped only when all REPS pick the same ticket.
5. At most MAX_IDEAS are stored and pushed.

Usage:
    python -m tasks.blog_spotter
"""

import math
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import prefs
from agent.activity_log import is_excluded_text, prior_day
from agent.loop import complete_text, resolve_backend, warm_model
from agent.nudge_actions import BLOG_SPACE, all_rows, buttons, record_blog
from agent.tools.clickup import space_tickets
from agent.tools.learnings_file import read_entry
from agent.tools.notify import notify
from tasks._common import embed, notify_failure, setup_logger

# One run a week covers the seven days before it.
WINDOW_DAYS = 7

# The judge's 0-10 score a session needs. Against Craig's labels, >= 6 kept 13 of
# his 14 yes rows; on the 30-day dry run about a third of sessions reach it.
MIN_SCORE = 6

# "A few a week" (Craig, 2026-12-02). Best score first, then newest.
MAX_IDEAS = 5

# Cosine of two sessions' embedded notes at which they count as one story.
# Measured on the 30-day dry run: known duplicates at 0.81-0.94, the closest
# different stories at 0.838; 0.85 caught 5 of 7 duplicates and merged no others.
DEDUPE_SIMILARITY = 0.85

# Replays of the "already a ticket?" check. A drop needs all of them to agree:
# a wrong drop loses an idea, a wrong keep only costs him a dismiss.
REPS = 3

# How much of a session the judge sees.
MAX_SESSION_CHARS = 2000

# Throwaway session folders ("scratch-2026-12-01-8bd0c1") are not projects.
_THROWAWAY_RE = re.compile(r"^(scratch|summary-)|-[0-9a-f]{6}$")

_NAME = prefs.user_name()
JUDGE_SYSTEM_PROMPT = f"""You read the notes from ONE work session of {_NAME}'s \
and decide if it holds a good blog post. He writes short posts for fellow builders \
and small-company founders. Each post is ONE lesson, told through a real thing that \
happened to him.

A good post needs all three:
1. A lesson another builder could reuse in their own project, not a fact only about his code.
2. A real hook: a number, a cost, an error, a date, or a measurement from the session.
3. Something he did not expect: a surprise, a mistake he caught, a tradeoff he had to price, \
or a before and after.

Score 0-10:
- 0-2: routine work, bookkeeping, or a fix with no lesson for anyone else.
- 3-5: there is a lesson, but it is common knowledge or has no real hook.
- 6-8: a reusable lesson with a concrete hook from the notes.
- 9-10: a surprising lesson with a strong hook; other builders would stop and read it.

Most sessions score 2-5. A 7 or more is rare: about one session in ten.
Use only what the notes say. Do not invent numbers.

Reply in exactly four lines, nothing else:
SCORE: <a whole number 0-10>
LESSON: <the one lesson, in one short sentence>
HOOK: <the incident, number, cost or error from the notes, in a few words, or NONE>
WHY: <why it is a good post: name the hook and the surprise from the notes, one line>"""

SAME_SYSTEM_PROMPT = """You get a possible blog-post idea and a numbered list of \
blog tickets that already exist. Find the ticket that is a post about the same \
incident or the same lesson. A ticket on a close topic but a different incident \
does not count.
Reply with one line, nothing else:
TICKET: <the ticket number, or 0 if none is about the same thing>"""

_SCORE_RE = re.compile(r"^\s*SCORE:\s*(\d+)", re.M | re.I)
_LESSON_RE = re.compile(r"^\s*LESSON:\s*(.+)$", re.M | re.I)
_WHY_RE = re.compile(r"^\s*WHY:\s*(.+)$", re.M | re.I)
_TICKET_RE = re.compile(r"^\s*TICKET:\s*(\d+)", re.M | re.I)


def parse_sessions(content: str, day, need: tuple = ("learned",)) -> list:
    """The day's sessions as {key, project, day, time, text, learned,
    accomplished}. Only sessions with a line in one of the `need` lists; here
    Learned, because the lesson is what a post is about. Pure."""
    sessions, current, section = [], None, None
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            parts = [p.strip() for p in stripped[4:].split(" · ")]
            current = None
            if len(parts) > 2 and not _THROWAWAY_RE.search(parts[1]):
                current = {"key": f"{day:%Y-%m-%d} {parts[1]} {parts[2]}", "project": parts[1],
                           "day": f"{day:%Y-%m-%d}", "time": parts[2], "lines": [], "learned": [],
                           "accomplished": []}
                sessions.append(current)
            continue
        if current is None or not stripped:
            continue
        current["lines"].append(stripped)
        if re.match(r"^\*\*\w+\*\*$", stripped):
            section = stripped.strip("*")
        elif section in ("Learned", "Accomplished") and stripped.startswith("- "):
            text = stripped[2:].strip()
            if text.lower().rstrip(".") not in ("none", "nothing"):
                current[section.lower()].append(text)
    out = []
    for s in sessions:
        s["text"] = "\n".join(s.pop("lines"))[:MAX_SESSION_CHARS]
        # The subjects he keeps out of every review (preferences.json).
        if any(s[k] for k in need) and not is_excluded_text(f"{s['project']} {s['text']}"):
            out.append(s)
    return out


def gather_sessions(last_day, logger) -> list:
    """WINDOW_DAYS of sessions ending on `last_day`. A missing day is skipped."""
    sessions = []
    for back in range(WINDOW_DAYS - 1, -1, -1):
        day = last_day - timedelta(days=back)
        result = read_entry("AI-Chat-Learnings", day)
        if "error" in result:
            logger.info(f"no AI-chat log for {day}: {result['error']}")
            continue
        sessions += parse_sessions(result["content"], day)
    return sessions


def parse_verdict(text: str) -> tuple | None:
    """(score, lesson, why) from a judge reply, or None when a line is missing."""
    found = [r.search(text or "") for r in (_SCORE_RE, _LESSON_RE, _WHY_RE)]
    if not all(found) or not found[1].group(1).strip() or not found[2].group(1).strip():
        return None
    return min(int(found[0].group(1)), 10), found[1].group(1).strip(), found[2].group(1).strip()


def judge(sessions: list, logger, backend) -> list:
    """Score each session in its own call; return the ones that parsed, as
    ideas {session, score, lesson, why}. Thinking OFF: a four-line template
    (AGENTS.md); 0 of ~360 dry-run calls failed to parse."""
    ideas = []
    for s in sessions:
        raw = complete_text(system_prompt=JUDGE_SYSTEM_PROMPT,
                            user_prompt=f"Project {s['project']}, {s['day']}:\n{s['text']}",
                            logger=logger, backend=backend, think=False)
        verdict = parse_verdict(raw)
        if verdict:
            ideas.append({"session": s, "score": verdict[0], "lesson": verdict[1], "why": verdict[2]})
        # " -> " marks quoted text, so chat/insights.py does not read a lesson that
        # says "failed" or "run complete" as this run's own status.
        logger.info(f"Judge [{s['key']}] -> {' | '.join((raw or '').strip().splitlines())}")
    if len(ideas) < len(sessions):
        logger.warning(f"{len(sessions) - len(ideas)} of {len(sessions)} judge repl(ies) "
                       "had no SCORE/LESSON/WHY lines; those sessions were dropped")
    return ideas


def _cosine(a: list, b: list) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0


def dedupe(ideas: list, vectors: list) -> list:
    """Keep the first of any two ideas whose sessions are one story. `ideas`
    must be best first. Pure."""
    kept = []
    for idea, vec in zip(ideas, vectors):
        if all(_cosine(vec, v) < DEDUPE_SIMILARITY for _, v in kept):
            kept.append((idea, vec))
    return [idea for idea, _ in kept]


def blog_listing(tickets: list) -> str:
    """The Blog tickets, numbered, with the first line of each description."""
    return "\n".join(
        f"{i}. {t['title']}: {(t['description'].splitlines() or [''])[0][:200]}"
        for i, t in enumerate(tickets, 1))


def existing_ticket(idea: dict, tickets: list, listing: str, logger, backend) -> dict | None:
    """The Blog ticket this idea already is, when all REPS picks agree."""
    picks = []
    for _ in range(REPS):
        raw = complete_text(
            system_prompt=SAME_SYSTEM_PROMPT,
            user_prompt=(f"Idea (from {idea['session']['project']}, {idea['session']['day']}): "
                         f"{idea['lesson']}\nNotes:\n{idea['session']['text'][:800]}\n\n"
                         f"Blog tickets:\n{listing}"),
            logger=logger, backend=backend, think=False)
        m = _TICKET_RE.search(raw or "")
        if not m:
            logger.warning(f"ticket check had no TICKET line ({len(raw or '')} chars)")
        picks.append(int(m.group(1)) if m and 0 < int(m.group(1)) <= len(tickets) else 0)
    if picks[0] and picks.count(picks[0]) == REPS:
        return tickets[picks[0] - 1]
    return None


def nudge_text(idea: dict) -> str:
    s = idea["session"]
    return (f"Post idea from {s['project']} ({s['day']}): {idea['lesson']} "
            f"Why: {idea['why']} Tap: files it as a {BLOG_SPACE} ticket.")


def main() -> int:
    logger = setup_logger("blog_spotter")
    logger.info("Starting blog spotter run")

    try:
        _, _, last_day = prior_day()
        sessions = gather_sessions(last_day, logger)
        done = {r.get("source") for r in all_rows() if r.get("action") == "blog"}
        fresh = [s for s in sessions if s["key"] not in done]
        logger.info(f"{len(sessions)} session(s) in the {WINDOW_DAYS} days to {last_day}, "
                    f"{len(sessions) - len(fresh)} already suggested")
        if not fresh:
            logger.info("No sessions to judge; nothing to push")
            logger.info("Blog spotter run complete")
            return 0

        backend = resolve_backend("blog_spotter")
        warm_model(logger=logger, backend=backend)
        ideas = [i for i in judge(fresh, logger, backend) if i["score"] >= MIN_SCORE]
        # Best score first, newest first within a score: the order everything below keeps.
        ideas.sort(key=lambda i: i["session"]["day"], reverse=True)
        ideas.sort(key=lambda i: -i["score"])  # stable, so newest stays first per score
        if ideas:
            ideas = dedupe(ideas, embed([f"clustering: {i['session']['text']}" for i in ideas]))
        logger.info(f"{len(ideas)} idea(s) at score >= {MIN_SCORE} after dedupe")

        result = space_tickets(BLOG_SPACE)
        if "error" in result:
            # Without the list every idea would look new; skip the week instead.
            raise RuntimeError(f"Blog tickets unavailable: {result['error']}")
        tickets, kept = result["items"], []
        listing = blog_listing(tickets)
        for idea in ideas:
            if len(kept) == MAX_IDEAS:
                break
            match = existing_ticket(idea, tickets, listing, logger, backend) if tickets else None
            if match:
                logger.info(f"{idea['session']['key']}: already a Blog ticket -> {match['title']}")
                continue
            kept.append(idea)
        if not kept:
            logger.info("No new post ideas this week; nothing to push")
            logger.info("Blog spotter run complete")
            return 0

        for idea in kept:
            idea["text"] = nudge_text(idea)
        try:
            actions = buttons(record_blog(kept))
        except Exception as e:
            # A button is a convenience; it must never cost the nudge itself.
            logger.warning(f"nudge buttons unavailable, pushing without them: {e}")
            actions = None
        message = "\n".join(f"{i}. {idea['text']}" for i, idea in enumerate(kept, 1))
        pushed = notify(message=message, title="Wren: post ideas from last week (a shortlist)",
                        priority="default", email_fallback=True, actions=actions)
        if pushed.get("error"):
            fallback = pushed.get("email_fallback") or {"error": "no fallback"}
            if "error" in fallback:
                logger.error(f"Push and email both failed: {pushed['error']}; {fallback['error']}")
                return 1
            logger.warning(f"blog spotter push did not send, emailed instead: {pushed['error']}")
        logger.info(f"Pushed {len(kept)} post idea(s)")
        logger.info("Blog spotter run complete")
        return 0
    except Exception as e:
        logger.exception(f"Blog spotter run failed: {e}")
        notify_failure("blog_spotter", e, logger)
        return 1


if __name__ == "__main__":
    sys.exit(main())
