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


@pytest.mark.parametrize("view", ["wright", "butir", "partisipan", "ringkasan", "opsi"])
def test_demo_views_stay_redacted_and_noindex(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, view: str
) -> None:
    _demo(client, monkeypatch, f"demo-{view}@example.com")
    r = client.get(f"/demo?view={view}")
    assert r.status_code == 200, (view, r.status_code)
    assert "SENTINEL" not in r.text, view
    assert '<meta name="robots" content="noindex">' in r.text, view
    assert "/s/" not in r.text, view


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
