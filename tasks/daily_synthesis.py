"""Find the link the user does not see: a lesson from yesterday's work on one
project that would help an open ticket on a DIFFERENT project — and push it.
Non-interactive, run by launchd every morning after ScribeJay's AI-chat log for
yesterday has been written.

Why this shape (docs/daily-synthesis.md has the history). The first engine
matched yesterday's activity to the SAME topic — he browsed Netlify, he has a
Netlify ticket — and those are links he already sees: of 12 open nudges on
2026-11-18 he wanted none. What he asked for instead is transfer: something done
in one place that is useful in another. Transfer links share a shape, not words,
so a keyword match cannot find them.

The pipeline, with Python owning the structure (AGENTS.md):

1. Lessons — yesterday's `Learned` and `Accomplished` bullets from the AI-chat
   log, each tagged with the project its session heading names. Bookkeeping
   bullets ("Created a ClickUp ticket") are dropped: they record the work, not a
   lesson from it.
2. Tickets — every open ClickUp item outside SKIP_SPACES.
3. Match by meaning — both sides embedded locally with EMBED_MODEL; pairs in the
   SAME area (WREN_SYNTHESIS_PROJECT_SPACES) are dropped, because a link inside
   one project is one he already sees. The best MAX_CANDIDATES go on.
4. Judge — one tool-free call per pair, thinking OFF: "would this lesson change
   how he does that ticket?" scored 0-10 plus one line. Similarity alone cannot
   do this: in the 2026-12-02 dry run real links sat at 0.73-0.78 and noise at
   0.70-0.80; the judge put 6 of 7 real links at 7+.
5. Every pair scoring MIN_NUDGE_SCORE or more becomes a nudge — no fixed count.
   The tap adds the lesson to the ticket as a comment (agent/nudge_actions.py).

The live output is a push; a dated copy is archived to SYNTHESIS_DIR, which is
deliberately NOT the vault's raw/ (LEARNINGS_DIR): raw/ is ObsidianWikiAgent's
ingest queue, and a nudge ingested as a source became a fabricated wiki page.

Usage:
    python -m tasks.daily_synthesis
"""

import math
import re
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import config, prefs
from agent.loop import complete_text, resolve_backend, warm_model
from agent.nudge_actions import buttons, record, recent_targets
from agent.tools.clickup import open_tickets
from agent.tools.learnings_file import read_entry
from agent.tools.notify import notify
from agent.tools.nudges import _synthesis_dir
from tasks._common import notify_failure, setup_logger
from agent.activity_log import is_excluded_text, persist_or_email, prior_day


# A ticket nudged in the last week is skipped: the same ticket every morning is
# noise even when each day's lesson is new.
RECENT_NUDGE_DAYS = 7

# How many pairs are judged. Bounds time on the single Ollama slot, NOT the
# number of nudges: each pair is its own ~0.7s call. Replayed on four real days
# (2026-12-02): 1-4 of the 10 scored 7+.
MAX_CANDIDATES = 10

# Spaces whose tickets are not project problems. The Blog Space holds post ideas
# ABOUT the work; the judge prompt says to score them 0-2, and on the live replay
# 3 of 11 nudges still went to them. Blog ideas are their own nudge kind, so they
# are dropped here, in Python, rather than asked of the model again.
SKIP_SPACES = {"Blog"}

# The judge's 0-10 score a pair needs to become a nudge. No cap on how many pass.
# Dry run 2026-12-02, 40 pairs x 3 reps against hand labels: >= 7 kept 6 of 7 real
# links and 9 of 33 others; he chose this cut ("more rather than less").
MIN_NUDGE_SCORE = 7

# Local embedding model, served by the same Ollama as the judge. Nothing leaves
# the machine. Its documented task prefixes are used below.
EMBED_MODEL = "nomic-embed-text"
EMBED_TIMEOUT_S = 120
_EMBED_BATCH = 64

# How much of a ticket's description the embedder and the judge see.
MAX_TICKET_CHARS = 600

# Bullets that record the work rather than teach anything: on the 2026-12-02 dry
# run, "Created a ClickUp ticket" and "Generated repository review report" matched
# other projects' tickets on the words alone.
_BOOKKEEPING_RE = re.compile(
    r"ClickUp|ticket|repository review|review report|[Cc]ommit|[Pp]ushed")

