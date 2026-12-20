"""Gather fractional-work opportunity signals and email the weekly Opportunity
Digest. Non-interactive — run by launchd each Sunday evening.

Three signals from free, ToS-clean sources (see AGENTS.md's data sourcing
policy — no LinkedIn scraping, no paid data SaaS):
  - funded: new SEC Form D filings in the watched states (EDGAR full-text
    search API)
  - hiring: product/eng leadership openings on watched companies' public
    Greenhouse/Lever/Ashby boards, plus HN "Who is hiring" posts
  - stalled_search: a watched leadership opening still unfilled after
    OPP_STALLED_DAYS — the founder-burnout signal worth a peer outreach

The pollers and the dedupe store do everything deterministic; the local LLM
only scores each NEW item 1-10 for fractional-operator fit and drafts a
one-line outreach angle. HTML is assembled in Python (morning-brief pattern).
Only items not seen before (or newly stalled) and scoring at least
opportunities.MIN_REPORT_SCORE are reported, so an empty day sends no
email. Each run also retires watched openings that have dropped off their
board (close_missing), so a filled role stops sitting in the pipeline.

The whole pipeline lives in build_and_send_digest(), shared by this scheduled
task (main, below) and the chat server's send_opportunity_digest tool.

Usage:
    python -m tasks.opportunity_digest
"""

import html
import json
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


import requests

from agent import config
from agent import prefs
from agent.loop import complete_text, resolve_backend, warm_model
from agent.store import atomic_write_json, load_json
from agent.tools import opportunities
from agent.tools.email import send_email
from agent.tools.notify import notify
from tasks._common import notify_failure, setup_logger, today_str
from tasks._urls import safe_url

_ROOT = Path(__file__).resolve().parent.parent

STATE_PATH = _ROOT / "config" / "opportunities_state.json"

EDGAR_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
HN_SEARCH_URL = "https://hn.algolia.com/api/v1/search_by_date"

# EDGAR requires a descriptive User-Agent naming a contact; anonymous UAs get
# throttled or blocked.
_EDGAR_UA = f"Wren opportunity scout ({config.getenv('BRIEF_TO_EMAIL', 'contact unset')})"

_TIMEOUT_S = 15
# EDGAR returns up to 100 hits per request and `from` strides by that much —
# NOT 10, which an earlier version of this poller assumed. With a stride of 10
# against 100-hit pages it re-fetched the same hits five times over and still
# bottomed out around 140 filings/state.
_EDGAR_PAGE_SIZE = 100
# Paging normally stops when the state's own reported hit total is exhausted;
# this is only a safety cap so a runaway window (first run after a long gap)
# can't fire unbounded requests. 300/state is ~5x the busiest observed week, so
# it should never bite in normal operation — and when it does, poll_edgar
# reports back rather than silently dropping what it didn't reach.
_EDGAR_MAX_PAGES = 3
# Cold-start window when no watermark exists yet: roughly the schedule's
# cadence (weekly), so a fresh install doesn't open with a half-empty digest.
_EDGAR_DEFAULT_LOOKBACK_DAYS = 7
_HN_MAX_PAGES = 3
# Batch size for scoring — a burst (first-ever run, busy Form D week) shouldn't
# build one unbounded prompt, so items are scored in chunks of this many per
# model call. Every item still gets scored; only the prompt size is bounded.
MAX_SCORE_ITEMS = 40
_SNIPPET_CHARS = 300


# Job-search terms (titles, HN phrases, states) from config/preferences.json.
_JOB_PREFS = prefs.job_search()


def _states() -> list:
    # Env wins; otherwise the states list from config/preferences.json.
    configured = config.getenv("OPP_STATES") or ",".join(_JOB_PREFS.get("states", []))
    return [s.strip().upper() for s in configured.split(",") if s.strip()]


def _stalled_days() -> int:
    return int(config.getenv("OPP_STALLED_DAYS", "45"))


def _score_threshold() -> int:
    return int(config.getenv("OPP_SCORE_THRESHOLD", "8"))


# Who the leads are scored for comes from config/preferences.json; the output
# format and scoring rubric are operational and stay here.
_NAME = prefs.user_name()
_POSITIONING = prefs.persona().get("positioning", "an independent operator")
_ENGAGEMENT = prefs.persona().get(
    "engagement_model", "works with companies part-time on product and engineering"
)

