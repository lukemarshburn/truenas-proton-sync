"""The sync engine.

A backup run works like this:

1. Walk the local folder (stat only, no reads) and compare size + mtime with
   the state DB. Only new or changed files are queued, so an unchanged NAS
   costs one cheap directory walk and zero Proton API calls.
2. Create any missing remote folders in one CLI call by uploading an empty
   "skeleton" copy of the new directory tree with folder strategy `merge`.
3. Upload changed files in batches (one CLI call per directory chunk), with
   file strategy `create-new-revision` so Proton keeps version history.
   Proton skips files whose SHA-1 already matches.
4. Record each successfully uploaded file in the state DB right away, so an
   interrupted run resumes where it stopped.

Nothing is ever deleted or trashed on Proton Drive in backup mode.
"""
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import cli, config, db

SECTION_ROOTS = ("/my-files", "/devices", "/shared-with-me")


class Cancelled(Exception):
    pass


# ------------------------------------------------------------------ excludes
def _glob_to_regex(pat: str) -> re.Pattern:
    i, out = 0, []
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pat.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pat.find("]", i)
            if j == -1:
                out.append(re.escape(c))
            else:
                out.append(pat[i:j + 1])
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


class Excluder:
    """gitignore-flavoured matching: patterns without '/' match a name at any depth."""

    def __init__(self, patterns: list[str]):
        self.name_pats, self.path_pats = [], []
        for p in patterns:
            p = p.strip()
            if not p or p.startswith("#"):
                continue
            p = p.lstrip("/")
            if "/" in p.rstrip("/"):
                self.path_pats.append(_glob_to_regex(p))
                if p.endswith("/**"):
                    self.path_pats.append(_glob_to_regex(p[:-3]))
            else:
                self.name_pats.append(_glob_to_regex(p.rstrip("/")))

    def excluded(self, rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return any(r.match(name) for r in self.name_pats) or any(r.match(rel) for r in self.path_pats)


# ------------------------------------------------------------------ helpers
def join_rel(d: str, name: str) -> str:
    return f"{d}/{name}" if d else name


def remote_for(task: dict, rel_dir: str) -> str:
    base = task["remote_path"].rstrip("/")
    return f"{base}/{rel_dir}" if rel_dir else base


def normalize_remote(path: str) -> str:
    path = "/" + path.strip().strip("/")
    if not path.startswith(SECTION_ROOTS):
        path = "/my-files" + (path if path != "/" else "")
    return path


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


@dataclass
class ScanResult:
    dirs: list[str] = field(default_factory=list)
    changed: list[tuple[str, str, int, int]] = field(default_factory=list)  # dir, name, size, mtime_ns
    total_files: int = 0
    total_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    excluded: int = 0


class RunContext:
    def __init__(self, run_id: int, task: dict | None, kind: str):
        self.run_id = run_id
        self.task = task
        self.kind = kind
        self.cancel_event = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.log_path = config.LOG_DIR / f"run-{run_id}.log"
        self._log = open(self.log_path, "a", encoding="utf-8", buffering=1)
        self.counters = dict(files_total=0, files_done=0, files_skipped=0, files_failed=0,
                             bytes_total=0, bytes_done=0)
        self.upload_started: float | None = None
        self.failures: list[dict] = []
        self._last_flush = 0.0

    # logging
    def log(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        for line in str(msg).splitlines() or [""]:
            self._log.write(f"[{ts}] {line}\n")

    def close(self) -> None:
        try:
            self._log.close()
        except Exception:  # noqa: BLE001
            pass

    # progress
    def progress(self, force: bool = False, **fields) -> None:
        for k in list(fields):
            if k in self.counters:
                self.counters[k] = fields.pop(k)
        now = time.time()
        if force or fields or now - self._last_flush > 1:
            db.update_run(self.run_id, **self.counters, **fields)
            self._last_flush = now

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    def cancel(self) -> None:
        self.cancel_event.set()
        p = self.proc
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


# ------------------------------------------------------------------ scanning
def scan(task: dict, ctx: RunContext, full: bool) -> ScanResult:
    root = Path(task["local_path"])
    if not root.is_dir():
        raise RuntimeError(f"Local folder {root} does not exist or is not a directory (is it mounted?)")
    ex = Excluder(list(task.get("excludes") or []))
    res = ScanResult()
    stack = [""]
    last_report = 0.0
    while stack:
        ctx.check_cancel()
        d = stack.pop()
        res.dirs.append(d)
        known = {} if full else db.known_files_in_dir(task["id"], d)
        try:
            entries = list(os.scandir(root / d if d else root))
        except OSError as e:
            res.errors.append(f"{d or '.'}: {e}")
            ctx.log(f"WARN cannot read directory {d or '.'}: {e}")
            continue
        for e in entries:
            rel = join_rel(d, e.name)
            if ex.excluded(rel):
                res.excluded += 1
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError as err:
                res.errors.append(f"{rel}: {err}")
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(rel)
            elif stat.S_ISREG(st.st_mode):
                res.total_files += 1
                res.total_bytes += st.st_size
                prev = known.get(e.name)
                if prev is None or prev != (st.st_size, st.st_mtime_ns):
                    res.changed.append((d, e.name, st.st_size, st.st_mtime_ns))
            # symlinks, sockets, fifos and devices are skipped on purpose
        now = time.time()
        if now - last_report > 1:
            last_report = now
            ctx.progress(phase="scanning", current=f"{res.total_files:,} files scanned, {len(res.changed):,} to upload")
    return res


# ------------------------------------------------------------------ CLI calls
def _run_cli(ctx: RunContext, args: list[str]) -> tuple[int, dict | None, str]:
    """Run a CLI command, stream output to the log, return (rc, json summary, raw)."""
    ctx.check_cancel()
    cmd = [config.PROTON_DRIVE_BIN, *args]
    if len(args) > 1 and args[1] in ("upload", "download"):
        paths = [a for a in args[2:] if not a.startswith("-") and a not in
                 ("merge", "skip", "create-new-revision", "replace", "--preserve=timestamps")]
        *srcs, dest = paths
        names = ", ".join(os.path.basename(s.rstrip("/")) or s for s in srcs)
        ctx.log(f"$ {args[1]} {len(srcs)} item(s) -> {dest}: {_short(names)}")
    else:
        ctx.log("$ proton-drive " + " ".join(_short(a) for a in args))
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, env=cli._env(), start_new_session=True, errors="replace",
    )
    ctx.proc = proc
    lines = []
    assert proc.stdout
    for line in proc.stdout:
        lines.append(line)
        if not line.lstrip().startswith("{"):
            ctx.log("  " + line.rstrip())
    rc = proc.wait()
    ctx.proc = None
    raw = "".join(lines)
    if ctx.cancel_event.is_set():
        raise Cancelled()
    summary = None
    for line in reversed(lines):
        s = line.strip()
        if s.startswith("{") and "transferredItems" in s:
            try:
                summary = json.loads(s)
            except json.JSONDecodeError:
                pass
            break
    if rc != 0 and summary is None and cli.looks_logged_out(raw):
        raise cli.NotLoggedIn(raw.strip()[-300:])
    return rc, summary, raw


def _short(a: str) -> str:
    return a if len(a) < 120 else a[:60] + "…" + a[-50:]


def _skeleton_upload(ctx: RunContext, tops: list[str], descendants: set[str], remote_parent: str,
                     local_root: str) -> bool:
    """Create folders remotely by uploading an empty directory tree with merge."""
    tmp = Path(config.TMP_DIR) / f"skel-{ctx.run_id}-{int(time.time() * 1000)}"
    try:
        for d in descendants:
            (tmp / d).mkdir(parents=True, exist_ok=True)
        args = [str(tmp / t) for t in tops]
        rc, summary, raw = _run_cli(ctx, ["filesystem", "upload", "--json", "-d", "merge", "-f", "skip", "-t",
                                          *args, remote_parent])
        ok = rc == 0 and (summary is None or summary.get("failedItems", 0) == 0)
        if not ok:
            ctx.log(f"ERROR creating folders under {remote_parent}: "
                    + (json.dumps(summary.get('failures')) if summary else raw.strip()[-500:]))
        return ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ensure_remote_root(ctx: RunContext, task: dict) -> None:
    remote = normalize_remote(task["remote_path"])
    section = next(s for s in SECTION_ROOTS if remote.startswith(s))
    rest = remote[len(section):].strip("/")
    if not rest:
        return
    parts = rest.split("/")
    ctx.log(f"Ensuring remote folder {remote} exists")
    descendants = {"/".join(parts[: i + 1]) for i in range(len(parts))}
    if not _skeleton_upload(ctx, [parts[0]], descendants, section, ""):
        raise RuntimeError(f"Could not create remote folder {remote}")


def create_remote_dirs(ctx: RunContext, task: dict, new_dirs: set[str]) -> set[str]:
    """Create new remote folders. Returns the set that was created OK."""
    created: set[str] = set()
    tops = sorted(d for d in new_dirs if d and (d.rsplit("/", 1)[0] if "/" in d else "") not in new_dirs)
    by_parent: dict[str, list[str]] = {}
    for t in tops:
        by_parent.setdefault(t.rsplit("/", 1)[0] if "/" in t else "", []).append(t)
    for parent, group in by_parent.items():
        for i in range(0, len(group), 200):
            ctx.check_cancel()
            batch = group[i:i + 200]
            desc = {d for d in new_dirs if any(d == t or d.startswith(t + "/") for t in batch)}
            ctx.progress(phase="creating folders", current=f"{len(desc)} folder(s) in /{parent}")
            # Skeleton path must end with the real folder name, so mirror the rel path.
            if _skeleton_upload(ctx, batch, desc, remote_for(task, parent), ""):
                created |= desc
    return created


def upload_chunks(ctx: RunContext, task: dict, files: list[tuple[str, str, int, int]],
                  skip_thumbnails: bool, retry_round: bool = False) -> list[tuple[str, str, int, int]]:
    """Upload files grouped per directory. Returns files that failed."""
    root = Path(task["local_path"])
    strategy = "create-new-revision" if task.get("file_strategy", "revision") == "revision" else "replace"
    by_dir: dict[str, list] = {}
    for f in files:
        by_dir.setdefault(f[0], []).append(f)
    failed_out = []
    for d in sorted(by_dir):
        group = by_dir[d]
        chunk, chunk_bytes = [], 0
        chunks = []
        for f in group:
            if chunk and (len(chunk) >= config.CHUNK_MAX_FILES or chunk_bytes + f[2] > config.CHUNK_MAX_BYTES):
                chunks.append(chunk)
                chunk, chunk_bytes = [], 0
            chunk.append(f)
            chunk_bytes += f[2]
        if chunk:
            chunks.append(chunk)
        for ch in chunks:
            ctx.check_cancel()
            names = [f[1] for f in ch]
            desc = names[0] if len(names) == 1 else f"{names[0]} +{len(names) - 1} more"
            ctx.progress(phase="retrying" if retry_round else "uploading",
                         current=f"{d + '/' if d else ''}{desc} ({human_bytes(sum(f[2] for f in ch))})")
            args = ["filesystem", "upload", "--json", "-f", strategy, "-d", "merge"]
            if skip_thumbnails:
                args.append("-t")
            args += [str(root / d / f[1]) if d else str(root / f[1]) for f in ch]
            args.append(remote_for(task, d))
            rc, summary, raw = _run_cli(ctx, args)
            fail_names: dict[str, str] = {}
            if summary is None:
                err = raw.strip()[-300:] or f"exit code {rc}"
                fail_names = {n: err for n in names}
            else:
                for fl in summary.get("failures") or []:
                    fail_names[os.path.basename(fl.get("name", ""))] = fl.get("error", "")
            ok_entries, thumb_retry = [], []
            for f in ch:
                if f[1] in fail_names:
                    err = fail_names[f[1]]
                    if not skip_thumbnails and "thumbnail" in err.lower():
                        thumb_retry.append(f)
                    else:
                        failed_out.append(f)
                        ctx.failures.append({"path": join_rel(f[0], f[1]), "error": err})
                        ctx.log(f"FAIL {join_rel(f[0], f[1])}: {err}")
                else:
                    ok_entries.append(f)
            db.mark_files(task["id"], ok_entries)
            c = ctx.counters
            skipped = summary.get("skippedItems", 0) if summary else 0
            ctx.progress(
                files_done=c["files_done"] + len(ok_entries),
                files_skipped=c["files_skipped"] + skipped,
                bytes_done=c["bytes_done"] + sum(f[2] for f in ok_entries),
                files_failed=len(ctx.failures),
            )
            if thumb_retry:
                ctx.log(f"Retrying {len(thumb_retry)} file(s) without thumbnails")
                failed_out += upload_chunks(ctx, task, thumb_retry, True, retry_round)
    return failed_out


# ------------------------------------------------------------------ run kinds
def run_backup(ctx: RunContext, full: bool = False) -> str:
    task = ctx.task
    assert task
    tid = task["id"]
    ctx.log(f"{'Full verify' if full else 'Backup'} of {task['local_path']} -> {task['remote_path']}")
    ctx.progress(force=True, status="running", phase="scanning", current="walking local folder")

    res = scan(task, ctx, full)
    ctx.log(f"Scan: {res.total_files:,} files ({human_bytes(res.total_bytes)}), "
            f"{len(res.changed):,} new/changed ({human_bytes(sum(f[2] for f in res.changed))}), "
            f"{res.excluded:,} excluded, {len(res.errors)} unreadable")
    for err in res.errors[:50]:
        ctx.log(f"WARN unreadable: {err}")
    ctx.progress(force=True, files_total=len(res.changed), bytes_total=sum(f[2] for f in res.changed))

    known_dirs = set() if full else db.known_dirs(tid)
    new_dirs = set(res.dirs) - known_dirs

    if not res.changed and not new_dirs:
        ctx.log("Everything is up to date.")
        return "success"

    if "" in new_dirs:
        ctx.progress(phase="preparing", current=f"checking {task['remote_path']}")
        ensure_remote_root(ctx, task)
        db.mark_dirs(tid, [""])
        new_dirs.discard("")
    if new_dirs:
        ctx.log(f"Creating {len(new_dirs):,} remote folder(s)")
        created = create_remote_dirs(ctx, task, new_dirs)
        db.mark_dirs(tid, created)
        missing = new_dirs - created
        if missing:
            ctx.log(f"WARN {len(missing)} folder(s) could not be created; their files will be retried next run")

    ctx.upload_started = time.time()
    failed = upload_chunks(ctx, task, res.changed, task.get("skip_thumbnails", False))
    if failed and not ctx.cancel_event.is_set():
        ctx.log(f"Retrying {len(failed)} failed file(s) once after 30s")
        ctx.progress(force=True, phase="waiting to retry", current="")
        for _ in range(30):
            ctx.check_cancel()
            time.sleep(1)
        before = len(ctx.failures)
        ctx.failures.clear()
        ctx.progress(files_failed=0)
        failed = upload_chunks(ctx, task, failed, task.get("skip_thumbnails", False), retry_round=True)
        ctx.log(f"Retry pass: {before - len(failed)} recovered, {len(failed)} still failing")

    if full and not failed:
        with db.tx() as c:
            c.execute("UPDATE tasks SET last_verify=? WHERE id=?", (time.time(), tid))
    elif not full and not known_dirs and not failed:
        # A first full upload doubles as a verify.
        with db.tx() as c:
            c.execute("UPDATE tasks SET last_verify=? WHERE id=?", (time.time(), tid))

    up = ctx.counters
    ctx.log(f"Done: {up['files_done']:,} uploaded/verified ({human_bytes(up['bytes_done'])}), "
            f"{up['files_skipped']:,} already identical on Proton, {len(failed):,} failed")
    return "partial" if failed or res.errors else "success"


def run_preview(ctx: RunContext) -> str:
    task = ctx.task
    assert task
    ctx.progress(force=True, status="running", phase="scanning", current="walking local folder")
    res = scan(task, ctx, full=False)
    nbytes = sum(f[2] for f in res.changed)
    ctx.log(f"Preview: {len(res.changed):,} of {res.total_files:,} files would be uploaded ({human_bytes(nbytes)})")
    new_dirs = set(res.dirs) - db.known_dirs(task["id"])
    ctx.log(f"{len(new_dirs):,} folder(s) would be created")
    for d, n, s, _ in sorted(res.changed)[:2000]:
        ctx.log(f"  + {join_rel(d, n)} ({human_bytes(s)})")
    if len(res.changed) > 2000:
        ctx.log(f"  … and {len(res.changed) - 2000:,} more")
    ctx.progress(force=True, files_total=len(res.changed), bytes_total=nbytes)
    return "success"


def run_restore(ctx: RunContext, remote_path: str, local_target: str) -> str:
    target = Path(local_target)
    target.mkdir(parents=True, exist_ok=True)
    ctx.log(f"Restore {remote_path} -> {target}")
    ctx.progress(force=True, status="running", phase="downloading", current=remote_path)
    rc, summary, raw = _run_cli(ctx, ["filesystem", "download", "--json", "--preserve=timestamps",
                                      "-f", "skip", "-d", "merge", remote_path, str(target)])
    if summary:
        ctx.progress(force=True, files_done=summary.get("transferredItems", 0),
                     bytes_done=summary.get("transferredBytes", 0),
                     files_skipped=summary.get("skippedItems", 0),
                     files_failed=summary.get("failedItems", 0))
        for fl in summary.get("failures") or []:
            ctx.log(f"FAIL {fl.get('name')}: {fl.get('error')}")
            ctx.failures.append({"path": fl.get("name"), "error": fl.get("error")})
    if rc != 0 and not summary:
        raise RuntimeError(raw.strip()[-500:] or f"download exited with {rc}")
    return "partial" if ctx.failures else "success"
