"""The newsletter test harness: reading the key and counting. No model."""

import json

import pytest

from evals import newsletter_eval as ne


def _row(week, keep, scores, title="t"):
    return {"week": week, "keep": keep, "scores": scores, "title": title}


def test_report_counts_a_keep_only_when_every_run_lists_it():
    r = ne.report([_row(0, True, [8, 8]), _row(0, True, [6, 3], "shaky"),
                   _row(0, True, [7, None], "blank"), _row(0, False, [7, 2]),
                   _row(1, False, [1, 1])])
    assert r[0] == {"keeps": 3, "found": 1, "missed": ["shaky", "blank"], "listed": 4,
                    "items": 4, "unparsed": 1}
    assert r[1]["keeps"] == 0 and r[1]["listed"] == 0


def test_load_key_picks_weeks_and_names_the_source(tmp_path):
    path = tmp_path / "key.json"
    path.write_text(json.dumps([{"week": 0, "chat": True}, {"week": 1, "chat": False}]))
    assert ne.load_key(path, {1}) == [{"week": 1, "chat": False, "facts": "", "source": "ticket"}]


def test_a_missing_day_is_skipped(monkeypatch, capsys):
    from datetime import date
    log = "### Claude · RunThing · 9:00 AM\n**Accomplished**\n- Added map pins.\n"
    monkeypatch.setattr(ne, "project_spaces", lambda: {"RunThing": "Run Thing"})
    monkeypatch.setattr(ne, "read_entry", lambda prefix, day:
                        {"content": log} if day.day == 2 else {"error": "none"})
    items = ne.log_items(date(2026, 11, 1), date(2026, 11, 2), ["SecretCo"])
    assert [i["title"] for i in items] == ["Added map pins."]
    assert "2026-11-01" in capsys.readouterr().out


def test_key_or_log_is_required():
    with pytest.raises(SystemExit):
        ne.main([])
