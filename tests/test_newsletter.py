"""agent/newsletter.py: the privacy rules, the store and the finished text. All
names are made up."""

from datetime import date, datetime

import pytest

from agent import newsletter as nl

START, END = date(2026, 11, 16), date(2026, 11, 22)
WEEK = "2026-11-22"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", "SecretCo")
    monkeypatch.setenv("WREN_NEWSLETTER_HOLD", "Acme Runners, Pat Example")


def _item(item_id, choice=None, group="suggested", **more):
    return {"id": item_id, "source": "ticket", "project": "Run Thing", "title": item_id,
            "facts": "", "day": WEEK, "score": 7, "headline": f"Head {item_id}",
            "text": f"Text {item_id}.", "section": "New", "flags": [], "held": None,
            "choice": choice, "group": group, "allowed": [], **more}


def _save(*items, missing=()):
    return nl.save_week(START, END, list(items), list(missing))


def _ids():
    return [i["id"] for i in nl.weeks()[WEEK]["items"]]


# ---- privacy ----


@pytest.mark.parametrize("value", ["", " , "])
def test_an_empty_never_list_raises(monkeypatch, value):
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", value)
    with pytest.raises(ValueError):
        nl.never_words()


@pytest.mark.parametrize("text, why", [
    ("Asked reader@example.com", ["an email address"]),
    ("Call 603-555-0100", ["a phone number"]),
    ("Call (603) 555-0100", ["a phone number"]),
    ("Set the price at $40", ["a money amount"]),
    ("Sent the Proposal", ["a business word"]),
    ("Two new clients", ["a business word"]),
    ("Met with acme runners for $5", ["the name “Acme Runners”", "a money amount"]),
    ("Drafted and sent marketing emails to local clubs", ["a message to someone"]),
    ("Emailed the Hilltown Harriers about the app", ["a message to someone"]),
    ("Fixed the email sign-in on older phones", []),
    ("Push messages now open the right page", []),
    ("Released 1.0.5 on 2026-11-22", []),
    ("Limit page visits to 300 a minute", []),
    ("Acme Runnersville is live", []),
])
def test_hold_reasons_names_every_rule(text, why):
    assert nl.hold_reasons(text, ["Acme Runners"]) == why


def test_scrub_takes_out_contact_details_and_prices_only():
    text = nl.scrub("Asked reader@mail.example.com or 603-555-0100 for $1,500. Done.")
    assert text == "Asked [removed] or [removed] for [removed] Done." and nl.hold_reasons(text, []) == []


# ---- store ----


def test_a_second_run_adds_items_and_keeps_his_work():
    _save(_item("a"), _item("b"))
    nl.update(WEEK, {"id": "b", "choice": "keep"})
    nl.update(WEEK, {"id": "b", "text": "My words."})
    nl.update(WEEK, {"note": "Hello."})
    nl.update(WEEK, {"move_up": "b"})
    _save(_item("a"), _item("b"), _item("c"), missing=["2026-11-20"])
    week = nl.weeks()[WEEK]
    assert [i["id"] for i in week["items"]] == ["b", "a", "c"]
    assert week["items"][0]["choice"] == "keep" and week["items"][0]["text"] == "My words."
    assert week["note"] == "Hello." and week["missing"] == ["2026-11-20"]


def test_weeks_are_newest_first_and_old_ones_go():
    nl.save_week(date(2025, 11, 10), date(2025, 11, 16), [], [])
    nl.save_week(date(2026, 11, 9), date(2026, 11, 15), [], [])
    _save()
    assert list(nl.weeks()) == [WEEK, "2026-11-15"]


def test_move_up_passes_the_closed_lists():
    _save(_item("a"), _item("held", group="held"), _item("b"))
    nl.update(WEEK, {"move_up": "b"})
    assert _ids() == ["b", "a", "held"]
    nl.update(WEEK, {"move_up": "b"})
    nl.update(WEEK, {"move_up": "nope"})
    assert _ids() == ["b", "a", "held"]


@pytest.mark.parametrize("change", [
    {"id": "a", "choice": "send"}, {"id": "a", "section": "Other"},
    {"id": "a", "group": "held"}, {"id": "nope", "choice": "keep"}])
def test_a_bad_change_is_refused(change):
    _save(_item("a"))
    before = nl.weeks()
    assert "error" in nl.update(WEEK, change)
    assert nl.weeks() == before


def test_an_unknown_week_is_refused():
    assert "error" in nl.update("2020-01-01", {"note": "x"})
    assert "error" in nl.compose("2020-01-01")


