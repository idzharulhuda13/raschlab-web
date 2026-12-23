"""Round-2 audit of login and access limits: each test failed on f54eeb2."""

import re

from app.auth import COOKIE_NAME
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
