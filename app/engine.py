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
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
    dirs_with_new: set[str] = field(default_factory=set)  # dirs holding files never synced before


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
        self.live: str | None = None
        self.pool: cli.SessionPool | None = (
            cli.SessionPool(LOOKUP_SESSIONS) if os.environ.get("USE_CLI_SESSIONS", "1") == "1" else None)
        self.rate_samples: list[tuple[float, int]] = []
        self.inflight_bytes = 0   # live bytes sent in the current CLI batch (from block log lines)
        self.dirs_checked = 0
        self.dirs_to_check = 0
        self.preview_summary: str | None = None
        self.deleted = 0
        self.deletion_note: str | None = None
        self.adopted = 0          # matched to existing Proton files by our own pre-check
        self.uploaded = 0         # actually transferred by the CLI
        self.uploaded_bytes = 0
        self._last_flush = 0.0

    # logging
    def log(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        for line in str(msg).splitlines() or [""]:
            self._log.write(f"[{ts}] {line}\n")

    def close(self) -> None:
        if self.pool:
            self.pool.close()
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
        b = self.counters["bytes_done"] + self.inflight_bytes
        if not self.rate_samples or self.rate_samples[-1][1] != b or now - self.rate_samples[-1][0] > 5:
            self.rate_samples.append((now, b))
            cutoff = now - 300
            while len(self.rate_samples) > 2 and self.rate_samples[0][0] < cutoff:
                self.rate_samples.pop(0)
        if force or fields or now - self._last_flush > 1:
            db.update_run(self.run_id, **self.counters, **fields)
            self._last_flush = now

    def rate(self) -> float | None:
        """Upload speed over the last few minutes (bytes/s), or None if unknown."""
        if len(self.rate_samples) < 2:
            return None
        (t0, b0), (t1, b1) = self.rate_samples[0], self.rate_samples[-1]
        return (b1 - b0) / (t1 - t0) if t1 > t0 else None

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    def cancel(self) -> None:
        self.cancel_event.set()
        if self.pool:
            self.pool.close()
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
                    if prev is None:
                        res.dirs_with_new.add(d)
            # symlinks, sockets, fifos and devices are skipped on purpose
        now = time.time()
        if now - last_report > 1:
            last_report = now
            ctx.progress(phase="scanning", current=f"{res.total_files:,} files scanned, {len(res.changed):,} to upload")
    return res


# ------------------------------------------------------------------ CLI activity
ACTIVITY_POLL = float(os.environ.get("ACTIVITY_POLL", "2"))
BLOCK_DONE = re.compile(r"block \d+: Uploaded$")
LOG_LINE = re.compile(r"^\S+\s+(DEBUG|INFO|WARN|WARNING|ERROR)\s+(?:\[[^\]]*\]\s*)?(.*)$")


class CliActivity(threading.Thread):
    """Follows the Proton CLI's own log file while a command runs.

    In --json mode the CLI prints nothing until it exits, but its log gets one
    INFO line per folder created / file started, plus WARN lines for rate
    limiting and network retries. We count those for live progress and copy
    warnings into the run log.
    """

    BLOCK = 4 * 1024 * 1024  # Proton upload block size (FILE_CHUNK_SIZE in the SDK)

    def __init__(self, ctx: "RunContext", label: str, total: int | None, unit: str, nbytes: int = 0):
        super().__init__(daemon=True)
        self.ctx, self.label, self.total, self.unit, self.nbytes = ctx, label, total, unit, nbytes
        self.blocks = 0
        self.files_done = 0
        self.noted_draft = False
        self.path = Path(os.environ.get("PROTON_DRIVE_CACHE_DIR", config.CONFIG_DIR / "proton-drive")) / "proton-drive.log"
        self.stop_event = threading.Event()
        self.folders = 0
        self.files = 0
        self.last_activity = time.time()
        self.warned_stall = False
        self._seen_warn: dict[str, int] = {}
        try:
            self.offset = self.path.stat().st_size
        except OSError:
            self.offset = 0

    def run(self) -> None:
        buf = ""
        while not self.stop_event.wait(ACTIVITY_POLL):
            buf = self._poll(buf)
            self._report()
        self._poll(buf)

    def _poll(self, buf: str) -> str:
        try:
            size = self.path.stat().st_size
            if size < self.offset:  # rotated
                self.offset = 0
            if size == self.offset:
                return buf
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(4_000_000)
                self.offset += len(data)
        except OSError:
            return buf
        buf += data.decode("utf-8", "replace")
        *lines, buf = buf.split("\n")
        for line in lines:
            self.last_activity = time.time()
            m = LOG_LINE.match(line.strip())
            if not m:
                continue
            level, msg = m.groups()
            if msg.startswith("Creating folder in"):
                self.folders += 1
            elif msg.startswith("Getting file uploader") or msg.startswith("Getting file revision uploader"):
                self.files += 1
            elif BLOCK_DONE.search(msg):
                self.blocks += 1
            elif msg.endswith(": Upload succeeded"):
                self.files_done += 1
            elif "Deleting existing draft" in msg:
                if not self.noted_draft:
                    self.noted_draft = True
                    self.ctx.log("  note: Proton is discarding an unfinished upload left by an earlier "
                                 "cancelled run and starting that file again (the 422 above is part of this)")
            elif level in ("WARN", "WARNING", "ERROR"):
                key = re.sub(r"[0-9a-zA-Z_-]{20,}|\d+", "#", msg)[:120]
                n = self._seen_warn.get(key, 0) + 1
                self._seen_warn[key] = n
                if n <= 3:
                    self.ctx.log(f"  proton {level}: {msg[:400]}")
                elif n in (10, 100, 1000):
                    self.ctx.log(f"  proton {level} (x{n}): {msg[:200]}")
        return buf

    def _report(self) -> None:
        idle = time.time() - self.last_activity
        parts = [self.label]
        if self.unit == "folders":
            if self.total:
                parts.append(f"{min(self.folders, self.total):,}/{self.total:,} folders")
        else:
            sent = min(self.blocks * self.BLOCK, self.nbytes) if self.nbytes else self.blocks * self.BLOCK
            self.ctx.inflight_bytes = sent
            if not self.files and not self.blocks:
                parts.append("reading file(s) to fingerprint them")
            else:
                if self.total and self.total > 1:
                    parts.append(f"{min(self.files_done, self.total):,}/{self.total:,} files done")
                parts.append(f"{human_bytes(sent)} of {human_bytes(self.nbytes)} sent" if self.nbytes
                             else f"{human_bytes(sent)} sent")
        # Uploads of a big file can go quiet between blocks; only flag real silences.
        parts.append("active" if idle < 30 else f"no activity for {int(idle)}s")
        self.ctx.live = " · ".join(parts)
        self.ctx.progress(current=self.ctx.live)
        if idle > 600 and not self.warned_stall:
            self.warned_stall = True
            self.ctx.log("WARN Proton CLI has logged nothing for 10 minutes; it may be stuck or rate limited")
        elif idle < 10:
            self.warned_stall = False

    def stop(self) -> None:
        self.stop_event.set()
        self.join(5)
        self.ctx.live = None
        self.ctx.inflight_bytes = 0


# ------------------------------------------------------------------ CLI calls
def _run_cli(ctx: RunContext, args: list[str], label: str = "", total: int | None = None,
             unit: str = "files", nbytes: int = 0) -> tuple[int, dict | None, str]:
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
    if ctx.pool is not None:
        return _run_cli_session(ctx, args, label, total, unit, nbytes)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, env=cli._env(), start_new_session=True, errors="replace",
    )
    ctx.proc = proc
    mon = CliActivity(ctx, label or args[1], total, unit, nbytes)
    mon.start()
    lines = []
    try:
        assert proc.stdout
        for line in proc.stdout:
            lines.append(line)
            if not line.lstrip().startswith("{"):
                ctx.log("  " + line.rstrip())
        rc = proc.wait()
    finally:
        mon.stop()
        ctx.proc = None
    if unit == "folders" and mon.folders:
        ctx.log(f"  {mon.folders:,} folder operation(s)")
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