SCORING_SYSTEM_PROMPT = f"""You score business-development leads for {_NAME}, {_POSITIONING} \
who {_ENGAGEMENT}. You'll get a JSON list of leads. Signals mean: "funded" = the company just \
raised money (investor pressure to ship), "stalled_search" = a leadership seat has sat \
open a long time (founder is stretched thin), "hiring" = they're seeking product/eng \
leadership.

For EACH lead output exactly one line in this format, nothing else:
n|score|angle

- n: the lead's "n" value, copied exactly.

- score: 1-10, how likely this company has a gap between product strategy and engineering \
execution that a fractional operator could fill. Investment funds, holding companies, \
banks, and real-estate vehicles score 1-2. Small operating tech/product companies with a \
fresh raise or a long-open leadership seat score high.
- angle: ONE short sentence suggesting {_NAME}'s outreach angle. Plain text, no pipe \
characters, no markdown.

Output only the n|score|angle lines, one per lead, no preamble."""


# ---- watermark -------------------------------------------------------------

def _read_edgar_watermark() -> Optional[str]:
    # Single-writer state (only this task writes it), so no locked() — atomic
    # writes alone make lock-free reads safe.
    return load_json(STATE_PATH, {}).get("edgar_window_start")


def _write_edgar_watermark(day: str) -> None:
    atomic_write_json(STATE_PATH, {"edgar_window_start": day})


# ---- pollers ---------------------------------------------------------------

# Form D is filed by every kind of exempt offering — most filings are pooled
# investment vehicles (funds, LPs, series LLCs, trusts), not operating
# startups. Skip the obvious ones so the scoring prompt isn't mostly noise;
# the model down-scores whatever slips through. "series" catches the serial
# series-LLC filers (e.g. "AQR Flex 1 Series LLC - Series 2026-…") that once
# flooded a digest with a dozen paperwork entries.
_FUND_NAME_RE = re.compile(
    r"\b(funds?|capital|partners(?:hip)?|holdings|realty|equity|investors|"
    r"investments?|acquisition|spv|series|trust|bancorp|l\.?p\.?)\b",
    re.IGNORECASE,
)


# EDGAR's full-text search returns a 500 now and then — twice in six weeks, and
# the next run was fine both times. A 5xx or a dropped connection is worth
# another attempt; a 4xx is our own malformed request, so retrying it only
# burns the window.
_EDGAR_RETRIES = 3
_EDGAR_RETRY_WAIT_S = 2


def _edgar_get(params: dict, headers: dict):
    """GET one EDGAR search page, retrying transient failures. Re-raises the
    last exception once the attempts run out, so poll_edgar's own handler still
    turns it into {"error": ...}."""
    for attempt in range(_EDGAR_RETRIES):
        try:
            resp = requests.get(EDGAR_SEARCH_URL, params=params,
                                headers=headers, timeout=_TIMEOUT_S)
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as e:
            # No response at all (timeout, connection reset) counts as transient.
            status = getattr(e.response, "status_code", None)
            if (status is not None and status < 500) or attempt == _EDGAR_RETRIES - 1:
                raise
            time.sleep(_EDGAR_RETRY_WAIT_S * (attempt + 1))


