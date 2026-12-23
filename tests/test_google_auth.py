"""Tests for agent/tools/google_auth.py's service construction — transport
wiring only. The OAuth flow and live API calls stay untested per the project's
live-API precedent (see tests/test_google_tasks.py); what's asserted here is
the one property a hung googleapis.com connection would otherwise exploit:
every built service rides an httplib2 transport with a timeout."""

import pytest

from agent.tools import google_auth as ga


@pytest.fixture(autouse=True)
def _fresh_service_cache(tmp_path, monkeypatch):
    # build_service() looks at the token file's timestamp; keep it off the real one.
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(tmp_path / "google_token.json"))
    ga._SERVICES.clear()
    yield
    ga._SERVICES.clear()


def test_build_service_uses_timeout_bearing_transport(monkeypatch):
    monkeypatch.setattr(ga, "get_credentials", lambda: object())
    captured = {}

    def fake_build(api, version, http=None):
        captured["http"] = http
        return f"service-{api}-{version}"

    monkeypatch.setattr(ga, "build", fake_build)

    service = ga.build_service("calendar", "v3")
    assert service == "service-calendar-v3"
    # An AuthorizedHttp wrapping an Http whose timeout is set — not build()'s
    # own default transport, which has none.
    assert captured["http"].http.timeout == ga.GOOGLE_HTTP_TIMEOUT_S


def test_build_service_caches_per_api_and_version(monkeypatch):
    monkeypatch.setattr(ga, "get_credentials", lambda: object())
    builds = []

    def fake_build(api, version, http=None):
        builds.append((api, version))
        return object()

    monkeypatch.setattr(ga, "build", fake_build)

    first = ga.build_service("gmail", "v1")
    assert ga.build_service("gmail", "v1") is first
    assert ga.build_service("tasks", "v1") is not first
    assert builds == [("gmail", "v1"), ("tasks", "v1")]


def test_reset_service_builds_a_new_client_on_a_new_transport(monkeypatch):
    """The cached client owns an httplib2 connection pool, and httplib2 keeps a
    dead socket in that pool after a broken pipe. So "reconnect" cannot mean
    reusing the client — it has to mean a new client on a new transport, or the
    retry fails exactly the way the first attempt did.

    Both halves are asserted: the old client is gone from the cache, AND the
    replacement was built with a transport of its own.
    """
    monkeypatch.setattr(ga, "get_credentials", lambda: object())
    transports = []

    def fake_build(api, version, http=None):
        transports.append(http)
        return object()

    monkeypatch.setattr(ga, "build", fake_build)

    first = ga.build_service("gmail", "v1")
    second = ga.reset_service("gmail", "v1")

    assert second is not first
    assert ga.build_service("gmail", "v1") is second
    assert len(transports) == 2
    assert transports[0] is not transports[1]


def test_reset_service_on_an_uncached_api_just_builds_one(monkeypatch):
    """Called before anything was cached — a plain build, not a KeyError."""
    monkeypatch.setattr(ga, "get_credentials", lambda: object())
    monkeypatch.setattr(ga, "build", lambda api, version, http=None: "fresh")

    assert ga.reset_service("gmail", "v1") == "fresh"


# --- token file: cross-process lock + atomic 0600 write ---------------------

import fcntl
import json
import os
import stat
from datetime import datetime, timedelta, timezone

from google.oauth2.credentials import Credentials


def _token_json(token, expiry):
    return {
        "token": token, "refresh_token": "refresh", "client_id": "id",
        "client_secret": "secret", "scopes": ga.SCOPES,
        "expiry": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "google_token.json"
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(path))
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setattr(ga, "_CACHED_CREDS", None)
    return path


_PAST = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
_FUTURE = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)


def test_refresh_replaces_the_token_file_whole_and_owner_only(token_file, monkeypatch):
    """The refreshed token lands as a new file swapped in (a reader never sees a
    half-written one) that only the owner can read — even when the old file
    had looser permissions."""
    token_file.write_text(json.dumps(_token_json("old", _PAST)))
    os.chmod(token_file, 0o644)
    before = os.stat(token_file).st_ino

    def fake_refresh(self, request):
        self.token, self.expiry = "new", _FUTURE
    monkeypatch.setattr(Credentials, "refresh", fake_refresh)

    assert ga.get_credentials().token == "new"
    assert os.stat(token_file).st_ino != before
    assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert json.loads(token_file.read_text())["token"] == "new"