# Throwaway session folders ("scratch-2026-12-01-8bd0c1", "silly-lumiere-1ccd6f")
# are not projects.
_THROWAWAY_RE = re.compile(r"^(scratch|summary-)|-[0-9a-f]{6}$")

_SECTION_RE = re.compile(r"^\*\*(\w+)\*\*$")
_LESSON_SECTIONS = ("Learned", "Accomplished")

_NAME = prefs.user_name()
JUDGE_SYSTEM_PROMPT = f"""You check ONE possible link for {_NAME}. On one side is \
something he learned or did while working on project A. On the other side is an \
open ticket in a DIFFERENT project B.

The question: would knowing what he learned in A change how he does the ticket in B, \
or save him work on it? He works on many projects and does not always see that a \
lesson from one fits another. That is the link you are looking for.

Score 0-10:
- 0-2: they only share a word or a broad area (both mention meetings, email, a calendar).
- 3-5: related, but the lesson would not change how he does the ticket.
- 6-8: the lesson is a concrete step, fix or warning he can reuse on the ticket.
- 9-10: the lesson already solves part of the ticket, and he would want to know today.

A ticket that is an idea for a blog post ABOUT the work is not a project problem: \
score it 0-2.

Reply in exactly two lines, nothing else:
SCORE: <a whole number 0-10>
NUDGE: <one short line to him: what he learned in A, and what it does for the ticket in B>"""


def project_spaces() -> dict:
    """WREN_SYNTHESIS_PROJECT_SPACES as {project: space}. Malformed pairs are
    skipped, not fatal: an unlisted project just counts as its own area."""
    raw = config.getenv("WREN_SYNTHESIS_PROJECT_SPACES", "")
    pairs = (p.split("=", 1) for p in raw.split(",") if "=" in p)
    return {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}


def gather_lessons(day, logger) -> list:
    """Yesterday's lessons as {project, area, kind, text} rows, from the AI-chat
    log ScribeJay's `ai_chat_learnings` routine writes at 4:30 AM. We read its
    output file, never its code — docs/scribejay.md. No file means no lessons,
    not a failure."""
    result = read_entry("AI-Chat-Learnings", day)
    if "error" in result:
        logger.info(f"no AI-chat log: {result['error']}")
        return []
    areas = project_spaces()
    lessons, project, section = [], None, None
    for line in result["content"].splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            parts = stripped[4:].split(" · ")  # "### Claude · <Project> · 3:42 PM"
            project = parts[1].strip() if len(parts) > 2 else None
            section = None
            continue
        heading = _SECTION_RE.match(stripped)
        if heading:
            section = heading.group(1)
            continue
        if not (project and section in _LESSON_SECTIONS and stripped.startswith("- ")):
            continue
        text = stripped[2:].strip()
        if (not text or text.lower().rstrip(".") in ("none", "nothing")
                or _BOOKKEEPING_RE.search(text) or _THROWAWAY_RE.search(project)
                # The subjects he keeps out of every review (preferences.json).
                or is_excluded_text(f"{project} {text}")):
            continue
        lessons.append({"project": project, "area": areas.get(project, project),
                        "kind": section, "text": text})
    return lessons


def gather_tickets(logger) -> list:
    """Open ClickUp items as {title, space, description}, or [] when ClickUp
    can't be read — that costs today's nudges, never the run."""
    try:
        result = open_tickets()
    except Exception as e:
        logger.warning(f"ClickUp tickets unavailable: {e}")
        return []
    if "error" in result:
        logger.warning(f"ClickUp tickets unavailable: {result['error']}")
        return []
    return result["items"]


def embed(texts: list) -> list:
    """One vector per text from the local Ollama. Raises on failure: without
    embeddings there are no candidates, and that is a broken run, not a quiet day."""
    host = config.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    vectors = []
    for i in range(0, len(texts), _EMBED_BATCH):
        r = requests.post(f"{host}/api/embed", timeout=EMBED_TIMEOUT_S,
                          json={"model": EMBED_MODEL, "input": texts[i:i + _EMBED_BATCH]})
        r.raise_for_status()
        vectors += r.json()["embeddings"]
    if len(vectors) != len(texts):
        raise RuntimeError(f"embedder returned {len(vectors)} vectors for {len(texts)} texts")
    return vectors