def _run_cli_session(ctx: RunContext, args: list[str], label: str, total: int | None,
                     unit: str, nbytes: int = 0) -> tuple[int, dict | None, str]:
    """Same contract as _run_cli, but through the run's persistent CLI shell."""
    mon = CliActivity(ctx, label or args[1], total, unit, nbytes)
    mon.start()
    try:
        try:
            out = ctx.pool.transfer.run(args)
        except cli.SessionDead:
            if ctx.cancel_event.is_set():
                raise Cancelled() from None
            ctx.log("  Proton CLI session ended unexpectedly; restarting it")
            out = ctx.pool.transfer.run(args)
    except cli.CliError as e:
        if ctx.cancel_event.is_set():
            raise Cancelled() from None
        out = str(e)
    finally:
        mon.stop()
    if ctx.cancel_event.is_set():
        raise Cancelled()
    if unit == "folders" and mon.folders:
        ctx.log(f"  {mon.folders:,} folder operation(s)")
    lines = out.splitlines()
    summary = None
    for line in lines:
        st = line.strip()
        if not st.startswith("{"):
            if st:
                ctx.log("  " + st)
            continue
        if "transferredItems" in st:
            try:
                summary = json.loads(st)
            except json.JSONDecodeError:
                pass
    if summary is None and cli.looks_logged_out(out):
        raise cli.NotLoggedIn(out.strip()[-300:])
    rc = 0 if summary is not None and not summary.get("failedItems") else 1
    if summary is None and not out.strip():
        rc = 0  # e.g. commands with no output
    return rc, summary, out


