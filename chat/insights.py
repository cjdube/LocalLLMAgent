"""Dashboard data layer for Wren.

Everything the dashboard shows is already on disk — this module reads and parses
it, with no Flask (or other web) imports so it stays unit-testable and runnable
standalone:

    python -m chat.insights                 # list discovered tasks
    python -m chat.insights morning_brief   # dump parsed runs for one task

Three sources:
  - launchd/*.plist  -> the schedule for each task (discover_tasks)
  - logs/<name>.log  -> run history, parsed from the task loggers' own markers
  - tool schemas     -> Wren's capabilities (describe_tools, given the lists
                        server.py already assembles)

Task discovery also reaches into sibling repos named by WREN_EXTERNAL_TASK_ROOTS
— see _external_roots() and docs/external-tasks.md.

system_map() additionally pulls the memory store, wiki page names, and saved
skills (via their agent.tools modules) to feed the /map visualization.
"""

import json
import logging
import os
import plistlib
import re
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

from agent import config
from agent.loop import active_model_label
from agent.tools.memory import recall
# _git is the same "degrade to None, never raise" wrapper project_scan reads its
# checkouts with (timeout included); the vault is one more local repo.
from agent.tools.projects import _git
from agent.tools.skills import list_skills, read_skill
from agent.tools.wiki import _vault, list_wiki_pages

_ROOT = Path(__file__).resolve().parent.parent
LAUNCHD_DIR = _ROOT / "launchd"
LOGS_DIR = _ROOT / "logs"
# Where launchd actually keeps the agents it runs. An external repo need not
# commit its plists at all: ScribeJay's `schedule install` generates them
# straight into here, which left this dashboard reading a folder holding one
# file. A module global rather than an inline path so tests/conftest.py can
# redirect it the same way it redirects LAUNCHD_DIR.
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
VENV_PYTHON = _ROOT / ".venv" / "bin" / "python"

# launchd hands the chat server the bare default PATH (/usr/bin:/bin:/usr/sbin:
# /sbin), and a run-now child (RunManager.start) inherits it — so a task that
# shells out to a tool installed under Homebrew, Cargo, or ~/.local/bin failed
# on demand while the identical scheduled run succeeded, because each task's own
# plist sets PATH and the server's does not. tasks/starred_installed.py resolved
# every version command to FileNotFoundError this way. Prepend the same bin dirs
# the task plists list so run-now matches the scheduled run.
_CHILD_PATH_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".cargo" / "bin"),
    str(Path.home() / ".local" / "bin"),
)


def _child_env() -> dict:
    """This process's environment with _CHILD_PATH_DIRS prepended to PATH.
    Prepended rather than replaced so nothing the server already has is lost."""
    env = dict(os.environ)
    current = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    env["PATH"] = os.pathsep.join(
        [d for d in _CHILD_PATH_DIRS if d not in current] + current
    )
    return env

# A log line the task loggers emit, e.g.
#   2026-07-06 06:11:41,889 [INFO] Starting morning brief run
_LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) \[(\w+)\] (.*)$")
_TS_FMT = "%Y-%m-%d %H:%M:%S,%f"

# launchd Weekday: 0 and 7 are Sunday, 1=Mon … 6=Sat.
_WEEKDAYS = {0: "Sunday", 1: "Monday", 2: "Tuesday", 3: "Wednesday",
             4: "Thursday", 5: "Friday", 6: "Saturday", 7: "Sunday"}

# Sibling repos whose launchd jobs the dashboard reports on. Value is a
# comma-separated list of `name=path` entries, e.g.
#   WREN_EXTERNAL_TASK_ROOTS=wiki=~/Projects/ObsidianWikiAgent
EXTERNAL_ROOTS_ENV = "WREN_EXTERNAL_TASK_ROOTS"

# Optional key in an external plist's EnvironmentVariables naming the structured
# log to read that job's run history from. Needed because a repo's log filenames
# need not match its plist's StandardOutPath basename — ObsidianWikiAgent's
# `learnings-ingest` job writes `wiki_ingest.llm-wiki-learnings.log` — and
# hard-coding a sibling's naming rule here would be worse than one explicit key.
RUN_LOG_ENV = "WREN_RUN_LOG"

# Display casing for an external root's short name. str.title() is right for
# most ("wiki" -> "Wiki") but wrong for an internally-capitalised name, and
# "Scribejay" next to ScribeJay's own icon reads as a typo on every row.
_SOURCE_TITLES = {"scribejay": "ScribeJay"}


# --------------------------------------------------------------------------- #
# Task discovery (schedules)
# --------------------------------------------------------------------------- #

def _external_roots() -> list[tuple[str, Path, str]]:
    """[(short_name, repo_root, label_prefix)] parsed from WREN_EXTERNAL_TASK_ROOTS.

    Entry syntax is `name=path` with an optional `#label_prefix`:

        wiki=~/Projects/ObsidianWikiAgent#local.wikiagent.,scribejay=~/Projects/ScribeJay

    The prefix is which labels in ~/Library/LaunchAgents belong to that root,
    and it defaults to `local.<name>.` — trailing dot included, which is what
    keeps `local.wiki.` from also matching `local.wikiagent.*`. The default is
    right for ScribeJay, so config/.env needs no `#`. It is wrong for the wiki
    root, whose labels do not follow its short name; that one is harmless today
    (the prefix matches nothing and the repo commits its plists) and the `#`
    exists so it can be fixed in .env rather than in code the day it isn't.
    Same shape as WREN_RUN_LOG below: one explicit value beats hard-coding a
    sibling repo's naming rule here.

    Read at call time, not import, so the value a test sets is the value used.
    A malformed or nonexistent entry is skipped rather than raised: a sibling
    repo that has been moved or unmounted means "no tasks from there", not a
    500 on every dashboard poll.
    """
    roots = []
    for entry in config.getenv(EXTERNAL_ROOTS_ENV, "").split(","):
        name, sep, rest = entry.partition("=")
        path, _, prefix = rest.partition("#")
        name, path, prefix = name.strip(), path.strip(), prefix.strip()
        if not sep or not name or not path:
            continue
        root = Path(path).expanduser()
        if root.is_dir():
            roots.append((name, root, prefix or f"local.{name}."))
    return roots


