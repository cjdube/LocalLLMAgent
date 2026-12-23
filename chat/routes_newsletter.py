"""The session-authenticated API behind the /newsletter page. The store, the
privacy rules and the finished text live in agent/newsletter.py. The furthest this
goes is a draft in his own Gmail; nothing here sends. See docs/newsletter.md.
"""

import logging

from flask import Blueprint, jsonify, request

from agent import newsletter
from agent.tools import email
from chat.auth import _authenticated
from chat.routes_dashboard import run_manager

logger = logging.getLogger("wren")

newsletter_bp = Blueprint("newsletter", __name__)


@newsletter_bp.route("/api/newsletter", methods=["GET"])
def api_newsletter():
    if not _authenticated():
        return jsonify({"error": "not authenticated"}), 401
    start, end = newsletter.this_week()
    return jsonify({"weeks": [{"id": key, **week} for key, week in newsletter.weeks().items()],
                    "this_week": {"id": end.isoformat(), "start": start.isoformat()},
                    "sections": newsletter.SECTIONS})


@newsletter_bp.route("/api/newsletter/look", methods=["POST"])
def api_newsletter_look():
    """Start the job for the week so far. The page then polls the job's status."""
    if not _authenticated():
        return jsonify({"error": "not authenticated"}), 401
    result = run_manager.start("newsletter", "--this-week")
    logger.info("newsletter: look at this week -> %s", result)
    if result["ok"]:
        # He can write and add his own updates while Wren reads.
        newsletter.save_week(*newsletter.this_week(), [], None)
    return jsonify(result), (200 if result["ok"] else 409)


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
