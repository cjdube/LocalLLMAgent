"""Tests for tasks/blog_spotter.py — session parsing, the judge, dedupe, the
"already a Blog ticket?" check, and main()'s branches.

The AI-chat log, ClickUp, the embedder, the model, warm-up and the push are all
stubbed — no vault, no network, no model. The nudge store is redirected to
tmp_path suite-wide by tests/conftest.py."""

import logging
from datetime import date

import pytest

from agent import nudge_actions as na
from tasks import blog_spotter as bs

_DAY = date(2026, 11, 22)

_LOG_FILE = """## AI Chat Learnings

### Claude · Townsight · 5:09 PM
**Accomplished**
- Rewrote agenda summaries in past tense once the meeting date passes.
**Learned**
- Agenda summaries should say "was scheduled", not "was held".

### Claude · RunApp · 9:00 AM
**Accomplished**
- Updated docs.
**Learned**
- None

### Claude · scratch-2026-11-22-ab12cd · 4:00 PM
**Learned**
- Throwaway session text.
"""


def _reply(score, lesson="Fixing words can add facts.", why="A sent email said will be held."):
    return f"SCORE: {score}\nLESSON: {lesson}\nHOOK: the email\nWHY: {why}"


@pytest.fixture
def stub(monkeypatch):
    """One day with one real session, no Blog tickets, a judge that scores 7."""
    calls = {"pushes": [], "judge": 0, "check": 0, "failures": []}

    def _logger(task_name):
        logger = logging.getLogger(f"test_{task_name}")
        logger.setLevel(logging.INFO)
        logger.handlers.clear()
        logger.propagate = True
        return logger
    monkeypatch.setattr(bs, "setup_logger", _logger)
    monkeypatch.setattr(bs, "prior_day", lambda: (None, None, _DAY))
    monkeypatch.setattr(bs, "read_entry", lambda prefix, day:
                        {"content": _LOG_FILE} if day == _DAY else {"error": "no file"})
    monkeypatch.setattr(bs, "space_tickets", lambda space: {"items": []})
    # One direction per text: no two count as one story unless a test says so.
    monkeypatch.setattr(bs, "embed", lambda texts: [[float(i == j) for j in range(len(texts))]
                                                    for i in range(len(texts))])
    monkeypatch.setattr(bs, "warm_model", lambda **k: None)
    calls["reply"] = _reply(7)
    calls["pick"] = "TICKET: 0"

    def _model(system_prompt, user_prompt, **kwargs):
        assert kwargs["think"] is False and kwargs["logger"] is not None
        if system_prompt == bs.SAME_SYSTEM_PROMPT:
            calls["check"] += 1
            return calls["pick"]
        calls["judge"] += 1
        return calls["reply"]
    monkeypatch.setattr(bs, "complete_text", _model)
    monkeypatch.setattr(bs, "notify", lambda **k: calls["pushes"].append(k) or {"ok": True})
    monkeypatch.setattr(bs, "notify_failure", lambda *a: calls["failures"].append(a))
    return calls


def test_parse_sessions_keeps_sessions_with_learned_lines_only():
    [s] = bs.parse_sessions(_LOG_FILE, _DAY)
    assert s["key"] == "2026-11-22 Townsight 5:09 PM" and s["project"] == "Townsight"
    assert s["learned"] == ['Agenda summaries should say "was scheduled", not "was held".']
    assert "**Accomplished**" in s["text"] and "Rewrote agenda" in s["text"]


def test_parse_sessions_honours_the_excluded_subjects(monkeypatch):
    monkeypatch.setattr(bs, "is_excluded_text", lambda text: "Townsight" in text)
    assert bs.parse_sessions(_LOG_FILE, _DAY) == []


def test_parse_verdict_needs_all_three_lines():
    assert bs.parse_verdict(_reply(12)) == (10, "Fixing words can add facts.", "A sent email said will be held.")
    assert bs.parse_verdict("SCORE: 7\nLESSON: x") is None
    assert bs.parse_verdict(None) is None


def test_dedupe_keeps_the_first_of_one_story():
    ideas = ["best", "same story", "other"]
    vecs = [[1.0, 0.0], [0.99, 0.05], [0.0, 1.0]]
    assert bs.dedupe(ideas, vecs) == ["best", "other"]


def test_an_idea_is_pushed_and_stored_as_a_blog_row(stub):
    assert bs.main() == 0
    [push] = stub["pushes"]
    assert "Post idea from Townsight (2026-11-22): Fixing words can add facts." in push["message"]
    assert "shortlist" in push["title"]
    [row] = na.all_rows()
    assert row["action"] == "blog" and row["source"] == "2026-11-22 Townsight 5:09 PM"


