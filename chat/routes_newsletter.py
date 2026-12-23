"""The session-authenticated API behind the /newsletter page. The store, the
privacy rules and the finished text live in agent/newsletter.py; nothing here
sends anything. See docs/newsletter.md.
"""

import logging

from flask import Blueprint, jsonify, request

from agent import newsletter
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
