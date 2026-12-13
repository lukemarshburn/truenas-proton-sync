"""FastAPI app: REST API + static single-page UI."""
import io
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, auth, cli, config, db, engine, notify
from .scheduler import Scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("protonsync")

STATIC = Path(__file__).parent / "static"
sched: Scheduler | None = None
login_mgr: cli.LoginManager | None = None
CLI_VERSION = {"value": None}


@asynccontextmanager
async def lifespan(app: FastAPI):
    global sched, login_mgr
    db.init()
    sched = Scheduler()
    login_mgr = cli.LoginManager(on_success=lambda: sched.set_auth("ok"))
    sched.start()
    CLI_VERSION["value"] = cli.version()
    log.info("ProtonSync %s started; %s", __version__, CLI_VERSION["value"])
    yield
    sched.stop()


app = FastAPI(title="ProtonSync", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)

OPEN_PATHS = {"/api/health", "/api/session", "/api/session/login", "/api/session/setup"}


@app.middleware("http")
async def require_login(request: Request, call_next):
    p = request.url.path
    if p.startswith("/api/") and p not in OPEN_PATHS:
        if not auth.check_token(request.cookies.get(auth.COOKIE)):
            return JSONResponse({"detail": "not authenticated"}, status_code=401)
    resp = await call_next(request)
    if p.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------ session
class PasswordIn(BaseModel):
    password: str = Field(min_length=1, max_length=512)


@app.get("/api/health")
def health():
    return {"ok": True, "version": __version__}


@app.get("/api/session")
def session(request: Request):
    return {"setup_needed": auth.setup_needed(),
            "authenticated": auth.check_token(request.cookies.get(auth.COOKIE))}


def _login_response() -> Response:
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.COOKIE, auth.make_token(), max_age=auth.MAX_AGE, httponly=True, samesite="strict")
    return resp


@app.post("/api/session/setup")
def session_setup(body: PasswordIn):
    if not auth.setup_needed():
        raise HTTPException(409, "already set up")
    if len(body.password) < 8:
        raise HTTPException(400, "Use at least 8 characters")
    auth.set_password(body.password)
    return _login_response()


@app.post("/api/session/login")
def session_login(body: PasswordIn):
    if not auth.verify_password(body.password):
        time.sleep(1.5)
        raise HTTPException(401, "Wrong password")
    return _login_response()


@app.post("/api/session/logout")
def session_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.post("/api/settings/password")
def change_password(body: PasswordIn):
    if os.environ.get("WEB_PASSWORD"):
        raise HTTPException(400, "Password is set by the WEB_PASSWORD environment variable")
    if len(body.password) < 8:
        raise HTTPException(400, "Use at least 8 characters")
    auth.set_password(body.password)
    return _login_response()


# ------------------------------------------------------------------ state
def _run_view(r: dict | None) -> dict | None:
    if not r:
        return None
    r = dict(r)
    cur = sched.current
    if cur and cur.run_id == r["id"]:
        r["bytes_done"] = min(r["bytes_total"] or 0, r["bytes_done"] + cur.inflight_bytes) or r["bytes_done"]
        rate = cur.rate()
        if rate and rate > 0 and r["phase"] in ("uploading", "retrying", "checking Proton"):
            r["rate"] = rate
            remaining = max(0, r["bytes_total"] - r["bytes_done"])
            r["eta"] = remaining / rate
    return r


@app.get("/api/state")
def state():
    tasks = []
    for t in db.list_tasks():
        t.update(db.task_stats(t["id"]))
        t["next_run"] = sched.next_due.get(t["id"])
        t["last_run"] = db.last_run(t["id"])
        t["queued_run"] = sched.pending.get(t["id"])
        t["watch_status"] = sched.watched.get(t["id"], (None, None))[1]
        t["running_run"] = (sched.current.run_id if sched.current and sched.current.task
                            and sched.current.task["id"] == t["id"] else None)
        tasks.append(t)
    current = db.get_run(sched.current.run_id) if sched.current else None
    return {
        "version": __version__,
        "cli_version": CLI_VERSION["value"],
        "auth": sched.auth,
        "login": login_mgr.session.public(),
        "paused": sched.paused,
        "current": _run_view(current),
        "tasks": tasks,
        "recent_runs": db.list_runs(limit=15),
        "source_roots": config.SOURCE_ROOTS,
        "restore_root": config.RESTORE_ROOT,
        "now": time.time(),
    }


class PauseIn(BaseModel):
    paused: bool


