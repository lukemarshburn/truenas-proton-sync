#!/usr/bin/env python3
"""Fake `proton-drive` CLI that mimics the official CLI's JSON behaviour against a
local folder (FAKE_PD_ROOT). Used by the test suite and CI smoke test."""
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("FAKE_PD_ROOT", "/tmp/fake-pd"))
SECTIONS = ("my-files", "devices", "shared-with-me")
STATE = ROOT / ".state"
FAIL = os.environ.get("FAKE_PD_FAIL", "")  # substring: files whose name contains it fail
CALLS = ROOT / ".calls"


def sdk_log(level, msg):
    d = os.environ.get("PROTON_DRIVE_CACHE_DIR")
    if not d:
        return
    Path(d).mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
    with open(Path(d) / "proton-drive.log", "a") as fh:
        fh.write(f"{ts} {level} [sdk] {msg}\n")
    if os.environ.get("FAKE_PD_SLOW"):
        time.sleep(float(os.environ["FAKE_PD_SLOW"]))


def out(o):
    print(json.dumps(o))


def logged_in():
    return (STATE / "session").exists()


def need_login():
    print("You need to login first", file=sys.stderr)
    sys.stderr.flush()
    sys.exit(1)


def rpath(p):
    p = p.strip("/")
    if not p or p.split("/")[0] not in SECTIONS:
        raise SystemExit(f"Path type is not supported: /{p}")
    return ROOT / p


