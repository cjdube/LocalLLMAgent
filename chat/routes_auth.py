"""Sign this device out. Signing EVERY device out is changing WREN_CHAT_TOKEN —
see chat/auth.py."""

from flask import Blueprint, redirect, session

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    # POST only, so a prefetch or a stray link can't sign you out.
    session.clear()
    return redirect("/")