# ScribeJay's settings left its checkout on 2026-08-30 for a config file under
# the user's home, so this is no longer read out of the external root.
SCRIBEJAY_CONFIG = Path.home() / ".scribejay" / "config.json"


def _scribejay_backend() -> str:
    """The backend ScribeJay actually runs on, for the /map agent label.

    The value lives in ScribeJay's own config, which this process never loads,
    so reading SCRIBEJAY_LLM_BACKEND from *our* environment reported "ollama" no
    matter what that repo was set to — and would have reported a value ScribeJay
    does not use had anyone set it here. Read its file instead. Still no import
    and no shell: one key out of a sibling's config, the same way the dashboard
    reads its plists and logs.

    Its chain is SCRIBEJAY_<TASK>_BACKEND -> SCRIBEJAY_LLM_BACKEND -> ollama,
    with no WREN_* fallback. Only the middle rung is a whole-agent setting, so
    only that one belongs on a label naming the agent. ScribeJay's schema maps
    it to section "model", name "backend".

    That key is currently ABSENT from this machine's config.json, and "ollama"
    is the right label for that: ScribeJay gives the setting no default on
    purpose, so nothing has picked one. Two jobs are overridden to gemini via
    model.per_task, which is per-task and so is not what this label reports.
    """
    try:
        data = json.loads(SCRIBEJAY_CONFIG.read_text(encoding="utf-8"))
        backend = (data.get("model") or {}).get("backend")
    except (OSError, ValueError, AttributeError):
        return "ollama"
    return backend.strip() if isinstance(backend, str) and backend.strip() else "ollama"


def _task_sources() -> list[tuple[str | None, list[Path], Path]]:
    """[(source, plist_paths, logs_dir)] — Wren's own first, source None.

    An external root's plists are looked for in TWO places: the `launchd/` it
    commits, and the labels matching its prefix in ~/Library/LaunchAgents. Both
    are needed because a sibling need not do it the same way. ObsidianWikiAgent
    commits its three; ScribeJay's `schedule install` generates them into
    LaunchAgents and commits only the self-healer, which is what took its eight
    routines off this dashboard on 2026-08-30.

    A plist found in both places is ONE task, and the LaunchAgents copy is the
    one kept: a committed plist is a template (`__SCRIBEJAY_ROOT__`, filled in
    by that repo's install.sh), while the installed copy is what launchd runs.

    Wren's own pair comes from the LAUNCHD_DIR / LOGS_DIR module globals rather
    than from _ROOT, because tests/conftest.py redirects those to tmp_path, and
    reads LAUNCHD_DIR alone — her own installed-but-uncommitted agents
    (local.wren.colima, local.wren.weighanchor) stay off the dashboard.
    """
    sources: list[tuple[str | None, list[Path], Path]] = [
        (None, sorted(LAUNCHD_DIR.glob("*.plist")), LOGS_DIR)]
    for name, root, prefix in _external_roots():
        found: dict[str, Path] = {}
        for path in sorted((root / "launchd").glob("*.plist")):
            found[path.name] = path
        for path in sorted(LAUNCH_AGENTS.glob(f"{prefix}*.plist")):
            found[path.name] = path  # installed copy wins
        sources.append((name, [found[k] for k in sorted(found)], root / "logs"))
    return sources

def _prettify(key: str) -> str:
    special = {"wren": "Wren Chat Server"}
    if key in special:
        return special[key]
    # Hyphens as well as underscores: Wren's own keys use underscores, but an
    # external repo's needn't (ObsidianWikiAgent's are `learnings-ingest`).
    return key.replace("_", " ").replace("-", " ").title()


def _log_key_from_stdout(std_out_path: str) -> str:
    """The structured log basename, e.g. .../morning_brief.launchd.log -> morning_brief."""
    name = Path(std_out_path).name
    return name[: -len(".launchd.log")] if name.endswith(".launchd.log") else Path(name).stem


# discover_tasks() re-globs and re-parses every launchd plist on each call, and
# task_by_key() calls it in full to find a single task — so one dashboard poll
# can parse the plists several times. Cache the parsed list keyed by the plist
# directory's (name, mtime_ns) signature; it invalidates for free the moment a
# plist is added, removed, or edited. Guarded by a lock (Flask runs threaded).
_TASKS_CACHE: dict[str, tuple] = {}
_TASKS_CACHE_LOCK = threading.Lock()


def _launchd_signature() -> tuple:
    sig = []
    for source, plist_paths, _ in _task_sources():
        for path in plist_paths:
            try:
                st = path.stat()
            except OSError:
                continue
            sig.append((source, path.name, st.st_mtime_ns))
    return tuple(sig)


def discover_tasks() -> list[dict]:
    """One entry per launchd plist, sorted daemons-last then by schedule time.

    Backed by a signature-keyed cache (see _TASKS_CACHE) so repeated calls in a
    single dashboard poll don't re-parse unchanged plists. Returns a fresh list
    each call so callers can't mutate the cached copy."""
    signature = _launchd_signature()
    with _TASKS_CACHE_LOCK:
        cached = _TASKS_CACHE.get("entry")
        if cached is not None and cached[0] == signature:
            tasks = cached[1]
        else:
            tasks = _discover_tasks_uncached()
            _TASKS_CACHE["entry"] = (signature, tasks)
    return list(tasks)


