# Daily synthesis — how it works

Wren's proactive routine. It looks for the link the user does not see: **a lesson
from yesterday's work on one project that would help an open ticket on a different
project** — e.g. *"You already wrote spam instructions for the Townsight sign-up
page; reuse them for PodiumBoard's login notice."* A tap adds the lesson to that
ticket as a ClickUp comment.

Runs daily at 5:45 AM, after ScribeJay's `ai_chat_learnings` routine (4:30) has
written yesterday's AI-chat log. The live output is an ntfy push, archived to
`SYNTHESIS_DIR`.

Code: `tasks/daily_synthesis.py`. Launchd: `launchd/local.wren.dailysynthesis.plist`.
Design history: ClickUp `86bd4ruez`.

## Why it changed (2026-12-02)

Until 2026-12-02 the task matched yesterday's browsing, YouTube Likes and AI-chat
bullets against wiki pages, projects, parked ClickUp items and watched companies,
**by shared words**. That finds links on the *same topic* — he browsed Netlify, he
has a Netlify ticket — which are links he already sees. On 2026-11-18 he walked the
12 open nudges and wanted none of them; the two closest were facts the wiki had
already ingested. After the 2026-11-12 redesign, 2 of 33 nudges were acted on.

What he asked for instead: *"activity I did in one place (or action I took in one
area) could be meaningfully applied or useful in another."* That is transfer, and
transfer links share a shape, not words — so the keyword matcher, the browsing and
YouTube sources, the wiki/project/company anchors, the "echo" kind and the
"save to wiki" button were all removed.

## The pipeline

1. **Lessons.** `gather_lessons` reads yesterday's AI-chat log (`read_entry`) and
   keeps the `Learned` and `Accomplished` bullets. Each session heading names its
   project (`### Claude · Townsight · 3:42 PM`), so every lesson knows where it came
   from, for free. Dropped in Python: `None` markers; **bookkeeping** bullets
   (`_BOOKKEEPING_RE`: "Created a ClickUp ticket", "Generated repository review
   report" — they record the work, and on the dry run they matched other projects'
   tickets on the words alone); throwaway session folders (`scratch-…`, `…-8bd0c1`);
   and any subject in `learnings.excluded_keywords` ([preferences](preferences.md)).
2. **Tickets.** `agent/tools/clickup.py:open_tickets` — every item in every Space
   whose status is not of type `closed` or `done` (PodiumBoard's "complete" is
   `done`; without that check 49 finished items came back as open). The **Blog**
   Space is skipped (`SKIP_SPACES`): its tickets are post ideas *about* the work, not
   problems a lesson solves. Blog-post ideas are a separate nudge kind: [blog-spotter.md](blog-spotter.md).
   A ticket nudged in the last `RECENT_NUDGE_DAYS` (7) days is skipped, read from
   the nudge store by exact title.
3. **Match by meaning.** Both sides are embedded with `nomic-embed-text` on the same
   local Ollama (`embed`; nothing leaves the machine). A lesson is never paired with
   a ticket in its own area: `WREN_SYNTHESIS_PROJECT_SPACES` maps each chat project to
   its Space, and an unlisted project counts as its own area. `candidate_pairs` keeps
   the most similar pairs, at most one per lesson and two per ticket, up to
   `MAX_CANDIDATES` (10).
4. **Judge.** One tool-free call per pair, thinking off: *would knowing what he
   learned in A change how he does the ticket in B?* `SCORE: 0-10` plus one `NUDGE:`
   line. Similarity cannot do this alone — see the measurements below.
5. **Push.** Every pair scoring `MIN_NUDGE_SCORE` (7) or more, at most one per
   ticket (the best), becomes a numbered line. Python adds what a tap does:
   `Tap: adds this lesson to "<ticket>".` No fixed count.

