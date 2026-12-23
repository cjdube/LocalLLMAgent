"""The weekly newsletter's store, its privacy rules, and the finished text.

tasks/newsletter.py fills one week at a time; the /newsletter page
(chat/routes_newsletter.py) saves Craig's choices here and asks for the text.
The rules live here because both sides need them: the job checks what it
gathered, and compose() checks the final words again, edits included.

An item: id, source (story, ticket, chat, or you for one he added himself),
project, title, facts, day, headline, text, section, flags, held (the rule that
held it, or None), choice (keep, skip, private or None), group (suggested, held or
skipped), allowed (reasons he let through once). A story also has lines: the ids of
the tickets and chat lines it is made of. Weeks before 2026-12-21 have a score.
"""

import re
import secrets
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from agent import config, prefs
from agent.dates import local_timezone
from agent.store import atomic_write_json, load_json, locked

_STORE_PATH = Path(__file__).resolve().parent.parent / "config" / "newsletter.json"

# Long enough for the choices to serve as the next test's answer key.
RETENTION_DAYS = 365

SECTIONS = ("Release", "New", "Business", "Learned", "Up next")
CHOICES = ("keep", "skip", "private", None)
_EDITABLE = {"choice": CHOICES, "section": SECTIONS, "group": ("suggested",)}
MAX_TEXT_CHARS = 5000

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)")

_MONEY_RE = re.compile(r"[$€£]\s?\d[\d,.]*[kKmM]?")
BUSINESS_WORD = "a business word"

# What holds an item back whatever its words, as (reason, pattern).
_PATTERNS = [
    ("an email address", _EMAIL_RE),
    ("a phone number", _PHONE_RE),
    ("a money amount", re.compile(r"[$€£]\s?\d")),
    (BUSINESS_WORD, re.compile(r"\b(?:contracts?|proposals?|invoices?|NDA|outreach"
                                   r"|prospects?|clients?)\b", re.I)),
    # Who he writes to is who he wants to win: a real run drafted an item that
    # named three clubs he had just emailed.
    ("a message to someone", re.compile(r"\bmarketing e?-?mails?\b"
                                        r"|\b(?:e-?mail(?:ed|s)?|messages?|pitch(?:ed)?)\b[^.\n]{0,40}?"
                                        r"\b(?:to )?(?-i:[A-Z][a-z]+ [A-Z][a-z]+)", re.I)),
]


# ---- privacy ----


def words(key: str) -> list:
    """A comma-separated setting as a list."""
    return [w.strip() for w in (config.getenv(key) or "").split(",") if w.strip()]


def never_words() -> list:
    """What the newsletter may never read or say. In settings, not here, because
    this repo is public; an empty list raises, so a lost setting stops the run
    instead of letting something through."""
    found = words("WREN_NEWSLETTER_NEVER")
    if not found:
        raise ValueError("WREN_NEWSLETTER_NEVER is empty: list what the newsletter must never read")
    return found


def has_never(text: str, never: list) -> bool:
    """Plain substring on purpose: too much is better than too little here."""
    return any(w.lower() in text.lower() for w in never)


def scrub(text: str) -> str:
    """`text` without email addresses, phone numbers and prices. They do not make the
    work private: holding on an address cost 4 of Craig's 18 keeps, and a new offer
    always has a price. So gathered facts are scrubbed first, then checked."""
    for pattern in (_EMAIL_RE, _PHONE_RE, _MONEY_RE):
        text = pattern.sub("[removed]", text)
    return text


def names_in(text: str, names: list) -> list:
    """The `names` in `text`: clients, possible clients and people he has not cleared."""
    return [n for n in names if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text, re.I)]


def hold_reasons(text: str, names: list) -> list:
    """Every rule that holds `text` back."""
    found = [f"the name “{n}”" for n in names_in(text, names)]
    return found + [why for why, pattern in _PATTERNS if pattern.search(text)]


# ---- the store ----


def _load() -> dict:
    return load_json(_STORE_PATH, {"weeks": {}})


def weeks() -> dict:
    """{last day of the week: week}, newest first."""
    return dict(sorted(_load()["weeks"].items(), reverse=True))


def this_week() -> tuple:
    """(Monday, Sunday) of the week that is not over yet, in local days."""
    today = datetime.now(ZoneInfo(local_timezone())).date()
    start = today - timedelta(days=today.weekday())
    return start, start + timedelta(days=6)


