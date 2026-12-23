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
    return nl._item(source, title, project, title, facts, "2026-11-20", "New")


def _ticket(title, description="", space="Run Thing"):
    return {"id": f"id{sum(map(ord, title))}", "title": title, "space": space, "day": "2026-11-20",
            "description": description}


@pytest.fixture
def run(monkeypatch):
    """main() with every collaborator faked. Tests change the entries."""
    fake = {"tickets": {"items": [_ticket("Map pins")]}, "log": LOG,
            "picks": {"New": "Map pins | 1", "Learned": "Cheaper pictures | 3"},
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
    seen = {}  # the same text is the same story, also across two calls
    monkeypatch.setattr(nl, "embed", lambda texts: [
        [float(j == seen.setdefault(t, len(seen))) for j in range(40)] for t in texts])

    def _model(system_prompt, user_prompt, **k):
        assert k["backend"] == "ollama" and k["think"] is False and k["logger"] is not None
        fake["prompts"].append(user_prompt)
        if system_prompt != nl.PICK_PROMPT:
            return fake["draft"]
        [section] = {s for s, *_, what in nl.KINDS if what in user_prompt}
        return fake["picks"].get(section, "NONE")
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
    assert nl.chat_items(log, DAY, ["SecretCo"], [], PROJECTS) == []


def test_drop_never_needs_a_list():
    with pytest.raises(ValueError):
        nl.drop_never(LOG, [])


def test_chat_items_reads_both_lists_and_leaves_out_unlisted_projects():
    items = nl.chat_items(LOG, DAY, ["SecretCo"], [], PROJECTS)
    assert [(i["section"], i["project"], i["title"]) for i in items] == [
        ("New", "Run Thing", "Added map pins to the app."),
        ("Learned", "Run Thing", "One picture per spot is cheaper.")]


def test_a_session_about_a_held_name_gives_only_the_lines_with_the_name():
    """The other lines say "Pat" or a short form, which no list of names catches."""
    log = ("### Claude · RunThing · 9:00 AM\n**Accomplished**\n- Wrote to Pat Example.\n- Pat said yes.\n"
           "### Claude · RunThing · 9:30 AM\n**Accomplished**\n- Added pins.\n")
    items = nl.chat_items(log, DAY, ["SecretCo"], ["Pat Example"], PROJECTS)
    assert [i["title"] for i in items] == ["Wrote to Pat Example.", "Added pins."]


def test_ticket_items_leave_out_the_old_status_line():
    [item] = nl.ticket_items([_ticket("Map pins", "Status: outline only. No code yet.\n\nPins on a map.")], ["SecretCo"])
    assert item["facts"].strip() == "Pins on a map."


def test_ticket_items_drop_reviews_and_never_words():
    items = nl.ticket_items([_ticket("Repository Review - Thing - 2026-11-22"),
                             _ticket("New page", "for SecretCo"),
                             _ticket("Map pins", "Asked reader@example.com")], ["SecretCo"])
    assert [(i["title"], i["facts"]) for i in items] == [("Map pins", "Asked [removed]")]


@pytest.mark.parametrize("title, routine", [
    ("Repository Review - Thing - 2026-11-22", True), ("Pushed the branch", True),
    ("Initiated mobile app release 1.0.5 for iPhone", True),
    ("Tests part 2: screen tests", True), ("Testing tool for clubs", False),
    ("Skill that updates tickets after each push", False)])
def test_is_routine(title, routine):
    assert nl.is_routine(title) is routine


# ---- the model steps ----


@pytest.mark.parametrize("reply, want", [
    ("Map pins | 1, 2", [("Map pins", ["a", "b"])]),
    ("STORY | **Map pins** | 2", [("Map pins", ["b"])]),
    ("Run Thing | Map pins | 2, 2, 9", [("Map pins", ["b"])]),
    ("Map pins | 1\n\nMore pins | 2", [("Map pins", ["a"]), ("More pins", ["b"])]),
    ("Only a bad number | 7", []), ("NONE", [])])
def test_pick_maps_the_numbers_back_to_lines(monkeypatch, reply, want):
    monkeypatch.setattr(nl, "KINDS", (("New", 2, False, "news"),))
    monkeypatch.setattr(nl, "complete_text", lambda **k: reply)
    found = nl.pick([_item("a"), _item("b")])
    assert [(h, [i["title"] for i in mine]) for _, h, mine in found] == want


def test_pick_shows_the_whole_week_once_for_each_kind_and_tickets_alone_for_new(monkeypatch):
    asked = []
    monkeypatch.setattr(nl, "complete_text", lambda **k: asked.append(k["user_prompt"]) or "NONE")
    nl.pick([_item("Map pins", facts="Notes."), _item("A lesson", source="chat")])
    assert len(set(asked)) == len(nl.KINDS) and all("Map pins :: Notes." in a for a in asked)
    assert ["A lesson" in a for a in dict.fromkeys(asked)] == [not tickets_only for _, _, tickets_only, _ in nl.KINDS]


def test_new_takes_the_stories_that_win_most_votes(monkeypatch):
    replies = iter(["b | 2\na | 1", "a | 1\nc | 3", "NONE", "a | 1\nc | 3", "c | 3"])
    monkeypatch.setattr(nl, "KINDS", (("New", 2, True, "news"),))
    monkeypatch.setattr(nl, "complete_text", lambda **k: next(replies))
    assert [h for _, h, _ in nl.pick([_item("a"), _item("b"), _item("c")])] == ["a", "c"]


def test_pick_that_cannot_be_read_is_a_failure_and_not_a_quiet_week(monkeypatch):
    monkeypatch.setattr(nl, "complete_text", lambda **k: "")
    with pytest.raises(RuntimeError):
        nl.pick([_item("a")])


def test_a_week_that_is_too_long_is_cut_and_said(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(nl, "MAX_WEEK_CHARS", 60)
    text = nl._week_text([_item("a"), _item("b"), _item("c")], logging.getLogger("t"))
    assert text.count("\n") == 1 and "2 of 3 lines" in caplog.text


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


# ---- the run ----


def test_a_run_stores_stories_and_pushes_a_count(run, monkeypatch):
    monkeypatch.setenv("WREN_PUBLIC_URL", "https://wren.test")
    assert nl.main() == 0
    assert run["window"] == (date(2026, 11, 16), date(2026, 11, 22))
    assert run["spaces"] == ["Run Thing", "VibeFoundry"]  # the never Space is not asked for
    new, learned = _week()["items"]
    assert new["headline"] == "Map pins are in" and new["facts"] == "- Map pins"
    assert new["choice"] is None and new["group"] == "suggested" and new["section"] == "New"
    assert learned["section"] == "Learned" and learned["facts"] == "- One picture per spot is cheaper."
    assert len(_week()["missing"]) == 6 and "2026-11-20" not in _week()["missing"]
    [push] = run["pushes"]
    assert push["message"] == "2 new item(s), 2 on the list: https://wren.test/newsletter"
    assert ("info", "Starting newsletter run") in run["lines"]
    assert run["lines"][-1] == ("info", "Newsletter run complete")


def test_no_item_words_in_the_log_or_the_push(run):
    nl.main()
    said = " ".join(text for _, text in run["lines"]) + run["pushes"][0]["message"]
    assert "pins" not in said and "offer" not in said and "picture" not in said


def test_a_story_from_a_client_work_chat_or_with_a_business_word_has_a_warning(run):
    run["tickets"] = {"items": [_ticket("Map pins"), _ticket("A page", "for new clients")]}
    run["picks"] = {"New": "Map pins | 1\nA page | 2", "Learned": "An offer page | 5"}
    nl.main()
    flagged = {i["title"]: nl.CLIENT_FLAG in i["flags"] for i in _week()["items"]}
    assert flagged == {"Map pins": False, "A page": True, "An offer page": True}


def test_a_held_item_never_reaches_the_model(run):
    run["tickets"] = {"items": [_ticket("Outing", "with Acme Runners"), _ticket("Map pins")]}
    nl.main()
    item = _by_title()["Outing"]
    assert item["group"] == "held" and "Acme Runners" in item["held"] and item["text"] == ""
    assert not [p for p in run["prompts"] if "Outing" in p]


def test_a_ticket_no_story_used_is_listed_as_left_out(run):
    run["tickets"] = {"items": [_ticket("Map pins"), _ticket("Small fix")]}
    run["picks"] = {"New": "Map pins | 1"}
    nl.main()
    assert [(i["title"], i["group"]) for i in _week()["items"]] == [
        ("Map pins", "suggested"), ("Small fix", "skipped")]


def test_two_kinds_cannot_make_two_stories_of_the_same_lines(run):
    run["picks"] = {"Business": "A pins offer | 1", "New": "Map pins | 1"}
    nl.main()
    assert [i["title"] for i in _week()["items"]] == ["A pins offer"]


def test_a_bad_draft_leaves_the_headline_and_warns(run):
    run["draft"] = "Here you go"
    nl.main()
    item = _by_title()["Map pins"]
    assert item["headline"] == "Map pins" and item["text"] == ""
    assert any(level == "warning" and "draft" in text for level, text in run["lines"])


def _embed_pins(monkeypatch):
    monkeypatch.setattr(nl, "embed", lambda texts: [[float("Map pins" in t), float("Map pins" not in t)]
                                                    for t in texts])


@pytest.mark.parametrize("old", [
    {"choice": "keep", "group": "suggested"},
    {"choice": "keep", "group": "suggested", "source": "you", "title": "", "headline": "Map pins"}])
def test_a_story_he_kept_or_wrote_before_does_not_come_back(run, monkeypatch, old):
    store.save_week(date(2026, 11, 9), date(2026, 11, 15), [{**_item("Map pins"), **old}], [])
    _embed_pins(monkeypatch)
    run["log"], run["picks"] = "# empty", {"New": "Map pins | 1"}
    nl.main()
    assert [i["group"] for i in _week()["items"]] == ["skipped"]


def test_a_look_at_this_week_reads_up_to_today_and_does_not_push(run, monkeypatch):
    # Friday 20: the week is not over, and today's chat log is not written yet.
    monkeypatch.setattr(nl, "prior_day", lambda: (None, None, date(2026, 11, 19)))
    monkeypatch.setattr(store, "this_week", lambda: (date(2026, 11, 16), date(2026, 11, 22)))
    monkeypatch.setattr(nl, "read_entry", lambda prefix, day: {"error": "none"})
    assert nl.main(this_week=True) == 0
    assert run["window"] == (date(2026, 11, 16), date(2026, 11, 20))
    assert _week()["missing"] == ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"]
    assert set(_by_title()) == {"Map pins"} and not run["pushes"]
    assert run["lines"][-1] == ("info", "Newsletter run complete")


def test_a_second_run_with_nothing_new_does_not_ask_the_model(run):
    nl.main()
    before = _week()["items"]
    run["prompts"].clear()
    nl.main()
    assert run["prompts"] == [] and _week()["items"] == before


def test_a_second_run_adds_a_story_with_a_new_line_and_keeps_his_work(run):
    run["log"], run["picks"] = "# empty", {"New": "Map pins | 1"}
    run["tickets"] = {"items": [_ticket("Map pins"), _ticket("Small fix")]}
    nl.main()
    store.update("2026-11-22", {"id": _week()["items"][0]["id"], "headline": "My words"})
    run["prompts"].clear()
    run["tickets"]["items"].append(_ticket("Repeat runs"))
    # Line 1 is the old small fix: alone, it is not a new story.
    run["picks"] = {"New": "A small fix | 1\nRepeat runs | 2"}
    nl.main()
    assert "] Map pins" not in run["prompts"][0]
    assert [i["title"] for i in _week()["items"] if i["group"] == "suggested"] == ["Map pins", "Repeat runs"]
    assert _week()["items"][0]["headline"] == "My words"
    assert run["pushes"][-1]["message"].startswith("1 new item(s), 2 on the list")


def test_a_full_list_waits_and_a_story_cut_by_it_comes_back(run, monkeypatch):
    monkeypatch.setattr(nl, "MAX_STORIES", 1)
    run["log"], run["picks"] = "# empty", {"New": "Map pins | 1\nRepeat runs | 2"}
    run["tickets"] = {"items": [_ticket("Map pins"), _ticket("Repeat runs")]}
    nl.main()
    run["prompts"].clear()
    nl.main()
    assert run["prompts"] == []
    store.update("2026-11-22", {"id": _week()["items"][0]["id"], "choice": "skip"})
    run["picks"] = {"New": "Repeat runs | 1"}
    nl.main()
    assert [i["title"] for i in _week()["items"] if i["group"] == "suggested"] == ["Map pins", "Repeat runs"]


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