def _discover_tasks_uncached() -> list[dict]:
    tasks = []
    for source, plist_paths, logs_dir in _task_sources():
        for plist_path in plist_paths:
            try:
                tasks.append(_task_from_plist(plist_path, source, logs_dir))
            except Exception as e:
                # One bad plist costs its own row, not the whole dashboard.
                # External roots aren't ours to keep well-formed, and `--` in an
                # XML comment is the live example: illegal XML that plutil and
                # launchd both accept, so the file works everywhere except here.
                logging.getLogger("wren").warning(
                    f"skipping unreadable plist {plist_path.name}: {e}")

    tasks.sort(key=lambda t: (t["is_daemon"], _sort_time(t["schedule"])))
    return tasks


def _task_from_plist(plist_path: Path, source: str | None, logs_dir: Path) -> dict:
    """One task entry. `source` is None for Wren's own plists, else the short
    name the external root was configured under."""
    with plist_path.open("rb") as fh:
        data = plistlib.load(fh)

    program_args = data.get("ProgramArguments", [])
    module = program_args[-1] if program_args else ""
    std_out = data.get("StandardOutPath", "")
    key = _log_key_from_stdout(std_out) if std_out else module.split(".")[-1]
    sci = data.get("StartCalendarInterval")
    interval = data.get("StartInterval")
    # Interval pollers (bg_worker, reminder_sweep) are classified as
    # daemons ON PURPOSE, not by accident: is_daemon is what blocks the
    # dashboard's "Run now" — a manually spawned poller could race
    # launchd's copy and pick up the same job twice — and skips run-history
    # parsing of their poll-shaped logs. Only the label distinguishes them
    # from the always-on chat server.
    is_daemon = sci is None or bool(data.get("KeepAlive"))
    if is_daemon and interval:
        human = f"Every {interval}s (poll)"
    elif is_daemon:
        human = "Always on"
    else:
        human = human_schedule(sci)

    # An external repo may name its structured log anything; WREN_RUN_LOG in the
    # plist's EnvironmentVariables says which file to read. Wren's own plists
    # don't set it and keep the <key>.log convention.
    #
    # Failing that, an EXTERNAL task's log directory comes from its own
    # StandardOutPath rather than from <root>/logs: a repo installed as a tool
    # writes outside its checkout (ScribeJay's SCRIBEJAY_LOGS_DIR resolves
    # through config.resolve_path() to ~/.scribejay/logs), and the plist already
    # carries the answer. Only when that path is absolute — a committed plist is
    # a template whose placeholder root is not.
    #
    # Never for Wren's own tasks, which stay on the LOGS_DIR global: it is what
    # tests/conftest.py redirects, so a plist here with an absolute
    # StandardOutPath would let the suite read and judge production logs.
    run_log = (data.get("EnvironmentVariables") or {}).get(RUN_LOG_ENV)
    if run_log:
        log_path = Path(run_log).expanduser()
    else:
        std_out_dir = Path(std_out).parent if std_out else None
        if source is not None and std_out_dir and std_out_dir.is_absolute():
            log_path = std_out_dir / f"{key}.log"
        else:
            log_path = logs_dir / f"{key}.log"

    return {
        # Prefixed so two repos can't collide on a key, and because the key is
        # a URL segment in /api/runs/<task_key>.
        "key": key if source is None else f"{source}-{key}",
        "display_name": _prettify(key) if source is None
                        else f"{_SOURCE_TITLES.get(source, source.title())}: {_prettify(key)}",
        "label": data.get("Label", ""),
        "module": module,
        "schedule": sci,
        "human_schedule": human,
        "log_path": str(log_path),
        "is_daemon": is_daemon,
        "external": source is not None,
    }


def _sort_time(sci: dict | None) -> tuple:
    if not sci:
        return (99, 99, 99)
    return (sci.get("Weekday", -1), sci.get("Hour", 0), sci.get("Minute", 0))


def task_by_key(key: str) -> dict | None:
    for task in discover_tasks():
        if task["key"] == key:
            return task
    return None


# --------------------------------------------------------------------------- #
# Schedule rendering
# --------------------------------------------------------------------------- #

def _fmt_time(hour: int, minute: int) -> str:
    suffix = "AM" if hour < 12 else "PM"
    h12 = hour % 12 or 12
    return f"{h12}:{minute:02d} {suffix}"


def human_schedule(sci: dict | None) -> str:
    if not sci:
        return "—"
    hour = sci.get("Hour", 0)
    minute = sci.get("Minute", 0)
    when = _fmt_time(hour, minute)
    if "Weekday" in sci:
        return f"{_WEEKDAYS.get(sci['Weekday'], '?')}s {when}"
    return f"Daily {when}"


def next_run(sci: dict | None, now: datetime | None = None) -> str | None:
    """Next fire time as an ISO string, or None for daemons / unschedulable."""
    if not sci:
        return None
    now = now or datetime.now()
    hour = sci.get("Hour", 0)
    minute = sci.get("Minute", 0)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

    if "Weekday" in sci:
        # launchd Sun=0/7 -> python Sun=6; launchd Mon=1..Sat=6 -> python 0..5.
        launchd_wd = sci["Weekday"]
        target_py = 6 if launchd_wd in (0, 7) else launchd_wd - 1
        for add in range(0, 8):
            day = candidate + timedelta(days=add)
            if day.weekday() == target_py and day > now:
                return day.isoformat(timespec="minutes")
        return None

    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.isoformat(timespec="minutes")


# --------------------------------------------------------------------------- #
# Run-history parsing
# --------------------------------------------------------------------------- #

def _rotated_log_paths(log_path: Path) -> list[Path]:
    """Oldest first: <name>.log.3, .2, .1, <name>.log — chronological order."""
    paths = []
    for i in range(3, 0, -1):
        rotated = log_path.with_name(f"{log_path.name}.{i}")
        if rotated.exists():
            paths.append(rotated)
    if log_path.exists():
        paths.append(log_path)
    return paths


def _read_lines(log_path: Path) -> list[str]:
    lines: list[str] = []
    for path in _rotated_log_paths(log_path):
        lines.extend(path.read_text(errors="replace").splitlines())
    return lines


