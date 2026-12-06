"""Local dashboard: FastAPI + Jinja2 + HTMX partials polled every `dashboard.poll_ms` (ARCHITECTURE §10).

One server shows every project in the machine-wide registry (`harness/registry.py`): `/` lists them, and
`/projects/<id>/...` holds the per-project pages. Each project's own `.harness/harness.db` is opened read-only per
request, so the server can be stopped and started at any time without affecting recording (NFR-5). Binds loopback
only (NFR-1).
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import config, db, registry
from . import queries

HERE = Path(__file__).resolve().parent
APP_ID = "cc-harness"
PID_NAME = "dashboard.pid"
PAGES = {"overview": "Board", "tasks": "Task list", "activity": "Activity", "analytics": "Models"}


def _local(ts: str | None) -> str:
    d = db.parse_ts(ts)
    return d.astimezone().strftime("%H:%M:%S") if d else "-"


def _when(ts: str | None) -> str:
    d = db.parse_ts(ts)
    if not d:
        return "-"
    d = d.astimezone()
    return d.strftime("%H:%M:%S") if d.date() == datetime.now().date() else d.strftime("%Y-%m-%d %H:%M")


def _reset(epoch: int | None) -> str:
    if not epoch:
        return "?"
    d = datetime.fromtimestamp(epoch)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%a %d/%m %H:%M")


def _report(text: str | None) -> Markup:
    """The worker's report (four `## ` sections) as light HTML: headings bold, other lines as paragraphs."""
    out = []
    for line in (text or "").splitlines():
        if line.startswith("<!--") or not line.strip():
            continue
        if line.startswith("## "):
            out.append(Markup('<div class="h">{}</div>').format(line[3:]))
        else:
            out.append(Markup("<p>{}</p>").format(line))
    return Markup("").join(out)


def _pct(v: Any) -> str:
    return "-" if v is None else f"{v:.0f}%"


