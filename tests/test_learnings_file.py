"""Tests for agent.tools.learnings_file — reading back the daily
learnings reviews ScribeJay writes.

LEARNINGS_DIR is read fresh in _learnings_dir() on every call, so pointing it at a
tmp_path via monkeypatch fully isolates these from the real vault.
"""

from datetime import date

from agent.tools import learnings_file as lf

DAY = date(2026, 7, 12)


def test_read_entry_reads_a_file_at_the_top(tmp_path, monkeypatch):
    monkeypatch.setenv("LEARNINGS_DIR", str(tmp_path))
    (tmp_path / "AI-Chat-Learnings-2026-07-12.md").write_text(
        "## AI Chat Learnings\n\n- a topic")

    assert lf.read_entry("AI-Chat-Learnings", DAY) == {
        "content": "## AI Chat Learnings\n\n- a topic"}


def test_read_entry_finds_a_file_filed_into_a_subdir(tmp_path, monkeypatch):
    # ObsidianWikiAgent moves ingested files from raw/ into raw/<type>/, so the flat
    # path is only where a file starts. Reading flat-only would degrade to silence.
    monkeypatch.setenv("LEARNINGS_DIR", str(tmp_path))
    filed = tmp_path / "daily-ai"
    filed.mkdir()
    (filed / "AI-Chat-Learnings-2026-07-12.md").write_text("- filed away")

    assert lf.read_entry("AI-Chat-Learnings", DAY) == {"content": "- filed away"}


def test_read_entry_missing_file_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("LEARNINGS_DIR", str(tmp_path))
    result = lf.read_entry("AI-Chat-Learnings", DAY)

    assert "error" in result and "no entry" in result["error"]