def test_his_own_update_joins_the_list_and_survives_a_second_run():
    _save(_item("a", "keep"), _item("s", group="skipped"))
    own = nl.update(WEEK, {"add": True})["item"]
    assert own["choice"] == "keep" and own["group"] == "suggested" and own["source"] == "you"
    assert "needs a headline and text" in nl.compose(WEEK)["error"]
    nl.update(WEEK, {"id": own["id"], "headline": "I gave a talk"})
    nl.update(WEEK, {"id": own["id"], "text": "Forty people came."})
    nl.update(WEEK, {"id": own["id"], "section": "Business"})
    _save(_item("a"), _item("s", group="skipped"))
    nl.update(WEEK, {"move_up": own["id"]})
    assert _ids() == [own["id"], "a", "s"]
    assert "TOP STORY: BUSINESS\n\nI gave a talk\nForty people came." in nl.compose(WEEK)["text"]


def test_his_own_update_gets_the_final_privacy_check_too():
    _save()
    own = nl.update(WEEK, {"add": True})["item"]
    nl.update(WEEK, {"id": own["id"], "headline": "Lunch"})
    nl.update(WEEK, {"id": own["id"], "text": "With Pat Example."})
    assert nl.compose(WEEK)["blocked"][0]["id"] == own["id"]


# ---- the finished text ----


def test_only_kept_items_go_in_and_the_first_is_the_lead():
    _save(_item("a", "skip"), _item("b", "keep", section="Learned"), _item("c", "private"),
          _item("d", "keep"), _item("e"), _item("f", "keep", group="held"))
    nl.update(WEEK, {"note": "My note."})
    out = nl.compose(WEEK)
    assert out["subject"] == "Weekly newsletter - November 16 to 22"
    for body, labels in ((out["text"], ("TOP STORY: LEARNED", "NEW")),
                         (out["html"], ("Top story: Learned", ">New<"))):
        order = ["Weekly newsletter", "November 16 to 22", "My note.", labels[0], "Head b", "Text b.",
                 labels[1], "Head d", "Text d.", "What did you build or learn?", "added you myself"]
        found = [body.index(words) for words in order]
        assert found == sorted(found)
        assert not [i for i in "acef" if f"Text {i}." in body]


def test_the_designed_version_escapes_his_words_and_keeps_paragraphs():
    _save(_item("a", "keep", headline="<b>Big</b>", text="One & two.\nSame.\n\n<script>x</script>"))
    page = nl.compose(WEEK)["html"]
    assert "<script" not in page and "<b>" not in page and "&lt;b&gt;Big" in page
    assert "One &amp; two.<br>Same.</p><p" in page


def test_dates_name_both_months_only_when_they_differ():
    assert nl._dates("2026-12-06", {"start": "2026-11-30"}) == "November 30 to December 6"


def test_nothing_kept_and_empty_text_are_errors():
    _save(_item("a"))
    assert "keep at least one" in nl.compose(WEEK)["error"]
    nl.update(WEEK, {"id": "a", "choice": "keep"})
    nl.update(WEEK, {"id": "a", "text": " "})
    assert "Head a" in nl.compose(WEEK)["error"]


def test_the_final_check_reads_his_edits_and_the_note():
    _save(_item("a", "keep"), _item("b", "keep"))
    nl.update(WEEK, {"id": "a", "headline": "Lunch with Pat Example"})
    nl.update(WEEK, {"note": "It cost $9."})
    out = nl.compose(WEEK)
    assert "text" not in out
    assert [(b["id"], b["reasons"]) for b in out["blocked"]] == [
        (None, ["a money amount"]), ("a", ["the name “Pat Example”"])]


def test_letting_a_rule_through_lasts_until_the_words_change():
    _save(_item("a", "keep", text="It cost $9."))
    assert "blocked" in nl.compose(WEEK)
    assert "$9" in nl.compose(WEEK, allow=True)["text"]
    assert "$9" in nl.compose(WEEK)["text"]
    nl.update(WEEK, {"id": "a", "text": "It cost $10."})
    assert "blocked" in nl.compose(WEEK)


def test_a_never_word_cannot_be_let_through():
    _save(_item("a", "keep", text="I fixed the secretco network."))
    out = nl.compose(WEEK, allow=True)
    assert "text" not in out and out["blocked"][0]["never"] is True


@pytest.mark.parametrize("now, week", [
    ("2026-11-16T04:30:00+00:00", (date(2026, 11, 9), date(2026, 11, 15))),  # still Sunday here
    ("2026-11-16T05:30:00+00:00", (date(2026, 11, 16), date(2026, 11, 22)))])
def test_this_week_is_monday_to_sunday_in_local_days(monkeypatch, now, week):
    monkeypatch.setenv("TIMEZONE", "America/New_York")

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(now).astimezone(tz)
    monkeypatch.setattr(nl, "datetime", _Clock)
    assert nl.this_week() == week
