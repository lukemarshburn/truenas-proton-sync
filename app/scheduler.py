"""Job queue, cron scheduler, filesystem watchers and auth monitoring."""
import logging
import queue
import threading
import time
from datetime import datetime

from croniter import croniter

from . import cli, db, engine, notify

log = logging.getLogger("protonsync.scheduler")


class Scheduler:
    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.current: engine.RunContext | None = None
        self.pending: dict[int, int] = {}  # task_id -> run_id queued
        self.lock = threading.RLock()
        self.next_due: dict[int, float] = {}
        self.watch_due: dict[int, float] = {}
        self.observer = None
        self.watched: dict[int, tuple] = {}
        self.auth = db.get_setting("auth_status", {"state": "unknown", "detail": "", "checked_at": 0})
        self.paused = bool(db.get_setting("paused", False))
        self._stop = threading.Event()

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        threading.Thread(target=self._worker, name="worker", daemon=True).start()
        threading.Thread(target=self._ticker, name="ticker", daemon=True).start()
        threading.Thread(target=self.refresh_auth, name="auth-check", daemon=True).start()
        self.reload_watchers()

    def stop(self) -> None:
        self._stop.set()
        if self.current:
            self.current.cancel()
        if self.observer:
            self.observer.stop()

    # ------------------------------------------------------------ auth
    def refresh_auth(self) -> dict:
        if self.current is not None:
            return self.auth  # a running job is proof enough; don't compete with it
        prev = self.auth.get("state")
        self.auth = cli.check_auth()
        db.set_setting("auth_status", self.auth)
        if self.auth["state"] == "logged_out" and prev != "logged_out":
            notify.event("auth", "Proton Drive sign-in required",
                         "ProtonSync is no longer signed in to Proton Drive. Open the web UI and sign in again.",
                         "error")
        return self.auth

    def set_auth(self, state: str, detail: str = "") -> None:
        self.auth = {"state": state, "detail": detail, "checked_at": time.time()}
        db.set_setting("auth_status", self.auth)

    # ------------------------------------------------------------ queue
    def enqueue(self, task_id: int | None, kind: str, trigger: str, **params) -> int:
        with self.lock:
            if (task_id is not None and kind in ("backup", "verify") and task_id in self.pending
                    and not params.get("allow_mass_delete")):
                return self.pending[task_id]
            if (task_id is not None and kind in ("backup", "verify") and self.current
                    and self.current.task and self.current.task["id"] == task_id
                    and trigger in ("schedule", "watch")):
                return self.current.run_id
            run_id = db.create_run(task_id, kind, trigger)
            if task_id is not None and kind in ("backup", "verify"):
                self.pending[task_id] = run_id
            self.q.put((run_id, task_id, kind, params))
            return run_id

    def cancel(self, run_id: int) -> bool:
        with self.lock:
            if self.current and self.current.run_id == run_id:
                self.current.cancel()
                return True
            for tid, rid in list(self.pending.items()):
                if rid == run_id:
                    del self.pending[tid]
            run = db.get_run(run_id)
            if run and run["status"] == "queued":
                db.update_run(run_id, status="cancelled", finished_at=time.time(), phase="cancelled")
                return True
        return False

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                run_id, task_id, kind, params = self.q.get(timeout=1)
            except queue.Empty:
                continue
            run = db.get_run(run_id)
            if not run or run["status"] != "queued":
                continue
            with self.lock:
                if task_id is not None:
                    self.pending.pop(task_id, None)
            task = db.get_task(task_id) if task_id is not None else None
            if task_id is not None and task is None:
                db.update_run(run_id, status="cancelled", finished_at=time.time(), message="task deleted")
                continue
            ctx = engine.RunContext(run_id, task, kind)
            self.current = ctx
            status, message = "failed", ""
            try:
                allow = bool(params.get("allow_mass_delete"))
                if kind == "backup":
                    status = engine.run_backup(ctx, full=False, allow_mass_delete=allow)
                elif kind == "verify":
                    status = engine.run_backup(ctx, full=True, allow_mass_delete=allow)
                elif kind == "preview":
                    status = engine.run_preview(ctx)
                elif kind == "restore":
                    status = engine.run_restore(ctx, params["remote_path"], params["local_target"])
                if status in ("success", "partial") and kind in ("backup", "verify", "restore"):
                    self.set_auth("ok")
            except engine.Cancelled:
                status, message = "cancelled", "Cancelled by user"
                ctx.log("Cancelled.")
            except cli.NotLoggedIn as e:
                status, message = "auth_required", "Proton Drive sign-in required"
                ctx.log(f"ERROR not signed in: {e}")
                was = self.auth.get("state")
                self.set_auth("logged_out", str(e))
                if was != "logged_out":
                    notify.event("auth", "Proton Drive sign-in required",
                                 "A sync run failed because the Proton session expired. Sign in again in the web UI.",
                                 "error")
            except Exception as e:  # noqa: BLE001
                log.exception("run %s failed", run_id)
                status, message = "failed", str(e)[:500]
                ctx.log(f"ERROR {e}")
            finally:
                c = ctx.counters
                if not message:
                    if kind == "preview":
                        message = ctx.preview_summary or (
                            f"{c['files_total']:,} files ({engine.human_bytes(c['bytes_total'])}) would upload")
                    elif kind in ("backup", "verify"):
                        message = (f"{ctx.uploaded:,} uploaded ({engine.human_bytes(ctx.uploaded_bytes)})"
                                   + (f", {c['files_skipped']:,} already on Proton" if c["files_skipped"] else "")
                                   + (f", {ctx.deleted:,} moved to Proton trash" if ctx.deleted else "")
                                   + (f", {c['files_failed']:,} failed" if c["files_failed"] else "")
                                   + (f"; {ctx.deletion_note}" if ctx.deletion_note else ""))
                    else:
                        message = (f"{c['files_done']:,} files, {engine.human_bytes(c['bytes_done'])}"
                                   + (f", {c['files_failed']:,} failed" if c["files_failed"] else ""))
                ctx.progress(force=True, status=status, finished_at=time.time(), phase=status, current="",
                             message=message)
                ctx.close()
                self.current = None
                self._notify_result(task, kind, status, message, run_id)
                db.prune_runs()

    def _notify_result(self, task, kind, status, message, run_id) -> None:
        if kind == "preview" or status in ("cancelled", "auth_required"):
            return
        name = task["name"] if task else "Restore"
        if status == "success":
            notify.event("success", f"✅ {name}: {kind} finished", message)
        else:
            notify.event("failure", f"⚠️ {name}: {kind} {status}", f"{message}\nRun #{run_id} — see the web UI log.",
                         "error")

    # ------------------------------------------------------------ cron
    def compute_next(self, task: dict, base: float | None = None) -> float | None:
        sched = (task.get("schedule") or "").strip()
        if not task.get("enabled") or not sched or sched == "manual":
            return None
        try:
            # Timezone-aware start, otherwise croniter treats the time as UTC
            # and schedules drift by the container's UTC offset.
            start = datetime.fromtimestamp(base or time.time()).astimezone()
            return croniter(sched, start).get_next(float)
        except Exception:  # noqa: BLE001
            return None

    def reschedule(self, task_id: int | None = None) -> None:
        with self.lock:
            tasks = [db.get_task(task_id)] if task_id else db.list_tasks()
            for t in tasks:
                if t is None:
                    continue
                nxt = self.compute_next(t)
                if nxt:
                    self.next_due[t["id"]] = nxt
                else:
                    self.next_due.pop(t["id"], None)

    def _kind_for(self, task: dict) -> str:
        vd = task.get("verify_days") or 0
        if vd > 0 and task.get("last_verify") and time.time() - task["last_verify"] > vd * 86400:
            return "verify"
        return "backup"

    def _ticker(self) -> None:
        self.reschedule()
        last_auth = time.time()
        while not self._stop.wait(5):
            try:
                now = time.time()
                if not self.paused:
                    for tid, due in list(self.next_due.items()):
                        if now >= due:
                            t = db.get_task(tid)
                            if t and t["enabled"]:
                                self.enqueue(tid, self._kind_for(t), "schedule")
                            self.reschedule(tid)
                    for tid, due in list(self.watch_due.items()):
                        if now >= due:
                            self.watch_due.pop(tid, None)
                            t = db.get_task(tid)
                            if t and t["enabled"] and t["watch"]:
                                self.enqueue(tid, "backup", "watch")
                if now - last_auth > 1800:
                    last_auth = now
                    self.refresh_auth()
            except Exception:  # noqa: BLE001
                log.exception("ticker error")

    # ------------------------------------------------------------ watchers
    def reload_watchers(self) -> None:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            return
        with self.lock:
            if self.observer:
                self.observer.stop()
                self.observer = None
            self.watched.clear()
            tasks = [t for t in db.list_tasks() if t["enabled"] and t["watch"]]
            if not tasks:
                return
            sched = self

            class Handler(FileSystemEventHandler):
                def __init__(self, tid, delay):
                    self.tid, self.delay = tid, delay

                def on_any_event(self, event):
                    if event.event_type in ("opened", "closed_no_write"):
                        return
                    sched.watch_due[self.tid] = time.time() + self.delay

            obs = Observer()
            for t in tasks:
                try:
                    obs.schedule(Handler(t["id"], max(10, t["watch_delay"])), t["local_path"], recursive=True)
                    self.watched[t["id"]] = (t["local_path"], "ok")
                except Exception as e:  # noqa: BLE001
                    self.watched[t["id"]] = (t["local_path"], f"error: {e}")
                    log.warning("cannot watch %s: %s", t["local_path"], e)
            obs.daemon = True
            obs.start()
            self.observer = obs