# parse_runs re-reads and re-parses every rotated log file on each call, and the
# dashboard hits it once per task on every /api/schedules poll. Cache the parsed
# runs keyed by the log files and their (mtime, size); the entry invalidates for
# free the moment a task appends a new line or a file rotates. Guarded by a lock
# because the chat server runs Flask with threaded=True.
_RUNS_CACHE: dict[str, tuple] = {}
_RUNS_CACHE_LOCK = threading.Lock()


def _log_signature(paths: list[Path]) -> tuple:
    sig = []
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            continue
        sig.append((str(path), st.st_mtime_ns, st.st_size))
    return tuple(sig)


def _parse_ts(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts, _TS_FMT)
    except ValueError:
        return None


def _is_run_start(msg: str) -> bool:
    # "Starting morning brief run", "Starting Strava download RERUN for 2026-07-02".
    # Deliberately excludes "Starting Wren chat server on port 8420".
    low = msg.lower()
    return low.startswith("starting ") and ("run" in low or "rerun" in low)


def _is_run_success(msg: str) -> bool:
    # Boundary messages never contain "->" (that marks tool call/result lines),
    # which keeps a tool result that happens to say "complete" from matching.
    if "->" in msg:
        return False
    low = msg.lower()
    return "complete" in low and ("run" in low or "rerun" in low)


def _parse_tool_call(msg: str) -> dict | None:
    """Recognise the loggers' three tool-activity shapes, all containing ' -> ':
        tool_call NAME(args) -> result
        NAME(args) -> result
        NAME -> result
    """
    if " -> " not in msg:
        return None
    left, _, result = msg.partition(" -> ")
    left = left.strip()
    if left.startswith("tool_call "):
        left = left[len("tool_call "):]
    m = re.match(r"^([A-Za-z_]\w*)\s*(?:\((.*)\))?$", left)
    if not m:
        return None
    return {"name": m.group(1), "args": (m.group(2) or "").strip(), "result": result.strip()}


def parse_runs(log_path, limit: int | None = None) -> list[dict]:
    """Group log lines into runs, most-recent first.

    A run = {id, start, end, duration_s, status, label, summary,
             tool_calls: [...], final_text, error}. status is one of
    "success" | "failure" | "running".

    Backed by a signature-keyed cache (see _RUNS_CACHE) so repeated dashboard
    polls of an unchanged log don't re-read and re-parse it. Always returns a
    fresh list so callers can't mutate the cached copy.
    """
    log_path = Path(log_path)
    key = str(log_path)
    signature = _log_signature(_rotated_log_paths(log_path))
    with _RUNS_CACHE_LOCK:
        cached = _RUNS_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            runs = cached[1]
        else:
            runs = _parse_runs_uncached(log_path)
            _RUNS_CACHE[key] = (signature, runs)
    return list(runs[:limit]) if limit else list(runs)


def _parse_runs_uncached(log_path: Path) -> list[dict]:
    runs: list[dict] = []
    current: dict | None = None

    def close():
        nonlocal current
        if current is not None:
            runs.append(current)
            current = None

    for line in _read_lines(log_path):
        m = _LINE_RE.match(line)
        if not m:
            # Continuation (e.g. an exception traceback) — attach to the run.
            if current is not None:
                current["error"] = (current.get("error") or "") + line + "\n"
            continue

        ts, level, msg = m.group(1), m.group(2), m.group(3)

        if _is_run_start(msg):
            close()
            current = {
                "id": ts.replace(" ", "T").replace(":", "").replace(",", ""),
                "start": ts,
                "end": None,
                "duration_s": None,
                "status": "running",
                "label": msg.strip(),
                "summary": "",
                "tool_calls": [],
                "final_text": "",
                "error": "",
            }
            continue

        if current is None:
            continue

        # The substring check skips tool-activity lines (they contain "->"):
        # a tool RESULT that happens to say "failed" (e.g. `fetch_strava ->
        # {"error": "... token refresh failed"}`) is the tool reporting an
        # error the run may recover from, not the run failing.
        if level in ("ERROR", "CRITICAL") or ("failed" in msg.lower() and "->" not in msg):
            current["status"] = "failure"
            current["end"] = ts
            current["error"] = (current.get("error") or "") + msg + "\n"
            _set_duration(current)
            continue

        if _is_run_success(msg):
            current["status"] = "success"
            current["end"] = ts
            current["summary"] = msg.strip()
            _set_duration(current)
            close()
            continue

        call = _parse_tool_call(msg)
        if call:
            current["tool_calls"].append(call)
            continue

        if msg.startswith("Agent final response:"):
            current["final_text"] = msg[len("Agent final response:"):].strip()

    close()

    runs.reverse()  # most-recent first
    for run in runs:
        run["error"] = (run.get("error") or "").strip()
    return runs  # caller (parse_runs) applies any limit against the cached copy


def _set_duration(run: dict) -> None:
    start = _parse_ts(run["start"])
    end = _parse_ts(run["end"]) if run["end"] else None
    if start and end:
        run["duration_s"] = round((end - start).total_seconds(), 1)


def parse_run_detail(log_path, run_id: str) -> dict | None:
    for run in parse_runs(log_path):
        if run["id"] == run_id:
            return run
    return None


# --------------------------------------------------------------------------- #
# Run statistics (the dashboard's duration charts)
# --------------------------------------------------------------------------- #