def _short(a: str) -> str:
    return a if len(a) < 120 else a[:60] + "…" + a[-50:]


def _skeleton_upload(ctx: RunContext, tops: list[str], descendants: set[str], remote_parent: str,
                     label: str = "creating folders") -> bool:
    """Create folders remotely by uploading an empty directory tree with merge."""
    tmp = Path(config.TMP_DIR) / f"skel-{ctx.run_id}-{int(time.time() * 1000)}"
    try:
        for d in descendants:
            (tmp / d).mkdir(parents=True, exist_ok=True)
        args = [str(tmp / t) for t in tops]
        rc, summary, raw = _run_cli(ctx, ["filesystem", "upload", "--json", "-d", "merge", "-f", "skip", "-t",
                                          *args, remote_parent],
                                     label=label, total=len(descendants), unit="folders")
        ok = rc == 0 and (summary is None or summary.get("failedItems", 0) == 0)
        if not ok:
            ctx.log(f"ERROR creating folders under {remote_parent}: "
                    + (json.dumps(summary.get('failures')) if summary else raw.strip()[-500:]))
        return ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def ensure_remote_root(ctx: RunContext, task: dict) -> bool:
    """Create the task's remote folder if needed. Returns True if it already existed."""
    remote = normalize_remote(task["remote_path"])
    section = next(s for s in SECTION_ROOTS if remote.startswith(s))
    rest = remote[len(section):].strip("/")
    if not rest:
        return True
    parent, name = remote.rsplit("/", 1)
    existed = True
    try:
        names = cli.list_folder_names_via(ctx.pool, parent or section)
        existed = names is not None and name in names
    except cli.NotLoggedIn:
        raise
    except Exception as e:  # noqa: BLE001
        ctx.log(f"WARN could not check whether {remote} exists ({e}); will compare files with Proton")
    parts = rest.split("/")
    ctx.log(f"Remote folder {remote} {'already exists' if existed else 'is new'}")
    descendants = {"/".join(parts[: i + 1]) for i in range(len(parts))}
    if not _skeleton_upload(ctx, [parts[0]], descendants, section, "preparing remote folder"):
        raise RuntimeError(f"Could not create remote folder {remote}")
    return existed


FOLDER_BATCH = int(os.environ.get("FOLDER_BATCH", "150"))
LOOKUP_SESSIONS = int(os.environ.get("LOOKUP_SESSIONS", "2"))


def plan_folder_batches(new_dirs: set[str], limit: int = FOLDER_BATCH) -> list[tuple[str, list[str], set[str]]]:
    """Split new folders into (remote parent, tops, folders) batches of at most ~limit folders.

    Every batch's parent either already exists or is created by an earlier
    batch. A subtree bigger than the limit is split: its root goes out alone
    (shallow) and its children become tops of later batches.
    """
    def parent_of(d: str) -> str:
        return d.rsplit("/", 1)[0] if "/" in d else ""

    children: dict[str, list[str]] = {}
    for d in new_dirs:
        children.setdefault(parent_of(d), []).append(d)
    size: dict[str, int] = {}
    for d in sorted(new_dirs, key=lambda x: x.count("/"), reverse=True):
        size[d] = 1 + sum(size[c] for c in children.get(d, []))

    def subtree(t: str) -> set[str]:
        out, stack = set(), [t]
        while stack:
            x = stack.pop()
            out.add(x)
            stack.extend(children.get(x, []))
        return out

    batches: list[tuple[str, list[str], set[str]]] = []
    queue = sorted(d for d in new_dirs if parent_of(d) not in new_dirs)
    while queue:
        by_parent: dict[str, list[str]] = {}
        for t in queue:
            by_parent.setdefault(parent_of(t), []).append(t)
        queue = []
        for parent in sorted(by_parent):
            cur_tops, cur_dirs = [], set()
            for t in sorted(by_parent[parent]):
                if size[t] > limit:
                    batches.append((parent, [t], {t}))
                    queue.extend(children.get(t, []))
                    continue
                if cur_tops and len(cur_dirs) + size[t] > limit:
                    batches.append((parent, cur_tops, cur_dirs))
                    cur_tops, cur_dirs = [], set()
                cur_tops.append(t)
                cur_dirs |= subtree(t)
            if cur_tops:
                batches.append((parent, cur_tops, cur_dirs))
    return batches


