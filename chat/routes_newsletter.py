"""The session-authenticated API behind the /newsletter page. The store, the
privacy rules and the finished text live in agent/newsletter.py. The furthest this
goes is a draft in his own Gmail; nothing here sends. See docs/newsletter.md.
"""

import logging

from flask import Blueprint, jsonify, request

from agent import newsletter
from agent.tools import email
from chat.auth import _authenticated

logger = logging.getLogger("wren")

newsletter_bp = Blueprint("newsletter", __name__)


@newsletter_bp.route("/api/newsletter", methods=["GET"])
def api_newsletter():
    if not _authenticated():
        return jsonify({"error": "not authenticated"}), 401
    return jsonify({"weeks": [{"id": key, **week} for key, week in newsletter.weeks().items()],
                    "sections": newsletter.SECTIONS})


@newsletter_bp.route("/api/newsletter/<week_id>", methods=["POST"])
def api_newsletter_update(week_id: str):
    if not _authenticated():
        return jsonify({"error": "not authenticated"}), 401
    change = request.get_json(silent=True)
    if not isinstance(change, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    result = newsletter.update(week_id, change)
    return jsonify(result), (400 if "error" in result else 200)


@newsletter_bp.route("/api/newsletter/<week_id>/compose", methods=["POST"])
def api_newsletter_compose(week_id: str):
    if not _authenticated():
        return jsonify({"error": "not authenticated"}), 401
    change = request.get_json(silent=True)
    allow = isinstance(change, dict) and change.get("allow") is True
    try:
        result = newsletter.compose(week_id, allow=allow)
    except ValueError as e:  # the never-read list is empty
        result = {"error": str(e)}
    logger.info("newsletter: compose week=%s allow=%s result=%s", week_id, allow,
                "error" if "error" in result else "blocked" if "blocked" in result else "ok")
    return jsonify(result), (400 if "error" in result else 200)


@newsletter_bp.route("/api/newsletter/<week_id>/draft", methods=["POST"])
def api_newsletter_draft(week_id: str):
    """Composes again here, so a draft can never skip the final privacy check."""
    if not _authenticated():
        return jsonify({"error": "not authenticated"}), 401
    try:
        made = newsletter.compose(week_id)
    except ValueError as e:  # the never-read list is empty
        made = {"error": str(e)}
    if "html" not in made:
        return jsonify(made), 400
    result = email.create_draft(made["subject"], made["text"], made["html"])
    logger.info("newsletter: draft week=%s result=%s", week_id, result.get("error") or "ok")
    if "error" in result:
        return jsonify({"error": f"Gmail did not make the draft: {result['error']}"}), 502
    return jsonify({"drafted": newsletter.mark_drafted(week_id)})
