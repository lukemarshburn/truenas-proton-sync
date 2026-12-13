"""SQLite persistence: settings, tasks, per-file sync state, run history."""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager

from . import config

_local = threading.local()
_write_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    local_path TEXT NOT NULL,
    remote_path TEXT NOT NULL,
    schedule TEXT NOT NULL DEFAULT '0 3 * * *',
    enabled INTEGER NOT NULL DEFAULT 1,
    excludes TEXT NOT NULL DEFAULT '[]',
    file_strategy TEXT NOT NULL DEFAULT 'revision',
    skip_thumbnails INTEGER NOT NULL DEFAULT 0,
    watch INTEGER NOT NULL DEFAULT 0,
    watch_delay INTEGER NOT NULL DEFAULT 120,
    verify_days INTEGER NOT NULL DEFAULT 30,
    mirror_deletes INTEGER NOT NULL DEFAULT 0,
    delete_guard_pct INTEGER NOT NULL DEFAULT 10,
    last_verify REAL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    task_id INTEGER NOT NULL,
    dir TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    uploaded_at REAL NOT NULL,
    PRIMARY KEY (task_id, dir, name)
);
CREATE TABLE IF NOT EXISTS dirs (
    task_id INTEGER NOT NULL,
    rel TEXT NOT NULL,
    PRIMARY KEY (task_id, rel)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER,
    kind TEXT NOT NULL,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    files_total INTEGER DEFAULT 0,
    files_done INTEGER DEFAULT 0,
    files_skipped INTEGER DEFAULT 0,
    files_failed INTEGER DEFAULT 0,
    bytes_total INTEGER DEFAULT 0,
    bytes_done INTEGER DEFAULT 0,
    phase TEXT,
    current TEXT,
    message TEXT
);
CREATE INDEX IF NOT EXISTS runs_task ON runs(task_id, id DESC);
"""


def conn() -> sqlite3.Connection:
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=ON")
        _local.conn = c
    return c


@contextmanager
def tx():
    """Serialized write transaction."""
    with _write_lock:
        c = conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise


def init() -> None:
    config.ensure_dirs()
    with _write_lock:
        conn().executescript(SCHEMA)
        cols = {r["name"] for r in conn().execute("PRAGMA table_info(tasks)")}
        for col, ddl in (("mirror_deletes", "INTEGER NOT NULL DEFAULT 0"),
                         ("delete_guard_pct", "INTEGER NOT NULL DEFAULT 10")):
            if col not in cols:
                conn().execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
        # Runs that were active when the container stopped can never finish.
        conn().execute(
            "UPDATE runs SET status='interrupted', finished_at=?, message=COALESCE(message,'') || ' (app restarted)' "
            "WHERE status IN ('queued','running')",
            (time.time(),),
        )


# ---------------------------------------------------------------- settings
def get_setting(key: str, default=None):
    row = conn().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    return json.loads(row["value"])


def set_setting(key: str, value) -> None:
    with tx() as c:
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )


# ---------------------------------------------------------------- tasks
TASK_FIELDS = (
    "name", "local_path", "remote_path", "schedule", "enabled", "excludes", "file_strategy",
    "skip_thumbnails", "watch", "watch_delay", "verify_days", "mirror_deletes", "delete_guard_pct",
)


def task_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["excludes"] = json.loads(d["excludes"] or "[]")
    for b in ("enabled", "skip_thumbnails", "watch", "mirror_deletes"):
        d[b] = bool(d[b])
    return d


def list_tasks() -> list[dict]:
    return [task_to_dict(r) for r in conn().execute("SELECT * FROM tasks ORDER BY id")]


def get_task(task_id: int) -> dict | None:
    r = conn().execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return task_to_dict(r) if r else None


def _task_values(data: dict) -> list:
    vals = []
    for f in TASK_FIELDS:
        v = data[f]
        if f == "excludes":
            v = json.dumps(list(v))
        elif isinstance(v, bool):
            v = int(v)
        vals.append(v)
    return vals


def create_task(data: dict) -> int:
    with tx() as c:
        cur = c.execute(
            f"INSERT INTO tasks({','.join(TASK_FIELDS)},created_at) VALUES({','.join('?' * len(TASK_FIELDS))},?)",
            [*_task_values(data), time.time()],
        )
        return cur.lastrowid


def update_task(task_id: int, data: dict, reset_state: bool = False) -> None:
    with tx() as c:
        c.execute(
            f"UPDATE tasks SET {','.join(f + '=?' for f in TASK_FIELDS)} WHERE id=?",
            [*_task_values(data), task_id],
        )
        if reset_state:
            c.execute("DELETE FROM files WHERE task_id=?", (task_id,))
            c.execute("DELETE FROM dirs WHERE task_id=?", (task_id,))
            c.execute("UPDATE tasks SET last_verify=NULL WHERE id=?", (task_id,))


def delete_task(task_id: int) -> None:
    with tx() as c:
        c.execute("DELETE FROM files WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM dirs WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM runs WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM tasks WHERE id=?", (task_id,))


def task_stats(task_id: int) -> dict:
    r = conn().execute(
        "SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM files WHERE task_id=?", (task_id,)
    ).fetchone()
    return {"synced_files": r["n"], "synced_bytes": r["b"]}


# ---------------------------------------------------------------- runs
def create_run(task_id: int | None, kind: str, trigger: str) -> int:
    with tx() as c:
        return c.execute(
            "INSERT INTO runs(task_id,kind,trigger,status,started_at,phase) VALUES(?,?,?,?,?,?)",
            (task_id, kind, trigger, "queued", time.time(), "queued"),
        ).lastrowid


def update_run(run_id: int, **fields) -> None:
    if not fields:
        return
    with tx() as c:
        c.execute(
            f"UPDATE runs SET {','.join(k + '=?' for k in fields)} WHERE id=?",
            [*fields.values(), run_id],
        )


def get_run(run_id: int) -> dict | None:
    r = conn().execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return dict(r) if r else None


def list_runs(task_id: int | None = None, limit: int = 50) -> list[dict]:
    if task_id is None:
        rows = conn().execute(
            "SELECT runs.*, tasks.name AS task_name FROM runs LEFT JOIN tasks ON tasks.id=runs.task_id "
            "ORDER BY runs.id DESC LIMIT ?", (limit,))
    else:
        rows = conn().execute(
            "SELECT runs.*, tasks.name AS task_name FROM runs LEFT JOIN tasks ON tasks.id=runs.task_id "
            "WHERE task_id=? ORDER BY runs.id DESC LIMIT ?", (task_id, limit))
    return [dict(r) for r in rows]


def last_run(task_id: int, kinds=("backup", "verify")) -> dict | None:
    r = conn().execute(
        f"SELECT * FROM runs WHERE task_id=? AND kind IN ({','.join('?' * len(kinds))}) "
        "AND status NOT IN ('queued','running') ORDER BY id DESC LIMIT 1",
        (task_id, *kinds),
    ).fetchone()
    return dict(r) if r else None


def prune_runs(keep_per_task: int = 200) -> None:
    with tx() as c:
        c.execute(
            "DELETE FROM runs WHERE id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER "
            "(PARTITION BY task_id ORDER BY id DESC) rn FROM runs) WHERE rn > ?)",
            (keep_per_task,),
        )


# ---------------------------------------------------------------- sync state
def known_files_in_dir(task_id: int, d: str) -> dict[str, tuple[int, int]]:
    return {
        r["name"]: (r["size"], r["mtime_ns"])
        for r in conn().execute("SELECT name,size,mtime_ns FROM files WHERE task_id=? AND dir=?", (task_id, d))
    }


def known_dirs(task_id: int) -> set[str]:
    return {r["rel"] for r in conn().execute("SELECT rel FROM dirs WHERE task_id=?", (task_id,))}


def mark_dirs(task_id: int, rels) -> None:
    with tx() as c:
        c.executemany("INSERT OR IGNORE INTO dirs(task_id,rel) VALUES(?,?)", [(task_id, r) for r in rels])


def mark_files(task_id: int, entries) -> None:
    """entries: iterable of (dir, name, size, mtime_ns)."""
    now = time.time()
    with tx() as c:
        c.executemany(
            "INSERT INTO files(task_id,dir,name,size,mtime_ns,uploaded_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(task_id,dir,name) DO UPDATE SET size=excluded.size, mtime_ns=excluded.mtime_ns, "
            "uploaded_at=excluded.uploaded_at",
            [(task_id, d, n, s, m, now) for d, n, s, m in entries],
        )


def reset_task_state(task_id: int) -> None:
    with tx() as c:
        c.execute("DELETE FROM files WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM dirs WHERE task_id=?", (task_id,))


def all_known_files(task_id: int) -> list[tuple[str, str, int]]:
    return [(r["dir"], r["name"], r["size"]) for r in
            conn().execute("SELECT dir,name,size FROM files WHERE task_id=?", (task_id,))]


def forget_paths(task_id: int, files=(), dirs=()) -> None:
    """Drop deleted files, and whole folders with everything under them, from the state DB."""
    with tx() as c:
        c.executemany("DELETE FROM files WHERE task_id=? AND dir=? AND name=?",
                      [(task_id, d, n) for d, n in files])
        for d in dirs:
            c.execute("DELETE FROM files WHERE task_id=? AND (dir=? OR dir LIKE ? ESCAPE '\\')",
                      (task_id, d, _like_prefix(d)))
            c.execute("DELETE FROM dirs WHERE task_id=? AND (rel=? OR rel LIKE ? ESCAPE '\\')",
                      (task_id, d, _like_prefix(d)))


def _like_prefix(d: str) -> str:
    return d.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
