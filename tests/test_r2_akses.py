"""Round-2 audit of login and access limits: each test failed on f54eeb2."""

import re

import pytest

from app.auth import COOKIE_NAME
import app.auth as auth_module
import app.db as db_module

FIRST = "password-pertama-1"
SECOND = "password-kedua-22"


def _token(html: str, path: str) -> str:
    return re.search(rf"/{path}\?token=([^\s\"'<>]+)", html).group(1)


def _login(client, password):
    return client.post(
        "/login", data={"email": "a@example.test", "password": password}, follow_redirects=False
    )


def test_registering_again_before_verifying_keeps_the_latest_password(client, sent_emails):
    for password in (FIRST, SECOND):
        client.post("/register", data={"email": "a@example.test", "password": password})
    client.post("/verify", data={"token": _token(sent_emails[-1][2], "verify")})

    assert COOKIE_NAME not in _login(client, FIRST).cookies
    assert COOKIE_NAME in _login(client, SECOND).cookies


def test_registering_again_after_verifying_never_changes_the_password(client, sent_emails):
    client.post("/register", data={"email": "a@example.test", "password": FIRST})
    client.post("/verify", data={"token": _token(sent_emails[-1][2], "verify")})
    client.post("/register", data={"email": "a@example.test", "password": SECOND})

    assert COOKIE_NAME not in _login(client, SECOND).cookies
    assert COOKIE_NAME in _login(client, FIRST).cookies


def test_too_long_password_is_not_called_too_short(client, sent_emails):
    page = client.post("/register", data={"email": "a@example.test", "password": "x" * 129}).text
    assert "Password harus 10 sampai 128 karakter." in page

    client.post("/register", data={"email": "a@example.test", "password": FIRST})
    client.post("/forgot", data={"email": "a@example.test"})
    token = _token(sent_emails[-1][2], "reset")
    page = client.post("/reset", data={"token": token, "password": "x" * 129}).text
    assert "Password harus 10 sampai 128 karakter." in page


def test_reset_page_keeps_its_token_out_of_caches_and_referers(client, sent_emails):
    client.post("/register", data={"email": "a@example.test", "password": FIRST})
    client.post("/forgot", data={"email": "a@example.test"})
    token = _token(sent_emails[-1][2], "reset")
    pages = [
        client.get(f"/reset?token={token}"),
        client.post("/reset", data={"token": token, "password": "pendek"}),
    ]
    for page in pages:
        assert page.status_code == 200
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["referrer-policy"] == "no-referrer"


def test_health_db_does_not_publish_the_driver_error(client, monkeypatch, caplog):
    def broken():
        raise RuntimeError('connection to server at "db.internal" failed for user "owner"')

    monkeypatch.setattr(db_module, "get_engine", broken)
    response = client.get("/health/db")
    assert response.status_code == 200
    assert response.json() == {"db": "error"}
    assert "db.internal" in caplog.text


def _before_first(monkeypatch, name, action):
    """Run ``action`` once, right before the first call of ``app.auth.<name>``: a request that got in between."""
    real, pending = getattr(auth_module, name), [action]

    def wrapped(*args):
        if pending:
            pending.pop()()
        return real(*args)

    monkeypatch.setattr(auth_module, name, wrapped)


@pytest.mark.parametrize("moment", ["hash_password", "_issue_verify"])
def test_verifying_during_a_second_sign_up_keeps_the_owners_password(client, sent_emails, monkeypatch, moment):
    client.post("/register", data={"email": "a@example.test", "password": FIRST})
    token = _token(sent_emails[-1][2], "verify")
    _before_first(monkeypatch, moment, lambda: client.post("/verify", data={"token": token}))
    client.post("/register", data={"email": "a@example.test", "password": SECOND})

    assert COOKIE_NAME not in _login(client, SECOND).cookies
    assert COOKIE_NAME in _login(client, FIRST).cookies


def test_two_first_sign_ups_at_once_are_not_a_server_error(client, sent_emails, monkeypatch):
    data = {"email": "a@example.test", "password": FIRST}
    _before_first(monkeypatch, "now_epoch", lambda: client.post("/register", data=data))
    response = client.post("/register", data=data, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/register?msg=sent")
    assert len(sent_emails) == 1