def create_remote_dirs(ctx: RunContext, task: dict, new_dirs: set[str], fresh: set[str],
                       all_fresh: bool = False) -> set[str]:
    """Create new remote folders in batches, recording each batch as it completes.

    Folders that did not exist on Proton before are added to `fresh`; files in
    them can be uploaded without first checking Proton for existing copies.
    """
    created: set[str] = set()
    failed_roots: list[str] = []
    batches = plan_folder_batches(new_dirs)
    total = len(new_dirs)
    listed: dict[str, set[str] | None] = {}
    ctx.log(f"Creating {total:,} remote folder(s) in {len(batches)} batch(es)")
    for parent, tops, dirs in batches:
        ctx.check_cancel()
        if any(parent == f or parent.startswith(f + "/") for f in failed_roots):
            continue  # parent failed, so this would fail too
        label = f"creating folders ({len(created):,}/{total:,} done)"
        ctx.progress(phase="creating folders", current=label)
        if all_fresh or parent in fresh:
            new_tops = set(tops)
        else:
            if parent not in listed:
                try:
                    listed[parent] = cli.list_folder_names_via(ctx.pool, remote_for(task, parent))
                except cli.NotLoggedIn:
                    raise
                except Exception as e:  # noqa: BLE001
                    ctx.log(f"WARN could not list {remote_for(task, parent)}: {e}")
                    listed[parent] = set(tops)  # unknown: assume they exist, files get checked
            names = listed[parent] or set()
            new_tops = {t for t in tops if t.rsplit("/", 1)[-1] not in names}
        if _skeleton_upload(ctx, tops, dirs, remote_for(task, parent), label):
            created |= dirs
            db.mark_dirs(task["id"], dirs)
            for t in new_tops:
                fresh |= {d for d in dirs if d == t or d.startswith(t + "/")}
        else:
            failed_roots.extend(tops)
    return created


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def match_existing(local: Path, size: int, mtime_ns: int, remote: dict | None, strict: bool) -> str | None:
    """Return None if the remote copy is identical (skip upload), else a reason to upload."""
    if remote is None:
        return "new"
    if remote["size"] is not None and remote["size"] != size:
        return "size differs"
    if not strict and remote["size"] == size and remote["mtime"] is not None \
            and abs(remote["mtime"] - mtime_ns / 1e9) < 2:
        return None
    if remote["sha1"]:
        try:
            return None if sha1_file(local) == remote["sha1"] else "content differs"
        except OSError as e:
            return f"unreadable ({e})"
    return "no fingerprint on Proton and date differs"


def upload_chunks(ctx: RunContext, task: dict, files: list[tuple[str, str, int, int]],
                  skip_thumbnails: bool, retry_round: bool = False, check_dirs: set[str] | None = None,
                  strict: bool = False) -> list[tuple[str, str, int, int]]:
    """Upload files grouped per directory. Returns files that failed.

    For folders in `check_dirs`, Proton is listed first and files that already
    exist there unchanged are recorded as synced without being uploaded.
    """
    root = Path(task["local_path"])
    strategy = "create-new-revision" if task.get("file_strategy", "revision") == "revision" else "replace"
    by_dir: dict[str, list] = {}
    for f in files:
        by_dir.setdefault(f[0], []).append(f)
    failed_out = []
    check_dirs = check_dirs or set()
    pool = ThreadPoolExecutor(max_workers=max(1, LOOKUP_SESSIONS), thread_name_prefix="list") if check_dirs else None
    listings = {d: pool.submit(cli.list_remote_files_via, ctx.pool, remote_for(task, d))
                for d in sorted(by_dir) if d in check_dirs} if pool else {}
    ctx.dirs_to_check = max(ctx.dirs_to_check, len(listings))
    try:
        for d in sorted(by_dir):
            failed_out += _upload_dir(ctx, task, root, d, by_dir[d], listings.get(d), strategy,
                                      skip_thumbnails, retry_round, strict)
    finally:
        if pool:
            pool.shutdown(wait=False, cancel_futures=True)
    return failed_out


