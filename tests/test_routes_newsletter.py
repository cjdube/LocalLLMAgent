"""chat/routes_newsletter.py: the login gate and what the page is told."""

import os

os.environ.setdefault("WREN_CHAT_TOKEN", "test-token")
os.environ.setdefault("FLASK_SECRET_KEY", "test-secret")

from datetime import date

import pytest

from agent import newsletter as nl
from chat import server as srv
from chat.auth import _TOKEN_TAG

URL = "/api/newsletter/2026-11-22"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", "SecretCo")
    srv.app.config["TESTING"] = True
    nl.save_week(date(2026, 11, 16), date(2026, 11, 22), [
        {"id": "a", "headline": "Head", "text": "It cost $9.", "section": "Built",
         "choice": "keep", "group": "suggested", "allowed": []}], [])
    with srv.app.test_client() as c:
        with c.session_transaction() as s:
            s["authenticated"] = True
            s["tok"] = _TOKEN_TAG
        yield c


def test_every_route_needs_the_login():
    with srv.app.test_client() as c:
        assert c.get("/api/newsletter").status_code == 401
        assert c.post(URL, json={"note": "x"}).status_code == 401
        assert c.post(URL + "/compose", json={}).status_code == 401
        assert b"Suggested" not in c.get("/newsletter").data


def test_list_and_save(client):
    assert client.post(URL, json={"note": "Hi."}).get_json() == {"ok": True}
    body = client.get("/api/newsletter").get_json()
    assert body["weeks"][0]["id"] == "2026-11-22" and body["weeks"][0]["note"] == "Hi."
    assert body["sections"] == list(nl.SECTIONS)
    assert client.post(URL, json={"id": "a", "choice": "send"}).status_code == 400
    assert client.post(URL, json=["x"]).status_code == 400


def test_compose_blocks_until_he_lets_it_through(client):
    assert client.post(URL + "/compose", json={}).get_json()["blocked"][0]["id"] == "a"
    assert "$9" in client.post(URL + "/compose", json={"allow": True}).get_json()["text"]


def test_compose_with_an_empty_never_list_says_so(client, monkeypatch):
    monkeypatch.setenv("WREN_NEWSLETTER_NEVER", "")
    r = client.post(URL + "/compose", json={})
    assert r.status_code == 400 and "WREN_NEWSLETTER_NEVER" in r.get_json()["error"]


def test_the_page_is_served_after_login(client):
    assert b"wren-nav" in client.get("/newsletter").data
