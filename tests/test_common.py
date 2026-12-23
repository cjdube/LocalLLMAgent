"""Tests for tasks/_common.py — the shared task-runner helpers (logger setup,
date string, best-effort failure push). Log output is redirected to a tmp dir
by conftest; the ntfy push is stubbed there too, and re-stubbed per-test here
to observe what notify_failure sends."""

import logging
from datetime import datetime

from tasks import _common


def test_today_str_is_iso_date():
    assert _common.today_str() == datetime.now().strftime("%Y-%m-%d")


def test_setup_logger_writes_to_the_redirected_dir():
    # conftest points _common.LOGS_DIR at a tmp dir for every test; assert
    # setup_logger writes there (and never the real logs/, which conftest's
    # handler guard would otherwise reject).
    logger = _common.setup_logger("unittest_task")
    logger.info("hello world")
    for handler in logger.handlers:
        handler.flush()
    log_file = _common.LOGS_DIR / "unittest_task.log"
    assert log_file.exists()
    assert "hello world" in log_file.read_text()


def test_setup_logger_is_isolated_and_does_not_stack_handlers():
    logger = _common.setup_logger("iso_task")
    assert logger.propagate is False
    # A second setup for the same name clears old handlers rather than doubling
    # them (file + stream), so re-running a task can't multiply its log lines.
    again = _common.setup_logger("iso_task")
    assert len(again.handlers) == 2


def test_a_quarantined_store_lands_in_the_task_log(tmp_path):
    # agent.store logs through its own logger. Without setup_logger wiring it
    # in, the line reached only stderr, where no dashboard or log check looks.
    from agent.store import load_json
    from chat.insights import _LINE_RE

    _common.setup_logger("store_task")
    bad = tmp_path / "broken.json"
    bad.write_text("{not json")
    load_json(bad, {})

    lines = (_common.LOGS_DIR / "store_task.log").read_text().splitlines()
    matched = [m for m in map(_LINE_RE.match, lines) if m]
    assert [m.group(2) for m in matched] == ["ERROR"]
    assert "broken.json is unreadable" in matched[0].group(3)


def test_notify_failure_pushes_high_priority_with_email_fallback(monkeypatch):
    calls = {}

    def fake_notify(message, title=None, priority=None, email_fallback=False):
        calls.update(message=message, title=title, priority=priority,
                     email_fallback=email_fallback)
        return {"ok": True}
    monkeypatch.setattr(_common, "notify", fake_notify)
    _common.notify_failure("morning_brief", "boom")
    assert calls["email_fallback"] is True     # a one-shot alert must not be lost
    assert calls["priority"] == "high"
    assert "morning_brief" in calls["title"]
    assert "boom" in calls["message"]


def test_notify_failure_defers_alert_during_startup_recovery(monkeypatch):
    from tasks import startup_recovery
    monkeypatch.setattr(startup_recovery, "recovering_task", lambda task, detail: task == "morning_brief")
    monkeypatch.setattr(_common, "notify", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not push")))

    _common.notify_failure("morning_brief", "Ollama down")


def test_notify_failure_swallows_push_errors(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("push exploded")
    monkeypatch.setattr(_common, "notify", boom)
    # Must not raise — the task failure it's reporting is already logged.
    _common.notify_failure("t", "detail", logger=logging.getLogger("test_common"))


def test_notify_failure_logs_when_push_reports_an_error(monkeypatch):
    monkeypatch.setattr(_common, "notify", lambda *a, **k: {"error": "ntfy down"})
    warnings = []

    class _Logger:
        def warning(self, msg, *args):
            warnings.append(msg % args if args else msg)

        def exception(self, *a, **k):
            pass

    _common.notify_failure("t", "d", logger=_Logger())
    assert any("did not send" in w for w in warnings)


def test_project_spaces_skips_malformed_pairs(monkeypatch):
    monkeypatch.setenv("WREN_SYNTHESIS_PROJECT_SPACES",
                       "RunApp=Join Our Run, junk, =Wren, Blog=, ScribeJay = Wren")
    assert _common.project_spaces() == {"RunApp": "Join Our Run", "ScribeJay": "Wren"}


def test_embed_asks_the_local_ollama_with_a_timeout(monkeypatch):
    seen = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"embeddings": [[0.1, 0.2]] * len(seen["json"]["input"])}

    def _post(url, timeout, json):
        seen.update(url=url, timeout=timeout, json=json)
        return _Resp()
    monkeypatch.setenv("OLLAMA_HOST", "http://box:11434/")
    monkeypatch.setattr(_common.requests, "post", _post)
    assert _common.embed(["a", "b"]) == [[0.1, 0.2], [0.1, 0.2]]
    assert seen["url"] == "http://box:11434/api/embed"
    assert seen["timeout"] == _common.EMBED_TIMEOUT_S
    assert seen["json"]["model"] == _common.EMBED_MODEL