def run_stats(days: int = 30, limit: int | None = 30, now: datetime | None = None) -> dict:
    """Per-task run-duration series, for charting how long each task takes.

    One entry per scheduled task — daemons are skipped, having no discrete runs
    — with its runs ordered OLDEST FIRST, which is how a chart plots them left
    to right and the reverse of what parse_runs returns.

    The point of the series is the spread, not the average. A task's dot strip
    on the dashboard shows ten identical green dots whether a run took 8 seconds
    or 25 minutes; morning_brief has done both. So median_s and max_s are
    reported together, and a run that never finished stays in the series with
    duration_s=None rather than being dropped: "started and never closed" is
    exactly the state worth seeing. Those runs are excluded from median_s/max_s
    and counted in `unfinished` instead.

    `limit` caps each series at its most recent N runs (None for no cap). The
    chart is 268 viewBox units wide and its dots are 4.8 across, so past ~57
    points they overlap into a smear that still renders and still says nothing —
    a slow, quiet degradation rather than a failure. Nothing today comes close
    (the busiest task is ~40 runs in 30 days), but `days` is a request parameter
    and only the accident of interval pollers being classified as daemons keeps
    a 30-second poller's 86,400 runs out of here.

    Because the cap is by run count and the window is by time, a busy task's
    chart may span fewer days than `days` — the two bounds don't agree, and the
    tighter one wins. `total` reports how many runs were in the window before
    the cap so the caller can say so; every other statistic here describes the
    runs actually returned, so a caption can never cite a max that isn't drawn.

    No timezone conversion happens here, and none belongs here: `logging` writes
    the log timestamps in local time and `now` is local, so both sides of the
    window comparison are already naive-local. (The UTC-vs-local rule in
    AGENTS.md is about feeds that hand us UTC — a log we wrote ourselves isn't
    one, and converting it would introduce the very skew that rule prevents.)
    """
    cutoff = (now or datetime.now()) - timedelta(days=days)
    tasks = []
    for task in discover_tasks():
        if task["is_daemon"]:
            continue
        windowed = []
        for run in reversed(parse_runs(task["log_path"])):
            started = _parse_ts(run["start"])
            if started is None or started < cutoff:
                continue
            windowed.append({k: run[k] for k in ("id", "start", "status", "duration_s")})

        # Keep the NEWEST `limit`, preserving oldest-first order: for a duration
        # chart the recent shape is what's being read, so the old end is what
        # can go.
        runs = windowed[-limit:] if limit is not None else windowed

        durations = [r["duration_s"] for r in runs if r["duration_s"] is not None]
        tasks.append({
            "key": task["key"],
            "display_name": task["display_name"],
            "runs": runs,
            "count": len(runs),
            "total": len(windowed),
            "unfinished": len(runs) - len(durations),
            "failures": sum(1 for r in runs if r["status"] == "failure"),
            "median_s": round(median(durations), 1) if durations else None,
            "max_s": max(durations) if durations else None,
        })
    return {"days": days, "limit": limit, "tasks": tasks}


# --------------------------------------------------------------------------- #
# Capabilities
# --------------------------------------------------------------------------- #

def describe_tools(tools: list[dict], write_tools) -> list[dict]:
    """Flatten OpenAI-format tool schemas into dashboard-friendly records."""
    out = []
    write_tools = set(write_tools)
    for schema in tools:
        fn = schema.get("function", schema)
        name = fn.get("name", "")
        params_schema = fn.get("parameters", {}) or {}
        required = set(params_schema.get("required", []))
        params = [
            {
                "name": pname,
                "type": pinfo.get("type", ""),
                "description": pinfo.get("description", ""),
                "required": pname in required,
            }
            for pname, pinfo in (params_schema.get("properties", {}) or {}).items()
        ]
        out.append({
            "name": name,
            "description": fn.get("description", ""),
            "parameters": params,
            "mutates": name in write_tools,
        })
    out.sort(key=lambda t: (t["mutates"], t["name"]))
    return out


# --------------------------------------------------------------------------- #
# System map (/map)
# --------------------------------------------------------------------------- #

# The /map page's grouping of chat tools by the external service each one talks
# to. Tool registration in chat/server.py is already a manual list, so this
# parallel map follows the same maintenance model: update it when registering a
# new tool. A drift-guard test asserts every registered tool name appears here;
# any unmapped tool still shows up on the map under "other".
TOOL_SERVICES = {
    "google_calendar": ("Google Calendar", ["get_upcoming_events", "log_calendar_event",
                                            "get_events_by_date"]),
    # Both directions now: send_email and reply_to_thread write, and the mail
    # tools read. Two different OAuth scopes on one service, so one node.
    "gmail": ("Gmail", ["send_email", "reply_to_thread", "search_mail", "read_email"]),
    "google_tasks": ("Google Tasks", ["get_tasks", "get_tasks_due_soon", "create_task",
                                      "update_task_due_date", "complete_task"]),
    # Routine-only since journaling moved to ScribeJay: these three services are
    # touched by scheduled tasks (ROUTINE_USES below), never by a chat tool, so
    # they draw on /map as service nodes with an empty tool list. The keys stay
    # because the routine edges point at them.
    "chrome": ("Chrome History", []),
    "strava": ("Strava", []),
    "weather": ("OpenWeatherMap", ["fetch_weather"]),
    "espn": ("ESPN Scoreboard", ["fetch_scores"]),
    "web_search": ("Tavily Search", ["search_web", "research_company"]),
    "firecrawl": ("Firecrawl", ["fetch_webpage", "evaluate_app", "evaluate_against"]),
    "github": ("GitHub", ["fetch_starred_repos"]),
    # The blog's comments database, read by the blog_comments routine only.
    "blog": ("Blog Comments (Cloudflare D1)", []),
    "youtube": ("YouTube", []),  # routine-only, see the note above
    # The routine failure-alert channel. list_notifications reads the log
    # notify() writes on every delivered push, so the map draws chat's one edge
    # into a service that was previously write-only.
    "ntfy": ("ntfy Push", ["list_notifications"]),
    "brief": ("Morning Brief", ["send_morning_brief"]),
    "memory": ("Memory", ["remember", "pin", "recall", "recategorize", "archive", "forget"]),
    "wiki": ("Obsidian Wiki", ["search_wiki", "read_wiki_page"]),
    "skills": ("Skills", ["list_skills", "read_skill", "write_skill", "delete_skill"]),
    "reminders": ("Reminders", ["set_reminder", "list_reminders", "cancel_reminder"]),
    # Files under config/imports/ the user uploaded in chat — local, like games.
    "imports": ("Uploaded Files", ["list_imports", "read_import"]),
    "scheduler": ("launchd Scheduler", ["list_scheduled_tasks"]),
    "games": ("Games", ["list_games"]),
    # Local checkouts under PROJECTS_DIR, not a hosted service — same as games.
    "projects": ("Projects", ["list_projects", "read_project"]),
    # A vault directory (SYNTHESIS_DIR), not a hosted service. Written by
    # daily_synthesis, read back by list_nudges.
    "nudges": ("Synthesis Nudges", ["list_nudges"]),
    # Reads and confirmation-gated writes. See docs/clickup.md.
    "clickup": ("ClickUp", ["list_clickup_spaces", "list_clickup_tasks",
                           "read_clickup_task", "add_clickup_task",
                           "move_clickup_task", "comment_on_clickup_task"]),
    "background": ("Background Tasks", ["run_in_background", "list_background_jobs", "get_job_result"]),
    # Wren reading Wren: config/settings.json for describe_setup, and the docs
    # corpus for the other two — this repo's README/ANALYSIS/docs plus the
    # Markdown of two SIBLING checkouts (the wiki engine and ScribeJay), read as
    # data and never imported. Files on this machine, not a hosted service —
    # same bucket as games and projects.
    "self": ("Wren's Own Files", ["describe_setup", "search_docs", "read_doc"]),
    "opportunities": ("Opportunity Scout", ["list_opportunities", "update_opportunity",
                                            "watch_company", "unwatch_company",
                                            "send_opportunity_digest",
                                            "research_opportunity"]),
}