A day with no AI-chat log, no tickets, or no pair at 7+ pushes nothing and logs
which. ClickUp unreachable is a WARNING and a quiet run; the embedder failing is a
failed run (`notify_failure`), because without it there are no candidates at all.

## Measurements (2026-12-02)

Scripts and outputs: `docs/reviews/2026-12-02-transfer-*.{py,md}` (gitignored) and
sections 10-11 of `docs/reviews/2026-11-18-nudges-handoff.md`.

- **Embeddings alone** over 30 days (960 lessons × 75 tickets, top 40 cross-area
  pairs): about 5 real transfer links, but the similarity score did not separate
  them — real links at 0.73-0.78, noise at 0.70-0.80.
- **Judge** over those 40 pairs × 3 reps: 120 of 120 replies parsed, scores stable
  across reps. Against hand labels, `>= 7` kept 6 of 7 real links and 9 of 33
  others; `>= 8` kept 4 and 2. He chose 7: *"I'd rather err on the side of getting
  more notifications than less."*
- **Live replay** of four real days through `main()`, push stubbed: 1, 3, 1 and 5
  nudges (10 in 4 days), no Blog tickets, no ticket twice in one push. The old
  engine sent up to 12 a morning.

## Acting on a nudge

The judged pair, not the model, decides the action: every nudge is a **ticket**
nudge. Rows go to `config/nudge_actions.json` (kept 90 days) with the ticket, the
lesson as evidence, the embedding similarity (`match_score`) and the judge's
`score`. The 3 best get an ntfy button (`N → ticket`; ntfy's limit; needs
`WREN_PUBLIC_URL`) that POSTs to `/api/nudges/act` with a signed token that names
one row and lives 7 days ([security-model.md](security-model.md)). The rest are
tapped on `/nudges`.

A tap (`agent/nudge_actions.py:perform`) comments on the ticket, found by title:

```
A lesson from other work on 2026-11-17 that may help here (from Wren's daily synthesis):
- accomplished in Townsight: Updated the newsletter sign-up success page to include ...
```

Facts only — the lesson word for word, its project and its day. Never the model's
line. The row is stamped `done` under the store lock, so a second tap does nothing;
a failed action leaves it open for a retry. Rows from before 2026-12-02 may carry
the retired `wiki` action: they still show on `/nudges` but cannot be performed.

## The /nudges page

Lists every stored row in three groups — **Open**, **Done**, **Dismissed** — with
the ticket it would comment on, the lesson behind it, and the judge's score.
**Add to ticket** calls the same `perform()` as the phone button; **Dismiss** stamps
`dismissed`, and a dismissed nudge can still be acted on later. Backed by
`GET /api/nudges`, `POST /api/nudges/<id>/act` and `POST /api/nudges/<id>/dismiss`
in `chat/routes_nudges.py` (session auth).

## Reading them back

The push is a one-shot alert and the archive was, for its first three weeks, write-
only: `agent/tools/wiki.py` is scoped to the vault's `wiki/` dir, so Wren could
read the user's entire notes wiki and none of her own suggestions. Asked to list
them in chat, she had nothing to call.

`agent/tools/nudges.py` closes that. `list_nudges(days=14)` returns the archive's
bullets as flat, newest-first `{date, text}` rows; the date comes from the
filename, never from anything the model parses. It sits in the deferred `nudges`
tool group (`agent/toolset.py`), pre-loaded on cues like *nudge*, *suggest*,
*recommend*, *notice*. The module also owns `SYNTHESIS_DIR` — the writer imports
`_synthesis_dir` from it — so the reader and the writer can't drift onto
different paths. (The task no longer reads the archive back: its repeat filter
reads ticket titles from `config/nudge_actions.json`, which is exact, where the
archive is model-written prose.)

Its description carries the same anti-fabrication wording as `list_games`: a
"what did you suggest?" tool is a catalogue question, the shape where a small
model answers plausibly from its own head instead of calling anything, and an
invented suggestion is indistinguishable from a real one. It also states that an
empty result is normal — most days produce no nudge — so silence doesn't get
reported back as a fault. Both sentences are pinned by tests.