def poll_edgar(start_date: str, end_date: str, states: list) -> dict:
    """New Form D filings with a principal place of business in `states`,
    filed within [start_date, end_date] (YYYY-MM-DD). Same-day filings by one
    filer (CIK) collapse to a single item with a filing count — a filer's
    paperwork volume is one signal, not many.

    Each state is paged (_EDGAR_PAGE_SIZE at a time) until EDGAR's own reported
    hit total is exhausted or _EDGAR_MAX_PAGES bites. EDGAR returns
    newest-first, so hitting that cap means the OLDEST filings in the window
    went unseen. That's reported back as "oldest_fetched" — the oldest date
    actually reached, across only the states that truncated — so the caller can
    hold the watermark there and pick the remainder up next run instead of
    skipping past it.

    Returns {"items": [...]}, optionally with "oldest_fetched", or
    {"error": ...}."""
    headers = {"User-Agent": _EDGAR_UA}
    grouped: dict = {}  # (cik, file_date) -> item
    truncated_dates = []
    try:
        for state in states:
            state_fetched, state_total, state_oldest = 0, 0, None
            for page in range(_EDGAR_MAX_PAGES):
                params = {
                    "forms": "D",
                    "startdt": start_date,
                    "enddt": end_date,
                    "locationCodes": state,
                    "from": page * _EDGAR_PAGE_SIZE,
                }
                resp = _edgar_get(params, headers)
                payload = resp.json().get("hits", {})
                hits = payload.get("hits", [])
                state_total = (payload.get("total") or {}).get("value", 0)
                state_fetched += len(hits)
                for hit in hits:
                    src = hit.get("_source", {})
                    file_date = src.get("file_date", "")
                    # Coverage is about what EDGAR returned, not what we kept,
                    # so track the oldest date before the fund-name filter.
                    if file_date and (state_oldest is None or file_date < state_oldest):
                        state_oldest = file_date
                    adsh = src.get("adsh", "")
                    names = src.get("display_names") or [""]
                    # "Acme Inc  (CIK 0001234567)" -> "Acme Inc"
                    company = re.sub(r"\s*\(CIK [0-9]+\)\s*$", "", names[0]).strip()
                    if not adsh or not company or _FUND_NAME_RE.search(company):
                        continue
                    ciks = src.get("ciks") or [""]
                    cik = ciks[0].lstrip("0") or "0"
                    key = (cik, file_date)
                    if key in grouped:
                        grouped[key]["filings"] += 1
                        continue
                    locations = src.get("biz_locations") or [""]
                    grouped[key] = {
                        # Keyed by filer+day (not accession number) so the
                        # collapsed group dedupes stably across runs.
                        "id": f"edgar:{cik}:{file_date}",
                        "filings": 1,
                        "source": "edgar",
                        "signal": "funded",
                        "company": company,
                        "title": f"Form D filed {file_date}",
                        "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/"
                               f"{adsh.replace('-', '')}/{adsh}-index.htm",
                        "location": locations[0],
                        "posted_at": file_date,
                    }
                if len(hits) < _EDGAR_PAGE_SIZE:
                    break
            # Only a state that actually ran out of pages holds the watermark
            # back. A fully-paged state has already reached start_date, so
            # folding its oldest date in would clamp to start_date itself and
            # the window would never advance.
            if state_oldest and state_fetched < state_total:
                truncated_dates.append(state_oldest)
    except (requests.exceptions.RequestException, ValueError) as e:
        return {"error": f"EDGAR poll failed: {e}"}
    items = []
    for item in grouped.values():
        filings = item.pop("filings")  # bookkeeping only — keep it out of the store
        if filings > 1:
            item["title"] += f" ({filings} filings)"
        items.append(item)
    result = {"items": items}
    if truncated_dates:
        result["oldest_fetched"] = min(truncated_dates)
    return result


# Titles worth flagging on a watched board, built from the term lists in
# config/preferences.json: a seniority term within 40 chars of a function
# term (functions are prefix-matched — "technolog" covers technology and
# technologies — so no trailing \b), or a standalone title acronym.
def _leadership_pattern() -> str:
    seniority = _JOB_PREFS.get("seniority_terms", [])
    functions = _JOB_PREFS.get("function_terms", [])
    acronyms = _JOB_PREFS.get("title_acronyms", [])
    alternatives = []
    if seniority and functions:
        alternatives.append(r"\b(?:%s)\b.{0,40}\b(?:%s)" % (
            "|".join(re.escape(t) for t in seniority),
            "|".join(re.escape(t) for t in functions),
        ))
    if acronyms:
        alternatives.append(r"\b(?:%s)\b" % "|".join(re.escape(t) for t in acronyms))
    # No terms configured -> match nothing (an empty alternation matches everything).
    return "(?:%s)" % "|".join(alternatives) if alternatives else r"(?!)"


_LEADERSHIP_RE = re.compile(_leadership_pattern(), re.IGNORECASE)


def _is_leadership(title: str) -> bool:
    return bool(_LEADERSHIP_RE.search(title or ""))


# iCIMS job URLs in the portal sitemap: /jobs/<numeric id>/<title-slug>/job
_ICIMS_JOB_URL_RE = re.compile(r"https://[^/]+\.icims\.com/jobs/(\d+)/([^/]+)/job$")


def _lever_iso(created_ms) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(created_ms) / 1000, tz=timezone.utc).isoformat()
    except (ValueError, TypeError, OSError):
        return None


