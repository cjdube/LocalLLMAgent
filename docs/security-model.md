# Security model / trust boundaries

The threat model here is deliberately small: a single user, a Tailscale-only
network surface, and a local model with no outbound API by default. Two
boundaries are worth stating explicitly — the **network** one (who can reach
Wren) and the **prompt-injection** one (what untrusted text can make her do).

## Network

The chat/dashboard server binds to `127.0.0.1` (override with `WREN_CHAT_HOST`).
`tailscale serve` reverse-proxies to that loopback address, so nothing needs to
listen on the LAN.

Access is gated by a 256-bit hex token (`WREN_CHAT_TOKEN`) compared in constant
time; the token cookie is the only credential. The token's entropy already makes
brute-force infeasible, but `/login` also applies a per-client failed-attempt
throttle (`LoginThrottle` in `chat/login_throttle.py`) as defense-in-depth — a
handful of wrong guesses trigger a short, backing-off lockout. The tuning stays
lenient enough that a legitimate mistyped token doesn't durably lock the single
user out. Behind `tailscale serve` the throttle keys on the `Tailscale-User-Login`
header (set by the proxy, trusted only from loopback), so another tailnet user's
wrong guesses lock out that user, not the owner.

A session cookie carries a short hash of the token it was opened with
(`chat/auth.py`). Changing `WREN_CHAT_TOKEN` and restarting therefore signs every
device out — the way to cut off a lost phone. **Log out** on `/settings`
(`POST /logout`) signs out just the device you are on.

Every response carries hardening headers — `Content-Security-Policy`,
`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`,
`Referrer-Policy: no-referrer` — against clickjacking and any future markup slip
(`_security_headers` in `chat/server.py`). The CSP still allows `'unsafe-inline'`
for style/script because the pages carry their logic in inline blocks; the
`self` + `frame-ancestors 'none'` policy is the meaningful win, and tightening to
nonces would mean moving that JS into `/static`.

### The endpoints without a session cookie

`POST /api/bg/resolve` is exempt, because a background-task approval button on
the phone calls it directly from the ntfy app. It's authenticated instead by an
HMAC-signed, ~1h-expiry, effectively single-use token
(`background.make_approval_token`, signed with `FLASK_SECRET_KEY`), and it does
exactly one thing — flip one already-model-proposed job to approved/denied — so
even a leaked token has a bounded blast radius. Single-use falls out of the job
state machine rather than a token store: `resolve_job` only acts on an
`awaiting_approval` job, so a replay finds nothing to do. Every hit is logged.
It's POST-only: a mutating GET invites prefetchers and leaves the token in more
access logs than it needs to. The access log that does see it is filtered
(`_RedactTokens` in `chat/server.py`), so `token=` is written as `REDACTED`.

