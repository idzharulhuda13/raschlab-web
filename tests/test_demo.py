"""Public demo (/demo): one configured analysis, read-only, no password, redacted like a share link."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.analysis import retention_sweep
from app.auth import COOKIE_NAME
from app.config import settings
from app.db import SessionLocal
from app.models import Analysis
from app.security import now_epoch

try:
    from test_share import _owner_and_analysis
except ImportError:
    from tests.test_share import _owner_and_analysis


def _demo(client: TestClient, monkeypatch: pytest.MonkeyPatch, email: str) -> int:
    _uid, aid, _ds = _owner_and_analysis(client, email=email, filename="contoh-sintetis.csv")
    monkeypatch.setattr(settings, "demo_analysis_id", aid)
    monkeypatch.setattr(settings, "demo_user_email", email.lower())
    client.cookies.delete(COOKIE_NAME)
    return aid


def test_demo_is_404_when_not_configured(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "demo_analysis_id", None)
    assert client.get("/demo").status_code == 404


def test_demo_renders_without_login_and_redacts(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _demo(client, monkeypatch, "demo1@example.com")
    r = client.get("/demo")
    assert r.status_code == 200, r.text[:300]
    body = r.text
    assert "Contoh hasil analisis RaschLab." in body
    assert "Contoh, data sintetis" in body
    assert "Hasil dibagikan" not in body
    assert "disimpan selama" not in body
    assert '<link rel="canonical" href="https://raschlab.idzharulhuda.com/demo">' in body
    assert '<meta name="robots" content="index, follow">' in body
    assert "SENTINEL" not in body
    assert "/share" not in body
    assert r.headers.get("cache-control") == "no-store"
    assert "x-robots-tag" not in {k.lower() for k in r.headers}


@pytest.mark.parametrize(
    "view", ["wright", "butir", "partisipan", "ringkasan", "opsi", "subsubtes", "tabulasi", "bandingkan"]
)
def test_demo_views_stay_redacted_and_noindex(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    _demo(client, monkeypatch, f"demo-{view}@example.com")
    r = client.get(f"/demo?view={view}")
    assert r.status_code == 200, (view, r.status_code)
    assert "SENTINEL" not in r.text, view
    assert '<meta name="robots" content="noindex">' in r.text, view
    assert "/s/" not in r.text, view


@pytest.mark.parametrize("frag", ["butir", "partisipan", "ringkasan", "opsi", "subsubtes", "tabulasi"])
def test_demo_fragments_redacted_and_noindex_header(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, frag: str
) -> None:
    _demo(client, monkeypatch, f"demo-frag-{frag}@example.com")
    r = client.get(f"/demo?fragment={frag}&view={frag}")
    assert r.status_code == 200, (frag, r.status_code)
    assert "SENTINEL" not in r.text, frag
    assert r.headers.get("x-robots-tag") == "noindex", frag


def test_demo_refuses_an_analysis_not_owned_by_the_demo_account(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _demo(client, monkeypatch, "demo-owner@example.com")
    _u, customer_aid, _d = _owner_and_analysis(client, email="customer@example.com", filename="rahasia.csv")
    client.cookies.delete(COOKIE_NAME)
    monkeypatch.setattr(settings, "demo_analysis_id", customer_aid)  # mistyped id
    r = client.get("/demo")
    assert r.status_code == 404
    assert "rahasia.csv" not in r.text


def test_mistyped_demo_id_gets_no_exception_anywhere(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _demo(client, monkeypatch, "demo-pin@example.com")
    _u, customer_aid, _d = _owner_and_analysis(client, email="cust2@example.com", filename="pelanggan.csv")
    monkeypatch.setattr(settings, "demo_analysis_id", customer_aid)  # typo lands on a customer
    client.cookies.delete(COOKIE_NAME)
    assert 'href="/demo"' not in client.get("/about").text
    assert "/demo</loc>" not in client.get("/sitemap.xml").text
    with SessionLocal() as db:
        db.execute(update(Analysis).where(Analysis.id == customer_aid).values(expires_at=now_epoch() - 10))
        db.commit()
        result = retention_sweep(db)
    assert result["deleted"] >= 1
    with SessionLocal() as db:
        assert db.scalar(select(Analysis).where(Analysis.id == customer_aid)) is None


def test_mistyped_demo_id_still_gets_the_expiry_notice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, sent_emails
) -> None:
    _demo(client, monkeypatch, "demo-pin2@example.com")
    _u, customer_aid, _d = _owner_and_analysis(client, email="cust3@example.com", filename="pelanggan2.csv")
    monkeypatch.setattr(settings, "demo_analysis_id", customer_aid)
    with SessionLocal() as db:
        db.execute(update(Analysis).where(Analysis.id == customer_aid).values(expires_at=now_epoch() + 3 * 86400))
        db.commit()
        result = retention_sweep(db)
    assert result["notified"] >= 1
    with SessionLocal() as db:
        assert db.scalar(select(Analysis).where(Analysis.id == customer_aid)).notice_sent_at is not None


def test_public_pages_survive_a_db_error_while_demo_is_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.public as public_mod

    _demo(client, monkeypatch, "demo-dbdown@example.com")

    def boom(_db):
        raise RuntimeError("db down")

    monkeypatch.setattr(public_mod, "verified_demo_id", boom)
    for path in ("/about", "/pricing", "/sitemap.xml"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "/demo" not in r.text, path


def test_share_guard_exempts_exactly_demo() -> None:
    from starlette.requests import Request as StarletteRequest
    from fastapi import HTTPException as FastHTTPException

    from app.share import SHARE_COOKIE, share_guard

    def req(path: str) -> StarletteRequest:
        cookie = f"{SHARE_COOKIE}=x".encode()
        return StarletteRequest({"type": "http", "path": path, "headers": [(b"cookie", cookie)], "query_string": b""})

    share_guard(req("/demo"))  # exempt: no raise
    for path in ("/demo-admin", "/demos", "/demo/x"):
        with pytest.raises(FastHTTPException):
            share_guard(req(path))


def test_demo_is_rate_limited(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.share as share_mod

    _demo(client, monkeypatch, "demo-rl@example.com")
    monkeypatch.setattr(share_mod, "DEMO_RATE_LIMIT", 3)
    codes = [client.get("/demo").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_demo_404_without_demo_email(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _demo(client, monkeypatch, "demo-noemail@example.com")
    monkeypatch.setattr(settings, "demo_user_email", None)
    assert client.get("/demo").status_code == 404
    assert 'href="/demo"' not in client.get("/about").text


def test_demo_404_when_analysis_not_done(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    aid = _demo(client, monkeypatch, "demo2@example.com")
    with SessionLocal() as db:
        db.execute(update(Analysis).where(Analysis.id == aid).values(status="failed"))
        db.commit()
    assert client.get("/demo").status_code == 404


def test_retention_sweep_keeps_demo_only(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    demo_id = _demo(client, monkeypatch, "demo3@example.com")
    _u, other_id, _d = _owner_and_analysis(client, email="demo4@example.com", filename="biasa.csv")
    past = now_epoch() - 10
    with SessionLocal() as db:
        db.execute(update(Analysis).where(Analysis.id.in_([demo_id, other_id])).values(expires_at=past))
        db.commit()
        retention_sweep(db)
    with SessionLocal() as db:
        ids = set(db.scalars(select(Analysis.id).where(Analysis.id.in_([demo_id, other_id]))).all())
    assert ids == {demo_id}


def test_retention_notice_skips_demo(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, sent_emails
) -> None:
    demo_id = _demo(client, monkeypatch, "demo7@example.com")
    _u, other_id, _d = _owner_and_analysis(client, email="demo8@example.com", filename="biasa.csv")
    soon = now_epoch() + 3 * 86400
    with SessionLocal() as db:
        db.execute(update(Analysis).where(Analysis.id.in_([demo_id, other_id])).values(expires_at=soon))
        db.commit()
        result = retention_sweep(db)
    assert result["notified"] == 1
    with SessionLocal() as db:
        demo_row = db.scalar(select(Analysis).where(Analysis.id == demo_id))
        other_row = db.scalar(select(Analysis).where(Analysis.id == other_id))
    assert demo_row.notice_sent_at is None
    assert other_row.notice_sent_at is not None


def test_public_pages_link_demo_only_when_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "demo_analysis_id", None)
    assert 'href="/demo"' not in client.get("/about").text
    assert 'href="/demo"' not in client.get("/pricing").text
    assert "/demo</loc>" not in client.get("/sitemap.xml").text

    _demo(client, monkeypatch, "demo5@example.com")
    assert 'href="/demo"' in client.get("/about").text
    assert 'href="/demo"' in client.get("/pricing").text
    assert "<loc>https://raschlab.idzharulhuda.com/demo</loc>" in client.get("/sitemap.xml").text


def test_demo_survives_a_stray_share_cookie(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _demo(client, monkeypatch, "demo6@example.com")
    client.cookies.set("raschlab_share", "anything")
    assert client.get("/demo").status_code == 200
    # Exact match only: a sibling path does not ride the demo exemption.
    assert client.get("/demo-admin").status_code == 404
    assert client.get("/datasets").status_code == 404