def _cosine(a: list, b: list) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0


def _ticket_text(ticket: dict) -> str:
    return f"{ticket['title']}. {ticket['description'][:MAX_TICKET_CHARS]}"


def candidate_pairs(lessons: list, tickets: list, lesson_vecs: list,
                    ticket_vecs: list) -> list:
    """Cross-area {lesson, ticket, similarity} pairs, most similar first, at most
    one per lesson and two per ticket (so one broad ticket can't take every
    slot), capped at MAX_CANDIDATES. Pure."""
    scored = [(_cosine(lv, tv), lesson, ticket)
              for lesson, lv in zip(lessons, lesson_vecs)
              for ticket, tv in zip(tickets, ticket_vecs)
              if lesson["area"] != ticket["space"]]
    scored.sort(key=lambda s: -s[0])
    used_lessons, per_ticket, pairs = set(), {}, []
    for similarity, lesson, ticket in scored:
        if lesson["text"] in used_lessons or per_ticket.get(ticket["title"], 0) >= 2:
            continue
        used_lessons.add(lesson["text"])
        per_ticket[ticket["title"]] = per_ticket.get(ticket["title"], 0) + 1
        pairs.append({"lesson": lesson, "ticket": ticket, "similarity": similarity})
        if len(pairs) == MAX_CANDIDATES:
            break
    return pairs


def render_candidate(pair: dict, day) -> str:
    """One pair as the judge's user prompt — the format the dry run measured."""
    lesson, ticket = pair["lesson"], pair["ticket"]
    return (f"A. Project {lesson['project']} ({day:%Y-%m-%d}), he {lesson['kind'].lower()}:\n"
            f"{lesson['text']}\n\n"
            f"B. Open ticket in {ticket['space']}: {ticket['title']}\n"
            f"{ticket['description'][:MAX_TICKET_CHARS]}")


_SCORE_RE = re.compile(r"^\s*SCORE:\s*(\d+)", re.M | re.I)
_NUDGE_RE = re.compile(r"^\s*NUDGE:\s*(.+)$", re.M | re.I)


def parse_verdict(text: str) -> tuple | None:
    """(score, line) from a judge reply, or None when either line is missing."""
    score, nudge = _SCORE_RE.search(text or ""), _NUDGE_RE.search(text or "")
    if not (score and nudge and nudge.group(1).strip()):
        return None
    return min(int(score.group(1)), 10), nudge.group(1).strip()


def with_tap(line: str, pair: dict) -> str:
    """The nudge plus what a tap writes, said in Python: the push used to end in
    a bare "Add it to the ticket?" and he could not tell what a tap would do."""
    return f"{line} Tap: adds this lesson to \"{pair['ticket']['title']}\"."


def judge(candidates: list, day, logger, backend) -> list:
    """Score each pair in its own tool-free call, thinking OFF; return
    (score, line, pair) for every reply that parsed, best first. Thinking OFF
    because this fills a two-line template and thinking tokens share the
    num_predict budget (AGENTS.md); 120 of 120 dry-run calls parsed."""
    verdicts = []
    for i, pair in enumerate(candidates, 1):
        raw = complete_text(system_prompt=JUDGE_SYSTEM_PROMPT,
                            user_prompt=render_candidate(pair, day),
                            logger=logger, backend=backend, think=False)
        logger.info(f"Judge [{i}]: {' | '.join((raw or '').strip().splitlines())}")
        verdict = parse_verdict(raw)
        if verdict:
            score, line = verdict
            verdicts.append((score, line, {**pair, "judge_score": score}))
    if len(verdicts) < len(candidates):
        logger.warning(f"{len(candidates) - len(verdicts)} of {len(candidates)} "
                       "judge repl(ies) had no SCORE/NUDGE lines; those candidates "
                       "were dropped")
    return sorted(verdicts, key=lambda v: -v[0])


