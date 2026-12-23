"""tasks/newsletter.py: gathering, scoring, merging and the run. The model,
ClickUp and the push are stubbed. All names are made up."""

from datetime import date, datetime

import pytest

from agent import newsletter as store
from tasks import newsletter as nl

DAY = date(2026, 11, 20)
PROJECTS = {"RunThing": "Run Thing"}
LOG = """# AI chat

### Claude · RunThing · 9:00 AM
**Accomplished**
- Added map pins to the app.
- Committed the change to main.
**Learned**
- One picture per spot is cheaper.

### Claude · RunThing · 11:00 AM
**Accomplished**
- Wrote a page.
**Learned**
- A note about SecretCo networks.

### Claude · NewClient · 1:00 PM
**Accomplished**
- Built their report.

### Claude · VibeFoundry · 2:00 PM
**Accomplished**
- Wrote a new offer page.
"""


def _item(title, source="ticket", facts="", project="Run Thing"):
    return nl._item(source, title, project, title, facts, "2026-11-20", "Built")


def _ticket(title, description="", space="Run Thing"):
    return {"id": f"id{sum(map(ord, title))}", "title": title, "space": space, "day": "2026-11-20",
            "description": description}


@pytest.fixture
def run(monkeypatch):
    """main() with every collaborator faked. Tests change the entries."""
    fake = {"tickets": {"items": [_ticket("Map pins")]}, "log": LOG, "score": "SCORE: 8",
            "draft": "HEADLINE: Map pins are in\nTEXT: I added map pins.", "prompts": [],
            "pushes": [], "failures": [], "spaces": None, "lines": [],
            "push": {"ok": True}}
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", "SecretCo")
    monkeypatch.setenv("WREN_NEWSLETTER_HOLD", "Acme Runners")
    monkeypatch.setenv("WREN_NEWSLETTER_SPACES", "Run Thing, VibeFoundry, SecretCo Work")
    monkeypatch.setenv("WREN_LLM_BACKEND", "gemini")
    monkeypatch.setattr(nl, "project_spaces", lambda: {
        "RunThing": "Run Thing", "VibeFoundry": "VibeFoundry", "NewClient": "New Client"})
    # Tuesday: the run must still cover Monday 16 to Sunday 22.
    monkeypatch.setattr(nl, "prior_day", lambda: (None, None, date(2026, 11, 24)))

    def _finished(spaces, start, end):
        fake["spaces"], fake["window"] = spaces, (start, end)
        return fake["tickets"]
    monkeypatch.setattr(nl, "finished_tickets", _finished)
    monkeypatch.setattr(nl, "read_entry", lambda prefix, day:
                        {"content": fake["log"]} if day == DAY else {"error": "none"})
    monkeypatch.setattr(nl, "warm_model", lambda **k: True)
    monkeypatch.setattr(nl, "embed", lambda texts: [[float(i == j) for j in range(len(texts))]
                                                    for i in range(len(texts))])

    def _model(system_prompt, user_prompt, **k):
        assert k["backend"] == "ollama" and k["think"] is False and k["logger"] is not None
        fake["prompts"].append(user_prompt)
        return fake["score"] if system_prompt == nl.SCORE_PROMPT else fake["draft"]
    monkeypatch.setattr(nl, "complete_text", _model)
    monkeypatch.setattr(nl, "notify", lambda **k: fake["pushes"].append(k) or fake["push"])
    monkeypatch.setattr(nl, "notify_failure", lambda *a: fake["failures"].append(a))

    class _Log:
        def __getattr__(self, level):
            return lambda text, *a: fake["lines"].append((level, str(text)))
    monkeypatch.setattr(nl, "setup_logger", lambda name: _Log())
    return fake


def _week():
    return store.weeks()["2026-11-22"]


def _by_title():
    return {i["title"]: i for i in _week()["items"]}


# ---- gathering ----


def test_a_never_word_drops_the_whole_session_and_only_that_session():
    kept = nl.drop_never(LOG, ["secretco"])
    assert "Wrote a page" not in kept and "SecretCo" not in kept
    assert "map pins" in kept and "Built their report" in kept


def test_a_never_word_past_the_session_cut_off_still_drops_the_session():
    log = "### Claude · RunThing · 9:00 AM\n**Accomplished**\n- First.\n- " + "x" * 5000 + " SecretCo\n"
    assert nl.chat_items(log, DAY, ["SecretCo"], PROJECTS) == []