def _ats_board_jobs(entry: dict) -> list:
    """Fetch one watched board and normalize its leadership openings.
    Raises requests exceptions — the caller degrades per board."""
    ats, slug, company = entry["ats"], entry["slug"], entry["company"]
    if not opportunities.SLUG_RE.fullmatch(slug or ""):
        # A row saved before watch_company checked the slug; the caller logs it.
        raise ValueError(f"refusing unsafe board slug {slug!r}")
    out = []
    if ats == "greenhouse":
        resp = requests.get(
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=_TIMEOUT_S
        )
        resp.raise_for_status()
        for job in resp.json().get("jobs", []):
            if not _is_leadership(job.get("title")):
                continue
            out.append({
                "id": f"greenhouse:{slug}:{job.get('id')}",
                "title": job.get("title", ""),
                "url": job.get("absolute_url", ""),
                "location": (job.get("location") or {}).get("name", ""),
                "posted_at": job.get("first_published"),
            })
    elif ats == "lever":
        resp = requests.get(
            f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"},
            timeout=_TIMEOUT_S,
        )
        resp.raise_for_status()
        for job in resp.json():
            if not _is_leadership(job.get("text")):
                continue
            out.append({
                "id": f"lever:{slug}:{job.get('id')}",
                "title": job.get("text", ""),
                "url": job.get("hostedUrl", ""),
                "location": (job.get("categories") or {}).get("location", ""),
                "posted_at": _lever_iso(job.get("createdAt")),
            })
    elif ats == "ashby":
        resp = requests.get(
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=_TIMEOUT_S
        )
        resp.raise_for_status()
        for job in resp.json().get("jobs", []):
            if not job.get("isListed", True) or not _is_leadership(job.get("title")):
                continue
            out.append({
                "id": f"ashby:{slug}:{job.get('id')}",
                "title": job.get("title", ""),
                "url": job.get("jobUrl", ""),
                "location": job.get("location", ""),
                "posted_at": job.get("publishedAt"),
            })
    elif ats == "icims":
        # iCIMS has no public JSON board API (its RSS endpoint renders HTML),
        # but the portal's robots.txt publishes a sitemap listing every open
        # job. Titles come from the URL slug; lastmod moves on any edit so
        # there's no trustworthy posted date — posted_at stays None and the
        # stalled clock runs from first_seen.
        resp = requests.get(f"https://{slug}.icims.com/sitemap.xml", timeout=_TIMEOUT_S)
        resp.raise_for_status()
        root = ElementTree.fromstring(resp.content)
        for node in root.iter():
            if not node.tag.endswith("}loc"):
                continue
            match = _ICIMS_JOB_URL_RE.match((node.text or "").strip())
            if not match:
                continue
            job_id, title_slug = match.groups()
            title = unquote(title_slug).replace("-", " ")
            if not _is_leadership(title):
                continue
            out.append({
                "id": f"icims:{slug}:{job_id}",
                "title": title,
                "url": match.group(0),
                "location": "",
                "posted_at": None,
            })
    for job in out:
        job.update({"source": "ats", "signal": "hiring", "company": company})
    return out


def poll_ats(watchlist: list) -> dict:
    """Leadership openings across every watched board. One board failing is
    reported in `errors` but never blocks the others.

    `boards_polled` lists the "<ats>:<slug>" of the boards that answered
    cleanly — the ones whose returned openings are a complete picture. Closure
    detection needs that distinction: absence from a board that errored means
    nothing, absence from one that answered means the posting came down."""
    items, errors, polled = [], [], []
    for entry in watchlist:
        try:
            items.extend(_ats_board_jobs(entry))
        except (requests.exceptions.RequestException, ValueError,
                ElementTree.ParseError) as e:
            errors.append(f"{entry['company']} ({entry['ats']}/{entry['slug']}): {e}")
        else:
            polled.append(f"{entry['ats']}:{entry['slug']}")
    return {"items": items, "errors": errors, "boards_polled": polled}


# Phrases that make an HN "Who is hiring" post worth scoring, from
# config/preferences.json. Deliberately leadership-shaped — plain "hiring
# engineers" posts are out of scope. Matched with word boundaries: bare
# substring checks let "cto" hit "direCTOr", "YoCTO", "faCTOry", and
# "conduCTOr". No phrases configured -> match nothing.
_HN_PHRASES = tuple(_JOB_PREFS.get("hn_phrases", []))
_HN_PHRASE_RE = re.compile(
    r"\b(?:%s)\b" % "|".join(re.escape(p) for p in _HN_PHRASES)
    if _HN_PHRASES else r"(?!)",
    re.IGNORECASE,
)


