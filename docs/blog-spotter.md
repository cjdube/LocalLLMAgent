# Blog spotter

`tasks/blog_spotter.py`, Mondays 6:15 AM (`local.wren.blogspotter`). It suggests
work from the last 7 days that might make a blog post. Craig runs the blog from
the ClickUp **Blog** Space; this task is only the top of that funnel. It
suggests, he taps.

## What it does

1. **Sessions.** Each `### Claude · <Project> · <time>` block of the AI-chat log
   (`AI-Chat-Learnings-<date>.md`, written by ScribeJay) for the 7 days before
   the run, if it has `Learned` lines. Throwaway session folders and the
   excluded subjects (`learnings.excluded_keywords` in `config/settings.json`) are skipped. A session already
   suggested (its `source` is in the nudge store) is not judged again.
2. **Judge.** One tool-free call per session, thinking off. Reply:
   `SCORE / LESSON / HOOK / WHY`. A session needs 6 or more.
3. **Dedupe.** The same story is often logged twice (one session per repo). Two
   sessions whose notes embed (`nomic-embed-text`) at cosine 0.85 or more count
   as one; the higher score stays.
4. **Already a post?** Every Blog ticket, open or done, numbered in one prompt.
   The model picks a number or 0, three times; Python maps the number back. An
   idea is dropped only when all three picks agree.
5. **Push.** At most 5 ideas, best score then newest, as one push titled "a
   shortlist". The first 3 get a button (needs `WREN_PUBLIC_URL`); all of them
   are on `/nudges` for 90 days.

## The tap

A tap (the phone button, or **File as post idea** on `/nudges`) creates a ticket
in the Blog Space at its opening status (`to do`). Title: the model's lesson
line. Description: the model's reason, the source session, and that session's
own `Learned` lines word for word. What happens to the ticket after that is
Craig's, not this task's.

Dismissing it on `/nudges` is the **no**. Both stamps (`done`, `dismissed`)
stay in `config/nudge_actions.json` as labels for tuning this later.

## The /nudges page

Lists every stored row as **Open**, **Done** or **Dismissed**, for 90 days, with
the same actions as the phone button. Backed by `GET /api/nudges`,
`POST /api/nudges/<id>/act` and `POST /api/nudges/<id>/dismiss` in
`chat/routes_nudges.py` (session auth). The phone button's signed token lives 7
days; after that the page is the way in.

It also shows old rows from daily synthesis, a 5:45 AM job that matched a lesson
from one project to an open ticket in another. It was removed on 2026-12-23: of
the 30 nudges after its 2026-12-02 redesign, 23 were dismissed, and no follow-up
work was found on the tickets behind the 7 taps. History: ClickUp `86bd4ruez`.

## Why a shortlist, not a ranking

Dry runs on 2026-12-02 (`docs/reviews/2026-12-02-blog-spotter.md`, gitignored):

- Craig labelled 20 candidate stories from 30 days: 11 yes, 9 no. With the
  sessions behind his 3 existing lessons-learned posts, that made a 22-row
  answer key.
- Four designs were scored on it, as the chance a yes session scores above a no
  session (0.5 = coin flip): this prompt 0.34, plus his labels as examples 0.36,
  one Learned line at a time 0.46, embeddings only 0.31. **None ordered his
  ideas better than chance.**
- What the score does do is drop routine work: 6 or more kept 13 of his 14 yes
  rows, and about two thirds of all sessions score below 6.
- A rule that the hook had to be a number in the notes cut his own real posts
  (their hook is an incident) and was removed.

So the push says "a shortlist", and the taps are the data. **Re-run the test
after about 50 taps** before trying to rank again.

## Settings

`WREN_BLOG_SPOTTER_BACKEND` picks the model backend (default: the global
`WREN_LLM_BACKEND`, i.e. local). A cloud backend sends a week of session notes
off the Mac: see [llm-backend.md](llm-backend.md).

Run it by hand: `.venv/bin/python -m tasks.blog_spotter`. Install the schedule
with `launchd/install.sh`.
