# Background tasks

Hand a multi-step job off to run detached from the chat turn; Wren works it and
pushes the user a summary when it's done. The chat tool `run_in_background`
(`agent/tools/background.py`) enqueues a job; the launchd poller
`tasks/bg_worker.py` runs one job per invocation and exits. State lives in
`config/bg_jobs.json`, written atomically under a cross-process file lock
(`agent/store.py`) so the chat server, the worker, and the approval endpoint
never clobber each other.

Starting a background task is itself confirmation-gated in chat
(`run_in_background` ∈ `toolset.WRITE_TOOLS`), so a job only runs because the user
tapped to start it.

## Execution posture — "A + push-to-approve"

A background run has no human present to confirm, so it can't be allowed to
write anything on its own. The worker **reads / researches / drafts freely**, but
the moment it wants any write (`toolset.WRITE_TOOLS` — e.g. `create_task`,
`log_calendar_event`, `send_email`) it **pauses** the job and pushes the user a
tap-to-approve notification. The next poll resumes the job once he's decided. So
untrusted content pulled mid-task can never trigger an unattended write.

Tools that write **prompt-visible state** — `remember`/`pin`/`recategorize`/
`archive`/`forget` and `write_skill`/`delete_skill` — are removed from a
background run's toolset entirely (`toolset.UNATTENDED_EXCLUDED_TOOLS`), not just
approval-gated: pinned memories and skills feed *future* system prompts, so a
poisoned page read mid-job must not be able to plant a durable instruction that
outlives the job, even behind a tap. The read side (`recall`, `read_skill`)
stays available. The background-management tools themselves are excluded too — a
job spawning or polling jobs is never useful, and `run_in_background` would let a
job replicate.

Until 2026-12-03, reversible *internal* writes to the user's own account
(creating a task, recoloring an event) ran unattended on a chat job. A page the
job read could steer them, so they pause now too. The whole policy is a few
editable sets in `agent/toolset.py`: `WRITE_TOOLS` (require approval),
`UNATTENDED_EXCLUDED_TOOLS` (don't offer at all), and
`MAIL_JOB_SAFE_TOOLS` below — reached through the two origin functions below,
never read directly by the worker.

## Where the job came from changes what is gated

A job built out of an email goes further. Its words were written by a
stranger, so even a read that takes a URL is gated — the URL could carry
mailbox content out.

So a job carries an `origin`, set at queue time (`background.start_job`). The
worker passes it to **two** functions in `agent/toolset.py` and never a tool
list: `confirm_set_for(origin)` says what pauses for a tap, and
`excluded_for(origin)` says what is not offered at all.

| Origin | Set at | Gates | Not offered |
| --- | --- | --- | --- |
| `"chat"` (default) | the user asking Wren, via `run_in_background` | every write (`CONSEQUENTIAL_TOOLS \| WRITE_TOOLS`) | `UNATTENDED_EXCLUDED_TOOLS` |
| `"mail"` | `tasks/mail_watcher.py`, on a `Wren/Do` email | everything except `MAIL_JOB_SAFE_TOOLS` | `UNATTENDED_EXCLUDED_TOOLS` |
| `"clickup"` | `tasks/clickup_watcher.py`, on a `wren-*` tag | every write (`CONSEQUENTIAL_TOOLS \| WRITE_TOOLS`) | the same, less `comment_on_clickup_task` |

Three design points worth keeping:

- **`run_in_background` has no `origin` parameter.** It is the model-facing tool,
  and text in the model's context must not be able to choose its own gates.
- **`MAIL_JOB_SAFE_TOOLS` names what is safe, not what is dangerous.** A tool
  added later is gated for mail jobs until someone classifies it, so forgetting
  costs an extra tap rather than an ungated write. See
  [mail-watch.md](mail-watch.md) for what earns a place on that list.
- **Excluded and gated are different answers, not degrees of the same one.**
  Excluded means the model may not do this; gated means the user does it and the
  model drafts it. The ClickUp row is the only place they diverge: leaving a
  comment is the entire job, so denying the tool would make the feature silently
  do nothing — it is gated instead, and the text is on the phone before it
  lands. See [clickup.md](clickup.md#what-the-origin-buys).

## Job lifecycle

```
pending ──(worker)──▶ done | failed
        └─(worker)──▶ awaiting_approval ──▶ approved | denied ──(worker)──▶ …
                                             └─(24h)──▶ expired
```

- **pending** — enqueued (or resumed after an approval); the next poll acts on it.
- **awaiting_approval** — the worker hit a consequential action and pushed for
  approval; the job's full conversation + the paused call are persisted.
- **approved / denied** — the user's decision; the next poll resumes from *after*
  the resolved call. The resolved state is persisted **before** the run
  continues, so a transient failure + retry can't execute an approved
  consequential action twice.
- **expired** — approval was not received within 24 hours; the paused call and
  conversation are discarded and one final phone notification is attempted.
- **done / failed / expired** — terminal. Terminal jobs older than 14 days are
  pruned on the next write, and only the newest 500 total records are retained.
  At most 100 unfinished jobs may be queued; a new handoff is refused once that
  bound is reached rather than growing the 30-second polling store indefinitely.

## Approval by phone

The approval push carries two ntfy action buttons (Approve / Deny) that POST to
`/api/bg/resolve` on the chat server. Each button URL embeds an **HMAC-signed,
time-limited token** (`agent/tools/background.py`, signed with `FLASK_SECRET_KEY`,
~1h expiry). The endpoint is token-authenticated rather than session-
authenticated — one of the two mutating routes reachable without the login cookie
(the other is `POST /api/nudges/act`, for nudge buttons), because the phone's ntfy
app calls it directly. Single-use falls out of the
state machine: `resolve_job` only acts on an `awaiting_approval` job, so a replay
finds nothing to do. A real transition is acknowledged with a confirming push
("Approved" / "Denied"), since the ntfy buttons have no selected state of their
own.

If the buttons expire (their token lifetime passed) or never rendered
(`WREN_PUBLIC_URL` was unset when the job paused), the worker **re-pushes** an
`awaiting_approval` job once per token lifetime, up to three reminders. It then
stays quiet until the 24-hour decision window closes and the job becomes
`expired`; this keeps a missed tap recoverable without sending hourly pushes
forever. During the window there is also a CLI fallback:
`python -m agent.tools.background --approve <id>` / `--deny <id>`.

## Failure handling

Transient errors — the model runner restarting, a network blip — don't
terminally fail a job. The worker leaves it actionable with a bumped attempt
counter and the next poll retries, marking it `failed` only after
`MAX_TRANSIENT_ATTEMPTS`. Transient classification covers both the Ollama path
(`OllamaUnavailable`, which `agent/loop.py` raises for every connection or
timeout error) and the Gemini path
(`google.genai` 5xx / httpx transport errors) when a task is cloud-routed.

**Crash caveat:** a job whose *process* is killed mid-run (not a caught error)
stays in its pre-run status and is retried from its last persisted point. Every
write pauses for approval, and approved writes are protected by the
persist-before-continue boundary above.

## Storage & config

- `config/bg_jobs.json` — the job store (pruned on write; capped list for the
  model's context).
- `WREN_PUBLIC_URL` — the base URL the ntfy approval buttons POST back to; unset
  means pushes still go, just without tap-to-approve buttons (CLI fallback then).
- `FLASK_SECRET_KEY` — signs the approval tokens (shared with the chat session
  cookie; no extra key to manage).