def _hn_clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(text or ""))).strip()


def poll_hn() -> dict:
    """Leadership-flavored posts from the current HN 'Who is hiring' thread."""
    try:
        resp = requests.get(
            HN_SEARCH_URL,
            params={"tags": "story,author_whoishiring", "hitsPerPage": 5},
            timeout=_TIMEOUT_S,
        )
        resp.raise_for_status()
        story = next(
            (h for h in resp.json().get("hits", [])
             if "who is hiring" in (h.get("title") or "").lower()),
            None,
        )
        if story is None:
            return {"items": []}
        story_id = story["objectID"]

        items = []
        for page in range(_HN_MAX_PAGES):
            resp = requests.get(
                HN_SEARCH_URL,
                params={"tags": f"comment,story_{story_id}", "hitsPerPage": 200, "page": page},
                timeout=_TIMEOUT_S,
            )
            resp.raise_for_status()
            hits = resp.json().get("hits", [])
            for hit in hits:
                # Top-level comments are the job posts; replies are chatter.
                if str(hit.get("parent_id")) != str(story_id):
                    continue
                raw = hit.get("comment_text") or ""
                # Match roles against the headline only (HN convention:
                # "Company | Role | Location" in the first paragraph) — a
                # body mentioning "our CTO" isn't a leadership opening. The
                # exception is "fractional": that's the exact engagement on
                # offer, wherever the post says it.
                headline = _hn_clean(raw.split("<p>", 1)[0])
                text = _hn_clean(raw)
                if (not _HN_PHRASE_RE.search(headline)
                        and "fractional" not in text.lower()):
                    continue
                # HN convention: "Company | Role | Location | ..." on line one.
                first_segment = text.split("|", 1)[0].strip()
                company = first_segment[:60] or "(unknown)"
                items.append({
                    "id": f"hn:{hit.get('objectID')}",
                    "source": "hn",
                    "signal": "hiring",
                    "company": company,
                    "title": text[:100],
                    "url": f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                    "location": "",
                    "posted_at": hit.get("created_at"),
                    "snippet": text[:_SNIPPET_CHARS],
                })
            if len(hits) < 200:
                break
    except (requests.exceptions.RequestException, ValueError, KeyError) as e:
        return {"error": f"HN poll failed: {e}"}
    return {"items": items}


# ---- scoring ---------------------------------------------------------------

def _compact_for_scoring(items: list) -> list:
    """The subset of fields the model needs — bounds the prompt. Leads are
    numbered 1..N for the batch rather than carrying their real id: see
    _parse_scores."""
    return [
        {"n": n, "signal": i["signal"], "company": i["company"],
         "title": i.get("title") or "", "location": i.get("location") or "",
         "snippet": (i.get("snippet") or "")[:_SNIPPET_CHARS]}
        for n, i in enumerate(items, 1)
    ]


def _parse_scores(text: str, batch: list) -> dict:
    """Parse 'n|score|angle' lines into {lead id: (score, angle)} defensively:
    out-of-range numbers, bad scores, and stray prose are dropped rather than
    crashing the digest. Leads the model skipped simply stay unscored.

    Keyed by batch position, not by lead id. Ids used to go out in the prompt
    and come back as the first field, which cost the 2026-07-14 run: a lead id
    is up to ~50 characters (`lever:<slug>:<uuid>`), and 40 of them per batch is
    a lot of random string for a small model to transcribe. It burned its whole
    token budget on that and returned nothing — the same failure that later took
    down the calendar colorizer, except here _parse_scores degrades to {} and
    the digest still goes out, so 11 leads were emailed unscored and silently."""
    scores = {}
    for line in (text or "").splitlines():
        parts = line.strip().split("|", 2)
        if len(parts) < 2:
            continue
        try:
            n = int(parts[0].strip())
            score = max(1, min(10, int(parts[1].strip())))
        except ValueError:
            continue
        if not 1 <= n <= len(batch):
            continue
        angle = parts[2].strip() if len(parts) == 3 else ""
        scores[batch[n - 1]["id"]] = (score, angle)
    return scores


