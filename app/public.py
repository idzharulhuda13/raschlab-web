import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.templating import Jinja2Templates

from app.analysis import verified_demo_id
from app.config import settings
from app.db import SessionLocal
from app.ui import initials_for

router = APIRouter()
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["initials_for"] = initials_for

ROBOTS_TXT_CONTENT = """User-agent: *
Allow: /
Sitemap: https://raschlab.idzharulhuda.com/sitemap.xml
"""

SITEMAP_XML_CONTENT = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://raschlab.idzharulhuda.com/about</loc>
    <lastmod>2026-10-16</lastmod>
    <changefreq>monthly</changefreq>
  </url>
  <url>
    <loc>https://raschlab.idzharulhuda.com/pricing</loc>
    <lastmod>2026-10-16</lastmod>
    <changefreq>monthly</changefreq>
  </url>
  <url>
    <loc>https://raschlab.idzharulhuda.com/changelog</loc>
    <lastmod>2026-10-16</lastmod>
    <changefreq>monthly</changefreq>
  </url>
{demo}</urlset>
"""

SITEMAP_DEMO_ENTRY = """  <url>
    <loc>https://raschlab.idzharulhuda.com/demo</loc>
    <lastmod>2026-12-21</lastmod>
    <changefreq>monthly</changefreq>
  </url>
"""


def _demo_available() -> bool:
    """True when /demo would render. Never takes a public page down: a DB error just hides the link.

    The session opens only when the demo env pair is set, so these pages need no database otherwise.
    """
    if settings.demo_analysis_id is None or not settings.demo_user_email:
        return False
    try:
        with SessionLocal() as db:
            return verified_demo_id(db) is not None
    except Exception:
        logger.warning("demo link check failed; hiding the /demo link", exc_info=True)
        return False


@router.get("/about", response_class=HTMLResponse)
def get_about(request: Request):
    return templates.TemplateResponse(
        request=request, name="about.html", context={"demo_available": _demo_available()}
    )


@router.get("/pricing", response_class=HTMLResponse)
def get_pricing(request: Request):
    return templates.TemplateResponse(
        request=request, name="pricing.html", context={"demo_available": _demo_available()}
    )


@router.get("/changelog", response_class=HTMLResponse)
def get_changelog(request: Request):
    return templates.TemplateResponse(request=request, name="changelog.html", context={})


@router.get("/robots.txt", response_class=PlainTextResponse)
def get_robots():
    return PlainTextResponse(content=ROBOTS_TXT_CONTENT, media_type="text/plain")


@router.get("/sitemap.xml")
def get_sitemap():
    demo = SITEMAP_DEMO_ENTRY if _demo_available() else ""
    return Response(content=SITEMAP_XML_CONTENT.replace("{demo}", demo), media_type="application/xml")