`POST /api/nudges/act` (`chat/routes_nudges.py`) is exempt for the same reason:
it backs the numbered buttons on a nudge. Its token names one
stored nudge and lives 7 days; single-use comes from the row's `done` stamp,
checked and set under the store lock. The action is fixed in Python when the
nudge is made — comment the facts on one ClickUp ticket, or create one ticket
in the Blog Space — so a leaked token can do only that one thing, once. Both actions
can send data off this machine; see
[Cloud backends widen the boundary](#cloud-backends-widen-the-boundary).

## Prompt injection

Untrusted external text flows into model prompts from several tools: Tavily
search results, fetched web pages, GitHub `recent_changes`, incoming email on the
`Wren/Watch` and `Wren/Do` labels, ClickUp Task titles and descriptions,
opportunity-scout feeds (SEC EDGAR, ATS boards, HN), and the vault pages
ScribeJay writes from AI-chat transcripts, browsing and video history. Any of these could contain text crafted to steer the model.
The blast radius is contained by design, in layers.

**Chat is the only place the model drives tool-calling freely**, and every write
tool there is confirmation-gated in code (`confirm_before` in `agent/loop.py`,
sourced from `toolset.WRITE_TOOLS`) — not merely requested in the prompt, so it
doesn't depend on a small local model reliably remembering to ask. The model
cannot send an email, create a calendar event, or write a memory without an
explicit user "yes".

The confirmation card shows the *substance* of the pending action, including the
email's **recipient** and a preview of its **body** — not just the subject — so an
injected or hallucinated message can't be approved sight-unseen. The recipient
isn't the model's to choose anyway: the model-facing `send_email` accepts only
what its schema declares (subject, body) and pins the recipient to
`BRIEF_TO_EMAIL` (`email.send_email_tool`), so an injected `to=` argument is
dropped rather than silently honored — the loop's `fn(**fn_args)` dispatch would
otherwise forward it. The chat card and the background approval push render
through the same describers (`toolset.describe_call` /
`describe_call_detail`), so the two surfaces can't drift on what they disclose.
Two drift-guard tests (`tests/test_toolset.py`) hold this. The first fails if a
newly gated tool has no describer, since the fallback would show raw JSON on the
one surface a human reads before approving. The second fails if any argument the
model can supply is rendered by *neither* describer — asserting a describer
merely exists is not enough, because a card can be perfectly readable and still
omit the part that matters. `add_clickup_task` hid `tags` that way, and a tag is
not decoration: `tasks/clickup_watcher.py` treats `wren-research` and
`wren-context` as job triggers. The same describer also read `args["list"]` where
the schema says `list_name`, so that branch never fired at all and the card never
named the List. `CARD_EXEMPT_ARGS` in that file lists what a card may leave out
and why — an opaque id the card resolves to a title, or an internal field that is
not the model's content — and a third case fails if an exemption names an
argument that no longer exists.

**The prose scheduled tasks keep the model out of the write path entirely.**
`morning_brief`, `blog_spotter`, `opportunity_digest`, `project_scan` and
`starred_blurbs` use the tool-free `complete_text` path — the model only writes
narrative prose and scores, it never calls a tool, so injected instructions have
nothing to actuate.

Two tasks go further and use **no model at all**, which removes the surface
rather than containing it. `log_inspector` scans logs in pure Python — a health
check that called the model couldn't report that the model is down. And in
`clickup_watcher` the tag *is* the decision: `wren-research` / `wren-context`
selects a prompt Python then fills in, so there is no classification step for
injected Task text to steer. (Its reason was Ollama's single slot, not security,
but the surface is gone either way.) The job that tag **queues** does drive the
model — and pauses for a tap on every write, because the user tagged the item and
walked away.

**Rendered output is escaped and scheme-validated.** All model output rendered to
HTML is `html.escape`d and any URL passes a scheme allow-list
(`tasks/_urls.py:safe_url`, the single copy every emitter imports)
before it reaches a page or an email, so injected output can't smuggle scripts or
`javascript:`/`data:` links in. The browser pages assign every model- or
log-derived string via `textContent`, never `innerHTML`.

**Long-term memory is a *persistence* vector.** A fact saved from untrusted text
("remember what that page said") is injected into every future system prompt. So:
capture is explicit and user-initiated, never a background scrape; the writes
(`remember` / `pin` / `recategorize` / `forget`) are confirmation-gated; and
pinned facts are rendered under a heading that frames them as reference facts to
recall, *not* instructions to act on (`memory.render_memory_block()`). `forget`
is gated too, so a poisoned memory can't be silently pruned to cover tracks. See
[memory.md](memory.md).

**Background tasks run detached, with nobody present to confirm** — so they
follow an **"A + push-to-approve"** posture (`toolset.confirm_set_for()`). The
worker reads, researches, and drafts freely, but any write (`toolset.WRITE_TOOLS`
— `create_task` as much as `send_email`) *pauses* the job and is pushed to the
phone for a tap-to-approve decision before it runs — the tap gets an immediate
confirming push ("Approved" / "Denied"), since the ntfy buttons have no selected
state of their own. So untrusted content pulled mid-task can never trigger an
unattended write: the "no human in the loop" leg of the injection
trifecta (untrusted input × consequential action × no confirmation) is removed
for every write.

Going further, the tools that write **prompt-visible state** —
`remember`/`pin`/`archive`/`recategorize`/`forget` and
`write_skill`/`delete_skill` — aren't in a background run's toolset **at all**
(`toolset.UNATTENDED_EXCLUDED_TOOLS`), not merely gated. Pinned memories and
skills feed *future* system prompts, so a poisoned page read mid-job must not be
able to plant a durable instruction that outlives the job, even behind an
approval tap. The read side (`recall`, `read_skill`) stays available.

**A job whose task text came out of an email gates far more.** The posture above
is calibrated to a task the user typed. `tasks/mail_watcher.py` queues a
`Wren/Do` email as a job with `origin="mail"`, and `toolset.confirm_set_for()`
then gates every tool outside `toolset.MAIL_JOB_SAFE_TOOLS` — including
reversible internal writes, and including read-only tools that take a
model-chosen URL or query (`fetch_webpage`, `search_web`, `evaluate_app`,
`evaluate_against`, `research_company`), since a URL is an exfiltration channel
whatever it fetches. The set is written as an allow list precisely so a tool
added later is gated by default; `run_in_background` takes no `origin`, so the
model can never place its own job on the looser branch. See
[mail-watch.md](mail-watch.md).

The same set also excludes `run_in_background`, `list_background_jobs` and
`get_job_result`, for a separate reason: a background job has no business
spawning or inspecting background jobs. That closes a job-queue recursion, not
an injection path. Starting a background task is itself confirmation-gated in
chat, so a job only runs because the user said to. See
[background.md](background.md).

## The rule, and where the policy lives

> The model can actuate a **consequential** write only with an explicit human
> "yes" — a tap in chat (`advance()` / `confirm_before`), or a phone approval for
> a background task's external/irreversible action.

No write runs *unattended*. Until 2026-12-03 a chat-started background task
could make a reversible, internal write (creating a task, recoloring an event)
without a tap; a page it read could steer that, so every background origin now
gates all of `WRITE_TOOLS`.

That whole line is three editable sets in `agent/toolset.py`:

| Set | Meaning | Move a tool here to… |
|---|---|---|
| `WRITE_TOOLS` | chat pauses for a tap | require confirmation in chat |
| `CONSEQUENTIAL_TOOLS` | external/irreversible; every background origin gates it | mark it as one the user cannot take back |
| `UNATTENDED_EXCLUDED_TOOLS` | removed from a background run's toolset entirely | deny it to background runs outright |

`CONSEQUENTIAL_TOOLS` is a subset of `WRITE_TOOLS`, and a test enforces it. If
new work ever wires the model to a write tool, hold this boundary — gate the
consequential ones, or keep the model out.

## Cloud backends widen the boundary

The local-first default means nothing about the user's day leaves the machine at
runtime. Selecting a cloud backend (`WREN_LLM_BACKEND` / `WREN_<TASK>_BACKEND`,
or tapping the frontier-escalation button) **sends that task's tool results and
conversation history to the provider**. `bg_worker` is the sharpest case, since
it ingests untrusted web content *and* runs unattended — pointing it at a cloud
backend is the riskiest single switch. See [llm-backend.md](llm-backend.md) and
[frontier-escalation.md](frontier-escalation.md).

Cloud spend has a hard daily stop: once the usage ledger's estimate for today
reaches `WREN_CLOUD_DAILY_USD_CAP` (default $5), `_llm_chat` refuses every cloud
call until midnight. A runaway loop costs at most that much.

Two nudge buttons write to ClickUp, only on a tap. A **ticket** tap (old rows
only; the job that made them was removed on 2026-12-23) posts the
nudge's facts (the lesson word for word, its project and day) to the matched
ticket as a comment. A **blog** tap creates a ticket in the Blog Space with the
session's Learned lines and the spotter's one-line reason. Neither sends
anything elsewhere.

## The build worker is the widest capability

`tasks/build_worker.py` runs Claude Code unattended with plain `Bash` and
edits accepted. The approval is the plan you wrote plus the `wren-build` tag
you added by hand, so the risk is model error, not an attacker. Its worktree
links the live `.venv` and the real `config/.env`, so a run can read every
secret Wren holds and can change the interpreter every Wren process uses. The
deny list blocks git writes by prefix only. The after-run proof catches a
commit in the worktree or the main checkout, a package change, and a
`config/.env` change, and reports each one. If the ClickUp workspace ever gains
a second person who can edit task descriptions, this boundary needs a fresh
look. See [clickup-build.md](clickup-build.md).

## The page shells sit outside the directory Flask serves

Flask registers `/static/<path:filename>` itself, over `chat/static/`. That route
runs **before** any handler here and authenticates nothing — which it must,
because the login form is rendered to callers who have not authenticated yet and
pulls its icons from `/static/`.

Every gate in `chat/server.py` is a per-handler `if not _authenticated()`; there
is no `before_request`. So while the page shells lived in `chat/static/`,
`GET /dashboard` correctly returned the login form while `GET
/static/dashboard.html` returned the whole page to anybody. The shells hold no
data — their APIs still answer 401 — but they do hold the complete internal API
surface, all inline JS, and the name of every routine, on the one
internet-adjacent surface there is.

They live in `chat/views/` now (`VIEWS_DIR`), which that route cannot reach, and
which `_view_page` and `/` read directly with `send_from_directory`. The property
is structural rather than a rule to remember: a page is private because of the
directory it is in.

Closing `/static` outright is **not** the fix — it breaks the login page's icons,
and nothing else would notice. `tests/test_server.py` pins both halves: no shell
is reachable under `/static/`, and `favicon.svg` / `apple-touch-icon.png` /
`nav.js` still are. A third case pins that the shells exist in `views/` and are
absent from `static/`, so the first case cannot pass by the files simply having
been deleted.

## A secret's value never leaves the process

`/settings` renders a field for every configuration key Wren has, which makes
`chat/routes_settings.py` the one route here that both reads the whole
configuration and writes it. Ten of those rows are marked `secret: true` in
`agent/schema.py`.

For those rows the API sends **no `value` key at all** — absent, not redacted,
not an empty string — and only `is_set`. The distinction is the point. A
redacted value is a key a later edit to the page can render by mistake, or a
placeholder that gets submitted back verbatim; an absent one cannot be either.
`config.set_value` refuses a secret whatever the caller is, so there is no
write path either.

Secrets therefore stay in `config/.env`, the file already treated as the
credential store, and are never copied into `config/settings.json`.
`agent/migrate_settings.py` leaves every one of them exactly where it is:
moving a credential into a second file to gain a set/not-set indicator that
already works is a net loss.

`tests/test_routes_settings.py` sets **every** key in `schema.secret_keys()` to
a marker string and asserts none of them appears anywhere in the response body
— not just in its own row. A secret leaking through the `preferences` blob or
inside a startup-warning string would pass a per-row assertion, and that is the
shape this guard exists to catch.

The form script is subject to the section above: `chat/static/settings-form.js`
is public, so it carries no keys, no values and no copy of the schema. It
renders only what the gated endpoint hands it, and inserts every string with
`textContent`.

The save is logged with **key names only**. A configuration change is worth an
audit line, and the values are what the rest of this is protecting. Both
halves are asserted: the key appears in the log, the value does not.

## Credentials never ride out inside an error string

`requests` puts the request URL — query string and all, unredacted — inside its
exception messages: `raise_for_status()` raises "401 Client Error: Unauthorized
for url: <url>", and a `ConnectionError` carries "Max retries exceeded with url:
<path?query>". Almost every API here authenticates by header, but
`fetch_forecast()` in `agent/tools/weather.py` passes its key as `appid=` in the query string, so
that exception text *is* a live credential.

That matters because the `{"error": ...}` dicts those exceptions become do not
stay local. They are rendered into the morning brief and **emailed**, handed to
the model as a tool result, and written to `logs/`. Between 2026-07 and
2026-09-02 a single failed weather call sent the OpenWeatherMap key to
`BRIEF_TO_EMAIL`.

`agent/tools/_http.py:redact_query_values` now blanks the value of every query
parameter on **every** branch of `http_error`, including the catch-all — an
exception type nobody anticipated is exactly the one that would carry a URL out.
Parameter names survive, so the message still says which call failed. The rule
for new work: a credential belongs in a header, and if it cannot be, assume its
exception text is public.

The tests that missed this are worth knowing about. `tests/test_weather.py` and
`tests/test_http.py` both built `HTTPError(response=resp)` with **no message**,
then asserted `startswith("HTTP 401")` — green for months against a string that
could not contain a URL. The replacements build the exception the way `requests`
does, and were confirmed to fail with the redaction disabled.

## Related

- `AGENTS.md` — the "Untrusted content boundary" and data-sourcing rules that
  govern new capabilities.
- [background.md](background.md) — the approval flow and exclusions in full.
- [memory.md](memory.md) — why the memory writes are gated, and the friction
  tradeoff.
- [settings.md](settings.md) — the settings page in full: the schema table, the
  four-layer resolve, and why the environment still outranks the file.
- Periodic audits of this posture land in `docs/reviews/`, which is
  gitignored — deliberately, so a link here would break a fresh checkout.
