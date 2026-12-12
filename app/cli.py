"""Thin wrapper around Proton's official `proton-drive` CLI."""
import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field

from . import config


class NotLoggedIn(Exception):
    pass


class CliError(Exception):
    pass


LOGIN_MARKERS = ("need to login", "need to log in", "not logged in", "session expired", "invalid refresh token")


def _env() -> dict:
    env = os.environ.copy()
    env.setdefault("HOME", str(config.CONFIG_DIR))
    return env


def looks_logged_out(text: str) -> bool:
    t = text.lower()
    return any(m in t for m in LOGIN_MARKERS)


def run(args: list[str], timeout: float = 120) -> tuple[int, str, str]:
    p = subprocess.run(
        [config.PROTON_DRIVE_BIN, *args], capture_output=True, text=True, timeout=timeout,
        env=_env(), stdin=subprocess.DEVNULL,
    )
    return p.returncode, p.stdout, p.stderr


def run_json(args: list[str], timeout: float = 120):
    rc, out, err = run([*args, "--json"], timeout)
    if rc != 0:
        msg = (err.strip() or out.strip() or f"exit code {rc}")
        if looks_logged_out(msg):
            raise NotLoggedIn(msg)
        raise CliError(msg)
    return parse_json_output(out)


def parse_json_output(out: str):
    out = out.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        pass
    # Fall back to the last line that parses (logs may precede the result).
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith(("{", "[")):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    raise CliError(f"Unparseable CLI output: {out[-500:]}")


def version() -> str:
    try:
        rc, out, err = run(["version"], timeout=30)
        return (out or err).strip().splitlines()[0] if (out or err).strip() else "unknown"
    except Exception as e:  # noqa: BLE001
        return f"unavailable ({e})"


def node_name(node: dict) -> str:
    n = node.get("name")
    if isinstance(n, dict):
        return n.get("value") or node.get("uid", "?")
    return n or node.get("uid", "?")


def list_folder(path: str) -> list[dict]:
    items = run_json(["filesystem", "list", path], timeout=120) or []
    result = []
    for node in items:
        if "path" in node and "type" not in node:  # root sections
            result.append({"name": node["path"].strip("/"), "type": "folder", "path": node["path"]})
            continue
        rev = node.get("activeRevision") or {}
        result.append({
            "name": node_name(node),
            "type": node.get("type"),
            "size": rev.get("claimedSize"),
            "modified": rev.get("claimedModificationTime") or node.get("modificationTime"),
        })
    return result