def test_refresh_holds_the_cross_process_lock(token_file, monkeypatch):
    """A second process must not be able to refresh at the same time: while
    this one refreshes, the token's sidecar flock is taken."""
    token_file.write_text(json.dumps(_token_json("old", _PAST)))
    held = {}

    def fake_refresh(self, request):
        fd = os.open(f"{token_file}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held["locked"] = False
        except BlockingIOError:
            held["locked"] = True
        finally:
            os.close(fd)
        self.token, self.expiry = "new", _FUTURE
    monkeypatch.setattr(Credentials, "refresh", fake_refresh)

    ga.get_credentials()
    assert held == {"locked": True}


def test_a_token_another_process_refreshed_is_adopted_not_refreshed_again(
        token_file, monkeypatch):
    """This process's cached token expired, but another process already wrote a
    fresh one while this one waited for the lock: use it, no second refresh."""
    stale = Credentials.from_authorized_user_info(_token_json("stale", _PAST), ga.SCOPES)
    monkeypatch.setattr(ga, "_CACHED_CREDS", stale)
    token_file.write_text(json.dumps(_token_json("fresh", _FUTURE)))

    def no_refresh(self, request):
        raise AssertionError("refreshed a token another process already refreshed")
    monkeypatch.setattr(Credentials, "refresh", no_refresh)

    assert ga.get_credentials().token == "fresh"


# --- a new consent reaches a process that is already running ----------------

def _consent(path, refresh_token, expiry=_FUTURE):
    """Write the token file the way another process does: a new file swapped in."""
    data = _token_json(f"access-{refresh_token}", expiry) | {"refresh_token": refresh_token}
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(json.dumps(data))
    os.utime(path, ns=(before + 10**9, before + 10**9))


def test_a_new_consent_replaces_a_token_that_still_looks_valid(token_file):
    """A revoked access token looks valid until it expires, up to an hour."""
    _consent(token_file, "revoked")
    assert ga.get_credentials().refresh_token == "revoked"
    _consent(token_file, "new")
    assert ga.get_credentials().refresh_token == "new"


def test_a_new_consent_is_used_even_after_its_access_token_expired(token_file, monkeypatch):
    """Nobody has to refresh the file first: this process does it, with the new
    refresh token and never with the revoked one."""
    _consent(token_file, "revoked")
    ga.get_credentials()
    _consent(token_file, "new", expiry=_PAST)
    used = []

    def fake_refresh(self, request):
        used.append(self.refresh_token)
        self.token, self.expiry = "refreshed", _FUTURE
    monkeypatch.setattr(Credentials, "refresh", fake_refresh)

    assert ga.get_credentials().token == "refreshed"
    assert used == ["new"]


def test_a_new_consent_rebuilds_the_cached_client(token_file, monkeypatch):
    """The cached client carries its own credentials, so replacing only the
    cached token would leave every tool on the revoked one."""
    monkeypatch.setattr(ga, "build", lambda api, version, http=None: http.credentials)
    _consent(token_file, "revoked")
    first = ga.build_service("gmail", "v1")
    assert ga.build_service("gmail", "v1") is first
    _consent(token_file, "new")
    assert ga.build_service("gmail", "v1").refresh_token == "new"


def test_this_process_refreshing_its_own_token_keeps_its_clients(token_file, monkeypatch):
    monkeypatch.setattr(ga, "build", lambda api, version, http=None: object())

    def fake_refresh(self, request):
        self.token, self.expiry = "refreshed", _FUTURE
    monkeypatch.setattr(Credentials, "refresh", fake_refresh)

    _consent(token_file, "mine", expiry=_PAST)
    first = ga.build_service("gmail", "v1")
    assert ga.build_service("gmail", "v1") is first
