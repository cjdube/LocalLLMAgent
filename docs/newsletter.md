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
2. **Hold.** The privacy rules below. A held item never reaches the model.
3. **Score.** One call per item, thinking off, 0-10. 4 or more goes on the list. An
   app release ticket is listed by its title: its notes list small fixes, and the
   model scored it 3.
4. **Merge.** Embeddings at 0.84 or more are one story, kept under its ticket. Two
   different version numbers are never one story. The merged item takes the strictest
   rule of its parts. A story he kept in the last 8 weeks does not come back.
5. **Draft.** A headline and two sentences for the best 12.
6. **Push** a count and a link, never an item's words.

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
- **Hold back.** `WREN_NEWSLETTER_HOLD` (names), money amounts, business words, and
  messages to someone. Held items show on the page with the rule, and no draft.
- **Contact details** are scrubbed first. Holding an item for an address in its notes
  cost 4 of Craig's 18 keeps.
- **VibeFoundry chat lines** can hold client contract details, so a good one starts as
  Private with no draft.
- **The final check** (`compose`) runs the same rules over the note, headlines and
  text he is about to copy. He can let a rule through until those words change; a
  never word cannot be let through.
- **Local model only.** Every call passes `backend="ollama"`, so `WREN_LLM_BACKEND`
  cannot send these notes off the Mac. The job's log has ids and scores, no words.

Rules catch known words only. On the first real run the model drafted an item that
named three clubs he had just emailed; that is where "messages to someone" comes
from. His review stays the last check.

## The page

Keep, Skip or Private; edit the headline and text; pick the section; Move up. The
first kept item is the top story, and its label names its section. He writes the opening note. Two
closed lists, skipped (closest calls first) and held, let him add an item to the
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

`evals/newsletter_eval.py` scores the items Craig marked keep or skip, or runs the
real chat log for some days. The marks and items are private, so they are a path,
never a file here.

```
.venv/bin/python -m evals.newsletter_eval --key <key.json> --weeks 1,3
.venv/bin/python -m evals.newsletter_eval --log 2026-12-09 2026-12-15 --never <word>
```

Results of 2026-12-23: 113 items over four weeks, 18 keep and 95 skip. Two weeks were
used to adjust the prompt and two were held back. Pass mark: 8 of 9 keeps on the
held-back weeks, at a score of 6 or more. **No model passed.**

| Held-back weeks | Keeps found | Runs |
|---|---|---|
| `gemma4:26b-mlx`, score 6 or more | 6 of 9 | 3 |
| `qwen3.8:27b-mlx`, score 6 or more | 7 of 9 | 1 |
| `gemma4:26b-mlx`, score 4 or more | 7 of 9 | 3, read after the test, so not blind |

Craig chose 4, with the near misses on top of the skipped list. **Run the test again
after about four issues**, with the new choices in `config/newsletter.json`. Leave
out items whose source is `you`: Wren never scored them.