def create_app(cfg: dict[str, Any] | None = None) -> FastAPI:
    """`cfg` holds the server settings (poll interval, registry busy timeout); each project page uses its own."""
    app = FastAPI(title="Claude Code Harness", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["local"] = _local
    templates.env.filters["when"] = _when
    templates.env.filters["pct"] = _pct
    templates.env.filters["reset"] = _reset
    templates.env.filters["report"] = _report
    templates.env.globals["pages"] = PAGES
    # cache-busting: the browser must not keep an old stylesheet after an upgrade
    templates.env.globals["asset_v"] = int(max(f.stat().st_mtime for f in (HERE / "static").iterdir()))
    server_cfg = cfg if cfg is not None else config.defaults()

    def project(pid: int) -> tuple[dict[str, Any], Path]:
        p = registry.get(pid, server_cfg)
        if p is None:
            raise HTTPException(404, f"unknown project {pid}")
        return p, Path(p["root"])

    def project_cfg(root: Path) -> dict[str, Any]:
        try:
            return config.load(root)
        except config.ConfigError as e:
            raise HTTPException(500, f"{root}: harness.toml error: {e}") from e

    def page(request: Request, name: str, partial: str, title: str, proj: dict[str, Any] | None = None) -> HTMLResponse:
        return templates.TemplateResponse(request, "base.html", {
            "page": name, "partial": partial, "title": title, "poll_ms": server_cfg["dashboard"]["poll_ms"],
            "project": proj, "base": f"/projects/{proj['id']}" if proj else ""})

    def partial(request: Request, template: str, ctx: dict[str, Any]) -> HTMLResponse:
        return templates.TemplateResponse(request, template, {**ctx, "now": datetime.now().strftime("%H:%M:%S")})

    def with_conn(root: Path, cfg: dict[str, Any], fn: Any) -> Any:
        conn = db.connect_ro(root, cfg)
        if conn is None:
            return None
        try:
            return fn(conn)
        finally:
            conn.close()

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse({"app": APP_ID})

    # ------------------------------------------------------------ all projects

    @app.get("/", response_class=HTMLResponse)
    def projects_page(request: Request) -> HTMLResponse:
        return page(request, "projects", "/p/projects", "Projects")

    @app.get("/p/projects", response_class=HTMLResponse)
    def p_projects(request: Request) -> HTMLResponse:
        items = []
        usage: dict[str, Any] | None = None
        for p in registry.projects(server_cfg):
            root = Path(p["root"])
            item: dict[str, Any] = {**p, "summary": None, "problem": None}
            if not root.is_dir():
                item["problem"] = "folder not found"
            else:
                try:
                    pcfg = config.load(root)
                    item["summary"] = with_conn(root, pcfg, lambda c, pc=pcfg: queries.project_summary(c, pc))
                    u = with_conn(root, pcfg, queries.latest_usage)
                    if u and (usage is None or u["ts"] > usage["ts"]):
                        usage = u
                    if item["summary"] is None:
                        item["problem"] = "no harness database yet"
                except config.ConfigError as e:
                    item["problem"] = f"harness.toml error: {e}"
            items.append(item)
        order = {"running": 0, "awaiting approval": 1, "active": 2, "idle": 3, "done": 4}
        items.sort(key=lambda i: (i["summary"] or {}).get("last_event") or i["last_seen_at"] or "", reverse=True)
        items.sort(key=lambda i: order.get(i["summary"]["state"], 5) if i["summary"] else 6)  # stable
        return partial(request, "p_projects.html", {"items": items, "usage": usage})

    # ------------------------------------------------------------ one project

    @app.get("/projects/{pid}", response_class=HTMLResponse)
    def overview_page(request: Request, pid: int) -> HTMLResponse:
        p, _ = project(pid)
        return page(request, "overview", f"/projects/{pid}/p/overview", "Board", p)

    @app.get("/projects/{pid}/tasks", response_class=HTMLResponse)
    def tasks_page(request: Request, pid: int) -> HTMLResponse:
        p, _ = project(pid)
        return page(request, "tasks", f"/projects/{pid}/p/tasks", "Tasks", p)

    @app.get("/projects/{pid}/tasks/{task_id}", response_class=HTMLResponse)
    def task_page(request: Request, pid: int, task_id: str) -> HTMLResponse:
        p, _ = project(pid)
        return page(request, "tasks", f"/projects/{pid}/p/tasks/{task_id}", task_id, p)

    @app.get("/projects/{pid}/activity", response_class=HTMLResponse)
    def activity_page(request: Request, pid: int) -> HTMLResponse:
        p, _ = project(pid)
        return page(request, "activity", f"/projects/{pid}/p/activity", "Activity", p)

    @app.get("/projects/{pid}/analytics", response_class=HTMLResponse)
    def analytics_page(request: Request, pid: int) -> HTMLResponse:
        p, _ = project(pid)
        return page(request, "analytics", f"/projects/{pid}/p/analytics", "Models", p)

    @app.get("/projects/{pid}/p/overview", response_class=HTMLResponse)
    def p_overview(request: Request, pid: int) -> HTMLResponse:
        _, root = project(pid)
        cfg = project_cfg(root)
        data = with_conn(root, cfg, lambda c: queries.board(c, cfg))
        return partial(request, "p_overview.html", {"d": data, "cfg": cfg, "base": f"/projects/{pid}"})

    @app.get("/projects/{pid}/p/tasks", response_class=HTMLResponse)
    def p_tasks(request: Request, pid: int) -> HTMLResponse:
        _, root = project(pid)
        cfg = project_cfg(root)
        return partial(request, "p_tasks.html", {"d": with_conn(root, cfg, lambda c: queries.tasks(c, cfg)),
                                                 "base": f"/projects/{pid}"})

    @app.get("/projects/{pid}/p/tasks/{task_id}", response_class=HTMLResponse)
    def p_task(request: Request, pid: int, task_id: str) -> HTMLResponse:
        _, root = project(pid)
        cfg = project_cfg(root)
        d = with_conn(root, cfg, lambda c: queries.task_page(c, cfg, task_id, root))
        if d is None:
            raise HTTPException(404, f"unknown task {task_id}")
        return partial(request, "p_task.html", {"d": d, "base": f"/projects/{pid}"})

    @app.get("/projects/{pid}/p/activity", response_class=HTMLResponse)
    def p_activity(request: Request, pid: int) -> HTMLResponse:
        _, root = project(pid)
        cfg = project_cfg(root)
        return partial(request, "p_activity.html", {"events": with_conn(root, cfg, lambda c: queries.timeline(c, cfg)) or [],
                                                    "base": f"/projects/{pid}"})

    @app.get("/projects/{pid}/p/analytics", response_class=HTMLResponse)
    def p_analytics(request: Request, pid: int) -> HTMLResponse:
        _, root = project(pid)
        cfg = project_cfg(root)
        return partial(request, "p_analytics.html", {"d": with_conn(root, cfg, lambda c: queries.analytics(c, cfg)),
                                                     "base": f"/projects/{pid}"})

    return app


def url(cfg: dict[str, Any], pid: int | None = None) -> str:
    base = f"http://{cfg['dashboard']['host']}:{cfg['dashboard']['port']}"
    return f"{base}/projects/{pid}" if pid is not None else f"{base}/"


def serve(cfg: dict[str, Any], port: int | None = None) -> None:
    import uvicorn

    host = cfg["dashboard"]["host"]
    port = port or cfg["dashboard"]["port"]
    print(f"Harness dashboard: http://{host}:{port}  (all projects in {registry.path()})")
    pid_file = registry.app_dir() / PID_NAME
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    try:
        uvicorn.run(create_app(cfg), host=host, port=port, log_level="warning")
    finally:
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pid_file.unlink()
