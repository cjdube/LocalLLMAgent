"""The newsletter try-out: it prints the picks and stores nothing. No model."""

from agent import newsletter as store
from evals import newsletter_eval as ne


def test_it_prints_each_run_and_stores_nothing(monkeypatch, capsys):
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", "SecretCo")
    monkeypatch.setattr(ne.newsletter, "gather", lambda *a: ([{"id": "a"}], []))
    monkeypatch.setattr(ne.newsletter, "build", lambda *a: [
        {"group": "suggested", "section": "New", "headline": "Map pins", "text": "I made pins.",
         "lines": ["a"], "project": "Run Thing", "flags": []}, {"group": "skipped"}])
    assert ne.main(["2026-11-16", "2026-11-22", "--runs", "2"]) == 0
    out = capsys.readouterr().out
    assert out.count("1 stories from 1 lines") == 2 and "[New] Map pins" in out
    assert store.weeks() == {}
