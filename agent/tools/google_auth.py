"""Shared Google OAuth helper for the calendar and email tools.

First run opens a browser for consent and caches a token at GOOGLE_TOKEN_PATH.
Subsequent runs (including unattended launchd runs) reuse/refresh that token
silently — no browser interaction required after the first authorization.

Setup (one-time, manual):
  1. https://console.cloud.google.com/ -> create/select a project
  2. Enable "Google Calendar API", "Gmail API" and "Google Tasks API"
  3. OAuth consent screen -> External -> add your own email as a test user
  4. Credentials -> Create Credentials -> OAuth client ID -> Desktop app
  5. Download the JSON, save it as config/google_credentials.json
  6. Run: python -m agent.tools.google_auth   (opens browser once, caches token)

Adding a new scope to SCOPES below requires deleting the cached
config/google_token.json and re-running this module once — a cached token is
locked to the scopes it was originally consented to.
"""

import json
import os
import threading
from pathlib import Path

import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from agent import config
from agent.store import atomic_write_json, locked

_ROOT = Path(__file__).resolve().parent.parent.parent

# Outbound timeout (seconds) for every Google API call. Without it the
# client's default httplib2 transport has NO timeout — the one HTTP surface in
# the repo that could hang forever, blocking a chat-turn thread (the Stop
# button can't interrupt a blocked tool call; should_cancel is only consulted
# between model chunks) or a launchd run past its next scheduled fire. 30s is
# generous for calendar/gmail/tasks round-trips. (Token refresh goes through
# google.auth's own transport, which defaults to a 120s timeout.)
GOOGLE_HTTP_TIMEOUT_S = int(config.getenv("GOOGLE_HTTP_TIMEOUT_S", "30"))

SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.send",
    # Make a draft (agent/tools/email.py:create_draft), for the /newsletter page.
    "https://www.googleapis.com/auth/gmail.compose",
    # Read the mailbox (agent/tools/gmail_read.py) and call users.watch, which
    # is what registers Gmail's push notifications. A *restricted* scope: an
    # OAuth app still in "Testing" issues refresh tokens that expire after 7
    # days, so confirm the consent screen reads "In production" before relying
    # on the cached token surviving. See docs/mail-watch.md.
    "https://www.googleapis.com/auth/gmail.readonly",
    # The mail watcher's streaming-pull subscriber (tasks/mail_watcher.py)
    # authenticates as the user with these same credentials — deliberately, so
    # there is no service-account key file to place and protect.
    "https://www.googleapis.com/auth/pubsub",
    "https://www.googleapis.com/auth/tasks",
]

# Cached for the life of the process so the always-on chat server and
# multi-call tasks don't re-read/parse the token file on every tool call.
_CACHED_CREDS: Credentials | None = None

# Serializes credential acquisition/refresh and service construction. The chat
# server runs Flask with threaded=True, so two requests can hit these globals
# at once — without the lock, concurrent token refreshes could race two writers
# on google_token.json, and two service builds could race the cache.
_LOCK = threading.Lock()

# Built Google API clients, cached per (api, version) — see build_service().
_SERVICES: dict[tuple[str, str], object] = {}


# When the token file this process last loaded or wrote was modified.
_TOKEN_MTIME: int | None = None


def _token_path() -> Path:
    return _ROOT / config.getenv("GOOGLE_TOKEN_PATH", "config/google_token.json")


def _drop_stale_caches() -> None:
    """Forget the cached token and clients when another process has replaced the
    token file. Caller holds _LOCK.

    After a new consent the old grant is revoked, but its access token still
    looks valid here for up to an hour, and each built client holds the old
    credentials for good. A replaced file is the only sign of it. An ordinary
    refresh by another process lands here too, and costs one rebuild."""
    global _CACHED_CREDS
    try:
        mtime = _token_path().stat().st_mtime_ns
    except OSError:
        return  # no file, as while a consent is under way: keep what works
    if mtime != _TOKEN_MTIME:
        _CACHED_CREDS = None
        _SERVICES.clear()