def _upload_dir(ctx, task, root, d, group, listing_future, strategy, skip_thumbnails, retry_round, strict):
    failed_out = []
    if listing_future is not None:
        ctx.dirs_checked += 1
        ctx.progress(phase="checking Proton",
                     current=f"folder {ctx.dirs_checked:,}/{ctx.dirs_to_check:,}: {d or '.'} ({len(group):,} files)")
        remote = None
        try:
            remote = listing_future.result()
        except cli.NotLoggedIn:
            raise
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "not found" not in msg.lower():
                ctx.log(f"WARN could not list {remote_for(task, d)}: {msg[:200]}")
        if remote:
            adopt, upload, reasons = [], [], {}
            for f in group:
                ctx.check_cancel()
                rf = remote.get(f[1])
                if rf and rf["sha1"] and rf["size"] == f[2] and f[2] > 64 * 1024 * 1024 and (
                        strict or rf["mtime"] is None or abs(rf["mtime"] - f[3] / 1e9) >= 2):
                    ctx.progress(current=f"folder {ctx.dirs_checked:,}/{ctx.dirs_to_check:,}: hashing "
                                         f"{f[1]} ({human_bytes(f[2])}) to compare with Proton")
                why = match_existing(root / d / f[1] if d else root / f[1], f[2], f[3], rf, strict)
                if why is None:
                    adopt.append(f)
                else:
                    upload.append(f)
                    if why != "new":
                        reasons[why] = reasons.get(why, 0) + 1
            if adopt:
                db.mark_files(task["id"], adopt)
                c = ctx.counters
                nbytes = sum(f[2] for f in adopt)
                ctx.adopted += len(adopt)
                ctx.progress(files_done=c["files_done"] + len(adopt), files_skipped=c["files_skipped"] + len(adopt),
                             bytes_total=c["bytes_total"] - nbytes)
            if adopt or reasons:
                why_txt = ", ".join(f"{n} {r}" for r, n in sorted(reasons.items()))
                ctx.log(f"{d or '.'}: {len(adopt):,} already on Proton, {len(upload):,} to upload"
                        + (f" ({why_txt})" if why_txt else ""))
            group = upload
    if not group:
        return failed_out
    chunks, chunk, chunk_bytes = [], [], 0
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
        batch_label = f"{d + '/' if d else ''}{desc} ({human_bytes(sum(f[2] for f in ch))})"
        ctx.progress(phase="retrying" if retry_round else "uploading", current=batch_label)
        args = ["filesystem", "upload", "--json", "-f", strategy, "-d", "merge"]
        if skip_thumbnails:
            args.append("-t")
        args += [str(root / d / f[1]) if d else str(root / f[1]) for f in ch]
        args.append(remote_for(task, d))
        rc, summary, raw = _run_cli(ctx, args, label=batch_label, total=len(ch), unit="files",
                                    nbytes=sum(f[2] for f in ch))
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
        uploaded = summary.get("transferredItems", 0) if summary else 0
        ctx.uploaded += uploaded
        ctx.uploaded_bytes += summary.get("transferredBytes", 0) if summary else 0
        ctx.log(f"  -> {uploaded} uploaded, {skipped} identical on Proton, {len(ch) - len(ok_entries)} failed")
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


# ------------------------------------------------------------------ mirror deletions
TRASH_BATCH = 50


@dataclass
class DeletionPlan:
    dirs: list[str] = field(default_factory=list)              # top-most folders gone locally
    files: list[tuple[str, str, int]] = field(default_factory=list)  # files gone (outside those folders)
    affected_files: int = 0
    affected_bytes: int = 0
    recorded_files: int = 0
    blocked: str | None = None

    @property
    def empty(self) -> bool:
        return not self.dirs and not self.files