def score_items(items: list, logger: Optional[logging.Logger] = None) -> dict:
    """Score every item, MAX_SCORE_ITEMS at a time — one model call per batch so
    a busy week's leads all get scored without any single prompt growing
    unbounded.

    Nothing has run the model since starred_blurbs an hour earlier, well past
    the 30m keep_alive, so the first batch always faces a cold model — and this
    is the batch scorer, whose failure mode when a call times out or comes back
    empty is leads going out silently unscored. Pre-load once before the loop
    (not per batch: the later batches reuse the resident instance) and only when
    there's actually something to score, so a quiet week pays nothing."""
    if not items:
        return {}
    backend = resolve_backend("opportunity_digest")
    warm_model(logger=logger, backend=backend)
    scores = {}
    for start in range(0, len(items), MAX_SCORE_ITEMS):
        batch = items[start:start + MAX_SCORE_ITEMS]
        raw = complete_text(
            system_prompt=SCORING_SYSTEM_PROMPT,
            user_prompt=f"leads: {json.dumps(_compact_for_scoring(batch))}",
            backend=backend,
            think=False,    # fixed n|score|angle output; see complete_text
            logger=logger,  # surfaces loop.py's num_predict cut-off warning
        )
        if logger:
            logger.info(f"scoring output ->\n{raw}")
        batch_scores = _parse_scores(raw, batch)
        # Unscored leads still reach the digest (they just score 0), so without
        # this the failure is invisible: on 2026-07-14 the model returned
        # nothing and 11 leads were emailed unscored in silence. Partial batches
        # count too — a run that scores 8 of 10 loses two leads just as quietly.
        if logger and len(batch_scores) < len(batch):
            logger.warning(
                f"scored only {len(batch_scores)} of {len(batch)} leads in this "
                f"batch — model returned {len(raw or '')} chars; the rest go out "
                f"unscored"
            )
        scores.update(batch_scores)
    return scores


# ---- digest ----------------------------------------------------------------

_STYLE = """
  <style>
    body { margin: 0; padding: 0; background: #f4f4f5; }
    .wrap { max-width: 640px; margin: 0 auto; padding: 24px 20px; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif; color: #1f2328; }
    .card { background: #ffffff; border-radius: 12px; padding: 28px 32px; box-shadow: 0 1px 3px rgba(0,0,0,0.06); }
    h1 { font-size: 22px; margin: 0 0 4px; }
    .date { color: #6b7280; font-size: 14px; margin: 0 0 16px; }
    hr { border: none; border-top: 1px solid #e5e7eb; margin: 0 0 20px; }
    .section { margin-bottom: 22px; }
    .section:last-child { margin-bottom: 0; }
    .section-title { font-size: 15px; font-weight: 600; margin: 0 0 8px; }
    .section-body { font-size: 14px; line-height: 1.55; color: #374151; }
    ul { margin: 0; padding-left: 20px; }
    li { margin-bottom: 10px; }
    .score { display: inline-block; background: #eef2ff; color: #3730a3; border-radius: 8px; padding: 0 6px; font-size: 12px; font-weight: 600; }
    .angle { color: #6b7280; font-style: italic; }
    .meta { color: #9ca3af; font-size: 12px; }
    .footer { margin: 20px 0 0; font-size: 13px; }
    a { color: #2563eb; text-decoration: none; }
  </style>
"""

_SECTIONS = (
    ("funded", "\U0001F195", "Just Funded"),
    ("stalled_search", "⏳", "Stalled Searches"),
    ("hiring", "\U0001F44B", "Hiring Signals"),
)


def _item_html(item: dict) -> str:
    company = html.escape(item["company"])
    url = safe_url(item.get("url") or "")
    name_html = f'<a href="{html.escape(url)}">{company}</a>' if url else company
    title = html.escape(item.get("title") or "")
    score = item.get("score")
    score_html = f' <span class="score">{int(score)}/10</span>' if score else ""
    angle = html.escape(item.get("angle") or "")
    angle_html = f'<br><span class="angle">{angle}</span>' if angle else ""
    location = html.escape(item.get("location") or "")
    meta_html = f' <span class="meta">{location}</span>' if location else ""
    return (f"<li><strong>{name_html}</strong>{score_html} — {title}"
            f"{meta_html}{angle_html}</li>")


def _triage_footer() -> str:
    """Link to the dashboard's /opportunities triage page — the digest itself
    is read-only. Empty when WREN_PUBLIC_URL isn't configured."""
    base = config.getenv("WREN_PUBLIC_URL", "").rstrip("/")
    url = safe_url(f"{base}/opportunities") if base else ""
    if not url:
        return ""
    return (f'<p class="footer"><a href="{html.escape(url)}">'
            f"Triage these in Wren &rarr;</a></p>")


