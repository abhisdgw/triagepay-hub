from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.db import init_db
from app.gateway.router import router as gateway_router
from app.routes.audit import router as audit_router
from app.routes.domains import router as domains_router
from app.routes.settings import router as settings_router
from app.routes.storefront import router as storefront_router
from app.routes.triage import router as triage_router

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db(seed=True)
    yield


app = FastAPI(
    title="TriagePay Hub",
    description="AI-first configurable multi-domain triage agent, public SaaS website & storefront, and built-in sandbox payment gateway.",
    version="2.0.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(storefront_router)
app.include_router(settings_router)
app.include_router(domains_router)
app.include_router(triage_router)
app.include_router(audit_router)
app.include_router(gateway_router)


@app.get("/", response_class=HTMLResponse)
def website_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "site.html").read_text(encoding="utf-8"))


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/app")
def app_redirect() -> RedirectResponse:
    return RedirectResponse(url="/dashboard", status_code=302)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