def test_a_low_score_pushes_nothing(stub):
    stub["reply"] = _reply(bs.MIN_SCORE - 1)
    assert bs.main() == 0
    assert stub["pushes"] == [] and na.all_rows() == []


def test_an_existing_blog_ticket_drops_the_idea_only_when_every_pick_agrees(stub, monkeypatch):
    monkeypatch.setattr(bs, "space_tickets", lambda space: {"items": [
        {"title": '"Will be held." Four days late.', "status": "to do", "description": "Lesson: ..."}]})
    stub["pick"] = "TICKET: 1"
    assert bs.main() == 0
    assert stub["check"] == bs.REPS and stub["pushes"] == []


def test_a_split_pick_keeps_the_idea(stub, monkeypatch):
    monkeypatch.setattr(bs, "space_tickets", lambda space: {"items": [
        {"title": "Other", "status": "to do", "description": ""}]})
    picks = iter(["TICKET: 1", "TICKET: 0", "TICKET: 1"])
    monkeypatch.setattr(bs, "complete_text", lambda system_prompt, user_prompt, **k:
                        next(picks) if system_prompt == bs.SAME_SYSTEM_PROMPT else _reply(7))
    assert bs.main() == 0
    assert len(stub["pushes"]) == 1


def test_a_session_already_suggested_is_not_judged_again(stub):
    assert bs.main() == 0
    judged = stub["judge"]
    assert bs.main() == 0
    assert stub["judge"] == judged and len(stub["pushes"]) == 1


def test_at_most_max_ideas_are_pushed(stub, monkeypatch):
    many = "\n".join(f"### Claude · P{n} · 9:0{n} AM\n**Learned**\n- Lesson {n}.\n" for n in range(8))
    monkeypatch.setattr(bs, "read_entry", lambda prefix, day: {"content": many})
    assert bs.main() == 0
    assert len(na.all_rows()) == bs.MAX_IDEAS


def test_an_unparsed_judge_reply_is_dropped_and_warned(stub, caplog):
    stub["reply"] = "I think this is a great post."
    with caplog.at_level(logging.WARNING):
        assert bs.main() == 0
    assert "1 of 1 judge repl(ies)" in caplog.text and stub["pushes"] == []


def test_dead_blog_list_fails_the_run_instead_of_reposting_old_ideas(stub, monkeypatch):
    monkeypatch.setattr(bs, "space_tickets", lambda space: {"error": "401"})
    assert bs.main() == 1
    assert stub["failures"] and stub["pushes"] == []


def test_no_sessions_is_a_quiet_week(stub, monkeypatch):
    monkeypatch.setattr(bs, "read_entry", lambda prefix, day: {"error": "no file"})
    assert bs.main() == 0
    assert stub["judge"] == 0 and stub["pushes"] == []


def test_push_and_email_both_failing_fails_the_run(stub, monkeypatch, caplog):
    """AGENTS.md: a collaborator that returns {"error": ...} must not reach the
    completion line, or the dashboard shows green for a run that told no one."""
    monkeypatch.setattr(bs, "notify", lambda **k: {
        "error": "ntfy down", "email_fallback": {"error": "gmail down"}})
    with caplog.at_level("INFO"):
        assert bs.main() == 1
    assert "run complete" not in caplog.text


def test_push_down_but_email_sent_still_completes(stub, monkeypatch):
    monkeypatch.setattr(bs, "notify", lambda **k: {
        "error": "ntfy down", "email_fallback": {"sent": True}})
    assert bs.main() == 0


def test_parse_sessions_can_keep_sessions_with_only_accomplished_lines():
    log = "### Claude · Townsight · 9:00 AM\n**Accomplished**\n- Shipped a page.\n**Learned**\n- None.\n"
    assert bs.parse_sessions(log, _DAY) == []
    [s] = bs.parse_sessions(log, _DAY, need=("accomplished", "learned"))
    assert s["accomplished"] == ["Shipped a page."] and s["learned"] == []


def test_the_models_words_cannot_change_the_run_status(stub, monkeypatch):
    """The dashboard reads status from log text. A lesson that says "run ...
    complete" closed the run as a success, and the failure after it was lost."""
    from chat import insights
    from tasks import _common
    monkeypatch.setattr(bs, "setup_logger", _common.setup_logger)
    stub["reply"] = _reply(7, lesson="A run is not complete when a step failed.")
    monkeypatch.setattr(bs, "space_tickets", lambda space: {"error": "401"})

    assert bs.main() == 1

    [run] = insights.parse_runs(_common.LOGS_DIR / "blog_spotter.log")
    assert run["status"] == "failure" and "401" in run["error"]
    assert "step failed" not in run["error"]