def render_digest_html(items: list) -> str:
    date_line = datetime.now().strftime("%A, %B %-d")
    sections = []
    for signal, icon, label in _SECTIONS:
        # Highest-scored first; unscored last.
        matching = sorted(
            (i for i in items if i["signal"] == signal),
            key=lambda i: i.get("score") or 0,
            reverse=True,
        )
        if not matching:
            continue
        lis = "".join(_item_html(i) for i in matching)
        sections.append(
            f'<div class="section"><p class="section-title">{icon} '
            f"{html.escape(label)} ({len(matching)})</p>"
            f'<div class="section-body"><ul>{lis}</ul></div></div>'
        )
    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8">{_STYLE}</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>Opportunity Digest</h1>
      <p class="date">{html.escape(date_line)}</p>
      <hr>
      {"".join(sections)}
      {_triage_footer()}
    </div>
  </div>
</body>
</html>"""


# Exposed so the chat agent can trigger the real deterministic pipeline on
# request instead of freehand-composing a digest-like email itself.
SEND_DIGEST_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "send_opportunity_digest",
        "description": (
            f"Run {_NAME}'s opportunity scout right now — poll the sources, score "
            "any NEW leads, and email the Opportunity Digest (nothing is sent "
            f"if there's nothing new). Use whenever {_NAME} asks to check for "
            "opportunities or send the digest — do NOT compose it yourself "
            "with send_email."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


def build_and_send_digest(logger: Optional[logging.Logger] = None) -> dict:
    """Poll all sources, dedupe into the store, score new items, and email the
    digest. Shared by the scheduled task (main, below) and the chat agent's
    send_opportunity_digest tool so both paths produce identical output."""
    log = logger or logging.getLogger("opportunity_digest")
    try:
        # The dashboard's run history is parsed out of this log: chat/insights.py
        # opens a run on "Starting ... run" and closes it on a "... run complete"
        # line, so every exit path below has to emit one or the run never shows
        # up (or hangs as "running"). Keep "->" out of both — it marks a line as
        # tool activity to the parser.
        log.info("Starting opportunity digest run")

        # Capture "today" before polling so the watermark written after a
        # successful run never skips filings made during this run.
        run_day = date.today().isoformat()
        edgar_start = _read_edgar_watermark() or (
            date.today() - timedelta(days=_EDGAR_DEFAULT_LOOKBACK_DAYS)
        ).isoformat()

        edgar_result = poll_edgar(edgar_start, run_day, _states())
        # A dead source degrades to [] rather than killing the run, but at INFO
        # that degradation was invisible: the 2026-08-23 EDGAR 500 sat in the
        # log unread while the run reported success. WARNING puts it in
        # log_inspector's morning sweep. Keep the " -> " — chat/insights.py
        # reads a line carrying it as tool activity, so the run still parses as
        # a success rather than a failure.
        log.log(logging.WARNING if edgar_result.get("error") else logging.INFO,
                f"poll_edgar({edgar_start}..{run_day}) -> "
                f"{len(edgar_result.get('items', []))} items, "
                f"error={edgar_result.get('error')}")
        # A truncated poll never reached the oldest filings in the window, so
        # the watermark holds where coverage actually ends — advancing it to
        # run_day would skip them for good.
        edgar_watermark = edgar_result.get("oldest_fetched") or run_day
        if "oldest_fetched" in edgar_result:
            log.warning(
                f"EDGAR poll hit the {_EDGAR_MAX_PAGES}-page-per-state safety "
                f"cap; holding watermark at {edgar_watermark} (instead of "
                f"{run_day}) so the remainder gets re-polled next run"
            )

        watchlist = opportunities.get_watchlist()
        ats_result = poll_ats(watchlist)
        for err in ats_result.get("errors", []):
            log.warning(f"ATS board poll failed: {err}")
        log.info(f"poll_ats({len(watchlist)} boards) -> "
                 f"{len(ats_result.get('items', []))} leadership openings")

        hn_result = poll_hn()
        log.log(logging.WARNING if hn_result.get("error") else logging.INFO,
                f"poll_hn -> {len(hn_result.get('items', []))} items, "
                f"error={hn_result.get('error')}")

        # Each source degrades to [] on error — one dead feed never kills the
        # digest, matching the weekly-learnings posture.
        candidates = (
            edgar_result.get("items", [])
            + ats_result.get("items", [])
            + hn_result.get("items", [])
        )
        inserted = opportunities.insert_new_items(candidates)
        log.info(f"{len(inserted)} new of {len(candidates)} polled")

        open_postings = {i["id"]: i.get("posted_at")
                         for i in ats_result.get("items", [])}
        flipped = opportunities.flip_stalled(open_postings, _stalled_days())
        if flipped:
            log.info(f"{len(flipped)} openings crossed the "
                     f"{_stalled_days()}-day stalled threshold")

        # Anything the store still holds for a cleanly-polled board that isn't
        # in that board's current openings has come down — filled, pulled, or
        # retitled. Runs before pending_new_items so a posting that closes
        # before its first digest is never reported as a live lead.
        closed = opportunities.close_missing(
            set(open_postings), ats_result.get("boards_polled", []))
        if closed:
            in_pipeline = [i for i in closed if i["status"] == "interested"]
            log.info(f"{len(closed)} watched openings no longer listed — closed "
                     f"({len(in_pipeline)} of them marked interested)")

        to_report = opportunities.pending_new_items()
        if not to_report:
            log.info("Nothing new — no digest sent")
            if not edgar_result.get("error"):
                _write_edgar_watermark(edgar_watermark)
            log.info("Opportunity digest run complete — nothing new")
            return {"sent": False, "new_items": 0}

        unscored = [i for i in to_report if i.get("score") is None]
        scores = score_items(unscored, log)
        opportunities.record_scores(scores)
        for item in to_report:
            if item["id"] in scores:
                item["score"], item["angle"] = scores[item["id"]]

        # Digested, not dismissed: a dismissed opening can never come back as
        # a stalled search, and the stall may earn it a higher score.
        low = [i for i in to_report
               if i.get("score") is not None
               and i["score"] < opportunities.MIN_REPORT_SCORE]
        if low:
            opportunities.mark_digested([i["id"] for i in low])
            log.info(f"{len(low)} leads scored below "
                     f"{opportunities.MIN_REPORT_SCORE} — left out")
            to_report = [i for i in to_report if i not in low]
        if not to_report:
            log.info("Nothing scored high enough — no digest sent")
            if not edgar_result.get("error"):
                _write_edgar_watermark(edgar_watermark)
            log.info("Opportunity digest run complete — nothing high enough")
            return {"sent": False, "new_items": 0, "below_threshold": len(low)}

        body_html = render_digest_html(to_report)
        result = send_email(
            subject=f"Opportunity Digest - {today_str()}",
            body=body_html,
            html=True,
        )
        log.info(f"send_email -> {result}")
        if "error" in result:
            log.error(f"Opportunity digest run failed: {result['error']}")
            return result

        opportunities.mark_digested([i["id"] for i in to_report])
        if not edgar_result.get("error"):
            _write_edgar_watermark(edgar_watermark)

        high = [i for i in to_report if (i.get("score") or 0) >= _score_threshold()]
        if high:
            top = max(high, key=lambda i: i["score"])
            notify(
                message=f"{len(high)} strong lead(s) — top: {top['company']} "
                        f"({top['score']}/10). Digest is in your inbox.",
                title="Wren: opportunity scout",
            )

        log.info(f"Digest sent: {len(to_report)} items, {len(high)} high-scoring")
        log.info("Opportunity digest run complete")
        return {"sent": True, "new_items": len(to_report), "high_scoring": len(high)}
    except Exception as e:
        log.exception(f"Opportunity digest run failed: {e}")
        return {"error": str(e)}


def digest_dispatch(logger: Optional[logging.Logger] = None):
    """A send_opportunity_digest dispatch callable bound to `logger` (ignoring
    stray model kwargs) — the digest counterpart to morning_brief.brief_dispatch,
    so the toolset registry and the chat server bind it the same way."""
    def _send(**_) -> dict:
        return build_and_send_digest(logger=logger)
    return _send


def main() -> int:
    logger = setup_logger("opportunity_digest")
    result = build_and_send_digest(logger=logger)
    if "error" in result:
        # Push only from the scheduled run — the chat tool shares
        # build_and_send_digest() but the user is present there to see the
        # error, so the alert lives here in main().
        notify_failure("opportunity_digest", result["error"], logger)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