def get_credentials() -> Credentials:
    # Held for the whole body so a concurrent refresh can't race two writers on
    # google_token.json (see _LOCK). The valid-cache fast path is cheap under it.
    with _LOCK:
        _drop_stale_caches()
        if _CACHED_CREDS and _CACHED_CREDS.valid:
            return _CACHED_CREDS

        creds_path = _ROOT / config.getenv("GOOGLE_CREDENTIALS_PATH", "config/google_credentials.json")
        token_path = _token_path()

        # The OAuth client-secret file is placed by hand (downloaded from Google
        # Cloud Console) and defaults to a world-readable 0644 — unlike every
        # other secret file in config/, which is 0600. Tighten it to owner-only
        # on read so a re-download can't silently leave it group/world-readable,
        # matching the token file, which atomic_write_json() creates 0600.
        if creds_path.exists():
            try:
                os.chmod(creds_path, 0o600)
            except OSError:
                pass

        # _LOCK only covers this process; the chat server, the mail watcher and
        # every scheduled task share this file, so the read-refresh-write is
        # also held under a cross-process flock.
        with locked(token_path):
            return _load_or_refresh(creds_path, token_path)


def _load_or_refresh(creds_path: Path, token_path: Path) -> Credentials:
    """Body of get_credentials(), run under both locks."""
    global _CACHED_CREDS, _TOKEN_MTIME
    creds = _CACHED_CREDS
    # Re-read the file even when a token is cached: another process may have
    # refreshed it while this one waited for the lock, and adopting that token
    # skips a second refresh and a second write.
    if token_path.exists():
        on_disk = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if creds is None or on_disk.valid:
            creds = on_disk

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not creds_path.exists():
                raise FileNotFoundError(
                    f"Missing {creds_path}. Download an OAuth client (Desktop app) JSON from "
                    "Google Cloud Console and save it there — see agent/tools/google_auth.py docstring."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), SCOPES)
            # Force the account chooser (prompt=select_account) so consent
            # can't silently bind to whatever account the browser happens to
            # be defaulted to — a wrong default grants Wren someone else's
            # calendar and mailbox.
            # GOOGLE_OAUTH_PORT pins the loopback listener. It matters
            # because this mini is headless and consent is done from the
            # Windows laptop over SSH: the browser resolves "localhost" to
            # the laptop, so the callback only lands if an `ssh -L` tunnel
            # forwards that port here — and a tunnel needs a port known in
            # advance. Default 0 keeps the random-port behavior for anyone
            # sitting at a machine with its own browser.
            port = int(config.getenv("GOOGLE_OAUTH_PORT", "0"))
            creds = flow.run_local_server(port=port, prompt="select_account")
        # Temp file + os.replace: a concurrent reader never sees a torn file, a
        # crash mid-write never leaves one, and mkstemp creates it 0600 so the
        # refresh token is never briefly group/world-readable.
        atomic_write_json(token_path, json.loads(creds.to_json()))

    _CACHED_CREDS = creds
    if token_path.exists():
        _TOKEN_MTIME = token_path.stat().st_mtime_ns
    return creds


def build_service(api: str, version: str):
    """Build (and cache per (api, version)) a Google API client. Shared by the
    calendar, gmail and tasks tools so each no longer carries an identical
    _SERVICE singleton. Built once per process; the underlying credentials
    refresh themselves. get_credentials() is called outside the service lock so
    the two locks never nest."""
    key = (api, version)
    with _LOCK:
        _drop_stale_caches()
        service = _SERVICES.get(key)
    if service is not None:
        return service
    creds = get_credentials()
    with _LOCK:
        service = _SERVICES.get(key)
        if service is None:
            # Passing an AuthorizedHttp built on a timeout-bearing
            # httplib2.Http, rather than credentials=, is what applies
            # GOOGLE_HTTP_TIMEOUT_S: given credentials, build() would wrap
            # them in an AuthorizedHttp of its own around a default Http with
            # no timeout. Refresh-on-401 behavior is identical — build() uses
            # this same AuthorizedHttp class internally.
            http = AuthorizedHttp(creds, http=httplib2.Http(timeout=GOOGLE_HTTP_TIMEOUT_S))
            service = build(api, version, http=http)
            _SERVICES[key] = service
        return service


def reset_service(api: str, version: str):
    """Drop the cached client for (api, version) and build a fresh one.

    For a **long-lived process only**. The cached service owns an httplib2
    connection pool, and Google closes an idle connection without telling us.
    httplib2 does not recover from that: on EPIPE it re-raises without calling
    conn.close(), so the dead socket stays in the pool and every later call
    fails the same way — which is how tasks/mail_watcher.py logged two "Broken
    pipe" failures five minutes apart. A new client means a new pool, which is
    the only thing that actually reconnects. See gmail_read.list_history.
    """
    with _LOCK:
        _SERVICES.pop((api, version), None)
    return build_service(api, version)


if __name__ == "__main__":
    get_credentials()
    print("Google OAuth token cached successfully.")
