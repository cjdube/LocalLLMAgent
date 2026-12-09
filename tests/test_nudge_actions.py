"""Tests for agent/nudge_actions.py — the one-tap action on a synthesis nudge:
a lesson from one project added as a comment on another project's ticket.

The store is redirected by conftest. ClickUp is stubbed per test.
"""

from datetime import date, datetime, timedelta

import pytest

from agent import nudge_actions as na


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.setenv("WREN_PUBLIC_URL", "https://host")


def _pair(title="Spam notice", text="Added spam tips to the sign-up page."):
    return {"lesson": {"project": "Townsight", "area": "Townsight", "kind": "Accomplished",
                       "text": text},
            "ticket": {"id": "t1", "title": title, "space": "PodiumBoard", "description": ""},
            "similarity": 0.7712, "judge_score": 8}


def test_record_stores_the_ticket_the_lesson_and_both_scores():
    [row] = na.record(date(2026, 10, 30), [("a", _pair())])
    assert row["action"] == "ticket" and row["target"] == "Spam notice"
    assert row["task_id"] == "t1"
    assert row["target_kind"] == "open ticket in PodiumBoard"
    assert row["evidence"] == [{"kind": "accomplished in Townsight",
                                "text": "Added spam tips to the sign-up page.", "urls": []}]
    assert row["match_score"] == 0.771 and row["score"] == 8


def test_a_push_carries_at_most_three_buttons():
    # ntfy rejects a fourth action; the rest are tapped on /nudges.
    rows = na.record(date(2026, 10, 30), [(str(i), _pair()) for i in range(5)])
    actions = na.buttons(rows)
    assert [a["label"] for a in actions] == ["1 → ticket", "2 → ticket", "3 → ticket"]
    assert actions[0]["method"] == "POST"
    assert actions[0]["url"].startswith("https://host/api/nudges/act?token=")


def test_no_public_url_means_no_buttons(monkeypatch):
    monkeypatch.delenv("WREN_PUBLIC_URL")
    assert na.buttons(na.record(date(2026, 10, 30), [("a", _pair())])) is None


def test_token_round_trips_and_rejects_garbage():
    assert na.read_token(na.make_token("abc")) == "abc"
    assert na.read_token("garbage") is None


@pytest.fixture
def by_id(monkeypatch):
    """The tap's ClickUp write, stubbed. The title path must not be reached for
    a row that carries a task id."""
    calls = []
    monkeypatch.setattr(na, "comment_on_clickup_task_by_id",
                        lambda task_id, comment: calls.append((task_id, comment)) or {"ok": True})
    monkeypatch.setattr(na, "comment_on_clickup_task",
                        lambda *a: pytest.fail("a row with a task id resolved a title"))
    return calls


def test_the_tap_comments_the_lesson_and_never_the_models_line(by_id):
    [row] = na.record(date(2026, 10, 30), [("Wren's own paraphrase.", _pair())])
    assert na.perform(row["id"])["done"]
    task_id, comment = by_id[0]
    assert task_id == "t1"
    assert "2026-10-30" in comment
    assert "- accomplished in Townsight: Added spam tips to the sign-up page." in comment
    assert "paraphrase" not in comment


def test_a_retired_wiki_row_cannot_be_performed(monkeypatch):
    [row] = na.record(date(2026, 10, 30), [("a", _pair())])
    data = na._load()
    data["nudges"][0]["action"] = "wiki"
    na.atomic_write_json(na._STORE_PATH, data)
    assert na.perform(row["id"])["error"] == "this kind of nudge is retired"


def test_a_row_from_before_task_ids_still_taps_by_title(monkeypatch):
    calls = []
    monkeypatch.setattr(na, "comment_on_clickup_task",
                        lambda title, comment: calls.append(title) or {"ok": True})
    [row] = na.record(date(2026, 10, 30), [("x", _pair())])
    data = na._load()
    del data["nudges"][0]["task_id"]
    na.atomic_write_json(na._STORE_PATH, data)
    assert na.perform(row["id"])["done"]
    assert calls == ["Spam notice"]


def test_a_second_tap_does_nothing(by_id):
    [row] = na.record(date(2026, 10, 30), [("x", _pair())])
    na.perform(row["id"])
    assert na.perform(row["id"]) == {"already": True, "row": na._load()["nudges"][0]}
    assert len(by_id) == 1


def test_a_failed_action_stays_open_for_a_retry(monkeypatch):
    monkeypatch.setattr(na, "comment_on_clickup_task_by_id", lambda *a: {"error": "down"})
    [row] = na.record(date(2026, 10, 30), [("x", _pair())])
    assert na.perform(row["id"])["error"] == "down"
    assert na._load()["nudges"][0]["done"] is None