def main() -> int:
    logger = setup_logger("daily_synthesis")
    logger.info("Starting daily synthesis run")

    try:
        _, _, day = prior_day()
        logger.info(f"Day: {day}")

        lessons = gather_lessons(day, logger)
        if not lessons:
            logger.info("No lessons from yesterday; nothing to synthesize")
            logger.info("Daily synthesis run complete")
            return 0
        tickets = gather_tickets(logger)
        try:
            recent = recent_targets(RECENT_NUDGE_DAYS)
        except Exception as e:
            logger.warning(f"nudge store unavailable, not skipping repeats: {e}")
            recent = set()
        tickets = [t for t in tickets if t["space"] not in SKIP_SPACES]
        fresh = [t for t in tickets if t["title"] not in recent]
        logger.info(f"{len(lessons)} lesson(s), {len(tickets)} open ticket(s), "
                    f"{len(tickets) - len(fresh)} skipped as nudged in the last "
                    f"{RECENT_NUDGE_DAYS} days")
        if not fresh:
            logger.info("No tickets to match; nothing to synthesize")
            logger.info("Daily synthesis run complete")
            return 0

        lesson_vecs = embed([f"search_query: {l['text']}" for l in lessons])
        ticket_vecs = embed([f"search_document: {_ticket_text(t)}" for t in fresh])
        candidates = candidate_pairs(lessons, fresh, lesson_vecs, ticket_vecs)
        logger.info(f"{len(candidates)} cross-project candidate(s)")
        if not candidates:
            logger.info("Every lesson was from the same area as every ticket; "
                        "nothing to synthesize")
            logger.info("Daily synthesis run complete")
            return 0

        backend = resolve_backend("daily_synthesis")
        warm_model(logger=logger, backend=backend)
        verdicts = judge(candidates, day, logger, backend)
        passed = [v for v in verdicts if v[0] >= MIN_NUDGE_SCORE]
        # One nudge per ticket: two lessons for one ticket made two near-identical
        # lines in one push on the replay. Verdicts are best first, so the best stays.
        seen, kept = set(), []
        for v in passed:
            if v[2]["ticket"]["title"] not in seen:
                seen.add(v[2]["ticket"]["title"])
                kept.append(v)
        logger.info(f"{len(passed)} of {len(candidates)} candidate(s) scored "
                    f">= {MIN_NUDGE_SCORE}, {len(kept)} after one per ticket")
        if not kept:
            logger.info("No lesson fit another project's ticket; nothing to push")
            logger.info("Daily synthesis run complete")
            return 0

        tagged = [(with_tap(line, pair), pair) for _, line, pair in kept]
        nudges = [text for text, _ in tagged]
        # Numbered, because each button is labelled with its nudge's number.
        message = "\n".join(f"{i}. {n}" for i, n in enumerate(nudges, 1))
        try:
            actions = buttons(record(day, tagged))
        except Exception as e:
            # A button is a convenience; it must never cost the nudge itself.
            logger.warning(f"nudge buttons unavailable, pushing without them: {e}")
            actions = None
        # One-shot alert (nothing retries it), so fall back to email if the push
        # fails. The push is the live channel; the archive below is the record.
        result = notify(message=message, title="Wren: a lesson that fits elsewhere",
                        priority="default", email_fallback=True, actions=actions)
        fallback = result.get("email_fallback") or {"error": "no fallback"}
        lost = bool(result.get("error")) and "error" in fallback
        if result.get("error") and not lost:
            logger.warning(f"synthesis push did not send, emailed instead: {result['error']}")
        logger.info(f"Pushed {len(nudges)} nudge(s)")

        body = (f"## Synthesis Suggestions: {day:%B %-d, %Y}\n\n"
                + "\n".join(f"- {n}" for n in nudges) + "\n")
        persist_or_email(
            body, "Daily-Synthesis", day,
            subject=f"Synthesis Suggestions (needs manual paste) - {day:%Y-%m-%d}",
            task_name="daily_synthesis", logger=logger, directory=_synthesis_dir(),
        )
        # Checked after the archive write so the nudges are still kept: only
        # the live alert was lost, but that must not read as a green run.
        if lost:
            logger.error(f"Push and email both failed: {result['error']}; {fallback['error']}")
            return 1
        logger.info("Daily synthesis run complete")
        return 0
    except Exception as e:
        logger.exception(f"Daily synthesis run failed: {e}")
        notify_failure("daily_synthesis", e, logger)
        return 1


if __name__ == "__main__":
    sys.exit(main())