def save_week(start: date, end: date, items: list, missing: list | None,
              seen: list = ()) -> dict:
    """Store a run. A second run for the same week adds what is new and leaves
    every item already there alone, with his choices, edits and order. `missing`
    is None when no run has finished yet: that only opens the week for his edits.
    `seen` is the ids of every line the run read, used or not."""
    with locked(_STORE_PATH):
        data = _load()
        cutoff = (end - timedelta(days=RETENTION_DAYS)).isoformat()
        data["weeks"] = {k: w for k, w in data["weeks"].items() if k >= cutoff}
        week = data["weeks"].setdefault(end.isoformat(), {
            "start": start.isoformat(), "note": "", "note_allowed": [], "items": [],
            "missing": []})
        have = {i["id"] for i in week["items"]}
        week["items"] += [i for i in items if i["id"] not in have]
        if missing is not None:
            week["missing"] = missing
            week["seen"] = sorted({*week.get("seen", []), *seen})
            week["checked"] = datetime.now().isoformat(timespec="seconds")
        atomic_write_json(_STORE_PATH, data)
    return week


def update(week_id: str, change: dict) -> dict:
    """Save one edit from the page: {note} or {id, choice|section|group|headline|
    text} or {move_up: id} or {add: true}. Returns {"ok": True}, with the new item
    after an add, or {"error": ...}."""
    with locked(_STORE_PATH):
        data = _load()
        week = data["weeks"].get(week_id)
        if week is None:
            return {"error": "no such week"}
        if "note" in change:
            week["note"], week["note_allowed"] = str(change["note"])[:MAX_TEXT_CHARS], []
        elif change.get("add") is True:
            item = {"id": f"you-{secrets.token_hex(6)}", "source": "you", "project": "Your own update",
                    "title": "", "facts": "", "day": date.today().isoformat(), "score": None,
                    "headline": "", "text": "", "section": "New", "flags": [], "held": None,
                    "choice": "keep", "group": "suggested", "allowed": []}
            week["items"].append(item)
            atomic_write_json(_STORE_PATH, data)
            return {"ok": True, "item": item}
        elif "move_up" in change:
            _move_up(week["items"], change["move_up"])
        else:
            item = next((i for i in week["items"] if i["id"] == change.get("id")), None)
            if item is None:
                return {"error": "no such item"}
            for field, allowed in _EDITABLE.items():
                if field in change:
                    if change[field] not in allowed:
                        return {"error": f"bad {field}"}
                    item[field] = change[field]
            for field in ("headline", "text"):
                if field in change:
                    # New words need a new look: an old OK does not cover them.
                    item[field], item["allowed"] = str(change[field])[:MAX_TEXT_CHARS], []
        atomic_write_json(_STORE_PATH, data)
    return {"ok": True}


def _move_up(items: list, item_id: str) -> None:
    """Past the nearest suggested item above it; the closed lists do not count."""
    at = next((n for n, i in enumerate(items) if i["id"] == item_id), 0)
    above = next((n for n in range(at - 1, -1, -1) if items[n]["group"] == "suggested"), None)
    if above is not None:
        items.insert(above, items.pop(at))


# ---- the finished text ----


def compose(week_id: str, allow: bool = False) -> dict:
    """The kept items as {"subject", "text", "html"}, or {"blocked": [{id, where,
    reasons, never}]} when the final check finds something private. `allow` lets
    the named rules through once and remembers it on the item; a never word is
    not one of them."""
    with locked(_STORE_PATH):
        data = _load()
        week = data["weeks"].get(week_id)
        if week is None:
            return {"error": "no such week"}
        kept = [i for i in week["items"] if i["choice"] == "keep" and i["group"] == "suggested"]
        if not kept:
            return {"error": "keep at least one item first"}
        empty = [i["headline"] for i in kept if not i["text"].strip() or not i["headline"].strip()]
        if empty:
            return {"error": f"this item needs a headline and text: {empty[0] or '(no headline)'}"}

        never, names, blocked = never_words(), words("WREN_NEWSLETTER_HOLD"), []
        parts = [(None, "your opening note", week["note"], week["note_allowed"])]
        parts += [(i["id"], i["headline"], f"{i['headline']}\n{i['text']}", i["allowed"])
                  for i in kept]
        for item_id, where, text, ok in parts:
            if has_never(text, never):
                blocked.append({"id": item_id, "where": where, "never": True,
                                "reasons": ["something the newsletter may never say"]})
                continue
            reasons = [r for r in hold_reasons(text, names) if r not in ok]
            if reasons and allow:
                ok += reasons
            elif reasons:
                blocked.append({"id": item_id, "where": where, "never": False, "reasons": reasons})
        if allow:
            atomic_write_json(_STORE_PATH, data)
    if blocked:
        return {"blocked": blocked}
    parts = _parts(week_id, week, kept)
    return {"subject": f"{parts['title']} - {_dates(week_id, week)}",
            "text": _render_text(parts), "html": _render_html(parts)}