# Which services each scheduled routine touches (mirrors the tasks' agent.tools
# imports) — drawn as edges on the map. Update alongside TOOL_SERVICES when a
# task gains or loses an integration.
ROUTINE_USES = {
    "morning_brief": ["google_calendar", "gmail", "github", "google_tasks", "weather", "ntfy"],
    # ScribeJay's eight are federated from its own repo, so their keys carry the
    # `scribejay-` prefix _task_from_plist() puts on every external task's key.
    # The prefix is the short name in WREN_EXTERNAL_TASK_ROOTS — rename it there
    # and these keys stop matching, drawing a routine with no edges.
    "scribejay-strava_download": ["google_calendar", "strava", "ntfy"],
    "scribejay-calendar_colorizer": ["google_calendar", "gmail", "ntfy"],
    # calendar = the time blocks it writes; ntfy = notify_failure.
    "scribejay-ai_session_time_blocks": ["google_calendar", "ntfy"],
    "scribejay-daily_chrome_learnings": ["chrome", "gmail", "ntfy"],
    # projects = the local checkouts it reads, the same node project_scan reads.
    # github = the `git fetch` in front of that read, which is how a commit pushed
    # from another machine reaches this disk; the remotes are GitHub, so a dead
    # GitHub is a real way this task comes up short (it warns and still writes the
    # day). gmail = persist_or_email fallback.
    "scribejay-daily_commits": ["projects", "github", "gmail", "ntfy"],
    # gmail twice over: the SENT metadata is the source, and it is also
    # persist_or_email's fallback. No model, so no other service.
    "scribejay-daily_correspondence": ["gmail", "ntfy"],
    "scribejay-daily_youtube_learnings": ["youtube", "gmail", "ntfy"],
    # Yesterday's AI-chat lessons (a vault file) matched against open ClickUp
    # tickets in other projects; "nudges" = the archive it writes; gmail =
    # notify's email fallback when the push fails.
    "daily_synthesis": ["wiki", "clickup", "nudges", "gmail", "ntfy"],
    # A week of the same AI-chat log, judged for post ideas; clickup = the Blog
    # tickets it checks against; nudges = the store its rows go to.
    "blog_spotter": ["wiki", "clickup", "nudges", "gmail", "ntfy"],
    # The same log plus finished tickets, for the /newsletter page.
    "newsletter": ["wiki", "clickup", "gmail", "ntfy"],
    "scribejay-ai_chat_learnings": ["gmail", "ntfy"],  # source is local chat files; gmail = persist_or_email fallback
    "opportunity_digest": ["opportunities", "gmail", "ntfy"],
    "starred_blurbs": ["github", "ntfy"],
    "starred_releases": ["github", "ntfy"],
    "blog_comments": ["blog", "gmail", "ntfy"],  # gmail = notify's email fallback
    "starred_installed": ["ntfy"],  # runs local version commands + reads local config; no external source
    "project_scan": ["projects", "ntfy"],  # reads local checkouts under PROJECTS_DIR; no external source
    "log_inspector": ["gmail", "ntfy"],  # rollup push via ntfy, email fallback on ntfy outage
    # The Gmail push pipeline. mail_watcher is the only always-on routine besides
    # the chat server: it holds a Pub/Sub streaming pull open and pushes a
    # one-line alert per Wren/Watch email. A Wren/Do email instead becomes a
    # background job, which is why the map draws an edge into the job store.
    # mail_watch_renew re-registers the watch daily, because Gmail drops it
    # after 7 days without saying so.
    "mail_watcher": ["gmail", "ntfy", "background"],
    "mail_watch_renew": ["gmail", "ntfy"],
    # Federated from ObsidianWikiAgent (WREN_EXTERNAL_TASK_ROOTS). These are the
    # other half of the learnings pipeline: the daily tasks above write into the
    # vault's raw/, and these file it into wiki/ — which is what agent/tools/wiki.py
    # and daily_synthesis then read.
    "wiki-learnings-ingest": ["wiki", "ntfy"],
    "wiki-learnings-lint": ["wiki"],  # report-only; no push, no vault writes without --fix
    "wiki-learnings-snapshot": ["wiki", "github"],
}

