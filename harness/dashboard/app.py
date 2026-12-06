"""Local dashboard: FastAPI + Jinja2 + HTMX partials polled every `dashboard.poll_ms` (ARCHITECTURE §10).

Binds loopback only (NFR-1). Opens the database read-only per request, so it can be stopped and started at any
time without affecting recording (NFR-5).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import config, db
from ..status import fmt_reset
from . import queries

HERE = Path(__file__).resolve().parent
PAGES = {"overview": "Overview", "tasks": "Tasks", "activity": "Activity", "analytics": "Analytics"}


def _local(ts: str | None) -> str:
    d = db.parse_ts(ts)
    return d.astimezone().strftime("%H:%M:%S") if d else "-"


def _pct(v: Any) -> str:
    return "-" if v is None else f"{v:.0f}%"


def create_app(root: Path, cfg: dict[str, Any] | None = None) -> FastAPI:
    app = FastAPI(title="Claude Code Harness", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["local"] = _local
    templates.env.filters["pct"] = _pct
    templates.env.filters["reset"] = fmt_reset
    templates.env.globals["pages"] = PAGES

    def conf() -> dict[str, Any]:
        return cfg if cfg is not None else config.load(root)

    def page(request: Request, name: str, partial: str, title: str) -> HTMLResponse:
        return templates.TemplateResponse(request, "base.html", {
            "page": name, "partial": partial, "title": title, "poll_ms": conf()["dashboard"]["poll_ms"],
            "root": str(root)})

    def partial(request: Request, template: str, ctx: dict[str, Any]) -> HTMLResponse:
        return templates.TemplateResponse(request, template, {**ctx, "now": datetime.now().strftime("%H:%M:%S")})

    def with_conn(fn: Any) -> Any:
        conn = db.connect_ro(root, conf())
        if conn is None:
            return None
        try:
            return fn(conn)
        finally:
            conn.close()

    @app.get("/", response_class=HTMLResponse)
    def overview_page(request: Request) -> HTMLResponse:
        return page(request, "overview", "/p/overview", "Overview")

    @app.get("/tasks", response_class=HTMLResponse)
    def tasks_page(request: Request) -> HTMLResponse:
        return page(request, "tasks", "/p/tasks", "Tasks")

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, task_id: str) -> HTMLResponse:
        return page(request, "tasks", f"/p/tasks/{task_id}", task_id)

    @app.get("/activity", response_class=HTMLResponse)
    def activity_page(request: Request) -> HTMLResponse:
        return page(request, "activity", "/p/activity", "Activity")

    @app.get("/analytics", response_class=HTMLResponse)
    def analytics_page(request: Request) -> HTMLResponse:
        return page(request, "analytics", "/p/analytics", "Analytics")

    @app.get("/p/overview", response_class=HTMLResponse)
    def p_overview(request: Request) -> HTMLResponse:
        data = with_conn(lambda c: queries.overview(c, conf()))
        return partial(request, "p_overview.html", {"d": data, "cfg": conf()})

    @app.get("/p/tasks", response_class=HTMLResponse)
    def p_tasks(request: Request) -> HTMLResponse:
        return partial(request, "p_tasks.html", {"d": with_conn(lambda c: queries.tasks(c, conf()))})

    @app.get("/p/tasks/{task_id}", response_class=HTMLResponse)
    def p_task(request: Request, task_id: str) -> HTMLResponse:
        d = with_conn(lambda c: queries.task_detail(c, conf(), task_id))
        if d is None:
            raise HTTPException(404, f"unknown task {task_id}")
        return partial(request, "p_task.html", {"d": d})

    @app.get("/p/activity", response_class=HTMLResponse)
    def p_activity(request: Request) -> HTMLResponse:
        return partial(request, "p_activity.html", {"events": with_conn(lambda c: queries.activity(c, conf())) or []})

    @app.get("/p/analytics", response_class=HTMLResponse)
    def p_analytics(request: Request) -> HTMLResponse:
        return partial(request, "p_analytics.html", {"d": with_conn(lambda c: queries.analytics(c, conf()))})

    return app


def serve(root: Path, cfg: dict[str, Any], port: int | None = None) -> None:
    import uvicorn

    host = cfg["dashboard"]["host"]
    port = port or cfg["dashboard"]["port"]
    print(f"Harness dashboard: http://{host}:{port}  (project {root})")
    uvicorn.run(create_app(root), host=host, port=port, log_level="warning")
