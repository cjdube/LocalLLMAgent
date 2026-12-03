"""Session-auth check shared by the chat server and its route blueprints.

Kept in its own tiny module so the blueprints (chat/routes_dashboard.py,
chat/routes_opportunities.py) and chat/server.py all import it one-way, without
importing each other.

A session is tied to the login token it was opened with, by a short hash
stored in the cookie. Changing WREN_CHAT_TOKEN (and restarting) therefore
signs every device out — the way to cut off a lost phone. Read at import, like
chat/server.py's own copy, so the two never disagree before a restart."""

import hashlib

from flask import session

from agent import config

_TOKEN_TAG = hashlib.sha256(
    (config.getenv("WREN_CHAT_TOKEN") or "").encode()).hexdigest()[:16]


def _authenticated() -> bool:
    return bool(session.get("authenticated")) and session.get("tok") == _TOKEN_TAG


def sign_in() -> None:
    session.permanent = True
    session["authenticated"] = True
    session["tok"] = _TOKEN_TAG
