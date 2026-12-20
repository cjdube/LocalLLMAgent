"""Tests for tasks/daily_synthesis.py — lesson parsing, the cross-area match, the
judge, and main()'s branches: a lesson that fits another project's ticket is
pushed, a quiet day pushes nothing, and a dead source degrades instead of crashing.

The AI-chat log, ClickUp, the embedder, the model, warm-up and the push are all
stubbed — no vault, no network, no model. TIMEZONE is pinned so the prior-day
window is deterministic (AGENTS.md: UTC→local day windows). SYNTHESIS_DIR and the
nudge store are redirected to tmp_path suite-wide by tests/conftest.py."""

import logging
from datetime import date, datetime, timedelta

import pytest

from agent import nudge_actions as na
from tasks import daily_synthesis as ds

_LOG = logging.getLogger("test_daily_synthesis")
_DAY = date(2026, 11, 17)

_LOG_FILE = """## AI Chat Learnings: November 17, 2026

### Claude · Townsight · 2:39 PM
**Accomplished**
- Updated the newsletter sign-up page with spam instructions.
- Created a ClickUp ticket for the follow-up.
**Learned**
- None

### Claude · PodiumBoard · 3:10 PM
**Learned**
- Supabase auth emails need a custom SMTP sender.

### Claude · scratch-2026-11-17-ab12cd · 4:00 PM
**Learned**
- Throwaway session text.
"""


@pytest.fixture(autouse=True)
def _pin_timezone(monkeypatch):
    monkeypatch.setenv("TIMEZONE", "America/New_York")


def _ticket(title, space, description=""):
    return {"title": title, "space": space, "description": description}


def _lesson(text, project="Townsight", area=None, kind="Learned"):
    return {"project": project, "area": area or project, "kind": kind, "text": text}


def _fake_embed(texts):
    # "spam" texts point one way, everything else the other: cosine 1.0 or 0.0.
    return [[1.0, 0.0] if "spam" in t.lower() else [0.0, 1.0] for t in texts]


@pytest.fixture
def stub(monkeypatch):
    """Yesterday's log, two tickets, and a judge that scores 8. Tests override."""
    calls = {"pushes": [], "model": 0, "embeds": 0, "failures": []}

    # setup_logger builds a non-propagating logger, which caplog cannot see.
    def _logger(task_name):
        logger = logging.getLogger(f"test_{task_name}")
        logger.setLevel(logging.INFO)
        logger.handlers.clear()
        logger.propagate = True
        return logger
    monkeypatch.setattr(ds, "setup_logger", _logger)
    monkeypatch.setattr(ds, "prior_day", lambda: (None, None, _DAY))
    monkeypatch.setattr(ds, "read_entry", lambda prefix, day: {"content": _LOG_FILE})
    monkeypatch.setattr(ds, "open_tickets", lambda: {"items": [
        _ticket("Add check spam/trash notice to email login", "PodiumBoard"),
        _ticket("Weekly digest layout", "Townsight"),
    ]})

    def _embed(texts):
        calls["embeds"] += 1
        return _fake_embed(texts)
    monkeypatch.setattr(ds, "embed", _embed)
    monkeypatch.setattr(ds, "warm_model", lambda **k: None)

    def _model(**k):
        calls["model"] += 1
        return "SCORE: 8\nNUDGE: Reuse Townsight's spam text on PodiumBoard's login."
    monkeypatch.setattr(ds, "complete_text", _model)
    monkeypatch.setattr(ds, "notify", lambda **k: calls["pushes"].append(k) or {"ok": True})
    monkeypatch.setattr(ds, "notify_failure",
                        lambda name, e, logger=None: calls["failures"].append(str(e)))
    return calls


# --------------------------------------------------------------------------- #
# lessons
# --------------------------------------------------------------------------- #

def test_lessons_keep_the_project_and_drop_bookkeeping_none_and_throwaways(stub, monkeypatch):
    monkeypatch.setenv("WREN_SYNTHESIS_PROJECT_SPACES", "Townsight=Townsight")
    lessons = ds.gather_lessons(_DAY, _LOG)
    assert [(l["project"], l["kind"], l["text"]) for l in lessons] == [
        ("Townsight", "Accomplished", "Updated the newsletter sign-up page with spam instructions."),
        ("PodiumBoard", "Learned", "Supabase auth emails need a custom SMTP sender."),
    ]
    # An unlisted project is its own area.
    assert [l["area"] for l in lessons] == ["Townsight", "PodiumBoard"]