# What a journaling routine leaves behind, in a handful of words. Only ScribeJay's
# routines have one: its map draws these where Wren's draws her memory band,
# because "what did this write?" is the whole question you ask of a journal.
# A drift-guard test asserts every ScribeJay routine appears here.
ROUTINE_WRITES = {
    "scribejay-strava_download": "rides → calendar",
    "scribejay-calendar_colorizer": "event colours",
    "scribejay-ai_session_time_blocks": "AI session time blocks",
    "scribejay-daily_chrome_learnings": "daily browsing page",
    "scribejay-daily_commits": "daily commits page",
    "scribejay-daily_correspondence": "daily correspondence page",
    "scribejay-daily_youtube_learnings": "daily YouTube page",
    "scribejay-ai_chat_learnings": "daily AI-chat page",
}


def _agent_of(task: dict) -> str:
    """Which agent owns a routine — what /map's agent toggle filters on.

    The launchd Label is the source of truth, not the module path and not which
    repo the plist was found in: launchd runs the label, and the labels were
    renamed to local.scribejay.* in the same commit that created scribejay/.

    The label is checked BEFORE `external` on purpose. ScribeJay now lives in its
    own repo and reaches this dashboard through WREN_EXTERNAL_TASK_ROOTS, so all
    eight of its routines arrive with external=True. Testing `external` first
    would drop every one of them into the grey "external" bucket — no teal rows,
    no `writes` labels, no routine ring — which is a silent presentation bug, not
    an error. "External" means a THIRD repo that is neither of our two agents
    (ObsidianWikiAgent's local.wikiagent.*), and that is exactly what the
    remaining branch still catches. See docs/external-tasks.md.
    """
    if task["label"].startswith("local.scribejay."):
        return "scribejay"
    if task["external"]:
        return "external"
    return "wren"

# Keep the payload bounded: memory texts are truncated for the map (the detail
# panel links to /memories for the full store) and the wiki band is capped.
_MEMORY_TEXT_MAX = 300
_WIKI_PAGES_MAX = 150


def _tool_summary(tool: dict) -> dict:
    return {k: tool[k] for k in ("name", "description", "mutates")}


def system_map(tools: list[dict], write_tools) -> dict:
    """Everything the /map page draws, in one payload: chat tools grouped by
    external service, scheduled routines with last-run status and the services
    they touch, the memory store plus wiki page names, and the saved skills
    (bodies included — they're small, and it saves a second endpoint)."""
    by_name = {t["name"]: t for t in describe_tools(tools, write_tools)}

    services, placed = [], set()
    for key, (label, names) in TOOL_SERVICES.items():
        members = [_tool_summary(by_name[n]) for n in names if n in by_name]
        placed.update(n for n in names if n in by_name)
        services.append({"key": key, "label": label, "tools": members})
    leftover = sorted(set(by_name) - placed)
    if leftover:
        services.append({"key": "other", "label": "Other",
                         "tools": [_tool_summary(by_name[n]) for n in leftover]})

    routines = []
    for task in discover_tasks():
        if task["is_daemon"]:
            continue
        runs = parse_runs(task["log_path"], limit=1)
        last = runs[0] if runs else None
        routines.append({
            "key": task["key"],
            "display_name": task["display_name"],
            "human_schedule": task["human_schedule"],
            "next_run": next_run(task["schedule"]),
            "last_run": None if last is None else {
                "status": last["status"], "start": last["start"],
                "duration_s": last["duration_s"]},
            "uses": ROUTINE_USES.get(task["key"], []),
            "agent": _agent_of(task),
            "writes": ROUTINE_WRITES.get(task["key"]),
        })

    entries = []
    for m in recall()["memories"]:
        text = m.get("text", "")
        if len(text) > _MEMORY_TEXT_MAX:
            text = text[:_MEMORY_TEXT_MAX] + "…"
        entries.append({
            "id": m.get("id"),
            "text": text,
            "category": m.get("category"),
            "scope": m.get("scope", "active"),
            "created": m.get("created"),
        })
    # The vault lives on an external drive; list_wiki_pages() returns an error
    # dict when it isn't mounted — the map just shows an empty wiki band.
    wiki = list_wiki_pages()
    pages = [] if "error" in wiki else wiki.get("pages", [])
    # The drawn band is capped, so send the true total too — otherwise the map's
    # page count reads as the cap and disagrees with the dashboard's.
    wiki_pages = [p[:-3] if p.endswith(".md") else p for p in pages[:_WIKI_PAGES_MAX]]
    wiki_page_count = len(pages)

    skills = []
    for s in list_skills()["skills"]:
        detail = read_skill(s["name"])
        skills.append({"name": s["name"], "description": s["description"],
                       "body": detail.get("body", "")})

    return {
        "agents": {
            "wren": {"name": "Wren", "model": active_model_label(),
                     "role": "reads the record, acts on request"},
            "scribejay": {"name": "ScribeJay",
                       "model": active_model_label(_scribejay_backend()),
                       "role": "writes the record"},
        },
        "services": services,
        "routines": routines,
        "memory": {"entries": entries, "wiki_pages": wiki_pages,
                   "wiki_page_count": wiki_page_count},
        "skills": skills,
    }


# --------------------------------------------------------------------------- #
# Vault health
# --------------------------------------------------------------------------- #

# The pending list is a prompt to go look, not the list itself — show the oldest
# few and a count.
_PENDING_SHOWN = 5


def _is_text_source(path: Path) -> bool:
    """Whether the ingest can actually read this raw file.

    Git's heuristic, mirroring ObsidianWikiAgent's list_raw_files: a NUL byte in
    the first 8 KB means binary. That repo excludes binaries from the ingest
    queue on purpose — read as text, a PNG returns hundreds of thousands of
    replacement characters and the model writes what the *filename* implies,
    citing the file for every claim (observed 2026-08-02). So a binary in raw/
    is never going to be filed, and counting it as "waiting" would cry wolf
    forever. They're reported separately instead.
    """
    try:
        with path.open("rb") as fh:
            return b"\x00" not in fh.read(8192)
    except OSError:
        return False