def plan_deletions(task: dict, allow_mass_delete: bool = False) -> DeletionPlan:
    """Work out what disappeared from the NAS since it was backed up.

    Only paths this app itself recorded are candidates, so files that exist on
    Proton but were never part of this task are never touched. A path counts
    as deleted only when it is really gone from disk (not merely excluded or
    unreadable).
    """
    root = Path(task["local_path"])
    plan = DeletionPlan()
    known = db.all_known_files(task["id"])
    plan.recorded_files = len(known)
    gone_dirs = {d for d in db.known_dirs(task["id"]) if d and not (root / d).is_dir()}
    plan.dirs = sorted(d for d in gone_dirs
                       if not any(d.startswith(g + "/") for g in gone_dirs if g != d))

    def under_gone_dir(d: str) -> bool:
        return any(d == g or d.startswith(g + "/") for g in plan.dirs)

    for d, n, size in known:
        local = root / d / n if d else root / n
        if os.path.lexists(local) and not local.is_dir():
            continue
        plan.affected_files += 1
        plan.affected_bytes += size
        if not under_gone_dir(d):
            plan.files.append((d, n, size))

    pct = task.get("delete_guard_pct", 10) or 0
    if not plan.empty and pct > 0 and not allow_mass_delete and plan.recorded_files:
        limit = max(20, plan.recorded_files * pct / 100)
        if plan.affected_files > limit:
            plan.blocked = (f"{plan.affected_files:,} of {plan.recorded_files:,} backed-up files "
                            f"({100 * plan.affected_files / plan.recorded_files:.0f}%) are gone from the NAS, "
                            f"over the {pct}% safety limit")
    return plan


def _cli_text(ctx: RunContext, args: list[str]) -> str:
    ctx.check_cancel()
    if ctx.pool is not None:
        try:
            return ctx.pool.transfer.run(args)
        except cli.SessionDead:
            if ctx.cancel_event.is_set():
                raise Cancelled() from None
            return ctx.pool.transfer.run(args)
    rc, out, err = cli.run(args, timeout=600)
    return out + err


def trash_remote(ctx: RunContext, paths: list[str]) -> set[str]:
    """Move remote paths to Proton's trash. Returns the paths that are gone from Drive."""
    if not paths:
        return set()
    out = _cli_text(ctx, ["filesystem", "trash", "--json", *paths])
    if cli.looks_logged_out(out) and "[" not in out:
        raise cli.NotLoggedIn(out.strip()[-300:])
    try:
        results = cli.parse_json_output(out)
    except cli.CliError:
        results = None
    if isinstance(results, list) and len(results) == len(paths) and all(r.get("ok") for r in results):
        return set(paths)
    if len(paths) == 1:
        if isinstance(results, list) and results and results[0].get("ok"):
            return set(paths)
        if "not found" in out.lower():
            return set(paths)  # already gone on Proton (deleted there, or by an earlier run)
        ctx.log(f"FAIL trashing {paths[0]}: {out.strip()[-300:]}")
        return set()
    done: set[str] = set()
    for p in paths:  # find out which ones failed
        done |= trash_remote(ctx, [p])
    return done


def apply_deletions(ctx: RunContext, task: dict, plan: DeletionPlan) -> int:
    """Trash deleted folders and files on Proton. Returns how many failed."""
    jobs = [("dir", d, remote_for(task, d)) for d in plan.dirs] + \
           [("file", (d, n), f"{remote_for(task, d)}/{n}") for d, n, _ in plan.files]
    failed = 0
    for i in range(0, len(jobs), TRASH_BATCH):
        batch = jobs[i:i + TRASH_BATCH]
        ctx.progress(phase="deleting", current=f"moving {min(i + len(batch), len(jobs)):,}/{len(jobs):,} "
                                                f"item(s) to Proton trash")
        ok = trash_remote(ctx, [j[2] for j in batch])
        gone_dirs = [j[1] for j in batch if j[0] == "dir" and j[2] in ok]
        gone_files = [j[1] for j in batch if j[0] == "file" and j[2] in ok]
        db.forget_paths(task["id"], files=gone_files, dirs=gone_dirs)
        for j in batch:
            if j[2] in ok:
                ctx.log(f"  trashed {'folder ' if j[0] == 'dir' else ''}{j[2]}")
        failed += len(batch) - len([j for j in batch if j[2] in ok])
        ctx.deleted += len([j for j in batch if j[2] in ok])
    return failed