def test_an_excluded_subject_never_becomes_a_lesson(stub, monkeypatch):
    monkeypatch.setattr(ds, "is_excluded_text", lambda text: "Supabase" in text)
    assert [l["project"] for l in ds.gather_lessons(_DAY, _LOG)] == ["Townsight"]


def test_no_log_means_no_lessons(stub, monkeypatch):
    monkeypatch.setattr(ds, "read_entry", lambda prefix, day: {"error": "no file"})
    assert ds.gather_lessons(_DAY, _LOG) == []


def test_project_spaces_skips_malformed_pairs(monkeypatch):
    monkeypatch.setenv("WREN_SYNTHESIS_PROJECT_SPACES",
                       "RunApp=Join Our Run, junk, =Wren, Blog=, ScribeJay = Wren")
    assert ds.project_spaces() == {"RunApp": "Join Our Run", "ScribeJay": "Wren"}


# --------------------------------------------------------------------------- #
# matching
# --------------------------------------------------------------------------- #

def test_a_lesson_never_pairs_with_a_ticket_in_its_own_area():
    lessons = [_lesson("spam tips", area="Townsight")]
    tickets = [_ticket("spam here too", "Townsight"), _ticket("spam over there", "PodiumBoard")]
    pairs = ds.candidate_pairs(lessons, tickets, _fake_embed(["spam"]),
                               _fake_embed(["spam", "spam"]))
    assert [p["ticket"]["space"] for p in pairs] == ["PodiumBoard"]


def test_one_pair_per_lesson_two_per_ticket_best_first(monkeypatch):
    lessons = [_lesson(f"spam {i}") for i in range(3)] + [_lesson("other")]
    tickets = [_ticket("spam ticket", "PodiumBoard"), _ticket("plain ticket", "Wren")]
    pairs = ds.candidate_pairs(lessons, tickets, _fake_embed([l["text"] for l in lessons]),
                               _fake_embed([t["title"] for t in tickets]))
    per_ticket = [p["ticket"]["title"] for p in pairs]
    assert per_ticket.count("spam ticket") == 2           # a third spam lesson is held back
    assert len({p["lesson"]["text"] for p in pairs}) == len(pairs)  # one per lesson
    assert pairs[0]["similarity"] >= pairs[-1]["similarity"]


def test_candidates_are_capped(monkeypatch):
    monkeypatch.setattr(ds, "MAX_CANDIDATES", 2)
    lessons = [_lesson(f"lesson {i}") for i in range(5)]
    tickets = [_ticket(f"t{i}", "Wren") for i in range(5)]
    pairs = ds.candidate_pairs(lessons, tickets, _fake_embed(["x"] * 5), _fake_embed(["x"] * 5))
    assert len(pairs) == 2


# --------------------------------------------------------------------------- #
# judge
# --------------------------------------------------------------------------- #

def test_render_names_both_projects_and_the_ticket():
    pair = {"lesson": _lesson("Spam tips.", kind="Accomplished"),
            "ticket": _ticket("Spam notice", "PodiumBoard", "x" * 900)}
    prompt = ds.render_candidate(pair, _DAY)
    assert prompt.startswith("A. Project Townsight (2026-11-17), he accomplished:\nSpam tips.")
    assert "B. Open ticket in PodiumBoard: Spam notice" in prompt
    assert "x" * ds.MAX_TICKET_CHARS in prompt and "x" * (ds.MAX_TICKET_CHARS + 1) not in prompt


def test_parse_verdict():
    assert ds.parse_verdict("SCORE: 12\nNUDGE: a line.") == (10, "a line.")
    assert ds.parse_verdict("SCORE: 7") is None
    assert ds.parse_verdict("") is None


def test_each_pair_is_its_own_call_with_thinking_off(monkeypatch):
    calls = []

    def _model(**k):
        calls.append(k)
        return f"SCORE: {len(calls) * 3}\nNUDGE: line {len(calls)}."
    monkeypatch.setattr(ds, "complete_text", _model)
    pairs = [{"lesson": _lesson(f"l{i}"), "ticket": _ticket(f"t{i}", "Wren")} for i in range(3)]

    verdicts = ds.judge(pairs, _DAY, _LOG, None)
    assert len(calls) == 3 and all(k["think"] is False and k["logger"] is _LOG for k in calls)
    assert [v[0] for v in verdicts] == [9, 6, 3]              # best first
    assert verdicts[0][2]["ticket"]["title"] == "t2"           # the pair travels with it
    assert verdicts[0][2]["judge_score"] == 9