def test_drop_never_needs_a_list():
    with pytest.raises(ValueError):
        nl.drop_never(LOG, [])


def test_chat_items_reads_both_lists_and_leaves_out_unlisted_projects():
    items = nl.chat_items(LOG, DAY, ["SecretCo"], PROJECTS)
    assert [(i["section"], i["project"], i["title"]) for i in items] == [
        ("Built", "Run Thing", "Added map pins to the app."),
        ("Learned", "Run Thing", "One picture per spot is cheaper.")]


def test_ticket_items_drop_reviews_and_never_words():
    items = nl.ticket_items([_ticket("Repository Review - Thing - 2026-11-22"),
                             _ticket("New page", "for SecretCo"),
                             _ticket("Map pins", "Asked reader@example.com")], ["SecretCo"])
    assert [(i["title"], i["facts"]) for i in items] == [("Map pins", "Asked [removed]")]


@pytest.mark.parametrize("title, routine", [
    ("Repository Review - Thing - 2026-11-22", True), ("Pushed the branch", True),
    ("Initiated mobile app release 1.0.5 for iPhone", True),
    ("Skill that updates tickets after each push", False)])
def test_is_routine(title, routine):
    assert nl.is_routine(title) is routine


# ---- the model steps ----


def test_a_release_ticket_is_listed_without_the_model(monkeypatch):
    monkeypatch.setattr(nl, "complete_text", lambda **k: "SCORE: 2")
    assert nl.score(_item("Mobile app release 1.0.4")) == 10
    assert nl.score(_item("Created the release 1.0.4 task", source="chat")) == 2
    assert nl.score(_item("Document the release steps")) == 2


@pytest.mark.parametrize("reply, want", [("SCORE: 12", 10), ("", None), (None, None)])
def test_score_reads_the_line(monkeypatch, reply, want):
    monkeypatch.setattr(nl, "complete_text", lambda **k: reply)
    assert nl.score(_item("Map pins")) == want


@pytest.mark.parametrize("reply, want", [
    ("HEADLINE: New pins\n\nTEXT: One.\nTwo.", ("New pins", "One. Two.")),
    ("TEXT: One.", None), ("", None)])
def test_draft_needs_both_lines(monkeypatch, reply, want):
    monkeypatch.setattr(nl, "complete_text", lambda **k: reply)
    assert nl.draft(_item("Map pins")) == want


def test_a_lesson_is_drafted_as_a_lesson(monkeypatch):
    asked = []
    monkeypatch.setattr(nl, "complete_text", lambda **k: asked.append(k["user_prompt"]) or "")
    nl.draft({**_item("One picture is cheaper"), "section": "Learned"})
    nl.draft(_item("Map pins"))
    assert asked[0].startswith("Kind: a lesson\n") and asked[1].startswith("Kind: finished work\n")


def test_same_story_keeps_two_versions_apart():
    same = [1.0, 0.0]
    a, b = _item("App release 1.0.4"), _item("App release 1.0.5")
    assert not nl.same_story(a, b, same, same)
    assert nl.same_story(a, _item("Released version 1.0.4"), same, same)
    assert nl.same_story(a, _item("Released the app"), same, same)
    assert not nl.same_story(a, _item("Released the app"), same, [0.0, 1.0])


def test_a_merged_story_takes_the_strictest_rule_and_every_fact():
    a, b = _item("Map pins", facts="Long notes."), _item("Added pins for Acme", source="chat")
    b.update(held="a rule", check_first=True, score=9)
    [(kept, _)] = nl.merge([a, b], [[1.0], [1.0]])
    assert kept is a and a["held"] == "a rule" and a["check_first"] and a["score"] == 9
    assert a["facts"] == "Long notes.\nAlso: Added pins for Acme"


# ---- the run ----


def test_a_run_stores_the_week_and_pushes_a_count(run, monkeypatch):
    monkeypatch.setenv("WREN_PUBLIC_URL", "https://wren.test")
    assert nl.main() == 0
    assert run["window"] == (date(2026, 11, 16), date(2026, 11, 22))
    assert run["spaces"] == ["Run Thing", "VibeFoundry"]  # the never Space is not asked for
    items = _by_title()
    assert set(items) == {"Map pins", "Added map pins to the app.",
                          "One picture per spot is cheaper.", "Wrote a new offer page."}
    assert items["Map pins"]["headline"] == "Map pins are in"
    assert items["Map pins"]["choice"] is None and items["Map pins"]["group"] == "suggested"
    assert len(_week()["missing"]) == 6 and "2026-11-20" not in _week()["missing"]
    [push] = run["pushes"]
    assert push["message"] == "4 item(s) to look at: https://wren.test/newsletter"
    assert ("info", "Starting newsletter run") in run["lines"]
    assert run["lines"][-1] == ("info", "Newsletter run complete")