@app.post("/api/pause")
def pause(body: PauseIn):
    sched.paused = body.paused
    db.set_setting("paused", body.paused)
    return {"paused": sched.paused}


# ------------------------------------------------------------------ tasks
class TaskIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    local_path: str
    remote_path: str
    schedule: str = "0 3 * * *"
    enabled: bool = True
    excludes: list[str] = Field(default_factory=lambda: list(config.DEFAULT_EXCLUDES))
    file_strategy: str = "revision"
    skip_thumbnails: bool = False
    watch: bool = False
    watch_delay: int = 120
    verify_days: int = 30
    mirror_deletes: bool = False
    delete_guard_pct: int = 10


def _validate_task(body: TaskIn) -> dict:
    from croniter import croniter

    data = body.model_dump()
    lp = os.path.realpath(data["local_path"])
    if not any(lp == r or lp.startswith(r.rstrip("/") + "/") for r in map(os.path.realpath, config.SOURCE_ROOTS)):
        raise HTTPException(400, f"Local folder must be inside {', '.join(config.SOURCE_ROOTS)}")
    if not os.path.isdir(lp):
        raise HTTPException(400, f"{lp} is not a folder the container can see")
    data["local_path"] = lp
    data["remote_path"] = engine.normalize_remote(data["remote_path"])
    s = data["schedule"].strip()
    if s and s != "manual" and not croniter.is_valid(s):
        raise HTTPException(400, f"Invalid cron expression: {s}")
    data["schedule"] = s or "manual"
    if data["file_strategy"] not in ("revision", "replace"):
        raise HTTPException(400, "file_strategy must be revision or replace")
    data["excludes"] = [e.strip() for e in data["excludes"] if e.strip()]
    data["watch_delay"] = max(10, min(86400, data["watch_delay"]))
    data["verify_days"] = max(0, min(3650, data["verify_days"]))
    data["delete_guard_pct"] = max(0, min(100, data["delete_guard_pct"]))
    return data


@app.post("/api/tasks")
def create_task(body: TaskIn):
    tid = db.create_task(_validate_task(body))
    sched.reschedule(tid)
    sched.reload_watchers()
    return db.get_task(tid)


@app.put("/api/tasks/{task_id}")
def update_task(task_id: int, body: TaskIn):
    old = db.get_task(task_id)
    if not old:
        raise HTTPException(404)
    data = _validate_task(body)
    moved = old["local_path"] != data["local_path"] or old["remote_path"] != data["remote_path"]
    db.update_task(task_id, data, reset_state=moved)
    sched.reschedule(task_id)
    sched.reload_watchers()
    return db.get_task(task_id)


@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: int):
    if sched.current and sched.current.task and sched.current.task["id"] == task_id:
        raise HTTPException(409, "Task is running; cancel it first")
    db.delete_task(task_id)
    sched.next_due.pop(task_id, None)
    sched.reload_watchers()
    return {"ok": True}


class RunIn(BaseModel):
    kind: str = "backup"
    allow_mass_delete: bool = False


@app.post("/api/tasks/{task_id}/run")
def run_task(task_id: int, body: RunIn):
    if not db.get_task(task_id):
        raise HTTPException(404)
    if body.kind not in ("backup", "verify", "preview"):
        raise HTTPException(400, "kind must be backup, verify or preview")
    params = {"allow_mass_delete": True} if body.allow_mass_delete else {}
    return {"run_id": sched.enqueue(task_id, body.kind, "manual", **params)}


@app.post("/api/tasks/{task_id}/reset")
def reset_task(task_id: int):
    if sched.current and sched.current.task and sched.current.task["id"] == task_id:
        raise HTTPException(409, "Task is running")
    db.reset_task_state(task_id)
    return {"ok": True}


class RestoreIn(BaseModel):
    remote_path: str
    local_target: str


@app.post("/api/restore")
def restore(body: RestoreIn):
    target = os.path.realpath(body.local_target)
    root = os.path.realpath(config.RESTORE_ROOT)
    if not (target == root or target.startswith(root + "/")):
        raise HTTPException(400, f"Restores can only be written inside {config.RESTORE_ROOT}")
    if not os.path.isdir(root) or not os.access(root, os.W_OK):
        raise HTTPException(400, f"{config.RESTORE_ROOT} is not mounted writable in the container")
    run_id = sched.enqueue(None, "restore", "manual",
                           remote_path=engine.normalize_remote(body.remote_path), local_target=target)
    return {"run_id": run_id}