def test_an_unparsable_reply_warns_with_the_counts(monkeypatch, caplog):
    replies = iter(["SCORE: 8\nNUDGE: ok.", "I think this is a good link."])
    monkeypatch.setattr(ds, "complete_text", lambda **k: next(replies))
    pairs = [{"lesson": _lesson(f"l{i}"), "ticket": _ticket(f"t{i}", "Wren")} for i in range(2)]
    with caplog.at_level(logging.WARNING):
        assert len(ds.judge(pairs, _DAY, _LOG, None)) == 1
    assert "1 of 2 judge repl(ies)" in caplog.text


def test_with_tap_says_what_a_tap_writes():
    pair = {"ticket": _ticket("Spam notice", "PodiumBoard")}
    assert ds.with_tap("Reuse it.", pair) == 'Reuse it. Tap: adds this lesson to "Spam notice".'


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def test_a_lesson_that_fits_another_project_is_pushed_with_a_button(stub, tmp_path,
                                                                     monkeypatch, caplog):
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WREN_PUBLIC_URL", "https://host")
    with caplog.at_level(logging.INFO):
        assert ds.main() == 0
    [push] = stub["pushes"]
    assert push["message"].startswith("1. Reuse Townsight's spam text on PodiumBoard's login. "
                                      'Tap: adds this lesson to "Add check spam/trash')
    assert [a["label"] for a in push["actions"]][0] == "1 → ticket"
    row = na._load()["nudges"][0]
    assert row["target"] == "Add check spam/trash notice to email login"
    assert row["evidence"][0]["text"].startswith("Updated the newsletter sign-up page")
    assert "- Reuse Townsight's" in next(tmp_path.glob("Daily-Synthesis-*.md")).read_text()
    assert "Starting daily synthesis run" in caplog.text
    assert "Daily synthesis run complete" in caplog.text


def test_the_threshold_keeps_seven_and_drops_six(stub, monkeypatch):
    replies = iter(["SCORE: 7\nNUDGE: keep.", "SCORE: 6\nNUDGE: drop."])
    monkeypatch.setattr(ds, "complete_text", lambda **k: next(replies))
    assert ds.main() == 0
    message = stub["pushes"][0]["message"]
    assert "keep." in message and "drop." not in message


def test_blog_space_tickets_are_never_candidates(stub, monkeypatch):
    monkeypatch.setattr(ds, "open_tickets", lambda: {"items": [
        _ticket("Spam lessons: a post", "Blog")]})
    assert ds.main() == 0
    assert stub["embeds"] == 0 and stub["pushes"] == []


def test_two_passing_lessons_for_one_ticket_make_one_nudge(stub, monkeypatch):
    monkeypatch.setattr(ds, "read_entry", lambda prefix, day: {"content": (
        "### Claude · Townsight · 1:00 PM\n**Learned**\n- spam tip one\n- spam tip two\n")})
    replies = iter(["SCORE: 9\nNUDGE: best.", "SCORE: 8\nNUDGE: second."])
    monkeypatch.setattr(ds, "complete_text", lambda **k: next(replies))
    assert ds.main() == 0
    assert stub["pushes"][0]["message"].count("Tap:") == 1
    assert "best." in stub["pushes"][0]["message"]


def test_a_quiet_day_pushes_nothing_and_still_completes(stub, monkeypatch, caplog):
    monkeypatch.setattr(ds, "complete_text", lambda **k: "SCORE: 2\nNUDGE: weak.")
    with caplog.at_level(logging.INFO):
        assert ds.main() == 0
    assert stub["pushes"] == []
    assert "Daily synthesis run complete" in caplog.text


def test_no_lessons_stops_before_the_embedder(stub, monkeypatch, caplog):
    monkeypatch.setattr(ds, "read_entry", lambda prefix, day: {"error": "no file"})
    with caplog.at_level(logging.INFO):
        assert ds.main() == 0
    assert stub["embeds"] == 0 and stub["model"] == 0
    assert "Daily synthesis run complete" in caplog.text


def test_an_unreachable_clickup_degrades_to_a_quiet_run(stub, monkeypatch, caplog):
    monkeypatch.setattr(ds, "open_tickets", lambda: {"error": "401"})
    with caplog.at_level(logging.INFO):
        assert ds.main() == 0
    assert "ClickUp tickets unavailable: 401" in caplog.text
    assert stub["pushes"] == [] and stub["failures"] == []
    assert "Daily synthesis run complete" in caplog.text


def test_a_ticket_nudged_this_week_is_skipped(stub, monkeypatch):
    pair = {"lesson": _lesson("x"), "ticket": _ticket("Add check spam/trash notice to email login",
                                                      "PodiumBoard")}
    na.record(_DAY - timedelta(days=1), [("old", pair)])
    assert ds.main() == 0
    # Only the other ticket is left to match (PodiumBoard's lesson -> Townsight).
    assert stub["model"] == 1
    assert "Add check spam" not in stub["pushes"][0]["message"]
    assert '"Weekly digest layout"' in stub["pushes"][0]["message"]


