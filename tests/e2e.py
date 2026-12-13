#!/usr/bin/env python3
"""End-to-end test: runs the real server against the fake proton-drive CLI.

Usage: python tests/e2e.py   (needs fastapi, uvicorn, croniter, qrcode, watchdog importable)
"""
import http.cookiejar
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PORT = int(os.environ.get("E2E_PORT", "18765"))
BASE = f"http://127.0.0.1:{PORT}"

work = Path(tempfile.mkdtemp(prefix="protonsync-e2e-"))
src = work / "mnt" / "tank" / "data"
restore = work / "restore"
fake_root = work / "fake-pd"
cfg = work / "config"
for d in (src, restore, cfg):
    d.mkdir(parents=True)

fake_bin = work / "proton-drive"
fake_bin.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
fake_bin.chmod(0o755)

# Local data
(src / "docs").mkdir()
(src / "docs" / "a.txt").write_text("hello a")
(src / "docs" / "b.txt").write_text("hello b")
(src / "photos" / "2024" / "summer").mkdir(parents=True)
(src / "photos" / "2024" / "summer" / "img1.jpg").write_bytes(os.urandom(200_000))
(src / "photos" / "2024" / "summer" / "img2.jpg").write_bytes(os.urandom(300_000))
(src / "empty-dir").mkdir()
(src / "top.bin").write_bytes(os.urandom(50_000))
(src / ".DS_Store").write_text("junk")
(src / "cache").mkdir()
(src / "cache" / "x.tmp").write_text("tmp")
(src / "cache" / "keep.dat").write_text("keep")
(src / "weird name ü & spaces.txt").write_text("unicode")

