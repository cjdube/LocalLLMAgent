# Review decisions

Read this before a repository review, audit or security review of this repo,
whether it is run by a person, `/repository-review`, or another AI agent. It
lists risks that are already known and were decided on purpose, so a review
spends its time on new findings.

A listed item may be raised again **only with a fact that changed**: a new
measurement, a new caller, a new exposure. Name that fact in the finding.
Repeating the item without one is noise.

## How to rate a finding here

- **The setup.** One user on one Mac mini. The chat server is reachable only
  over a private tailnet (`tailscale serve`, not Funnel), and every page needs
  a login. There are no other tenants and no public traffic.
- **Severity.** Save P1 for a finding that can break credentials, lose data,
  or be reached by someone other than the owner. A race or a leak that needs
  two rare events at once is P2 or P3.
- **Bring a number.** A performance or growth finding gives the current size
  or rate, and when it would start to hurt. An unmeasured one is deferred
  until someone measures it.
- **Check the live values.** Model context size, caps and timeouts come from
  `config.getenv()`: environment, then `config/settings.json`, then the
  `agent/schema.py` default. Do not assume a library default (for example,
  `OLLAMA_NUM_CTX` is not 8,192).
- **Follow AGENTS.md.** A finding that asks for the opposite of a written
  convention must argue against the convention, not ignore it. For example,
  thread-spawners get an autouse stub in their own test file, not in
  `tests/conftest.py`.

## Closed: do not re-raise

| Item | Decision | Reason |
|------|----------|--------|
| `logs/*.launchd.log` files grow forever | Leave them (2026-08-05; again 2026-12-20) | About 15–18 MB a year, and nothing reads them whole: `/logs` reads a 512 KB tail, and `log_inspector` skips them. Rotation fails because the chat server holds the file open. Dropping the stdout handler under launchd was also declined. On disk pressure, truncate in place (`: > file`). See [logs.md](logs.md). |
| Chat history is lost on restart | Deliberate (2026-07-09) | Facts persist through the memory tools, not transcripts. Saving full histories would also add context pressure. |
| `send_email` has no recipient field | Deliberate | It always sends to `BRIEF_TO_EMAIL`, so a prompt injection cannot pick an address. A recipient field needs its own design and is not a bug. |
| `advance()` drops tool calls after a gated write in one batch | Deferred (2026-07-09) | The model emits one tool call per turn, so this never fires. Reopen if `OLLAMA_MODEL` moves to a model that batches calls. The `advance()` docstring and a logged warning record it. |
| The mail watcher records a failure before it pushes the alert | Accepted (2026-10-14) | It loses one alert only if ntfy and email are both down. The 08:00 `log_inspector` rollup still reports it. |
| `log_inspector` alerts on a failure that was already fixed | Accepted (2026-07-26) | The alert is true: something did break inside the 24-hour window. |
| Old `token=` values in `logs/wren.launchd.log` | Left on purpose (2026-12-03) | Logging them was fixed. The logged values were single-use or expired within an hour, so they are spent. |
| `agent/nudge_actions.py:perform()` holds the store lock across the ClickUp call | Deliberate | A double tap must not create two tickets. The code comment says so. |
| No daily nudges linking a lesson to another project's ticket | Removed (2026-12-23) | 23 of the last 30 were dismissed and no follow-up was found on the 7 tapped. The "work happened but the ticket did not move" idea was closed the same day: 8 flags on 69 tickets, none real. The weekly blog ideas stay. |
| ntfy pushes carry signed action keys | Checked (2026-12-03) | The self-hosted topic refuses anonymous reads (403), and the publish token cannot read. |

## Deferred: real, with a trigger to act

| Item | Act when |
|------|----------|
| `get_events_in_range` does not page past 250 events | A wide calendar range is needed in a tool answer. |
| `memory.recall()` needs the whole query as one substring | The memory store grows enough for missed recalls to show. |
| Vault scans and `git` calls on request threads (`/wiki/review`, `/api/vault_health`) | A page feels slow, after it has been timed. |
| `chat/insights.py` holds `_RUNS_CACHE_LOCK` / `_TASKS_CACHE_LOCK` while it reads logs | The dashboard feels slow, after it has been timed. With one user nothing queues behind these locks. |
| `tests/test_conftest.py` asserts only 6 of the redirected `config/` stores; `PLUGINS_PATH` is redirected per file | `tests/conftest.py` next changes. `PLUGINS_PATH` is only read by Wren's code, so a test cannot damage it. |
| The Blog ticket list in the `blog_spotter` prompt has no cap | The Blog Space nears a few hundred tickets. The limit is near 800 at the live `num_ctx`. |
| Two jobs at Sunday 20:00; `starred_blurbs` fetches missing READMEs again each week | The Sunday logs show GitHub rate-limit errors. |
| `agent/migrate_settings.py` rewrites `config/.env` in place | The migration has to run again. It makes a backup first. |
| Naive `datetime.now()` / `date.today()` in prompt and header helpers | The Mac's time zone stops matching `TIMEZONE`, or Wren runs on another machine. |
| The game proxy passes encoded `?`/`#` and follows redirects | A game takes input from other people, or the server is exposed beyond the tailnet. |
| Counts in `README.md`, `ANALYSIS.md` and `docs/` go out of date | The next docs pass. Replace the counts with names instead of updating them. |

## Keeping this file current

When the owner declines or defers a review finding, add a row here in the
same commit as the decision, with the date and the reason. When an item is
fixed, delete its row.