def _parse_time(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e11 else float(v)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def list_remote_files(path: str, timeout: float = 600) -> dict[str, dict]:
    """name -> {size, mtime, sha1} for the files directly inside a remote folder."""
    return _files_from_listing(run_json(["filesystem", "list", path], timeout=timeout) or [])


def _files_from_listing(items: list) -> dict[str, dict]:
    out = {}
    for node in items:
        if node.get("type") != "file":
            continue
        rev = node.get("activeRevision") or {}
        digests = rev.get("claimedDigests") or {}
        out[node_name(node)] = {
            "size": rev.get("claimedSize"),
            "mtime": _parse_time(rev.get("claimedModificationTime")),
            "sha1": (digests.get("sha1") or "").lower() or None,
        }
    return out


def list_folder_names(path: str, timeout: float = 600) -> set[str] | None:
    """Names of child folders, or None if the folder itself doesn't exist."""
    try:
        items = run_json(["filesystem", "list", path, "-t", "folder"], timeout=timeout) or []
    except CliError as e:
        if "not found" in str(e).lower() or "does not exist" in str(e).lower():
            return None
        raise
    return {node_name(n) for n in items}


def check_auth() -> dict:
    """Returns {'state': 'ok'|'logged_out'|'error', 'detail': str}."""
    try:
        run_json(["filesystem", "list", "/"], timeout=90)
        return {"state": "ok", "detail": "", "checked_at": time.time()}
    except NotLoggedIn as e:
        return {"state": "logged_out", "detail": str(e), "checked_at": time.time()}
    except Exception as e:  # noqa: BLE001
        return {"state": "error", "detail": str(e)[:500], "checked_at": time.time()}


# --------------------------------------------------------------- login flow
@dataclass
class LoginSession:
    state: str = "idle"  # idle | starting | waiting | success | error
    url: str | None = None
    error: str | None = None
    started_at: float = 0
    proc: subprocess.Popen | None = field(default=None, repr=False)

    def public(self) -> dict:
        return {"state": self.state, "url": self.url, "error": self.error, "started_at": self.started_at}


class LoginManager:
    TIMEOUT = 15 * 60

    def __init__(self, on_success=None):
        self.session = LoginSession()
        self.lock = threading.Lock()
        self.on_success = on_success

    def start(self) -> dict:
        with self.lock:
            if self.session.state in ("starting", "waiting") and self.session.proc and self.session.proc.poll() is None:
                return self.session.public()
            proc = subprocess.Popen(
                [config.PROTON_DRIVE_BIN, "auth", "login", "--json"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, env=_env(), start_new_session=True,
            )
            self.session = LoginSession(state="starting", started_at=time.time(), proc=proc)
            threading.Thread(target=self._watch, args=(self.session,), daemon=True).start()
        # Wait briefly for the URL so the UI can show it right away.
        for _ in range(100):
            if self.session.state != "starting":
                break
            time.sleep(0.1)
        return self.session.public()

    def _watch(self, s: LoginSession) -> None:
        output = []
        deadline = time.time() + self.TIMEOUT
        assert s.proc and s.proc.stdout
        for line in s.proc.stdout:
            output.append(line)
            stripped = line.strip()
            if stripped.startswith("{") and "signInUrl" in stripped:
                try:
                    s.url = json.loads(stripped)["signInUrl"]
                    s.state = "waiting"
                except (json.JSONDecodeError, KeyError):
                    pass
            if time.time() > deadline:
                break
        try:
            rc = s.proc.wait(timeout=max(1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            self._kill(s)
            s.state, s.error = "error", "Timed out waiting for sign-in (15 minutes)."
            return
        if rc == 0:
            s.state = "success"
            if self.on_success:
                try:
                    self.on_success()
                except Exception:  # noqa: BLE001
                    pass
        elif s.state != "error":
            s.state = "error"
            s.error = "".join(output).strip()[-1000:] or f"login exited with code {rc}"

    @staticmethod
    def _kill(s: LoginSession) -> None:
        if s.proc and s.proc.poll() is None:
            try:
                os.killpg(s.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def cancel(self) -> dict:
        with self.lock:
            self._kill(self.session)
            self.session.state = "idle"
            self.session.url = None
        return self.session.public()


def logout() -> None:
    rc, out, err = run(["auth", "logout"], timeout=60)
    if rc != 0 and not looks_logged_out(out + err):
        raise CliError((err or out).strip())


# --------------------------------------------------------------- persistent sessions
PROMPT = b"proton-drive> "


def quote_arg(a: str) -> str:
    """Quote for the CLI's interactive-shell parser (splitQuotedLine)."""
    return '"' + a.replace("\\", "\\\\").replace('"', '\\"') + '"'


class SessionDead(CliError):
    pass


class CliSession:
    """One long-lived `proton-drive` interactive shell.

    Starting the CLI means decrypting the session, fetching account keys and
    opening caches. A one-shot call repeats that for every command, and its
    path resolution starts cold every time. The interactive shell does it once
    and keeps caches warm, so commands sent to it are much cheaper.
    Commands must be sent one at a time: wait for the prompt before the next.
    """

    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.commands = 0

    def start(self, timeout: float = 180) -> None:
        self.proc = subprocess.Popen(
            [config.PROTON_DRIVE_BIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=_env(), start_new_session=True,
        )
        out = self._read_until_prompt(timeout)
        if looks_logged_out(out):
            self.close()
            raise NotLoggedIn(out.strip())

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _read_until_prompt(self, timeout: float | None) -> str:
        import select

        assert self.proc and self.proc.stdout
        fd = self.proc.stdout.fileno()
        buf = b""
        deadline = time.time() + timeout if timeout else None
        while not buf.endswith(PROMPT):
            wait = None if deadline is None else max(0.0, deadline - time.time())
            if deadline is not None and wait == 0:
                self.close()
                raise CliError("Proton CLI did not respond in time")
            r, _, _ = select.select([fd], [], [], min(wait, 5) if wait is not None else 5)
            if not r:
                if self.proc.poll() is not None:
                    break
                continue
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            buf += chunk
        text = buf.decode("utf-8", "replace")
        if not buf.endswith(PROMPT):
            self.close()
            raise SessionDead(text.strip()[-500:] or "Proton CLI exited")
        return text[: -len(PROMPT)]

    def run(self, args: list[str], timeout: float | None = None) -> str:
        if any("\n" in a or "\r" in a for a in args):
            raise CliError("argument contains a newline")
        with self.lock:
            if not self.alive:
                self.start()
            assert self.proc and self.proc.stdin
            line = " ".join(quote_arg(a) for a in args) + "\n"
            try:
                self.proc.stdin.write(line.encode())
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                self.close()
                raise SessionDead(str(e)) from e
            self.commands += 1
            return self._read_until_prompt(timeout)

    def run_json(self, args: list[str], timeout: float | None = 600):
        out = self.run([*args, "--json"], timeout)
        stripped = out.strip()
        if looks_logged_out(stripped) and not stripped.startswith(("[", "{")):
            raise NotLoggedIn(stripped)
        try:
            return parse_json_output(stripped)
        except CliError:
            raise CliError(stripped[-500:] or "no output") from None

    def close(self) -> None:
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


class SessionPool:
    """A few interactive shells for read-only lookups, plus one for transfers."""

    def __init__(self, size: int = 3):
        import queue as _q

        self.idle: "_q.Queue[CliSession]" = _q.Queue()
        self.all: list[CliSession] = []
        for _ in range(size):
            s = CliSession()
            self.all.append(s)
            self.idle.put(s)
        self.transfer = CliSession()
        self.all.append(self.transfer)
        self.closed = False

    def call_json(self, args: list[str], timeout: float = 600):
        if self.closed:
            raise CliError("session pool closed")
        s = self.idle.get()
        try:
            try:
                return s.run_json(args, timeout)
            except SessionDead:
                return s.run_json(args, timeout)  # one restart
        finally:
            self.idle.put(s)

    def close(self) -> None:
        self.closed = True
        for s in self.all:
            s.close()


def list_remote_files_via(pool: "SessionPool | None", path: str) -> dict[str, dict]:
    items = pool.call_json(["filesystem", "list", path]) if pool else run_json(["filesystem", "list", path], 600)
    return _files_from_listing(items or [])


def list_folder_names_via(pool: "SessionPool | None", path: str) -> set[str] | None:
    try:
        items = (pool.call_json(["filesystem", "list", path, "-t", "folder"]) if pool
                 else run_json(["filesystem", "list", path, "-t", "folder"], 600)) or []
    except CliError as e:
        if "not found" in str(e).lower() or "does not exist" in str(e).lower():
            return None
        raise
    return {node_name(n) for n in items}