env = os.environ.copy()
env.update({
    "CONFIG_DIR": str(cfg), "PROTON_DRIVE_BIN": str(fake_bin), "FAKE_PD_ROOT": str(fake_root),
    "SOURCE_ROOTS": str(work / "mnt"), "RESTORE_ROOT": str(restore), "PORT": str(PORT),
    "FAKE_PD_LOGIN_DELAY": "2", "CHUNK_MAX_FILES": "2", "FOLDER_BATCH": "60", "ACTIVITY_POLL": "0.2",
})
server = subprocess.Popen(
    [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
    cwd=REPO, env=env, stdout=open(work / "server.log", "w"), stderr=subprocess.STDOUT,
)

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def call(method, path, body=None, expect=200):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with opener.open(req, timeout=30) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    assert code == expect, f"{method} {path} -> {code}: {raw[:300]!r}"
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw.decode()


def wait_run(run_id, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        runs = call("GET", "/api/runs?limit=50")
        r = next((x for x in runs if x["id"] == run_id), None)
        if r and r["status"] not in ("queued", "running"):
            return r
        time.sleep(0.4)
    raise AssertionError(f"run {run_id} did not finish")


def uploads_since(mark):
    lines = (fake_root / ".calls").read_text().splitlines()[mark:]
    return [json.loads(l) for l in lines if '"upload"' in l]


def calls_mark():
    p = fake_root / ".calls"
    return len(p.read_text().splitlines()) if p.exists() else 0


ok = False
try:
    for _ in range(100):
        try:
            urllib.request.urlopen(BASE + "/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.2)
    print("server up")

    # --- web auth
    call("GET", "/api/state", expect=401)
    assert call("GET", "/api/session")["setup_needed"] is True
    call("POST", "/api/session/setup", {"password": "short"}, expect=400)
    call("POST", "/api/session/setup", {"password": "correct horse battery"})
    assert call("GET", "/api/session")["authenticated"] is True
    st = call("GET", "/api/state")
    print("cli:", st["cli_version"])

    # --- proton sign in flow
    time.sleep(1.5)
    assert call("POST", "/api/proton/check")["state"] == "logged_out"
    s = call("POST", "/api/proton/login")
    assert s["state"] == "waiting" and s["url"].startswith("https://account.proton.me"), s
    svg = call("GET", "/api/proton/login/qr.svg")
    assert "<svg" in svg
    for _ in range(40):
        s = call("GET", "/api/proton/login")
        if s["state"] == "success":
            break
        time.sleep(0.25)
    assert s["state"] == "success", s
    assert call("GET", "/api/state")["auth"]["state"] == "ok"
    print("proton login OK")

    # --- browse
    lb = call("GET", "/api/local/browse?path=" + urllib.request.quote(str(work / "mnt")))
    assert any(e["name"] == "tank" for e in lb["entries"])
    call("GET", "/api/local/browse?path=/etc", expect=400)
    rb = call("GET", "/api/remote/browse?path=/")
    assert {e["name"] for e in rb["entries"]} >= {"my-files"}

    # --- task validation
    call("POST", "/api/tasks", {"name": "bad", "local_path": "/etc", "remote_path": "/my-files/x"}, expect=400)
    call("POST", "/api/tasks", {"name": "bad", "local_path": str(src), "remote_path": "/my-files/x",
                                "schedule": "not cron"}, expect=400)
    task = call("POST", "/api/tasks", {
        "name": "Data", "local_path": str(src), "remote_path": "NAS Backup/data",
        "schedule": "manual", "excludes": ["**/.DS_Store", "*.tmp"],
    })
    assert task["remote_path"] == "/my-files/NAS Backup/data", task
    tid = task["id"]

    # --- preview
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "preview"})["run_id"])
    assert r["status"] == "success" and r["files_total"] == 7, r
    log = call("GET", f"/api/runs/{r['id']}/log")
    assert "img1.jpg" in log and ".DS_Store" not in log and "x.tmp" not in log
    assert not (fake_root / "my-files" / "NAS Backup").exists()
    print("preview OK")

    # --- first backup (remote folder is new, so nothing needs comparing)
    m = calls_mark()
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"])
    print("first backup:", r["status"], r["message"])
    assert r["status"] == "success", call("GET", f"/api/runs/{r['id']}/log")
    dest = fake_root / "my-files" / "NAS Backup" / "data"
    assert (dest / "photos" / "2024" / "summer" / "img2.jpg").read_bytes() == \
        (src / "photos" / "2024" / "summer" / "img2.jpg").read_bytes()
    assert (dest / "empty-dir").is_dir()
    assert (dest / "weird name ü & spaces.txt").read_text() == "unicode"
    assert not (dest / ".DS_Store").exists() and not (dest / "cache" / "x.tmp").exists()
    assert (dest / "cache" / "keep.dat").exists()
    assert r["files_done"] == 7 and r["files_failed"] == 0
    first_lists = [l for l in (fake_root / ".calls").read_text().splitlines()[m:] if '"list"' in l]
    assert not any("NAS Backup/data" in l for l in first_lists), first_lists

    # --- second backup: nothing to do, zero upload calls
    m = calls_mark()
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "success" and r["files_total"] == 0, r
    assert uploads_since(m) == [], uploads_since(m)
    print("no-op backup OK (0 uploads)")

    # --- modify + add + delete
    time.sleep(0.01)
    (src / "docs" / "a.txt").write_text("hello a v2")
    (src / "docs" / "new folder" / "deep").mkdir(parents=True)
    (src / "docs" / "new folder" / "deep" / "n.txt").write_text("new")
    (src / "docs" / "b.txt").unlink()
    m = calls_mark()
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "success" and r["files_total"] == 2, r
    assert (dest / "docs" / "a.txt").read_text() == "hello a v2"
    assert (dest / "docs" / "new folder" / "deep" / "n.txt").read_text() == "new"
    assert (dest / "docs" / "b.txt").exists(), "backup mode must never delete remotely"
    ups = uploads_since(m)
    assert len(ups) == 3, ups  # 1 skeleton + 2 file chunks (a.txt in docs, n.txt in deep)
    assert any("create-new-revision" in u for u in ups)
    assert len(list((fake_root / ".state" / "revisions").iterdir())) == 1
    print("incremental OK:", len(ups), "upload calls")

    # --- failure + retry path (retry waits 30s, so cancel during the wait)
    (src / "docs" / "will-FAIL.txt").write_text("x")
    env_fail = True
    os.environ["FAKE_PD_FAIL"] = "FAIL"
    # inject failure through a marker file the fake reads via env -> use wrapper rewrite
    fake_bin.write_text(f"#!/bin/sh\nFAKE_PD_FAIL=FAIL exec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
    run_id = call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"]
    for _ in range(100):
        cur = call("GET", "/api/state")["current"]
        if cur and cur["phase"] == "waiting to retry":
            break
        time.sleep(0.2)
    assert cur and cur["phase"] == "waiting to retry", cur
    call("POST", f"/api/runs/{run_id}/cancel")
    r = wait_run(run_id)
    assert r["status"] == "cancelled", r
    log = call("GET", f"/api/runs/{run_id}/log")
    assert "FAIL docs/will-FAIL.txt: Simulated failure" in log
    fake_bin.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "success" and r["files_total"] == 1, r
    print("failure/cancel/resume OK")

    # --- verify: re-sends everything, remote skips identical; remote-deleted file comes back
    (dest / "top.bin").unlink()
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "verify"})["run_id"])
    assert r["status"] == "success", r
    assert (dest / "top.bin").exists()
    assert r["files_skipped"] >= 7, r
    assert call("GET", "/api/state")["tasks"][0]["last_verify"]
    print("verify OK (skipped identical:", r["files_skipped"], ")")

    # --- many folders: batched creation, live progress from the CLI log, warnings surfaced
    for a in range(8):
        for b in range(30):
            (src / "big" / f"a{a}" / f"b{b}").mkdir(parents=True)
        (src / "big" / f"a{a}" / "b0" / "f.txt").write_text(str(a))
    fake_bin.write_text(f"#!/bin/sh\nFAKE_PD_SLOW=0.03 FAKE_PD_WARN=1 exec {sys.executable} "
                        f"{HERE / 'fake_proton_drive.py'} \"$@\"\n")
    m = calls_mark()
    run_id = call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"]
    live_seen = set()
    for _ in range(300):
        cur = call("GET", "/api/state")["current"]
        if cur and cur["id"] == run_id and cur.get("current"):
            live_seen.add(cur["current"])
        if not cur:
            break
        time.sleep(0.1)
    r = wait_run(run_id)
    assert r["status"] == "success", (r, call("GET", f"/api/runs/{run_id}/log"))
    for a in range(8):
        assert (dest / "big" / f"a{a}" / "b29").is_dir() and (dest / "big" / f"a{a}" / "b0" / "f.txt").exists()
    skeleton_calls = [u for u in uploads_since(m) if "-t" in u and "skip" in u]
    assert len(skeleton_calls) >= 4, len(skeleton_calls)  # 249 folders / FOLDER_BATCH=60
    log = call("GET", f"/api/runs/{run_id}/log")
    assert "folder operation(s)" in log and "proton WARN" in log, log[-1500:]
    assert any(re.search(r"\d+/\d+ folders · ", s) for s in live_seen), live_seen
    fake_bin.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
    print(f"batched folders OK: {len(skeleton_calls)} folder batches, live: {[s for s in sorted(live_seen) if 'folders' in s or 'files ·' in s][:4]}")

    # --- one big file: live byte progress from the CLI's per-block log lines
    (src / "big.zip").write_bytes(os.urandom(40 * 1024 * 1024))
    fake_bin.write_text(f"#!/bin/sh\nFAKE_PD_SLOW=0.12 exec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
    run_id = call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"]
    mids = []
    for _ in range(200):
        cur = call("GET", "/api/state")["current"]
        if not cur:
            break
        if "sent" in (cur.get("current") or ""):
            mids.append((cur["current"], cur["bytes_done"], cur["bytes_total"]))
        time.sleep(0.15)
    r = wait_run(run_id)
    assert r["status"] == "success", r
    partial = [m for m in mids if 0 < m[1] < m[2]]
    assert partial, mids
    assert any(re.search(r"[\d.]+ MB of 40\.0 MB sent", m[0]) for m in mids), mids
    fake_bin.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
    print(f"big file live progress OK: e.g. '{partial[len(partial) // 2][0]}'")

    # --- existing files on Proton (uploaded by another app): recognised, not re-uploaded
    adopt_src = work / "mnt" / "tank" / "adopt"
    adopt_dst = fake_root / "my-files" / "Existing"
    (adopt_src / "sub").mkdir(parents=True)
    (adopt_src / "newsub").mkdir()
    (adopt_dst / "sub").mkdir(parents=True)
    for n, body in {"same.txt": "same", "touched.txt": "touched", "nodigest.txt": "nodig",
                    "differ.txt": "AAAA", "new.txt": "new"}.items():
        (adopt_src / n).write_text(body)
    (adopt_src / "sub" / "deep.txt").write_text("deep")
    (adopt_src / "newsub" / "x.txt").write_text("x")
    shutil.copy2(adopt_src / "same.txt", adopt_dst / "same.txt")            # same size+date
    shutil.copy2(adopt_src / "sub" / "deep.txt", adopt_dst / "sub" / "deep.txt")
    (adopt_dst / "touched.txt").write_text("touched")                        # same content, new date
    (adopt_dst / "nodigest.txt").write_text("nodig")                         # same content, no SHA-1
    (adopt_dst / "differ.txt").write_text("BBBB")                            # same size, other content
    os.utime(adopt_dst / "touched.txt", (1_600_000_000, 1_600_000_000))
    os.utime(adopt_dst / "nodigest.txt", (1_600_000_000, 1_600_000_000))
    os.utime(adopt_dst / "differ.txt", (1_600_000_000, 1_600_000_000))
    fake_bin.write_text(f"#!/bin/sh\nFAKE_PD_SHA_UPPER=1 FAKE_PD_NODIGEST=nodigest.txt exec {sys.executable} "
                        f"{HERE / 'fake_proton_drive.py'} \"$@\"\n")
    t_adopt = call("POST", "/api/tasks", {"name": "Adopt", "local_path": str(adopt_src),
                                          "remote_path": "/my-files/Existing", "schedule": "manual"})
    sessions_file = fake_root / ".state" / "sessions"
    # Preview must ask Proton too, not just the app's own records
    r = wait_run(call("POST", f"/api/tasks/{t_adopt['id']}/run", {"kind": "preview"})["run_id"])
    plog = call("GET", f"/api/runs/{r['id']}/log")
    assert r["status"] == "success", (r, plog)
    assert "2 already on Proton (same size and date)" in plog, plog
    assert "2 on Proton with the same size but a different date" in plog, plog
    assert "3 would be uploaded" in plog, plog
    assert r["message"].startswith("3 files") and "2 already on Proton" in r["message"], r["message"]
    print(f"preview with Proton lookup OK: '{r['message']}'")
    sess_before = len(sessions_file.read_text().splitlines()) if sessions_file.exists() else 0
    m = calls_mark()
    r = wait_run(call("POST", f"/api/tasks/{t_adopt['id']}/run", {"kind": "backup"})["run_id"])
    log = call("GET", f"/api/runs/{r['id']}/log")
    assert r["status"] == "success", (r, log)
    sent = {Path(a).name for u in uploads_since(m) for a in u if a.startswith(str(adopt_src))}
    assert sent == {"nodigest.txt", "differ.txt", "new.txt", "x.txt"}, sent
    assert "same.txt" not in sent and "touched.txt" not in sent and "deep.txt" not in sent, sent
    lists = [json.loads(l) for l in (fake_root / ".calls").read_text().splitlines()[m:] if '"list"' in l]
    assert not any(a.endswith("/newsub") for l in lists for a in l), lists  # new folder: no lookup needed
    assert r["files_skipped"] == 3 and "already on Proton" in r["message"], r
    assert "1 content differs" in log and "1 no fingerprint on Proton and date differs" in log, log
    assert (adopt_dst / "differ.txt").read_text() == "AAAA" and (adopt_dst / "newsub" / "x.txt").exists()
    first_msg = r["message"]
    n_cmds = calls_mark() - m
    n_sess = len(sessions_file.read_text().splitlines()) - sess_before
    assert 1 <= n_sess <= 3, n_sess  # commands go through a few long-lived CLI shells
    assert n_cmds > n_sess, (n_cmds, n_sess)
    # second run: nothing listed, nothing uploaded
    m = calls_mark()
    r = wait_run(call("POST", f"/api/tasks/{t_adopt['id']}/run", {"kind": "backup"})["run_id"])
    assert r["files_total"] == 0 and calls_mark() == m, (r, calls_mark() - m)
    fake_bin.write_text(f"#!/bin/sh\nexec {sys.executable} {HERE / 'fake_proton_drive.py'} \"$@\"\n")
    call("DELETE", f"/api/tasks/{t_adopt['id']}")
    print(f"existing files OK: '{first_msg}', uploaded only {sorted(sent)}; {n_cmds} commands over {n_sess} CLI session(s)")

    # --- mirror deletions (off by default, opt-in per task, with a safety limit)
    msrc = work / "mnt" / "tank" / "mirror"
    mdst = fake_root / "my-files" / "Mirror"
    (msrc / "keep").mkdir(parents=True)
    (msrc / "old folder" / "deep").mkdir(parents=True)
    for i in range(30):
        (msrc / "keep" / f"k{i}.txt").write_text(f"k{i}")
    (msrc / "a.txt").write_text("a")
    (msrc / "b.txt").write_text("b")
    (msrc / "old folder" / "x.txt").write_text("x")
    (msrc / "old folder" / "deep" / "y.txt").write_text("y")
    tm = call("POST", "/api/tasks", {"name": "Mirror", "local_path": str(msrc), "remote_path": "/my-files/Mirror",
                                     "schedule": "manual"})
    assert tm["mirror_deletes"] is False and tm["delete_guard_pct"] == 10, tm   # default OFF
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "success" and (mdst / "old folder" / "deep" / "y.txt").exists(), r
    (mdst / "remote-only.txt").write_text("not ours")          # on Proton, never part of this task
    # default off: deleting locally removes nothing remotely
    (msrc / "b.txt").unlink()
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "backup"})["run_id"])
    assert (mdst / "b.txt").exists(), "deleted remotely while mirror deletions was off"
    # turn it on
    body = {k: tm[k] for k in ("name", "local_path", "remote_path", "schedule", "enabled", "excludes",
                               "file_strategy", "skip_thumbnails", "watch", "watch_delay", "verify_days")}
    tm = call("PUT", f"/api/tasks/{tm['id']}", {**body, "mirror_deletes": True, "delete_guard_pct": 10})
    assert tm["mirror_deletes"] is True
    import shutil as _sh
    _sh.rmtree(msrc / "old folder")
    (msrc / "a.txt").unlink()
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "preview"})["run_id"])
    plog = call("GET", f"/api/runs/{r['id']}/log")
    assert "1 folder(s) and 2 file(s) would be moved to Proton trash" in plog, plog
    assert (mdst / "a.txt").exists(), "preview must not delete"
    m = calls_mark()
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "backup"})["run_id"])
    log = call("GET", f"/api/runs/{r['id']}/log")
    assert r["status"] == "success" and "4 moved to Proton trash" not in r["message"], (r, log)
    assert "3 moved to Proton trash" in r["message"], (r["message"], log)
    assert not (mdst / "old folder").exists() and not (mdst / "a.txt").exists() and not (mdst / "b.txt").exists()
    assert (mdst / "remote-only.txt").exists() and (mdst / "keep" / "k5.txt").exists()
    trashed = sorted(p.name.split("-", 1)[1] for p in (fake_root / ".trash").iterdir())
    assert {"old folder", "a.txt", "b.txt"} <= set(trashed), trashed
    trash_calls = [l for l in (fake_root / ".calls").read_text().splitlines()[m:] if '"trash"' in l]
    assert len(trash_calls) == 1, trash_calls      # one batched call for folder + files
    # already deleted on Proton too: not an error
    (msrc / "keep" / "k0.txt").unlink()
    (mdst / "keep" / "k0.txt").unlink()
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "success", (r, call("GET", f"/api/runs/{r['id']}/log"))
    # safety limit: a "missing dataset" style mass disappearance is held back
    hidden = work / "hidden-keep"
    _sh.move(str(msrc / "keep"), str(hidden))
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "partial" and "deletions blocked" in r["message"], r
    assert (mdst / "keep" / "k5.txt").exists(), "safety limit did not hold back deletions"
    r = wait_run(call("POST", f"/api/tasks/{tm['id']}/run", {"kind": "backup", "allow_mass_delete": True})["run_id"])
    assert r["status"] == "success" and not (mdst / "keep").exists(), (r, call("GET", f"/api/runs/{r['id']}/log"))
    assert (mdst / "remote-only.txt").exists()
    call("DELETE", f"/api/tasks/{tm['id']}")
    print(f"mirror deletions OK: off by default, preview, folder+files trashed in 1 call, "
          f"remote-only file kept, safety limit held back then allowed")

    # --- restore
    rid = call("POST", "/api/restore", {"remote_path": "/my-files/NAS Backup/data/docs",
                                        "local_target": str(restore / "r1")})["run_id"]
    r = wait_run(rid)
    assert r["status"] == "success", r
    assert (restore / "r1" / "docs" / "a.txt").read_text() == "hello a v2"
    call("POST", "/api/restore", {"remote_path": "/my-files/x", "local_target": str(src)}, expect=400)
    print("restore OK")

    # --- schedule + edit + notifications settings
    t2 = call("PUT", f"/api/tasks/{tid}", {**{k: task[k] for k in task if k in (
        "name", "local_path", "remote_path", "excludes", "file_strategy", "skip_thumbnails",
        "watch", "watch_delay", "verify_days", "enabled")}, "schedule": "0 4 1 1 *"})
    st = call("GET", "/api/state")
    assert st["tasks"][0]["next_run"] > time.time() + 3600 and st["tasks"][0]["synced_files"] >= 18, st["tasks"][0]
    call("PUT", "/api/settings", {"notify_url": "", "notify_on": {"failure": True, "auth": True, "success": False}})
    call("POST", "/api/settings/test-notify", {"notify_url": ""}, expect=400)

    # --- watch mode
    t3 = call("PUT", f"/api/tasks/{tid}", {**{k: t2[k] for k in t2 if k in (
        "name", "local_path", "remote_path", "excludes", "file_strategy", "skip_thumbnails",
        "verify_days", "enabled", "schedule")}, "watch": True, "watch_delay": 10})
    time.sleep(1)
    (src / "docs" / "watched.txt").write_text("live")
    for _ in range(60):
        if (dest / "docs" / "watched.txt").exists():
            break
        time.sleep(0.5)
    assert (dest / "docs" / "watched.txt").exists(), "watch mode did not sync"
    runs = call("GET", "/api/runs?limit=5")
    assert any(r["trigger"] == "watch" for r in runs)
    print("watch mode OK")

    # --- proton logout -> runs fail with auth_required
    call("POST", "/api/proton/logout")
    (src / "docs" / "after-logout.txt").write_text("x")
    r = wait_run(call("POST", f"/api/tasks/{tid}/run", {"kind": "backup"})["run_id"])
    assert r["status"] == "auth_required", r
    assert call("GET", "/api/state")["auth"]["state"] == "logged_out"
    print("auth expiry handling OK")

    # --- web logout
    call("POST", "/api/session/logout")
    jar.clear()
    call("GET", "/api/state", expect=401)
    call("POST", "/api/session/login", {"password": "wrong"}, expect=401)
    call("POST", "/api/session/login", {"password": "correct horse battery"})
    call("DELETE", f"/api/tasks/{tid}")
    assert call("GET", "/api/state")["tasks"] == []
    ok = True
    print("\nALL E2E CHECKS PASSED")
finally:
    server.terminate()
    server.wait(10)
    if not ok:
        print("---- server log ----")
        print((work / "server.log").read_text()[-4000:])
        print("work dir kept at", work)
    else:
        shutil.rmtree(work, ignore_errors=True)
sys.exit(0 if ok else 1)