# ------------------------------------------------------------------ run kinds
def run_backup(ctx: RunContext, full: bool = False, allow_mass_delete: bool = False) -> str:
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

    plan = DeletionPlan()
    if task.get("mirror_deletes") and not res.errors:
        plan = plan_deletions(task, allow_mass_delete)
        if not plan.empty:
            ctx.log(f"Mirror deletions: {len(plan.dirs):,} folder(s) and {len(plan.files):,} file(s) were deleted "
                    f"on the NAS ({plan.affected_files:,} files, {human_bytes(plan.affected_bytes)} in total)")
    elif task.get("mirror_deletes") and res.errors:
        ctx.log("WARN some folders could not be read, so deletions are skipped this run to be safe")

    known_dirs = set() if full else db.known_dirs(tid)
    new_dirs = set(res.dirs) - known_dirs

    if not res.changed and not new_dirs and plan.empty:
        ctx.log("Everything is up to date.")
        return "success"

    fresh: set[str] = set()   # folders known to have been empty on Proton
    all_fresh = False
    if "" in new_dirs:
        ctx.progress(phase="preparing", current=f"checking {task['remote_path']}")
        all_fresh = not ensure_remote_root(ctx, task)
        db.mark_dirs(tid, [""])
        new_dirs.discard("")
    if new_dirs:
        created = create_remote_dirs(ctx, task, new_dirs, fresh, all_fresh)
        missing = new_dirs - created
        if missing:
            ctx.log(f"WARN {len(missing)} folder(s) could not be created; their files will be retried next run")

    # Folders that may already hold copies on Proton (uploaded by another app,
    # an earlier install, or a lost state DB) get listed and compared first.
    if all_fresh:
        check_dirs: set[str] = set()
    else:
        candidates = {f[0] for f in res.changed} if full else res.dirs_with_new
        check_dirs = candidates - fresh
    if check_dirs:
        ctx.log(f"Comparing {len(check_dirs):,} folder(s) with what is already on Proton")
    ctx.upload_started = time.time()
    failed = upload_chunks(ctx, task, res.changed, task.get("skip_thumbnails", False),
                           check_dirs=check_dirs, strict=full)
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

    delete_failed = 0
    if not plan.empty:
        if plan.blocked:
            ctx.deletion_note = f"deletions blocked: {plan.blocked}"
            ctx.log(f"WARN Deletions NOT applied: {plan.blocked}. If this is intended, use "
                    f"'Sync and allow deletions' on the task, or raise the safety limit. If it isn't "
                    f"(e.g. a dataset is not mounted), fix that first; nothing was deleted on Proton.")
        elif failed:
            ctx.log("Deletions postponed to the next run because some uploads failed")
        else:
            ctx.log(f"Moving {len(plan.dirs) + len(plan.files):,} item(s) to Proton trash")
            delete_failed = apply_deletions(ctx, task, plan)

    if full and not failed:
        with db.tx() as c:
            c.execute("UPDATE tasks SET last_verify=? WHERE id=?", (time.time(), tid))
    elif not full and not known_dirs and not failed:
        # A first full upload doubles as a verify.
        with db.tx() as c:
            c.execute("UPDATE tasks SET last_verify=? WHERE id=?", (time.time(), tid))

    up = ctx.counters
    ctx.log(f"Done: {ctx.uploaded:,} uploaded ({human_bytes(ctx.uploaded_bytes)}), "
            f"{up['files_skipped']:,} already on Proton, {len(failed):,} failed"
            + (f", {ctx.deleted:,} moved to Proton trash" if ctx.deleted else "")
            + (f", {delete_failed:,} could not be trashed" if delete_failed else ""))
    blocked = bool(plan.blocked and not plan.empty)
    return "partial" if failed or res.errors or delete_failed or blocked else "success"


