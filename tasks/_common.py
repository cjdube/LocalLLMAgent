"""Shared helpers for task runners (unattended entrypoints run by launchd)."""

import logging
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests

from agent import config
from agent.tools.notify import notify

_ROOT = Path(__file__).resolve().parent.parent
# Unset in production, so this is the real logs/. The test suite sets it (see
# tests/conftest.py) because it is the only redirect that survives into a child
# interpreter — monkeypatching this module's attribute can't cross a subprocess.
LOGS_DIR = Path(config.getenv("WREN_LOGS_DIR") or _ROOT / "logs")


def setup_logger(task_name: str) -> logging.Logger:
    LOGS_DIR.mkdir(exist_ok=True)
    log_path = LOGS_DIR / f"{task_name}.log"

    logger = logging.getLogger(task_name)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    # Rotate so the always-on chat server's log can't grow without bound.
    file_handler = RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=3)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    # agent.* modules (store, config, schema) log through their own loggers,
    # which otherwise have no handler: a quarantined store reached only bare
    # stderr, which neither the dashboard nor log_inspector reads.
    agent_logger = logging.getLogger("agent")
    agent_logger.setLevel(logging.WARNING)
    agent_logger.handlers.clear()
    agent_logger.addHandler(file_handler)
    agent_logger.addHandler(stream_handler)

    return logger


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def notify_failure(task_name: str, detail: object, logger: logging.Logger = None) -> None:
    """Push a one-line failure alert for a scheduled task (best-effort).

    Swallows any error from the push itself so an ntfy outage can never mask
    the original task failure — the failure is already logged by the caller.

    Falls back to email if the push doesn't land: this alert fires once and is
    gone if it doesn't arrive, and nothing retries it. (ntfy was down for four
    days in July 2026 without anyone noticing.)"""
    # A recovery-launched task can fail simply because a reboot has not brought
    # every dependency up yet. Its coordinator records the detail and sends one
    # summary after the queue drains, rather than buzzing once per task.
    try:
        from tasks.startup_recovery import recovering_task
        if recovering_task(task_name, detail):
            if logger:
                logger.info("startup recovery recorded failure; summary alert deferred")
            return
    except Exception:
        # Failure reporting must remain best-effort even if the optional
        # recovery store is unavailable or the interpreter is being repaired.
        pass
    try:
        result = notify(
            message=f"{task_name} failed: {detail}",
            title=f"Wren: {task_name} failed",
            priority="high",
            email_fallback=True,
        )
        if logger and result.get("error"):
            logger.warning(f"Failure push via ntfy did not send: {result['error']}")
    except Exception:
        if logger:
            logger.exception("notify_failure raised while sending the failure push")


def project_spaces() -> dict:
    """WREN_SYNTHESIS_PROJECT_SPACES as {project: space}. Malformed pairs are
    skipped, not fatal: an unlisted project just counts as its own area."""
    raw = config.getenv("WREN_SYNTHESIS_PROJECT_SPACES", "")
    pairs = (p.split("=", 1) for p in raw.split(",") if "=" in p)
    return {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}


# Local embedding model, served by the same Ollama as the judge. Nothing leaves
# the machine. Callers add its documented task prefixes ("clustering: ").
EMBED_MODEL = "nomic-embed-text"
EMBED_TIMEOUT_S = 120
_EMBED_BATCH = 64


def embed(texts: list) -> list:
    """One vector per text from the local Ollama. Raises on failure: a
    caller that cannot embed has a broken run, not a quiet day."""
    host = config.getenv("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    vectors = []
    for i in range(0, len(texts), _EMBED_BATCH):
        r = requests.post(f"{host}/api/embed", timeout=EMBED_TIMEOUT_S,
                          json={"model": EMBED_MODEL, "input": texts[i:i + _EMBED_BATCH]})
        r.raise_for_status()
        vectors += r.json()["embeddings"]
    if len(vectors) != len(texts):
        raise RuntimeError(f"embedder returned {len(vectors)} vectors for {len(texts)} texts")
    return vectors