def mark_drafted(week_id: str) -> str:
    """Stamp when a Gmail draft was made, so the page can say one already exists."""
    stamp = datetime.now().isoformat(timespec="seconds")
    with locked(_STORE_PATH):
        data = _load()
        data["weeks"][week_id]["drafted"] = stamp
        atomic_write_json(_STORE_PATH, data)
    return stamp


def _dates(week_id: str, week: dict) -> str:
    """"December 14 to 20", or "November 30 to December 6"."""
    start, end = date.fromisoformat(week["start"]), date.fromisoformat(week_id)
    last = f"{end.day}" if start.month == end.month else f"{end:%B} {end.day}"
    return f"{start:%B} {start.day} to {last}"


def _parts(week_id: str, week: dict, kept: list) -> dict:
    """What both versions of the newsletter say, in order. `groups` is (label,
    items); the lead story comes first and names its section too."""
    lead, rest = kept[0], kept[1:]
    groups = [(f"Top story: {lead['section']}", [lead])]
    groups += [(s, mine) for s in SECTIONS if (mine := [i for i in rest if i["section"] == s])]
    return {
        "title": config.getenv("WREN_NEWSLETTER_TITLE"),
        "intro": f"What {prefs.user_name()} built, shipped and learned. {_dates(week_id, week)}.",
        "note": week["note"].strip(), "groups": groups,
        "ask": "What did you build or learn? Hit reply and tell me. I'd like to hear what worked and "
               "what fell over.",
        "footer": config.getenv("WREN_NEWSLETTER_FOOTER"),
    }


def _render_text(p: dict) -> str:
    blocks = [p["title"], p["intro"], p["note"]]
    for label, items in p["groups"]:
        blocks.append(label.upper())
        blocks += [f"{i['headline']}\n{i['text'].strip()}" for i in items]
    return "\n\n".join(b for b in [*blocks, "YOUR TURN\n" + p["ask"], p["footer"]] if b)


# Styles sit on each element, in a table, because mail apps drop style sheets.
_SERIF = "font-family:Georgia,'Times New Roman',serif;"
_SANS = "font-family:Helvetica,Arial,sans-serif;"


def _paragraphs(text: str, style: str = "margin:0 0 14px;") -> str:
    return "".join(f'<p style="{style}">{escape(p.strip()).replace(chr(10), "<br>")}</p>'
                   for p in re.split(r"\n\s*\n", text.strip()) if p.strip())


def _row(inner: str, background: str = "#F6F8F4", more: str = "") -> str:
    return (f'<tr><td bgcolor="{background}" style="background:{background};padding:24px 32px 10px;'
            f'{_SANS}font-size:16px;line-height:1.6;color:#16232E;{more}">{inner}</td></tr>')


def _label(text: str) -> str:
    return (f'<p style="margin:0 0 14px;padding:0 0 6px;border-bottom:1px solid #B9C4BB;{_SANS}'
            f'font-size:14px;font-weight:bold;color:#33607F;">{escape(text)}</p>')


def _render_html(p: dict) -> str:
    rows = [_row(f'<p style="margin:0 0 10px;{_SERIF}font-size:36px;line-height:1.1;font-weight:bold;'
                 f'color:#F6F8F4;">{escape(p["title"])}</p>'
                 f'<p style="margin:0 0 16px;font-size:15px;color:#CBD3CC;">{escape(p["intro"])}</p>',
                 "#16232E")]
    if p["note"]:
        rows.append(_row(_paragraphs(p["note"])))
    for n, (label, items) in enumerate(p["groups"]):
        size = 22 if n else 28
        rows.append(_row(_label(label) + "".join(
            f'<p style="margin:0 0 6px;{_SERIF}font-size:{size}px;line-height:1.2;font-weight:bold;">'
            f'{escape(i["headline"].strip())}</p>{_paragraphs(i["text"], "margin:0 0 18px;")}'
            for i in items), "#F6F8F4" if n else "#E8DBB8"))
    rows.append(_row(_label("Your turn") + _paragraphs(p["ask"])))
    rows.append(_row(_paragraphs(p["footer"], "margin:0 0 12px;font-size:14px;color:#5C6B76;"),
                     more="border-top:2px solid #16232E;"))
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            'style="max-width:640px;margin:0 auto;border-collapse:collapse;">'
            + "".join(rows) + "</table>")
