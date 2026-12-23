# Weekly newsletter

Craig shares the week's high points with a small, hand-picked list. Wren suggests
items with first-draft text on `/newsletter`; he picks, edits, makes a Gmail draft and
sends.
**Wren never sends it, and never holds the reader list.** Plan and history:
ClickUp `1k5u5p51g28`.

## The weekly job

`tasks/newsletter.py`, Mondays 6:30 AM (`local.wren.newsletter`), after ScribeJay
has written Sunday's chat log. It covers Monday to Sunday; a late run covers the
same week.

1. **Gather.** Tickets finished in the week (`finished_tickets`, by the local finish
   day; `won't do` and cancelled ones do not count), and every `Accomplished` and `Learned` line of
   the AI-chat log. Repository reviews and bookkeeping lines are dropped.
   Finished subtasks count. Prices and contact details are taken out.
2. **Hold.** The privacy rules below. A held item never reaches the model.
3. **Pick.** The model reads the whole week at once, one call for each kind: Business,
   Release, New, Learned. It names a story and the numbers of its lines, and Python
   maps them back. New reads the tickets alone, five times, and
   the most frequent answers win. At most 8 stories.
4. **Drop repeats.** A story made of lines another story used, or one that is the same
   (embeddings at 0.84 or more) as one on the list or one he kept in the last 8 weeks.
   Two different version numbers are never one story.
5. **Draft.** A headline and two sentences for each story, from its own lines.
6. **Push** a count and a link, never an item's words.

**The week so far.** The page can start the same job for the current week
(`--this-week`, through the dashboard's `RunManager`), so he can build the list over
the week. It reads up to now, and sends no push. Today's work is there only as
finished tickets, because the chat log is written at night. A later
run, Monday's too, adds a story only when it has a line that no run read before, and
only while fewer than 8 are kept or undecided.

ClickUp down is a failed run. A missing chat-log day is not: the page names the day.

## Privacy, in code

The model is never asked whether something is private.

- **Allowed Spaces.** `WREN_NEWSLETTER_SPACES` names what may be read. A new Space is
  left out until it is added. A chat project follows its Space
  (`WREN_SYNTHESIS_PROJECT_SPACES`).
- **Never read.** `WREN_NEWSLETTER_NEVER`: a chat session with one of these words is
  dropped whole from the raw text, a ticket with one is dropped, and a Space whose
  name has one is not asked for. The words live in settings because this repo is
  public. **An empty list stops the job and the copy.**
- **Hold back.** `WREN_NEWSLETTER_HOLD` (names) and messages to someone. Held items show
  on the page with the rule, and no draft. A chat session with one of the names is
  about that person: only its lines with the name are listed, as held, and its other
  lines are dropped, because they say a first name or a short form. **A short form in
  another session gets through, so add short forms to the list too.**
- **Prices and contact details** are taken out of the text first. Holding an item for
  an address in its notes cost 4 of Craig's 18 keeps.
- **A warning** is on a story with a business word, or from a VibeFoundry chat, because
  it can hold client details. The business words used to hold an item, and that hid
  the biggest story of the first week.
- **The final check** (`compose`) runs the same rules over the note, headlines and
  text he is about to copy. He can let a rule through until those words change; a
  never word cannot be let through.
- **Local model only.** Every call passes `backend="ollama"`, so `WREN_LLM_BACKEND`
  cannot send these notes off the Mac. The job's log has ids and counts, no words.

Rules catch known words only. On the first real run the model drafted an item that
named three clubs he had just emailed; that is where "messages to someone" comes
from. His review stays the last check.

## The page

The week list starts with **This week so far**. Picking it the first time starts a
look; **Check for new items** looks again. New items go to the end, so he can keep
typing.

Keep, Skip or Private; edit the headline and text; pick the section; Move up. The
first kept item is the top story, and its label names its section. He writes the opening note. Two
closed lists, tickets that were left out and held items, let him add an item to the
list and write it himself. **Add your own update** puts in an empty item, already kept, for
something Wren did not find; it gets the same final privacy check. Changes save as he types to `config/newsletter.json`,
kept a year. A second run of the job never overwrites them.

`WREN_NEWSLETTER_TITLE` and `WREN_NEWSLETTER_FOOTER` are the first and last lines. The
subject is the title, a dash and the week's dates. **Copy newsletter** puts a designed
version and a plain one on the clipboard, so a paste into Gmail keeps the design.
Python builds both and escapes every word; the model never writes HTML.

**Make Gmail draft** puts the same two versions in his own Gmail Drafts, addressed to
him; he adds his Gmail contact label to Bcc and sends. The route composes again, so a
draft cannot skip the final check. Each press makes a new draft: one he has edited in
Gmail is never changed. It needs the `gmail.compose` permission.

## Testing the model

```
.venv/bin/python -m evals.newsletter_eval 2026-12-14 2026-12-20 --runs 2
```

It prints the stories for a past week and stores nothing. The output is private.

The first version scored each line alone, 0 to 10. On 2026-12-23 it found 2 of the 5
stories Craig named for the week. Of the other three, a business word held one, one was
in small pieces that each scored 3, and one (reader growth) is in no source.

| Same two weeks of text, 2026-12-23 | Of the 4 stories in the data |
|---|---|
| Score each line, `gemma4:26b-mlx` | 2 |
| Whole week, one call, first brief, `gemini-3.8-flash` | 2, both runs |
| Whole week, one call for each kind, this brief, `gemma4:26b-mlx` | 4, in 10 of 10 runs |

So the brief and the input mattered more than the model. The brief was written after he
named the stories, so the last row is not a blind test: his keep and skip choices in the
next weeks are. The drafts still make small mistakes. One gave the wrong version number.
