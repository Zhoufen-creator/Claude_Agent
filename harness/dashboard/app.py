"""Local dashboard: FastAPI + Jinja2 + HTMX partials polled every `dashboard.poll_ms` (ARCHITECTURE §10).

One server shows every project in the machine-wide registry (`harness/registry.py`): `/` lists them, and
`/projects/<id>/...` holds the per-project pages. Each project's own `.harness/harness.db` is opened read-only per
request, so the server can be stopped and started at any time without affecting recording (NFR-5). Binds loopback
only (NFR-1).
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import config, db, finish, owner, pin, registry
from . import approval, ending, moves, queries, settings, stage, stickers, summary, terminal

HERE = Path(__file__).resolve().parent
APP_ID = "cc-harness"
PID_NAME = "dashboard.pid"
PAGES = {"overview": "Board", "terminal": "Terminal", "approval": "Approval", "tasks": "Task list", "activity": "Activity",
         "analytics": "Models"}


def _local(ts: str | None) -> str:
    d = db.parse_ts(ts)
    return d.astimezone().strftime("%H:%M:%S") if d else "-"


def _when(ts: str | None) -> str:
    d = db.parse_ts(ts)
    if not d:
        return "-"
    d = d.astimezone()
    return d.strftime("%H:%M:%S") if d.date() == datetime.now().date() else d.strftime("%Y-%m-%d %H:%M")


def _clock(ts: str | None) -> str:
    d = db.parse_ts(ts)
    return d.astimezone().strftime("%H:%M") if d else "-"


def _days(events: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """The timeline (already newest first) cut into days."""
    return [(day, list(items)) for day, items in groupby(events, key=lambda e: str(e["day"]))]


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


def _ticks(text: str | None) -> Markup:
    """Summary text: `path` and `command` spans in backticks become <code> (everything else escaped)."""
    parts = (text or "").split("`")
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1 and i < len(parts) - 1:
            out.append(Markup("<code>{}</code>").format(part))
        else:
            out.append(Markup("{}").format(part if i % 2 == 0 else "`" + part))
    return Markup("").join(out)


def _pct(v: Any) -> str:
    return "-" if v is None else f"{v:.0f}%"


def create_app(cfg: dict[str, Any] | None = None, terminals: terminal.Terminals | None = None) -> FastAPI:
    """`cfg` holds the server settings (poll interval, registry busy timeout); each project page uses its own."""
    shells = terminals if terminals is not None else terminal.Terminals()
    app = FastAPI(title="Claude Code Harness", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["local"] = _local
    templates.env.filters["when"] = _when
    templates.env.filters["clock"] = _clock
    templates.env.filters["days"] = _days
    templates.env.filters["pct"] = _pct
    templates.env.filters["reset"] = _reset
    templates.env.filters["report"] = _report
    templates.env.filters["ticks"] = _ticks
    templates.env.globals["dict"] = dict
    templates.env.globals["pages"] = PAGES
    templates.env.globals["jobs"] = queries.JOB
    templates.env.globals["board_moves"] = moves.allowed_moves()
    templates.env.globals["stickers"] = stickers.groups
    templates.env.globals["stage"] = stage.pictures
    # cache-busting: the browser must not keep an old stylesheet after an upgrade
    templates.env.globals["asset_v"] = int(max(f.stat().st_mtime for f in (HERE / "static").iterdir()))
    server_cfg = cfg if cfg is not None else config.defaults()
    tokens = approval.Tokens(server_cfg["dashboard"]["page_token_ttl_s"])
    # sessions live in this app instance only: a dashboard restart logs the owner out (D-125 revised)
    sessions = approval.Sessions(server_cfg["plan"]["session_idle_s"], server_cfg["plan"]["session_max_s"])
    endings = ending.Endings()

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

    def account_usage() -> dict[str, Any] | None:
        """The newest usage reading of any registered project. Usage is per account, and only the project whose Claude
        Code ran last has a fresh reading. Local databases only: no Claude or MCP call, so no tokens."""
        newest: dict[str, Any] | None = None
        for p in registry.projects(server_cfg):
            try:
                u = with_conn(Path(p["root"]), server_cfg, queries.latest_usage)
            except (sqlite3.Error, OSError):  # one broken project must not hide the others' reading
                continue
            if u and (newest is None or u["ts"] > newest["ts"]):
                newest = u
        return queries.usage_view(newest)

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        return JSONResponse({"app": APP_ID})

    @app.get("/terminals")
    def terminals_open() -> JSONResponse:
        """How many shells this server runs: `harness dashboard --down` would end them."""
        return JSONResponse({"open": shells.count()})

    def picture(f: Path | None) -> FileResponse:
        if f is None:
            raise HTTPException(404, "no such picture")
        return FileResponse(f, media_type=stickers.media_type(f), headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/stickers/{name}")
    def sticker(name: str) -> FileResponse:
        """A picture from the owner's sticker folder (see `stickers`)."""
        return picture(stickers.files().get(name))

    @app.get("/scene/{name}")
    def scene_picture(name: str) -> FileResponse:
        """A picture from the owner's scene folder (see `stage`)."""
        return picture(stage.files().get(name))

    # ------------------------------------------------------------ all projects

    @app.get("/", response_class=HTMLResponse)
    def projects_page(request: Request) -> HTMLResponse:
        return page(request, "projects", "/p/projects", "Projects")

    def project_items() -> list[dict[str, Any]]:
        items = []
        for p in registry.projects(server_cfg):
            root = Path(p["root"])
            item: dict[str, Any] = {**p, "summary": None, "problem": None}
            if not root.is_dir():
                item["problem"] = "folder not found"
            else:
                try:
                    pcfg = config.load(root)
                    item["summary"] = with_conn(root, pcfg, lambda c, pc=pcfg: queries.project_summary(c, pc))
                    if item["summary"] is None:
                        item["problem"] = "no harness database yet"
                except config.ConfigError as e:
                    item["problem"] = f"harness.toml error: {e}"
            items.append(item)
        order = ("running", "awaiting approval", "ready to merge", "active", "idle", "done")
        items.sort(key=lambda i: (i["summary"] or {}).get("last_event") or i["last_seen_at"] or "", reverse=True)
        items.sort(key=lambda i: order.index(i["summary"]["state"]) if i["summary"] else len(order))  # stable
        return items

    @app.get("/p/projects", response_class=HTMLResponse)
    def p_projects(request: Request) -> HTMLResponse:
        return partial(request, "p_projects.html", {"items": project_items(), "usage": account_usage()})

    @app.get("/p/scene")
    def scene_all() -> JSONResponse:
        """What the stage on the all-projects page shows."""
        return JSONResponse(stage.of_all(project_items()))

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

    def form_data(body: bytes) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

    def session_of(request: Request) -> str | None:
        """The caller's session token if it is valid (and restart its idle timer), else None."""
        token = request.cookies.get(approval.COOKIE)
        return token if sessions.touch(token) else None

    def refuse_request(request: Request) -> Response | None:
        problem = approval.request_problem(request.headers.get("host"), request.headers.get("origin"),
                                           server_cfg["dashboard"]["port"])
        return Response(f"refused: {problem}", status_code=403, media_type="text/plain") if problem else None

    def login_view(request: Request, next_path: str, message: str | None = None, status_code: int = 200,
                   proj: dict[str, Any] | None = None, page: str = "approval") -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {
            "page": page if proj else "", "title": "Log in", "project": proj,
            "base": f"/projects/{proj['id']}" if proj else "", "next": next_path, "message": message,
            "has_pin": pin.exists(), "locked_until": pin.locked_until()}, status_code=status_code)

    def approval_view(request: Request, pid: int, message: str | None = None, ok: bool = False,
                      status_code: int = 200) -> HTMLResponse:
        p, root = project(pid)
        cfg = project_cfg(root)
        prop = with_conn(root, cfg, approval.proposal)
        enabled = bool(cfg["plan"].get("dashboard_approval"))
        has_pin = pin.exists()
        session = session_of(request)
        if prop and enabled and has_pin and session is None:
            return login_view(request, f"/projects/{pid}/approval", message or "Log in with the owner PIN to approve "
                              "or reject plans.", status_code, p)
        token = tokens.issue(session, pid, prop["plan_id"], prop["revision"]) if prop and enabled and session else None
        owner_st = with_conn(root, cfg, lambda c: queries.owner_state(c, cfg)) or {}
        return templates.TemplateResponse(request, "approval.html", {
            "page": "approval", "title": "Approval", "project": p, "base": f"/projects/{pid}", "d": prop,
            "enabled": enabled, "has_pin": has_pin, "token": token, "message": message, "ok": ok,
            "logged_in": session is not None, "owner": owner_st, "cfg": cfg}, status_code=status_code)

    def inbox_view(request: Request, pid: int, message: str | None = None, ok: bool = False,
                   status_code: int = 200) -> HTMLResponse:
        p, root = project(pid)
        cfg = project_cfg(root)
        session = session_of(request)
        try:
            box = with_conn(root, cfg, lambda c: owner.inbox(c, cfg["dashboard"]["owner_rows"]))
        except sqlite3.OperationalError:  # database from before schema 3: no owner_messages yet
            box = None
        box = box or {"open": [], "answered": []}
        if session:
            for q in box["open"]:
                q["token"] = tokens.issue(session, pid, approval.INBOX, q["id"])
        owner_st = with_conn(root, cfg, lambda c: queries.owner_state(c, cfg)) or {}
        return templates.TemplateResponse(request, "inbox.html", {
            "page": "inbox", "title": "Inbox", "project": p, "base": f"/projects/{pid}", "box": box,
            "logged_in": session is not None, "has_pin": pin.exists(), "message": message, "ok": ok,
            "owner": owner_st, "cfg": cfg}, status_code=status_code)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/") -> HTMLResponse:  # noqa: A002 (query parameter name)
        target = approval.safe_next(next)
        if session_of(request):
            return HTMLResponse(status_code=303, headers={"Location": target})
        return login_view(request, target)

    @app.post("/login", response_class=HTMLResponse)
    async def login_post(request: Request) -> Response:
        refused = refuse_request(request)
        if refused:
            return refused
        form = form_data(await request.body())
        target = approval.safe_next(form.get("next"))
        m = re.match(r"^/projects/(\d+)(/|$)", target)
        hit = registry.get(int(m.group(1)), server_cfg) if m else None
        # wrong-PIN alerts go to the project the login came from, else to every registered project
        alert_to = [hit] if hit else registry.projects(server_cfg)
        alert_dbs = []
        for it in alert_to:
            try:
                alert_dbs.append((Path(it["root"]), config.load(Path(it["root"]))))
            except config.ConfigError:
                continue
        ok, msg = approval.login(form.get("pin", ""), server_cfg, alert_dbs)
        if not ok:
            return login_view(request, target, msg, 403)
        resp = Response(status_code=303, headers={"Location": target})
        resp.headers["set-cookie"] = approval.cookie_header(sessions.create())
        return resp

    @app.get("/logout")
    def logout(request: Request) -> Response:
        sessions.end(request.cookies.get(approval.COOKIE))
        resp = Response(status_code=303, headers={"Location": "/login"})
        resp.headers["set-cookie"] = approval.clear_cookie_header()
        return resp

    @app.get("/projects/{pid}/approval", response_class=HTMLResponse)
    def approval_page(request: Request, pid: int) -> HTMLResponse:
        return approval_view(request, pid)

    @app.post("/projects/{pid}/approval", response_class=HTMLResponse)
    async def approval_post(request: Request, pid: int) -> Response:
        _, root = project(pid)
        refused = refuse_request(request)
        if refused:
            return refused
        session = session_of(request)
        if session is None:
            return approval_view(request, pid, "Your session ended or you are not logged in: log in again.", False, 403)
        form = form_data(await request.body())
        issued = tokens.take(form.get("token", ""), session, pid)
        if issued is None or issued[0] == approval.INBOX:
            return Response("refused: missing, used or expired page token; reload the approval page",
                            status_code=403, media_type="text/plain")
        cfg = project_cfg(root)
        ok, msg = approval.decide(root, cfg, plan_id=issued[0], revision=issued[1], form=form)
        return approval_view(request, pid, msg, ok, 200 if ok else 403)

    @app.get("/projects/{pid}/terminal", response_class=HTMLResponse)
    def terminal_page(request: Request, pid: int) -> HTMLResponse:
        p, root = project(pid)
        cfg = project_cfg(root)
        base = f"/projects/{pid}"
        off = None if cfg["terminal"]["enabled"] else "The terminal is off for this project (terminal.enabled = false)."
        off = off or terminal.unavailable()
        if not off and session_of(request) is None:
            return login_view(request, f"{base}/terminal", "Log in with the owner PIN to use the terminal.", 200, p,
                              "terminal")
        return templates.TemplateResponse(request, "terminal.html", {
            "page": "terminal", "title": "Terminal", "project": p, "base": base, "off": off,
            "start_command": cfg["terminal"]["start_command"], "close_login": terminal.CLOSE_LOGIN,
            "build": sys.getwindowsversion().build if sys.platform == "win32" else 0})

    @app.websocket("/projects/{pid}/terminal/ws")
    async def terminal_ws(ws: WebSocket, pid: int) -> None:
        """The shell's input and output (see `terminal`). Refused before the handshake unless it comes from the
        dashboard's own page; without a valid owner session it is closed before anything is sent."""
        p = registry.get(pid, server_cfg)
        if p is None or approval.request_problem(ws.headers.get("host"), ws.headers.get("origin"),
                                                 server_cfg["dashboard"]["port"]):
            await ws.close()
            return
        token = ws.cookies.get(approval.COOKIE)
        await ws.accept()
        if not sessions.touch(token):
            await ws.close(terminal.CLOSE_LOGIN)
            return
        root = Path(p["root"])
        try:
            cfg = config.load(root)
        except config.ConfigError:
            cfg = None
        if cfg is None or not cfg["terminal"]["enabled"]:
            await ws.close()
            return
        await terminal.serve(ws, shells, pid, root, cfg,
                             lambda used: sessions.touch(token) if used else sessions.valid(token))

    @app.post("/projects/{pid}/usage/allow")
    def usage_allow(request: Request, pid: int) -> JSONResponse:
        """Go on past the usage limits reached now until they reset (owner session, same origin)."""
        _, root = project(pid)
        refused = refuse_request(request)
        if refused:
            return JSONResponse({"ok": False, "message": bytes(refused.body).decode()}, status_code=403)
        if session_of(request) is None:
            return JSONResponse({"ok": False, "login": f"/login?next=/projects/{pid}",
                                 "message": "Log in with the owner PIN to go past a usage limit."}, status_code=401)
        if not (request.headers.get("content-type") or "").startswith("application/json"):
            return JSONResponse({"ok": False, "message": "expected a JSON request"}, status_code=415)
        cfg = project_cfg(root)
        if not db.db_path(root).exists():
            return JSONResponse({"ok": False, "message": "this project has no harness database yet"}, status_code=409)
        conn = db.connect(root, cfg)
        try:
            ok, msg = owner.allow_usage(conn, cfg)
        finally:
            conn.close()
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)

    @app.post("/projects/{pid}/plan")
    async def plan_end(request: Request, pid: int) -> JSONResponse:
        """Merge or leave a finished plan, or run its final checks again (owner session, same origin)."""
        _, root = project(pid)
        refused = refuse_request(request)
        if refused:
            return JSONResponse({"ok": False, "message": bytes(refused.body).decode()}, status_code=403)
        if session_of(request) is None:
            return JSONResponse({"ok": False, "login": f"/login?next=/projects/{pid}",
                                 "message": "Log in with the owner PIN to merge or leave a plan."}, status_code=401)
        if not (request.headers.get("content-type") or "").startswith("application/json"):
            return JSONResponse({"ok": False, "message": "expected a JSON request"}, status_code=415)
        try:
            body = await request.json()
            action, plan_id = str(body["action"]), str(body["plan_id"])
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"ok": False, "message": "give action and plan_id"}, status_code=400)
        ok, msg = await run_in_threadpool(endings.act, pid, root, project_cfg(root), action, plan_id)
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)

    @app.get("/projects/{pid}/inbox", response_class=HTMLResponse)
    def inbox_page(request: Request, pid: int) -> HTMLResponse:
        return inbox_view(request, pid)

    @app.post("/projects/{pid}/inbox", response_class=HTMLResponse)
    async def inbox_post(request: Request, pid: int) -> Response:
        _, root = project(pid)
        refused = refuse_request(request)
        if refused:
            return refused
        session = session_of(request)
        if session is None:
            return inbox_view(request, pid, "Your session ended or you are not logged in: log in again.", False, 403)
        form = form_data(await request.body())
        issued = tokens.take(form.get("token", ""), session, pid)
        if issued is None or issued[0] != approval.INBOX:
            return Response("refused: missing, used or expired page token; reload the inbox page",
                            status_code=403, media_type="text/plain")
        cfg = project_cfg(root)
        text = form.get("option") or form.get("answer", "")
        ok, msg = approval.answer(root, cfg, issued[1], text)
        return inbox_view(request, pid, msg, ok, 200 if ok else 403)

    @app.get("/projects/{pid}/p/overview", response_class=HTMLResponse)
    def p_overview(request: Request, pid: int) -> HTMLResponse:
        _, root = project(pid)
        cfg = project_cfg(root)
        job = endings.state(pid)  # before the data: a merge that ends in between must not show what it had half done
        data = with_conn(root, cfg, lambda c: {**queries.board(c, cfg), "finish": finish.view(c, root, cfg),
                                               "closed": finish.closed(c)})
        return partial(request, "p_overview.html", {"d": data, "cfg": cfg, "base": f"/projects/{pid}",
                                                    "ending": job,
                                                    "usage": account_usage()})

    @app.get("/projects/{pid}/p/scene")
    def scene_project(pid: int) -> JSONResponse:
        """What the stage on this project's pages shows."""
        _, root = project(pid)
        cfg = project_cfg(root)
        return JSONResponse(stage.of_project(with_conn(root, cfg, lambda c: queries.board(c, cfg)), f"/projects/{pid}"))

    @app.get("/projects/{pid}/settings", response_class=HTMLResponse)
    def settings_page(request: Request, pid: int) -> HTMLResponse:
        """The project's harness.toml as a form and as a file (owner session). Opens a broken file too."""
        p, root = project(pid)
        base = f"/projects/{pid}"
        if session_of(request) is None:
            return login_view(request, f"{base}/settings", "Log in with the owner PIN to change settings.", 200, p, "settings")
        try:
            d = settings.view(root)
        except (settings.Refused, OSError) as e:
            raise HTTPException(404, str(e)) from e
        return templates.TemplateResponse(request, "settings.html", {
            "page": "settings", "title": "Settings", "project": p, "base": base, "d": d, "groups": settings.GROUPS})

    @app.post("/projects/{pid}/settings")
    async def settings_save(request: Request, pid: int) -> JSONResponse:
        """Save harness.toml (owner session, same origin); every refusal leaves the file as it was."""
        _, root = project(pid)
        refused = refuse_request(request)
        if refused:
            return JSONResponse({"ok": False, "message": bytes(refused.body).decode()}, status_code=403)
        if session_of(request) is None:
            return JSONResponse({"ok": False, "login": f"/login?next=/projects/{pid}/settings",
                                 "message": "Log in with the owner PIN to change settings."}, status_code=401)
        if not (request.headers.get("content-type") or "").startswith("application/json"):
            return JSONResponse({"ok": False, "message": "expected a JSON request"}, status_code=415)
        try:
            body = await request.json()
        except ValueError:
            body = None
        try:
            cfg = config.load(root)
        except config.ConfigError:  # the owner is repairing the file
            cfg = server_cfg
        try:
            out = settings.save(root, cfg, body)
        except settings.Refused as e:
            return JSONResponse({"ok": False, "message": str(e)}, status_code=e.status_code)
        return JSONResponse({"ok": True, "message": out["message"], "sha": out["sha"]})

    @app.post("/projects/{pid}/remove")
    async def project_remove(request: Request, pid: int) -> JSONResponse:
        """Take a project off the list (owner session, same origin). Its folder and database are not touched."""
        p = registry.get(pid, server_cfg)
        refused = refuse_request(request)
        if refused:
            return JSONResponse({"ok": False, "message": bytes(refused.body).decode()}, status_code=403)
        if session_of(request) is None:
            return JSONResponse({"ok": False, "login": "/login?next=/",
                                 "message": "Log in with the owner PIN to remove projects."}, status_code=401)
        if not (request.headers.get("content-type") or "").startswith("application/json"):
            return JSONResponse({"ok": False, "message": "expected a JSON request"}, status_code=415)
        if shells.get(pid) is not None:
            return JSONResponse({"ok": False, "message": "Its terminal is still open: close it on the project's "
                                                         "Terminal page first"}, status_code=409)
        if p is None or not registry.remove(pid, server_cfg):
            return JSONResponse({"ok": False, "message": f"unknown project {pid}"}, status_code=404)
        return JSONResponse({"ok": True, "message": f"Removed {p['name']} from the list"})

    @app.post("/projects/{pid}/rename")
    async def project_rename(request: Request, pid: int) -> JSONResponse:
        """Rename a project on the list (owner session, same origin). Only the shown name changes."""
        p = registry.get(pid, server_cfg)
        refused = refuse_request(request)
        if refused:
            return JSONResponse({"ok": False, "message": bytes(refused.body).decode()}, status_code=403)
        if session_of(request) is None:
            return JSONResponse({"ok": False, "login": "/login?next=/",
                                 "message": "Log in with the owner PIN to rename projects."}, status_code=401)
        if not (request.headers.get("content-type") or "").startswith("application/json"):
            return JSONResponse({"ok": False, "message": "expected a JSON request"}, status_code=415)
        try:
            body = await request.json()
        except ValueError:
            body = None
        name = " ".join(str(body.get("name", "")).split()) if isinstance(body, dict) else ""
        limit = server_cfg["dashboard"]["project_name_max_chars"]
        if not name:
            return JSONResponse({"ok": False, "message": "give a name"}, status_code=400)
        if len(name) > limit:
            return JSONResponse({"ok": False, "message": f"the name has {len(name)} characters; the limit is {limit}"
                                                        " (dashboard.project_name_max_chars)"}, status_code=400)
        if p is None or not registry.rename(pid, name, server_cfg):
            return JSONResponse({"ok": False, "message": f"unknown project {pid}"}, status_code=404)
        return JSONResponse({"ok": True, "name": name, "message": f"Renamed {p['name']} to {name}"})

    @app.get("/projects/{pid}/p/badges")
    def p_badges(pid: int) -> JSONResponse:
        """Counts for the navigation badges; zeros when the project has no database yet."""
        _, root = project(pid)
        cfg = project_cfg(root)
        data = with_conn(root, cfg, queries.nav_badges)
        return JSONResponse(data or {"overview": 0, "approval": 0, "inbox": 0, "alert_ids": [], "inbox_ids": [],
                                     "proposal": None, "terminal_id": 0})

    @app.post("/projects/{pid}/board/move")
    async def board_move(request: Request, pid: int) -> JSONResponse:
        """Drag and drop on the board (owner session; same-origin JSON request, so no page token is needed)."""
        _, root = project(pid)
        refused = refuse_request(request)
        if refused:
            return JSONResponse({"ok": False, "message": bytes(refused.body).decode()}, status_code=403)
        if session_of(request) is None:
            return JSONResponse({"ok": False, "login": f"/login?next=/projects/{pid}",
                                 "message": "Log in with the owner PIN to move tasks."}, status_code=401)
        if not (request.headers.get("content-type") or "").startswith("application/json"):
            return JSONResponse({"ok": False, "message": "expected a JSON request"}, status_code=415)
        try:
            body = await request.json()
            task_id, to = str(body["task_id"]), str(body["to"])
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"ok": False, "message": "give task_id and to"}, status_code=400)
        ok, msg = moves.move(root, project_cfg(root), task_id, to)
        return JSONResponse({"ok": ok, "message": msg}, status_code=200 if ok else 409)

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
        return partial(request, "p_task.html", {"d": d, "base": f"/projects/{pid}",
                                                "summary_on": bool(cfg["summary"]["enabled"])})

    @app.get("/projects/{pid}/p/peek/{task_id}", response_class=HTMLResponse)
    def p_peek(request: Request, pid: int, task_id: str) -> HTMLResponse:
        """The short view of one task that opens over the board, the task list and the activity page."""
        _, root = project(pid)
        cfg = project_cfg(root)
        d = with_conn(root, cfg, lambda c: queries.task_page(c, cfg, task_id, root))
        if d is None:
            raise HTTPException(404, f"unknown task {task_id}")
        return partial(request, "p_peek.html", {"d": d, "base": f"/projects/{pid}",
                                                "summary_on": bool(cfg["summary"]["enabled"])})

    @app.get("/projects/{pid}/p/summary/{task_id}", response_class=HTMLResponse)
    def p_summary(request: Request, pid: int, task_id: str, revision: int | None = None) -> HTMLResponse:
        """One card's owner summary (D-128): from the cache, else one model call; the English card on failure."""
        _, root = project(pid)
        cfg = project_cfg(root)
        card = with_conn(root, cfg, lambda c: queries.card_of(c, task_id, revision))
        if card is None:
            raise HTTPException(404, f"unknown task {task_id}")
        s = summary.get(cfg, card)
        t = {**card, "id": task_id, "review": card.get("review", "auto")}
        return templates.TemplateResponse(request, "_summary.html", {"t": t, "s": s,
                                                                     "model": s["model"] if s else None})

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
    from .prefetch import Prefetcher

    prefetcher = Prefetcher(cfg)  # summarises newly proposed revisions in the background (D-130)
    prefetcher.start()
    shells = terminal.Terminals()
    try:
        uvicorn.run(create_app(cfg, shells), host=host, port=port, log_level="warning")
    finally:
        shells.kill_all()
        prefetcher.stop()
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pid_file.unlink()