# ------------------------------------------------------------------ runs
@app.get("/api/runs")
def runs(task_id: int | None = None, limit: int = 100):
    return db.list_runs(task_id, min(limit, 500))


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: int):
    return {"ok": sched.cancel(run_id)}


@app.get("/api/runs/{run_id}/log", response_class=PlainTextResponse)
def run_log(run_id: int, tail: int = 400):
    path = config.LOG_DIR / f"run-{run_id}.log"
    if not path.exists():
        return ""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 2_000_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    return "\n".join(lines[-max(1, min(tail, 20000)):])


@app.get("/api/runs/{run_id}/log/download")
def run_log_download(run_id: int):
    path = config.LOG_DIR / f"run-{run_id}.log"
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, filename=f"protonsync-run-{run_id}.log", media_type="text/plain")


# ------------------------------------------------------------------ browsing
@app.get("/api/local/browse")
def local_browse(path: str = ""):
    roots = [os.path.realpath(r) for r in config.SOURCE_ROOTS + [config.RESTORE_ROOT]]
    if not path:
        return {"path": "", "parent": None,
                "entries": [{"name": r, "path": r} for r in roots if os.path.isdir(r)]}
    rp = os.path.realpath(path)
    if not any(rp == r or rp.startswith(r + "/") for r in roots):
        raise HTTPException(400, "outside allowed roots")
    try:
        entries = sorted(
            ({"name": e.name, "path": os.path.join(rp, e.name)} for e in os.scandir(rp)
             if e.is_dir(follow_symlinks=False) and e.name not in (".zfs",)),
            key=lambda e: e["name"].lower(),
        )
    except OSError as e:
        raise HTTPException(400, str(e)) from e
    parent = None if rp in roots else os.path.dirname(rp)
    return {"path": rp, "parent": parent if parent is not None else "", "entries": entries}


@app.get("/api/remote/browse")
def remote_browse(path: str = "/my-files"):
    try:
        items = cli.list_folder(path)
    except cli.NotLoggedIn as e:
        sched.set_auth("logged_out", str(e))
        raise HTTPException(401, "Not signed in to Proton Drive") from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)[:400]) from e
    items.sort(key=lambda i: (i.get("type") != "folder", i["name"].lower()))
    parent = None if path in ("/", "") else (path.rstrip("/").rsplit("/", 1)[0] or "/")
    return {"path": path, "parent": parent, "entries": items}


# ------------------------------------------------------------------ proton account
@app.post("/api/proton/login")
def proton_login():
    return login_mgr.start()


@app.get("/api/proton/login")
def proton_login_state():
    return login_mgr.session.public()


@app.post("/api/proton/login/cancel")
def proton_login_cancel():
    return login_mgr.cancel()


@app.get("/api/proton/login/qr.svg")
def proton_login_qr():
    url = login_mgr.session.url
    if not url:
        raise HTTPException(404)
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), media_type="image/svg+xml")


@app.post("/api/proton/logout")
def proton_logout():
    if sched.current:
        raise HTTPException(409, "A job is running")
    try:
        cli.logout()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, str(e)[:400]) from e
    sched.set_auth("logged_out", "Signed out")
    return {"ok": True}


@app.post("/api/proton/check")
def proton_check():
    return sched.refresh_auth()


# ------------------------------------------------------------------ settings
class SettingsIn(BaseModel):
    notify_url: str = ""
    notify_on: dict = Field(default_factory=lambda: {"success": False, "failure": True, "auth": True})


@app.get("/api/settings")
def get_settings():
    return {
        "notify_url": db.get_setting("notify_url", ""),
        "notify_on": db.get_setting("notify_on", {"success": False, "failure": True, "auth": True}),
        "password_from_env": bool(os.environ.get("WEB_PASSWORD")),
        "default_excludes": config.DEFAULT_EXCLUDES,
    }


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    db.set_setting("notify_url", body.notify_url.strip())
    db.set_setting("notify_on", {k: bool(body.notify_on.get(k)) for k in ("success", "failure", "auth")})
    return get_settings()


@app.post("/api/settings/test-notify")
def test_notify(body: SettingsIn):
    if not body.notify_url.strip():
        raise HTTPException(400, "Enter a notification URL first")
    try:
        notify.send("ProtonSync test", "Notifications from your TrueNAS ProtonSync app are working.",
                    url=body.notify_url.strip())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Sending failed: {e}") from e
    return {"ok": True}


# ------------------------------------------------------------------ UI
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/{full_path:path}", include_in_schema=False)
def spa(full_path: str):
    return FileResponse(STATIC / "index.html")