def test_unknown_or_expired_nudge_is_an_error():
    assert "error" in na.perform("nope")


def test_dismiss_marks_an_open_nudge_and_perform_still_works_after(by_id):
    [row] = na.record(date(2026, 10, 30), [("a", _pair())])
    assert na.dismiss(row["id"])["dismissed"]
    assert na._load()["nudges"][0]["dismissed"]
    assert na.perform(row["id"])["done"]  # changing your mind is allowed


def test_a_done_nudge_cannot_be_dismissed(by_id):
    [row] = na.record(date(2026, 10, 30), [("a", _pair())])
    na.perform(row["id"])
    assert "error" in na.dismiss(row["id"])
    assert na._load()["nudges"][0]["dismissed"] is None
    assert "error" in na.dismiss("nope")


def test_recent_targets_covers_only_the_window():
    na.record(date(2026, 10, 30), [("old", _pair("Old ticket")), ("new", _pair("New ticket"))])
    data = na._load()
    data["nudges"][0]["created"] = (datetime.now() - timedelta(days=8)).isoformat()
    na.atomic_write_json(na._STORE_PATH, data)
    assert na.recent_targets(7) == {"New ticket"}


def test_all_rows_is_newest_first():
    na.record(date(2026, 10, 29), [("old", _pair())])
    data = na._load()
    data["nudges"][0]["created"] = (datetime.now() - timedelta(days=1)).isoformat()
    na.atomic_write_json(na._STORE_PATH, data)
    na.record(date(2026, 10, 30), [("new", _pair())])
    assert [n["text"] for n in na.all_rows()] == ["new", "old"]


def test_old_rows_are_pruned_on_write():
    na.record(date(2026, 10, 20), [("x", _pair())])
    data = na._load()
    data["nudges"][0]["created"] = (
        datetime.now() - timedelta(days=na.RETENTION_DAYS + 1)).isoformat()
    na.atomic_write_json(na._STORE_PATH, data)
    na.record(date(2026, 10, 30), [("y", _pair())])
    assert [n["text"] for n in na._load()["nudges"]] == ["y"]


def test_a_week_old_row_outlives_its_button_token():
    """The page is the way in after the phone's button expires."""
    assert na.RETENTION_DAYS * 86400 > na._TOKEN_MAX_AGE_S


# ---- blog: a post idea from tasks/blog_spotter.py, filed as a Blog ticket ----


def _idea(lesson="Check what the old host does first.", why="A $599 surprise."):
    return {"text": "Post idea: ...", "lesson": lesson, "why": why, "score": 7,
            "session": {"key": "2026-11-07 PodiumBoardSite 6:25 AM", "project": "PodiumBoardSite",
                        "day": "2026-11-07", "learned": ["SOC 2 costs $599/month.", "Free tools skip review."]}}


def test_record_blog_stores_the_session_facts_and_its_source():
    [row] = na.record_blog([_idea()])
    assert row["action"] == "blog" and row["day"] == "2026-11-07"
    assert row["target"] == "Check what the old host does first."
    assert row["source"] == "2026-11-07 PodiumBoardSite 6:25 AM" and row["score"] == 7
    assert [e["text"] for e in row["evidence"]] == ["SOC 2 costs $599/month.", "Free tools skip review."]
    assert row["done"] is None and row["dismissed"] is None and row["id"]


def test_a_blog_button_is_labelled_post_idea():
    rows = na.record_blog([_idea()])
    assert [a["label"] for a in na.buttons(rows)] == ["1 → post idea"]


def test_the_blog_tap_files_a_blog_ticket_with_the_sessions_own_lines(monkeypatch):
    calls = []
    monkeypatch.setattr(na, "add_clickup_task", lambda title, space, description=None:
                        calls.append((title, space, description)) or {"created": True, "url": "u"})
    [row] = na.record_blog([_idea()])
    assert na.perform(row["id"])["done"]
    [(title, space, description)] = calls
    assert title == "Check what the old host does first." and space == "Blog"
    assert "2026-11-07 PodiumBoardSite 6:25 AM" in description
    assert "Why it may be a good post: A $599 surprise." in description
    assert "- SOC 2 costs $599/month.\n- Free tools skip review." in description
    assert na._load()["nudges"][0]["result"]["url"] == "u"


def test_a_blog_row_is_not_a_recent_ticket_target():
    """recent_targets feeds daily_synthesis's ticket repeat filter only."""
    na.record_blog([_idea()])
    assert na.recent_targets(7) == set()
