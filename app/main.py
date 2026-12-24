import logging
import os
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import DataError

from app.config import settings
from app.db import check_db
from app.auth import router as auth_router
from app.ingest import router as ingest_router
from app.analyze import router as analyze_router
from app.explore import router as explore_router
from app.export import router as export_router
from app.share import PAGE_NOT_FOUND_MSG, router as share_router, share_guard
from app.summary_pdf import router as summary_router
from app.public import router as public_router
from app.ui import initials_for

logger = logging.getLogger(__name__)

APP_VERSION = "0.1.0"


class App(FastAPI):
    @property
    def routes(self):
        return [
            route
            for r in self.router.routes
            for route in (r.original_router.routes if hasattr(r, "original_router") else [r])
        ]


app = App(
    title="RaschLab",
    docs_url="/docs" if settings.app_env.lower() == "dev" else None,
    redoc_url="/redoc" if settings.app_env.lower() == "dev" else None,
    openapi_url="/openapi.json" if settings.app_env.lower() == "dev" else None,
    dependencies=[Depends(share_guard)],
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR = BASE_DIR / "templates"
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["initials_for"] = initials_for

app.include_router(auth_router)
app.include_router(ingest_router)
app.include_router(analyze_router)
app.include_router(explore_router)
app.include_router(export_router)
app.include_router(summary_router)
app.include_router(share_router)
app.include_router(public_router)


@app.exception_handler(DataError)
async def number_out_of_range(request: Request, exc: DataError):
    """An id in the address too large for the column (/analyses/99999999999) names no page."""
    if getattr(exc.orig, "sqlstate", None) != "22003":
        raise exc
    logger.warning("number out of range on %s", request.url.path, exc_info=exc)
    return await http_exception_handler(request, HTTPException(status_code=404, detail=PAGE_NOT_FOUND_MSG))


@app.get("/", response_class=HTMLResponse)
def read_root(request: Request):
    if not settings.gate_open:
        return templates.TemplateResponse(request=request, name="gate.html", status_code=200)
    return RedirectResponse(url="/register", status_code=307)


@app.get("/health")
def health():
    git_commit = os.getenv("GIT_COMMIT")
    commit = git_commit[:7] if git_commit else "dev"
    return {
        "status": "ok",
        "version": APP_VERSION,
        "commit": commit,
    }


@app.get("/health/db")
def health_db():
    return {"db": check_db()}
