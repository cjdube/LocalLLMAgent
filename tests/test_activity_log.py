"""Tests for agent/activity_log.py — the prior-day range math, the keyword
exclusions, and the persist-or-email fallback tasks/daily_synthesis.py uses. Collaborators are
monkeypatched; nothing touches the model, the vault, or Gmail.

The journaling-only helpers that used to live here are in tests/test_journal.py."""

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from agent import activity_log as lc

_TZ = ZoneInfo("America/New_York")
_LOG = logging.getLogger("test_activity_log")


# --------------------------------------------------------------------------- #
# prior_day
# --------------------------------------------------------------------------- #

def test_prior_day_returns_yesterday_full_span():
    # Run Monday 2026-07-13 05:00 (the launchd shape): covers all of Sunday 07-12.
    start, end, day = lc.prior_day(now=datetime(2026, 7, 13, 5, 0, tzinfo=_TZ))
    assert day == date(2026, 7, 12)
    assert (start.year, start.month, start.day) == (2026, 7, 12)
    assert (start.hour, start.minute, start.second) == (0, 0, 0)
    assert (end.hour, end.minute, end.second) == (23, 59, 59)


def test_prior_day_crosses_month_boundary():
    start, end, day = lc.prior_day(now=datetime(2026, 8, 1, 5, 0, tzinfo=_TZ))
    assert day == date(2026, 7, 31)


# --------------------------------------------------------------------------- #
# is_excluded_text — subjects kept out of every review
# --------------------------------------------------------------------------- #

@pytest.fixture
def excluded_kw(monkeypatch):
    monkeypatch.setattr(lc, "_EXCLUDED_KEYWORDS", ["acme"])


def test_is_excluded_text_is_case_insensitive(excluded_kw):
    assert lc.is_excluded_text("Acme Speakers Bureau")
    assert lc.is_excluded_text("volunteering for acme")
    assert not lc.is_excluded_text("Gemini API pricing")
    assert not lc.is_excluded_text("")


# --------------------------------------------------------------------------- #
# persist_or_email — the write-fails -> email fallback contract
# --------------------------------------------------------------------------- #

@pytest.fixture
def spy(monkeypatch):
    seen = {"emails": [], "failures": [], "writes": []}
    monkeypatch.setattr(lc, "write_entry",
                        lambda content, prefix, day, directory=None: seen["writes"].append((prefix, content, directory)) or {"written": True})
    monkeypatch.setattr(lc, "send_email",
                        lambda subject, body: seen["emails"].append((subject, body)) or {"message_id": "m1"})
    monkeypatch.setattr(lc, "notify_failure",
                        lambda name, detail, logger=None: seen["failures"].append(str(detail)))
    return seen


def test_persist_writes_and_sends_no_email(spy):
    lc.persist_or_email("body", "Daily-Chrome", date(2026, 7, 12), "subj", "daily_chrome_learnings", _LOG)
    assert spy["writes"] and not spy["emails"] and spy["failures"] == []


def test_persist_write_failure_emails_the_draft(spy, monkeypatch):
    monkeypatch.setattr(lc, "write_entry", lambda content, prefix, day, directory=None: {"error": "target dir not found"})
    lc.persist_or_email("body", "Daily-Chrome", date(2026, 7, 12), "subj", "daily_chrome_learnings", _LOG)
    assert spy["emails"] == [("subj", "body")]
    assert any("vault write failed" in f for f in spy["failures"])


def test_persist_write_and_email_both_failing_raises(spy, monkeypatch):
    monkeypatch.setattr(lc, "write_entry", lambda content, prefix, day, directory=None: {"error": "target dir not found"})
    monkeypatch.setattr(lc, "send_email", lambda subject, body: {"error": "gmail 503"})
    with pytest.raises(RuntimeError, match="both failed"):
        lc.persist_or_email("body", "Daily-Chrome", date(2026, 7, 12), "subj", "daily_chrome_learnings", _LOG)