**The answer is rendered in Python, not written by the model.** Alongside the
rows, `list_nudges` returns `summary`: the finished reply, one `- **date** —
text` line per nudge (or the wording for an empty window). The description tells
the model to send that back unchanged. This was measured on the real 16-row
archive: told to write the rows out itself, the model answered with *"The daily
synthesis note on 'screenwatcher' fits your automation interests"* — a
suggestion that was never sent — on 1 of 3 runs. Transcribing a long list is the
copy-the-content failure [model-constraints.md](model-constraints.md) describes,
and the anti-fabrication sentence doesn't survive it. Relaying the rendered block
instead: 6 of 6 runs reproduced all 16 rows verbatim (one curly apostrophe
normalized to a straight one).

Verified against the live model, 3 runs each of "what have you been suggesting to
me lately?", "list the nudges from the last two weeks", and an out-of-window "what
did you suggest back in March?": 9 of 9 called the tool, the `nudges` group
pre-loaded every time, and the March ask declined ("my nudge history only goes
back 90 days") rather than inventing one.

## Why the archive is not in `raw/`

It was, for two days (2026-07-23 and 07-24), and that was a category error worth
recording. `raw/` is ObsidianWikiAgent's ingest queue: every file it finds there
is treated as a *source* and written up as a wiki page. But a nudge is a question
addressed to the user, not a source. The ingest agent dutifully converted

> "You were exploring LM Studio for local agents—is this worth adding to your
> 'claude-code-agent-architecture' research?"

into the declarative claim *"The current focus involves exploring [[lm-studio]]
… within the research surrounding [[claude-code-agent-architecture]]"* — a
fabrication by restatement, on a dated orphan page whose only content pointed at
two pages already in the graph.

So the archive lives in a sibling directory the ingest agent doesn't walk. It is
still inside the vault (Obsidian browses it fine); it just isn't a source. A
`SYNTHESIS_DIR` pointed back at `raw/` reintroduces the bug — hence the guard
test `test_archive_goes_to_synthesis_dir_not_learnings_dir`.

The retired **wiki** button (2026-11-01 to 2026-12-02) did write to `raw/`,
on a tap, as a fact-only note. On 2026-11-18 it was shown to add nothing: every
AI-chat fact it saved was already ingested from `raw/daily-ai/`, and each tap
also created a stub `wren-nudge-*` page. Nothing in this task writes to `raw/` now.

## Why one call per pair, thinking off

Until 2026-11-12 the whole shortlist went to one call with thinking on. Thinking
tokens share `num_predict`, and that call ran out on 23% of first tries and gave up
on 7 of 117 runs. One pair is a two-line template, which AGENTS.md says runs
thinking off: 0.7s a call, and every dry-run reply parsed. A reply missing either
line is dropped and logged as a WARNING with the counts.

## Tuning

- `MIN_NUDGE_SCORE`, `MAX_CANDIDATES`, `RECENT_NUDGE_DAYS`, `SKIP_SPACES`,
  `MAX_TICKET_CHARS`, `_BOOKKEEPING_RE` in `tasks/daily_synthesis.py`.
- `WREN_SYNTHESIS_PROJECT_SPACES` on `/settings` — add a project there when a new
  repo starts appearing in the AI-chat log, or its lessons will pair with its own
  Space's tickets.
- `SYNTHESIS_DIR` — where the archive is written. Must exist; a missing dir emails
  the nudges instead.
- `WREN_DAILY_SYNTHESIS_BACKEND` routes the judge to a cloud model (default: local
  Ollama). The embedder is always the local Ollama.
- Dry-run any change against real data first (`docs/reviews/2026-12-02-transfer-*.py`
  and a `main()` replay with the push stubbed), and replay the judge 3x on the live
  model before changing its prompt.