def vault_health(now: datetime | None = None) -> dict:
    """Is the learnings wiki in good shape? — as distinct from "did its jobs run".

    The scheduled-task rows answer the second question and cannot answer the
    first: an ingest that skips a file still starts, still logs "Wiki ingest run
    complete", and still shows green. Daily-YouTube-2026-08-02.md sat unfiled for
    two days that way. So this reads the vault itself rather than the logs.

    Read-only, and degrades rather than raises: the vault lives outside this repo
    and may be missing, unmounted, or not a git checkout at all.
    """
    now = now or datetime.now()
    vault = _vault()
    if not vault.is_dir():
        return {"available": False, "vault": str(vault),
                "error": f"vault not found (check WIKI_VAULT_PATH): {vault}"}

    pages = list_wiki_pages()
    wiki_pages = 0 if "error" in pages else len(pages.get("pages", []))

    # Basenames, recursed, exactly as the ingest tracks them: raw/ is sorted into
    # subdirectories after the fact, and .ingested.json records bare names so
    # that sorting doesn't cause a re-ingest.
    ingested, binaries, pending = set(), 0, []
    ingested_path = vault / "wiki" / ".ingested.json"
    try:
        loaded = json.loads(ingested_path.read_text())
        ingested = set(loaded) if isinstance(loaded, list) else set()
    except (OSError, ValueError):
        pass  # no state file yet, or unreadable — everything reads as pending

    raw_dir = vault / "raw"
    if raw_dir.is_dir():
        seen = set()
        for path in raw_dir.rglob("*"):
            if not path.is_file() or path.name.startswith(".") or path.name in seen:
                continue
            seen.add(path.name)
            if not _is_text_source(path):
                binaries += 1
            elif path.name not in ingested:
                try:
                    age = (now - datetime.fromtimestamp(path.stat().st_mtime)).days
                except OSError:
                    age = 0
                pending.append({"name": path.name, "days": max(age, 0)})

    # Oldest first: age is the signal. One file dropped this morning is the
    # normal state before the 9am ingest; the same file still there on Thursday
    # is the thing worth seeing.
    pending.sort(key=lambda p: -p["days"])

    return {
        "available": True,
        "vault": str(vault),
        "wiki_pages": wiki_pages,
        "pending": pending[:_PENDING_SHOWN],
        "pending_count": len(pending),
        "binaries": binaries,
        # %cs is the committer date as a bare ISO day — no parsing and no
        # timezone slicing, matching agent/tools/projects.py.
        "last_commit": _git(vault, "log", "-1", "--format=%cs"),
        "unpushed": _unpushed(vault),
    }


def _unpushed(vault: Path) -> int | None:
    """Commits the vault has that its remote doesn't, or None if it isn't a
    checkout / has no upstream.

    Read against the local remote-tracking ref, never a fetch: this runs on a
    dashboard poll. That's also what makes it the right signal here — the
    snapshot job's push is what advances origin/main, so a push that keeps
    failing leaves this number climbing, which is exactly the state that went
    unnoticed from 2026-08-02.
    """
    count = _git(vault, "rev-list", "--count", "@{upstream}..HEAD")
    return int(count) if count and count.isdigit() else None


# --------------------------------------------------------------------------- #
# Run-now
# --------------------------------------------------------------------------- #

class RunManager:
    """Triggers a scheduled task on demand as its own subprocess — exactly the
    command launchd runs — so its output lands in the same log and shows up in
    run history automatically. Only keys from discover_tasks() are accepted."""

    def __init__(self):
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def start(self, task_key: str) -> dict:
        task = task_by_key(task_key)
        if task is None:
            return {"ok": False, "error": "unknown task"}
        # Checked before is_daemon: an external task isn't ours to spawn (the
        # `-m module` command below is a Wren convention), and the one we'd most
        # want to trigger — the wiki ingest — routinely runs one to three hours
        # holding the only Ollama slot, starving chat for the duration.
        if task["external"]:
            return {"ok": False, "error": "runs from another repo — start it with launchctl"}
        if task["is_daemon"]:
            return {"ok": False, "error": "the chat server is always-on and can't be run on demand"}

        with self._lock:
            existing = self._procs.get(task_key)
            if existing is not None and existing.poll() is None:
                return {"ok": False, "error": "already running"}

            launchd_log = LOGS_DIR / f"{task_key}.launchd.log"
            # The child gets its own dup of this fd at fork; close the parent's
            # copy right after Popen so it isn't left dangling in this process.
            with open(launchd_log, "a") as out:
                proc = subprocess.Popen(
                    [str(VENV_PYTHON), "-m", task["module"]],
                    cwd=str(_ROOT),
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    env=_child_env(),
                )
            self._procs[task_key] = proc
        return {"ok": True, "running": True}

    def status(self, task_key: str) -> dict:
        with self._lock:
            proc = self._procs.get(task_key)
            if proc is None:
                return {"running": False, "returncode": None}
            code = proc.poll()
            if code is not None:
                # poll() reaped the exited child; drop the handle too so
                # finished runs don't accumulate in _procs for the life of
                # the server.
                del self._procs[task_key]
        return {"running": code is None, "returncode": code}


# --------------------------------------------------------------------------- #
# Standalone use
# --------------------------------------------------------------------------- #

def _main(argv: list[str]) -> int:
    if len(argv) < 2:
        for task in discover_tasks():
            flag = " (daemon)" if task["is_daemon"] else ""
            nxt = next_run(task["schedule"])
            print(f"{task['key']:20s} {task['human_schedule']:20s} "
                  f"next={nxt or '—'}{flag}")
        return 0

    task = task_by_key(argv[1])
    if task is None:
        print(f"unknown task: {argv[1]}")
        return 1
    runs = parse_runs(task["log_path"], limit=10)
    print(f"{task['display_name']} — {len(runs)} recent run(s):")
    for run in runs:
        print(json.dumps({k: v for k, v in run.items()
                          if k not in ("tool_calls", "error")}, default=str))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv))