def test_no_item_words_in_the_log_or_the_push(run):
    nl.main()
    said = " ".join(text for _, text in run["lines"]) + run["pushes"][0]["message"]
    assert "pins" not in said and "offer" not in said and "picture" not in said


def test_a_check_first_chat_line_starts_private_with_no_draft(run):
    nl.main()
    item = _by_title()["Wrote a new offer page."]
    assert item["choice"] == "private" and item["group"] == "suggested"
    assert item["headline"] == item["text"] == "" and item["section"] == "Business"


def test_a_held_item_never_reaches_the_model(run):
    run["tickets"] = {"items": [_ticket("Outing", "with Acme Runners"), _ticket("Map pins")]}
    nl.main()
    item = _by_title()["Outing"]
    assert item["group"] == "held" and "Acme Runners" in item["held"] and item["text"] == ""
    assert not [p for p in run["prompts"] if "Outing" in p]


def test_low_scores_are_skipped_and_the_lowest_chat_lines_are_not_kept(run):
    run["score"] = "SCORE: 2"
    nl.main()
    assert [(i["title"], i["group"]) for i in _week()["items"]] == [("Map pins", "skipped")]


def test_an_unread_score_is_logged_and_the_item_kept_as_skipped(run):
    run["score"] = "no idea"
    nl.main()
    assert {i["group"] for i in _week()["items"]} == {"skipped"}
    assert any(level == "warning" and "4 of 4" in text for level, text in run["lines"])


def test_a_bad_draft_leaves_the_title_and_warns(run):
    run["draft"] = "Here you go"
    nl.main()
    item = _by_title()["Map pins"]
    assert item["headline"] == "Map pins" and item["text"] == ""
    assert any(level == "warning" and "draft" in text for level, text in run["lines"])


def test_at_most_max_drafts_are_suggested(run):
    run["log"] = "# empty"
    run["tickets"] = {"items": [_ticket(f"Thing {n}") for n in range(nl.MAX_DRAFTS + 3)]}
    nl.main()
    groups = [i["group"] for i in _week()["items"]]
    assert groups.count("suggested") == nl.MAX_DRAFTS and groups.count("skipped") == 3


def test_a_story_he_kept_before_does_not_come_back(run, monkeypatch):
    old = {**_item("Map pins"), "choice": "keep", "group": "suggested"}
    store.save_week(date(2026, 11, 9), date(2026, 11, 15), [old], [])
    monkeypatch.setattr(nl, "embed", lambda texts: [[float("Map pins" in t), float("Map pins" not in t)]
                                                    for t in texts])
    run["log"] = "# empty"
    nl.main()
    assert _week()["items"] == []


def test_wren_does_not_suggest_what_he_already_added_himself(run, monkeypatch):
    own = {**_item(""), "source": "you", "headline": "Map pins", "choice": "keep", "group": "suggested"}
    store.save_week(date(2026, 11, 9), date(2026, 11, 15), [own], [])
    monkeypatch.setattr(nl, "embed", lambda texts: [[float("Map pins" in t), float("Map pins" not in t)]
                                                    for t in texts])
    run["log"] = "# empty"
    nl.main()
    assert _week()["items"] == []


def test_clickup_down_is_a_failed_run_and_stores_nothing(run):
    run["tickets"] = {"error": "401"}
    assert nl.main() == 1
    assert store.weeks() == {} and run["failures"] and not run["pushes"]
    assert ("info", "Newsletter run complete") not in run["lines"]


def test_an_empty_never_list_stops_the_run_before_anything_is_read(run, monkeypatch):
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", "")
    assert nl.main() == 1
    assert run["spaces"] is None and run["failures"]


def test_push_and_email_both_failing_is_a_failed_run(run):
    run["push"] = {"error": "down", "email_fallback": {"error": "down too"}}
    assert nl.main() == 1
    assert ("info", "Newsletter run complete") not in run["lines"]