def test_a_ticket_nudged_over_a_week_ago_is_fair_game(stub, monkeypatch):
    pair = {"lesson": _lesson("x"), "ticket": _ticket("Add check spam/trash notice to email login",
                                                      "PodiumBoard")}
    na.record(_DAY, [("old", pair)])
    data = na._load()
    data["nudges"][0]["created"] = (datetime.now() - timedelta(days=ds.RECENT_NUDGE_DAYS + 1)).isoformat()
    na.atomic_write_json(na._STORE_PATH, data)
    assert ds.main() == 0
    assert len(stub["pushes"]) == 1


def test_archive_goes_to_synthesis_dir_not_learnings_dir(stub, tmp_path, monkeypatch):
    # LEARNINGS_DIR is the vault's raw/, which ObsidianWikiAgent ingests as
    # sources — a nudge ingested as a source becomes a fabricated wiki claim.
    raw, nudges = tmp_path / "raw", tmp_path / "nudges"
    raw.mkdir()
    nudges.mkdir()
    monkeypatch.setenv("LEARNINGS_DIR", str(raw))
    monkeypatch.setenv("SYNTHESIS_DIR", str(nudges))
    assert ds.main() == 0
    assert len(list(nudges.glob("Daily-Synthesis-*.md"))) == 1
    assert list(raw.iterdir()) == []


def test_every_passing_link_is_pushed_no_fixed_cap(stub, monkeypatch):
    monkeypatch.setattr(ds, "read_entry", lambda prefix, day: {"content": (
        "### Claude · Townsight · 1:00 PM\n**Learned**\n"
        + "".join(f"- lesson {i}\n" for i in range(5)))})
    monkeypatch.setattr(ds, "open_tickets", lambda: {"items": [
        _ticket(f"ticket {i}", "PodiumBoard") for i in range(5)]})
    # Lesson i points at ticket i, so each ticket gets its own lesson.
    monkeypatch.setattr(ds, "embed", lambda texts: [
        [1.0 if str(j) in t.split(".")[0][-1:] else 0.0 for j in range(5)] for t in texts])
    assert ds.main() == 0
    assert stub["pushes"][0]["message"].count("Tap:") == 5


def test_an_unreadable_nudge_store_costs_the_filter_not_the_run(stub, monkeypatch, caplog):
    monkeypatch.setattr(ds, "recent_targets", lambda days: (_ for _ in ()).throw(OSError("bad json")))
    with caplog.at_level(logging.WARNING):
        assert ds.main() == 0
    assert "not skipping repeats: bad json" in caplog.text
    assert len(stub["pushes"]) == 1


def test_an_embedder_failure_is_a_failed_run(stub, monkeypatch, caplog):
    monkeypatch.setattr(ds, "embed", lambda texts: (_ for _ in ()).throw(OSError("ollama down")))
    assert ds.main() == 1
    assert stub["failures"] == ["ollama down"]
    assert stub["pushes"] == []


def test_button_failure_still_pushes_the_nudge(stub, monkeypatch):
    monkeypatch.setattr(ds, "record", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    assert ds.main() == 0
    assert stub["pushes"][0]["actions"] is None


def test_embed_asks_the_local_ollama_with_a_timeout(monkeypatch):
    seen = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"embeddings": [[0.1, 0.2]] * len(seen["json"]["input"])}

    def _post(url, timeout, json):
        seen.update(url=url, timeout=timeout, json=json)
        return _Resp()
    monkeypatch.setenv("OLLAMA_HOST", "http://box:11434/")
    monkeypatch.setattr(ds.requests, "post", _post)
    assert ds.embed(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]
    assert seen["url"] == "http://box:11434/api/embed"
    assert seen["timeout"] == ds.EMBED_TIMEOUT_S
    assert seen["json"]["model"] == ds.EMBED_MODEL


def test_push_and_email_both_failing_fails_the_run_but_keeps_the_archive(
        stub, tmp_path, monkeypatch, caplog):
    """The nudges are still archived (the record), but a run whose alert reached
    no one must not log its completion line and read green."""
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WREN_PUBLIC_URL", "https://host")
    monkeypatch.setattr(ds, "notify", lambda **k: {
        "error": "ntfy down", "email_fallback": {"error": "gmail down"}})
    with caplog.at_level(logging.INFO):
        assert ds.main() == 1
    assert "run complete" not in caplog.text
    assert next(tmp_path.glob("Daily-Synthesis-*.md")).read_text()