def run_preview(ctx: RunContext) -> str:
    """Dry run: what a backup would do right now. Read-only on both sides.

    Files the app has no record of are looked up on Proton (one listing per
    folder), so files that are already there aren't reported as uploads.
    Nothing is hashed; same-size files with different dates are reported as
    "will be fingerprint-checked" because only the real run reads them.
    """
    task = ctx.task
    assert task
    ctx.progress(force=True, status="running", phase="scanning", current="walking local folder")
    res = scan(task, ctx, full=False)
    known_dirs = db.known_dirs(task["id"])
    new_dirs = set(res.dirs) - known_dirs

    by_dir: dict[str, list] = {}
    for f in res.changed:
        by_dir.setdefault(f[0], []).append(f)
    lookups = sorted(d for d in by_dir if d in res.dirs_with_new)
    ctx.dirs_to_check = len(lookups)
    upload, already, maybe = [], [], []
    root_missing = False
    if lookups:
        try:
            root_missing = cli.list_folder_names_via(ctx.pool, task["remote_path"]) is None
        except cli.NotLoggedIn:
            raise
        except Exception:  # noqa: BLE001
            root_missing = False
    remote_by_dir: dict[str, dict | None] = {}
    if lookups and not root_missing:
        ctx.log(f"Looking up {len(lookups):,} folder(s) on Proton")
        with ThreadPoolExecutor(max_workers=max(1, LOOKUP_SESSIONS), thread_name_prefix="list") as pool:
            futs = {d: pool.submit(cli.list_remote_files_via, ctx.pool, remote_for(task, d)) for d in lookups}
            for n, d in enumerate(lookups, 1):
                ctx.check_cancel()
                ctx.progress(phase="checking Proton", current=f"folder {n:,}/{len(lookups):,}: {d or '.'}")
                try:
                    remote_by_dir[d] = futs[d].result()
                except cli.NotLoggedIn:
                    raise
                except Exception:  # noqa: BLE001
                    remote_by_dir[d] = None  # folder missing on Proton (or unreadable): treat as new
    for d, files in by_dir.items():
        remote = remote_by_dir.get(d) or {}
        for f in files:
            rf = remote.get(f[1])
            if rf is None:
                upload.append(f)
            elif rf["size"] is not None and rf["size"] != f[2]:
                upload.append(f)
            elif rf["mtime"] is not None and abs(rf["mtime"] - f[3] / 1e9) < 2:
                already.append(f)
            elif rf["sha1"]:
                maybe.append(f)
            else:
                upload.append(f)

    up_bytes = sum(f[2] for f in upload)
    ctx.log(f"Preview: {res.total_files:,} files on the NAS ({human_bytes(res.total_bytes)})")
    ctx.log(f"  {res.total_files - len(res.changed):,} already backed up by this app")
    if lookups:
        ctx.log(f"  {len(already):,} already on Proton (same size and date) - will be recorded, not uploaded")
        if maybe:
            ctx.log(f"  {len(maybe):,} on Proton with the same size but a different date - will be fingerprint-"
                    f"checked and only uploaded if the content differs ({human_bytes(sum(f[2] for f in maybe))})")
    ctx.log(f"  {len(upload):,} would be uploaded ({human_bytes(up_bytes)})")
    ctx.log(f"  {len(new_dirs):,} folder(s) the app hasn't seen yet (created on Proton if missing)")
    if res.excluded:
        ctx.log(f"  {res.excluded:,} excluded by your patterns")
    if task.get("mirror_deletes"):
        plan = plan_deletions(task)
        if plan.empty:
            ctx.log("  Mirror deletions: nothing was deleted on the NAS")
        else:
            ctx.log(f"  Mirror deletions: {len(plan.dirs):,} folder(s) and {len(plan.files):,} file(s) would be "
                    f"moved to Proton trash ({plan.affected_files:,} files, {human_bytes(plan.affected_bytes)})")
            if plan.blocked:
                ctx.log(f"  WARN a normal sync would NOT apply these: {plan.blocked}")
            for d in plan.dirs[:200]:
                ctx.log(f"  - {d}/  (folder)")
            for d, n, sz in plan.files[:1000]:
                ctx.log(f"  - {join_rel(d, n)} ({human_bytes(sz)})")
            ctx.deletion_note = (f"{plan.affected_files:,} would be moved to Proton trash"
                                 + (" (blocked by safety limit)" if plan.blocked else ""))
    big = sorted(upload, key=lambda f: -f[2])[:20]
    if big:
        ctx.log("Largest uploads:")
        for d, n, s, _ in big:
            ctx.log(f"  + {join_rel(d, n)} ({human_bytes(s)})")
    ctx.log("Files that would be uploaded:")
    for d, n, s, _ in sorted(upload)[:2000]:
        ctx.log(f"  + {join_rel(d, n)} ({human_bytes(s)})")
    if len(upload) > 2000:
        ctx.log(f"  … and {len(upload) - 2000:,} more")
    ctx.progress(force=True, files_total=len(upload), bytes_total=up_bytes,
                 files_skipped=len(already))
    ctx.preview_summary = (f"{len(upload):,} files ({human_bytes(up_bytes)}) would upload"
                           + (f", {len(already):,} already on Proton" if already else "")
                           + (f", {len(maybe):,} to fingerprint-check" if maybe else "")
                           + (f", {ctx.deletion_note}" if ctx.deletion_note else ""))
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