def sha1(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


class Summary:
    def __init__(self):
        self.t = self.b = 0
        self.skipped = []
        self.failures = []

    def dump(self):
        out({"transferredItems": self.t, "transferredBytes": self.b, "skippedItems": len(self.skipped),
             "failedItems": len(self.failures), "failures": self.failures})


def upload(args):
    fstrat = dstrat = ""
    rest = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-f", "--file-conflict-strategy"):
            fstrat = args[i + 1]; i += 2; continue
        if a in ("-d", "--folder-conflict-strategy"):
            dstrat = args[i + 1]; i += 2; continue
        if a in ("-t", "--skip-thumbnails", "--json", "-j"):
            i += 1; continue
        rest.append(a); i += 1
    *locals_, parent = rest
    dest = rpath(parent)
    if not dest.is_dir():
        print(f"Node not found: {parent}", file=sys.stderr)
        sys.exit(1)
    s = Summary()

    def up(local: Path, into: Path):
        target = into / local.name
        if local.is_dir():
            sdk_log("INFO", f"Creating folder in {into.name}")
            if target.exists():
                if dstrat == "merge":
                    pass
                elif dstrat == "skip":
                    s.skipped.append(local.name); return
                else:
                    s.failures.append({"name": local.name, "error": "Name conflict (folder) already exists"}); return
            else:
                target.mkdir()
                s.t += 1
            for c in sorted(local.iterdir()):
                up(c, target)
            return
        sdk_log("INFO", f"Getting file uploader for parent {into.name}")
        if os.environ.get("FAKE_PD_WARN"):
            sdk_log("WARN", "POST /drive/v2/volumes/abc/files: Too many requests, retrying")
        if FAIL and FAIL in local.name:
            s.failures.append({"name": local.name, "error": "Simulated failure"}); return
        if target.exists():
            # Like the real CLI: only skips when Proton has a stored SHA-1 that matches exactly.
            nodigest = set(filter(None, os.environ.get("FAKE_PD_NODIGEST", "").split(",")))
            stored = None if target.name in nodigest else sha1(target)
            if os.environ.get("FAKE_PD_SHA_UPPER") and stored:
                stored = stored.upper()
            if stored == sha1(local):
                s.skipped.append(local.name); return
            if fstrat not in ("create-new-revision", "replace"):
                s.failures.append({"name": local.name, "error": "Name conflict (file) already exists"}); return
            if fstrat == "create-new-revision":
                (STATE / "revisions").mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, STATE / "revisions" / f"{local.name}.{time.time_ns()}")
        size = local.stat().st_size
        rev = f"vol~{time.time_ns()}"
        sdk_log("INFO", f"revision {rev}: Starting upload")
        for i in range(max(1, -(-size // (4 * 1024 * 1024)))):
            sdk_log("INFO", f"revision {rev}: block {i + 1}: Upload started")
            sdk_log("INFO", f"revision {rev}: block {i + 1}: Uploaded")
        shutil.copy2(local, target)
        sdk_log("INFO", f"revision {rev}: Upload succeeded")
        s.t += 1
        s.b += size

    for l in locals_:
        up(Path(l), dest)
    s.dump()
    sys.exit(1 if s.failures else 0)


def download(args):
    rest = [a for a in args if not a.startswith("-")]
    # drop option values
    clean, skip = [], False
    for a in args:
        if skip:
            skip = False; continue
        if a in ("-f", "-d"):
            skip = True; continue
        if a.startswith("-"):
            continue
        clean.append(a)
    *remotes, local = clean
    s = Summary()
    for r in remotes:
        src = rpath(r)
        dst = Path(local) / src.name
        for p in [src] + sorted(src.rglob("*")):
            t = dst / p.relative_to(src) if p != src else dst
            if p.is_dir():
                t.mkdir(parents=True, exist_ok=True)
            elif t.exists():
                s.skipped.append(p.name)
            else:
                shutil.copy2(p, t); s.t += 1; s.b += p.stat().st_size
    s.dump()


def repl():
    """Mimics the real CLI's interactive shell: prompt, one command per line."""
    import shlex
    while True:
        sys.stdout.write("proton-drive> ")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return
        line = line.strip()
        if line in ("exit", "quit"):
            return
        if not line:
            continue
        try:
            argv = shlex.split(line)
        except ValueError:
            print("Unclosed quote in command line", file=sys.stderr)
            continue
        try:
            command(argv)
        except SystemExit:
            pass
        sys.stdout.flush()
        sys.stderr.flush()


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(exist_ok=True)
    for sec in SECTIONS:
        (ROOT / sec).mkdir(exist_ok=True)
    if not sys.argv[1:]:
        with open(STATE / "sessions", "a") as f:
            f.write("start\n")
        return repl()
    command(sys.argv[1:])


def command(argv):
    with open(CALLS, "a") as f:
        f.write(json.dumps(argv) + "\n")
    if argv[0] == "version":
        print("Proton Drive CLI fake@0.0.0\nProton Drive SDK fake@0.0.0")
        return
    cmd = argv[:2]
    if cmd == ["auth", "login"]:
        out({"signInUrl": "https://account.proton.me/desktop/login?app=drive#payload=FAKE"})
        sys.stdout.flush()
        time.sleep(float(os.environ.get("FAKE_PD_LOGIN_DELAY", "3")))
        (STATE / "session").write_text("ok")
        return
    if cmd == ["auth", "logout"]:
        (STATE / "session").unlink(missing_ok=True)
        return
    if not logged_in():
        need_login()
    if cmd[0] in ("filesystem", "fs") and cmd[1] in ("list", "ls"):
        rest = argv[2:]
        only = None
        if "-t" in rest:
            only = rest[rest.index("-t") + 1]
            rest = rest[:rest.index("-t")] + rest[rest.index("-t") + 2:]
        p = [a for a in rest if not a.startswith("-")][0]
        if p.strip("/") == "":
            out([{"path": f"/{s}"} for s in SECTIONS]); return
        d = rpath(p)
        if not d.is_dir():
            print(f"Node not found: {d.name}", file=sys.stderr)
            sys.exit(1)
        nodigest = set(filter(None, os.environ.get("FAKE_PD_NODIGEST", "").split(",")))
        items = []
        for c in sorted(d.iterdir()):
            if c.name.startswith("."):
                continue
            kind = "folder" if c.is_dir() else "file"
            if only and kind != only:
                continue
            rev = None
            if kind == "file":
                st = c.stat()
                digest = sha1(c)
                if os.environ.get("FAKE_PD_SHA_UPPER"):
                    digest = digest.upper()
                rev = {"claimedSize": st.st_size,
                       "claimedModificationTime": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(st.st_mtime))
                       + f".{int(st.st_mtime * 1000) % 1000:03d}Z",
                       "claimedDigests": None if c.name in nodigest else {"sha1": digest, "sha1Verified": False}}
            items.append({"uid": c.name, "name": {"ok": True, "value": c.name}, "type": kind,
                          "activeRevision": rev})
        out(items); return
    if cmd[0] in ("filesystem", "fs") and cmd[1] in ("upload", "up"):
        return upload(argv[2:])
    if cmd[0] in ("filesystem", "fs") and cmd[1] == "trash":
        paths = [a for a in argv[2:] if not a.startswith("-")]
        targets = []
        for pth in paths:  # like the real CLI: resolve everything first, any miss fails the command
            t = rpath(pth)
            if not t.exists():
                print(f"Node not found: {t.name}", file=sys.stderr)
                sys.stderr.flush()
                sys.exit(1)
            targets.append(t)
        trash = ROOT / ".trash"
        trash.mkdir(exist_ok=True)
        res = []
        for t in targets:
            shutil.move(str(t), str(trash / f"{time.time_ns()}-{t.name}"))
            res.append({"uid": t.name, "ok": True})
        sys.stdout.write("[\n" + ",\n".join(json.dumps(r) for r in res) + "\n]\n")
        return
    if cmd[0] in ("filesystem", "fs") and cmd[1] in ("download", "down"):
        return download(argv[2:])
    print(f"unsupported fake command {argv}", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
