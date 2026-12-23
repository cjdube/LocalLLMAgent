"""Tests for agent/activity_log.py — the prior-day range math and the keyword
exclusions."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from agent import activity_log as lc

_TZ = ZoneInfo("America/New_York")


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
