/* ProtonSync web UI: dependency-free single page app. */
"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ICON = {
  folder: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#a58bff" stroke-width="2"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/></svg>',
  file: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9Z"/><path d="M14 3v6h6"/></svg>',
  up: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 19V5m-6 6 6-6 6 6"/></svg>',
};
const S = { view: "dashboard", state: null, timer: null, settings: null };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
    credentials: "same-origin",
  });
  if (res.status === 401 && !path.startsWith("/api/session") && !path.startsWith("/api/remote")) {
    stopPolling();
    renderLogin(false);
    throw new Error("Session expired");
  }
  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("json") ? await res.json() : await res.text();
  if (!res.ok) {
    let msg = data && data.detail ? data.detail : data;
    if (Array.isArray(msg)) msg = msg.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; ");
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return data;
}

function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), kind === "err" ? 7000 : 3500);
}

const fmtBytes = (n) => {
  if (n == null) return "–";
  const u = ["B", "KB", "MB", "GB", "TB", "PB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${i ? n.toFixed(n < 10 ? 2 : 1) : n} ${u[i]}`;
};
const fmtNum = (n) => (n ?? 0).toLocaleString();
const fmtDur = (s) => {
  if (s == null || !isFinite(s)) return "–";
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}h ${m}m` : m ? `${m}m ${sec}s` : `${sec}s`;
};
const fmtTime = (t) => {
  if (!t) return "never";
  const d = new Date(t * 1000);
  const diff = (Date.now() / 1000 - t);
  const rel = Math.abs(diff) < 60 ? "just now" : diff > 0 ? `${fmtDur(diff)} ago` : `in ${fmtDur(-diff)}`;
  return `<span title="${esc(d.toLocaleString())}">${rel}</span>`;
};
const STATUS = {
  success: ["s-ok", "Success"], partial: ["s-warn", "Partial"], failed: ["s-err", "Failed"],
  running: ["s-run", "Running"], queued: ["s-run", "Queued"], cancelled: ["", "Cancelled"],
  interrupted: ["s-warn", "Interrupted"], auth_required: ["s-err", "Sign-in needed"],
};
const statusPill = (s) => { const [c, l] = STATUS[s] || ["", s]; return `<span class="pill ${c}"><span class="dot"></span>${esc(l)}</span>`; };
const KIND = { backup: "Backup", verify: "Full verify", preview: "Preview", restore: "Restore" };

/* ------------------------------------------------------------------ boot */
async function boot() {
  try {
    const s = await api("/api/session");
    if (s.setup_needed) return renderLogin(true);
    if (!s.authenticated) return renderLogin(false);
    startApp();
  } catch (e) {
    $("#app").innerHTML = `<div class="center"><div class="card">Cannot reach the ProtonSync server: ${esc(e.message)}</div></div>`;
  }
}

function renderLogin(setup) {
  $("#app").innerHTML = `
  <div class="center"><div class="login card">
    <img src="/static/icon.svg" alt="">
    <h1>ProtonSync</h1>
    <div class="muted">${setup ? "Welcome! Choose a password for this web interface." : "Sign in to continue"}</div>
    <form id="lf">
      <label class="field"><span>${setup ? "New password (8+ characters)" : "Password"}</span>
        <input type="password" id="pw" autocomplete="${setup ? "new-password" : "current-password"}" autofocus required></label>
      ${setup ? `<label class="field"><span>Confirm password</span><input type="password" id="pw2" autocomplete="new-password" required></label>` : ""}
      <button class="btn primary" style="width:100%;justify-content:center">${setup ? "Create password" : "Sign in"}</button>
      <div id="lerr" class="s-err small" style="margin-top:10px"></div>
    </form>
  </div></div>`;
  $("#lf").onsubmit = async (ev) => {
    ev.preventDefault();
    const pw = $("#pw").value;
    if (setup && pw !== $("#pw2").value) { $("#lerr").textContent = "Passwords do not match"; return; }
    try {
      await api(setup ? "/api/session/setup" : "/api/session/login", { method: "POST", body: { password: pw } });
      startApp();
    } catch (e) { $("#lerr").textContent = e.message; }
  };
}

function startApp() {
  $("#app").innerHTML = `
  <div class="topbar">
    <div class="brand"><img src="/static/icon.svg" alt=""> ProtonSync <small id="ver"></small></div>
    <nav class="nav">
      <button data-view="dashboard">Dashboard</button>
      <button data-view="activity">Activity</button>
      <button data-view="settings">Settings</button>
    </nav>
    <div class="spacer"></div>
    <span id="acct"></span>
    <button class="btn sm ghost" id="logout" title="Sign out of the web UI">⎋</button>
  </div>
  <main id="main"></main>`;
  document.querySelectorAll(".nav button").forEach((b) => (b.onclick = () => go(b.dataset.view)));
  $("#logout").onclick = async () => { await api("/api/session/logout", { method: "POST" }); location.reload(); };
  const v = location.hash.slice(1);
  go(["dashboard", "activity", "settings"].includes(v) ? v : "dashboard");
  startPolling();
}

function go(view) {
  S.view = view;
  location.hash = view;
  document.querySelectorAll(".nav button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $("#main").innerHTML = "";
  if (view === "settings") renderSettings();
  else refresh();
}

function startPolling() {
  stopPolling();
  S.timer = setInterval(() => { if (!document.hidden && S.view !== "settings") refresh(); }, 2000);
}
function stopPolling() { if (S.timer) clearInterval(S.timer); S.timer = null; }

async function refresh() {
  try {
    S.state = await api("/api/state");
  } catch (e) { return; }
  renderTop();
  if (S.view === "dashboard") renderDashboard();
  else if (S.view === "activity") renderActivity();
}

function renderTop() {
  const st = S.state;
  $("#ver").textContent = `v${st.version}`;
  const a = st.auth.state;
  const pill = a === "ok" ? `<span class="pill s-ok"><span class="dot"></span>Proton connected</span>`
    : a === "logged_out" ? `<span class="pill s-err"><span class="dot"></span>Not signed in</span>`
    : a === "error" ? `<span class="pill s-warn" title="${esc(st.auth.detail)}"><span class="dot"></span>Proton unreachable</span>`
    : `<span class="pill"><span class="dot"></span>Checking…</span>`;
  $("#acct").innerHTML = pill;
}

/* ------------------------------------------------------------------ dashboard */
function renderDashboard() {
  const st = S.state;
  const totals = st.tasks.reduce((a, t) => ({ f: a.f + t.synced_files, b: a.b + t.synced_bytes }), { f: 0, b: 0 });
  const nexts = st.tasks.map((t) => t.next_run).filter(Boolean).sort();
  const lastOk = st.recent_runs.find((r) => ["backup", "verify"].includes(r.kind) && r.status === "success");
  const failures = st.recent_runs.filter((r) => ["failed", "partial", "auth_required"].includes(r.status)).length;

  let banners = "";
  if (st.auth.state === "logged_out") {
    banners += `<div class="banner err"><div class="grow"><b>Connect your Proton account.</b>
      <div class="small muted">ProtonSync signs in through Proton's official login page. Your password and 2FA code never touch this app.</div></div>
      <button class="btn primary" id="b-signin">Sign in to Proton</button></div>`;
  } else if (st.auth.state === "error") {
    banners += `<div class="banner warn"><div class="grow"><b>Can't reach Proton Drive right now.</b>
      <div class="small mono">${esc(st.auth.detail).slice(0, 300)}</div></div>
      <button class="btn" id="b-recheck">Check again</button></div>`;
  }
  if (st.paused) {
    banners += `<div class="banner info"><div class="grow"><b>Scheduled syncs are paused.</b> Manual runs still work.</div>
      <button class="btn" id="b-resume">Resume</button></div>`;
  }

  $("#main").innerHTML = `
  ${banners}
  <div class="grid cols-4">
    <div class="card stat"><div class="label">Protected</div><div class="value">${fmtBytes(totals.b)}</div><div class="sub">${fmtNum(totals.f)} files backed up</div></div>
    <div class="card stat"><div class="label">Last successful sync</div><div class="value">${lastOk ? fmtTime(lastOk.finished_at) : "never"}</div><div class="sub">${lastOk ? esc(lastOk.task_name || "") : "&nbsp;"}</div></div>
    <div class="card stat"><div class="label">Next scheduled</div><div class="value">${nexts.length ? fmtTime(nexts[0]) : "–"}</div><div class="sub">${st.paused ? "paused" : `${st.tasks.filter((t) => t.enabled).length} active task(s)`}</div></div>
    <div class="card stat"><div class="label">Recent problems</div><div class="value ${failures ? "s-warn" : ""}">${failures}</div><div class="sub">in last ${st.recent_runs.length} runs</div></div>
  </div>
  <h2>Sync tasks <span class="spacer"></span>
    <button class="btn sm" id="b-pause">${st.paused ? "Resume schedules" : "Pause schedules"}</button>
    <button class="btn sm" id="b-restore">⤓ Restore</button>
    <button class="btn primary sm" id="b-add">+ New task</button></h2>
  <div id="tasks">${st.tasks.length ? st.tasks.map(taskCard).join("") :
    `<div class="card empty">No sync tasks yet.<br><br><button class="btn primary" id="b-add2">+ Create your first task</button></div>`}</div>
  <h2>Recent activity <span class="spacer"></span><button class="btn sm ghost" id="b-all">View all →</button></h2>
  <div class="card" style="padding:0">${runsTable(st.recent_runs.slice(0, 8))}</div>`;

  const on = (id, fn) => { const el = $(id); if (el) el.onclick = fn; };
  on("#b-signin", openSignin);
  on("#b-recheck", async () => { toast("Checking…"); await api("/api/proton/check", { method: "POST" }); refresh(); });
  on("#b-resume", () => setPaused(false));
  on("#b-pause", () => setPaused(!st.paused));
  on("#b-add", () => openTaskEditor());
  on("#b-add2", () => openTaskEditor());
  on("#b-restore", () => openRestore());
  on("#b-all", () => go("activity"));
  bindRunRows();
  document.querySelectorAll("[data-act]").forEach((b) => (b.onclick = () => taskAction(+b.dataset.id, b.dataset.act)));
}

async function setPaused(p) { await api("/api/pause", { method: "POST", body: { paused: p } }); refresh(); }

function taskCard(t) {
  const st = S.state;
  const running = st.current && t.running_run === st.current.id ? st.current : null;
  const last = t.last_run;
  let status = running ? statusPill("running") : t.queued_run ? statusPill("queued") : last ? statusPill(last.status) : `<span class="pill">Never run</span>`;
  const sched = t.schedule === "manual" ? "Manual only" : describeCron(t.schedule);
  let prog = "";
  if (running) {
    const pct = running.bytes_total ? Math.min(100, (100 * running.bytes_done) / running.bytes_total) : 0;
    const indet = ["scanning", "preparing", "creating folders", "checking Proton", "waiting to retry", "deleting"].includes(running.phase) || !running.files_total;
    prog = `<div class="progress">
      <div class="bar ${indet ? "indet" : ""}"><div style="width:${pct}%"></div></div>
      <div class="row"><span><b>${esc(running.phase || "")}</b>${running.files_total ? ` · ${fmtNum(running.files_done)} / ${fmtNum(running.files_total)} files · ${fmtBytes(running.bytes_done)} / ${fmtBytes(running.bytes_total)}` : ""}${running.files_skipped ? ` · ${fmtNum(running.files_skipped)} already on Proton` : ""}${running.files_failed ? ` · <span class="s-err">${fmtNum(running.files_failed)} failed</span>` : ""}</span>
      <span>${running.rate ? `${fmtBytes(running.rate)}/s · ETA ${fmtDur(running.eta)}` : ""}</span></div>
      <div class="current">${esc(running.current || "")}</div></div>`;
  }
  const busy = !!(running || t.queued_run);
  return `<div class="task ${t.enabled ? "" : "disabled"}">
    <div class="task-head">
      <div class="task-title">${esc(t.name)}</div>${status}
      ${t.watch ? `<span class="pill" title="Watching for file changes">● Live${t.watch_status && t.watch_status !== "ok" ? " ⚠" : ""}</span>` : ""}
      ${!t.enabled ? `<span class="pill">Disabled</span>` : ""}
      ${t.mirror_deletes ? `<span class="pill s-warn" title="Files deleted on the NAS are moved to Proton trash">Mirror deletions</span>` : ""}
      <div class="spacer"></div>
      ${running ? `<button class="btn sm danger" data-act="cancel" data-id="${running.id}">■ Cancel</button>`
        : `<button class="btn sm primary" data-act="backup" data-id="${t.id}" ${busy ? "disabled" : ""}>↑ Sync now</button>
           <button class="btn sm" data-act="preview" data-id="${t.id}" ${busy ? "disabled" : ""} title="List what would be uploaded, without uploading">Preview</button>
           <button class="btn sm" data-act="verify" data-id="${t.id}" ${busy ? "disabled" : ""} title="Re-check every file against Proton Drive">Verify</button>
           ${t.mirror_deletes && last && (last.message || "").includes("deletions blocked") ? `<button class="btn sm danger" data-act="allowdel" data-id="${t.id}" ${busy ? "disabled" : ""} title="Run once and apply the deletions the safety limit held back">Sync and allow deletions</button>` : ""}`}
      <button class="btn sm" data-act="edit" data-id="${t.id}">Edit</button>
    </div>
    <div class="paths"><span>${esc(t.local_path)}</span><span class="arrow">→</span><span>☁ ${esc(t.remote_path)}</span></div>
    <div class="meta">
      <span>Backed up <b>${fmtNum(t.synced_files)}</b> files · <b>${fmtBytes(t.synced_bytes)}</b></span>
      <span>Schedule <b>${esc(sched)}</b></span>
      <span>Next <b>${t.next_run && !st.paused ? fmtTime(t.next_run) : "–"}</b></span>
      <span>Last run <b>${last ? fmtTime(last.finished_at) : "never"}</b>${last && last.message ? ` <span class="muted">(${esc(last.message)})</span>` : ""}</span>
      ${t.verify_days ? `<span>Verify every <b>${t.verify_days}d</b> (last ${t.last_verify ? fmtTime(t.last_verify) : "never"})</span>` : ""}
    </div>${prog}</div>`;
}

async function taskAction(id, act) {
  try {
    if (act === "edit") return openTaskEditor(S.state.tasks.find((t) => t.id === id));
    if (act === "cancel") { await api(`/api/runs/${id}/cancel`, { method: "POST" }); toast("Cancelling…"); return refresh(); }
    if (act === "allowdel") {
      const t = S.state.tasks.find((x) => x.id === id);
      if (!confirm(`The last sync held back deletions:\n\n${t.last_run.message}\n\nRun once and move those files to Proton trash? Check the Preview log first if you're unsure. If a dataset isn't mounted, fix that instead.`)) return;
      const r = await api(`/api/tasks/${id}/run`, { method: "POST", body: { kind: "backup", allow_mass_delete: true } });
      toast(`Sync with deletions queued (run #${r.run_id})`, "ok");
      return refresh();
    }
    if (act === "verify" && !confirm("A full verify re-hashes every local file and checks it against Proton Drive. Missing or changed files are re-uploaded. This can take a long time on large datasets. Continue?")) return;
    const r = await api(`/api/tasks/${id}/run`, { method: "POST", body: { kind: act } });
    toast(`${KIND[act]} queued (run #${r.run_id})`, "ok");
    if (act === "preview") watchRunThenShowLog(r.run_id);
    refresh();
  } catch (e) { toast(e.message, "err"); }
}

async function watchRunThenShowLog(runId) {
  for (let i = 0; i < 600; i++) {
    await new Promise((r) => setTimeout(r, 1500));
    const runs = await api(`/api/runs?limit=30`);
    const r = runs.find((x) => x.id === runId);
    if (r && !["queued", "running"].includes(r.status)) return openLog(r);
  }
}

function describeCron(c) {
  const m = c.trim().split(/\s+/);
  if (m.length !== 5) return c;
  const [mi, h, dom, mon, dow] = m;
  const pad = (x) => String(x).padStart(2, "0");
  const days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  if (/^\d+$/.test(mi) && /^\d+$/.test(h) && dom === "*" && mon === "*" && dow === "*") return `Daily at ${pad(h)}:${pad(mi)}`;
  if (/^\d+$/.test(mi) && /^\d+$/.test(h) && dom === "*" && mon === "*" && /^\d$/.test(dow)) return `${days[+dow]}s at ${pad(h)}:${pad(mi)}`;
  if (/^\d+$/.test(mi) && h === "*" && dom === "*") return `Hourly at :${pad(mi)}`;
  let x;
  if ((x = mi.match(/^\*\/(\d+)$/)) && h === "*") return `Every ${x[1]} min`;
  if (/^\d+$/.test(mi) && (x = h.match(/^\*\/(\d+)$/))) return `Every ${x[1]} hours`;
  return c;
}

/* ------------------------------------------------------------------ runs */
function runsTable(runs) {
  if (!runs.length) return `<div class="empty">No runs yet.</div>`;
  return `<table><thead><tr><th>#</th><th>Task</th><th>Type</th><th>Status</th><th>Started</th><th>Duration</th><th>Result</th></tr></thead><tbody>
  ${runs.map((r) => `<tr class="click" data-run="${r.id}">
    <td class="muted">${r.id}</td><td>${esc(r.task_name || (r.kind === "restore" ? "—" : "(deleted)"))}</td>
    <td>${KIND[r.kind] || esc(r.kind)} <span class="muted small">${esc(r.trigger)}</span></td>
    <td>${statusPill(r.status)}</td><td>${fmtTime(r.started_at)}</td>
    <td>${r.finished_at ? fmtDur(r.finished_at - r.started_at) : "…"}</td>
    <td class="small">${esc(r.message || r.current || "")}</td></tr>`).join("")}</tbody></table>`;
}

function bindRunRows() {
  document.querySelectorAll("tr[data-run]").forEach((tr) => (tr.onclick = async () => {
    const id = +tr.dataset.run;
    const list = S.state.recent_runs.find((r) => r.id === id) ? S.state.recent_runs : await api("/api/runs?limit=500");
    openLog(list.find((r) => r.id === id) || { id });
  }));
}

async function renderActivity() {
  const runs = await api("/api/runs?limit=200");
  if (S.view !== "activity") return;
  $("#main").innerHTML = `<h2 style="margin-top:0">Activity</h2><div class="card" style="padding:0">${runsTable(runs)}</div>`;
  S.state.recent_runs = runs;
  bindRunRows();
}

function colorLog(text) {
  return esc(text).split("\n").map((l) =>
    /ERROR|FAIL/.test(l) ? `<span class="e">${l}</span>` : /WARN/.test(l) ? `<span class="w">${l}</span>` :
    /\] \$ /.test(l) ? `<span class="c">${l}</span>` : l).join("\n");
}

function openLog(run) {
  const m = modal(`Run #${run.id} — ${KIND[run.kind] || ""} ${esc(run.task_name || "")}`, `
    <div class="row" style="margin-bottom:12px">${run.status ? statusPill(run.status) : ""}
      <span class="muted small">${esc(run.message || "")}</span><div class="spacer"></div>
      <a class="btn sm" href="/api/runs/${run.id}/log/download">Download full log</a></div>
    <pre class="log" id="logbox">Loading…</pre>`, "", true);
  let stop = false;
  const load = async () => {
    if (stop) return;
    try {
      const txt = await api(`/api/runs/${run.id}/log?tail=3000`);
      const box = $("#logbox", m.el);
      if (!box) return;
      const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
      box.innerHTML = colorLog(txt || "(empty)");
      if (atBottom) box.scrollTop = box.scrollHeight;
    } catch (e) { /* ignore */ }
  };
  load();
  const iv = setInterval(() => { if (["running", "queued"].includes(run.status) || (S.state.current && S.state.current.id === run.id)) load(); }, 2000);
  m.onClose = () => { stop = true; clearInterval(iv); };
}

/* ------------------------------------------------------------------ modals */
function modal(title, body, footer = "", wide = false) {
  const root = $("#modal-root");
  const el = document.createElement("div");
  el.className = "overlay";
  el.innerHTML = `<div class="modal ${wide ? "wide" : ""}"><header>${title}<div class="spacer"></div>
    <button class="btn sm ghost" data-close>✕</button></header><div class="body">${body}</div>${footer ? `<footer>${footer}</footer>` : ""}</div>`;
  root.appendChild(el);
  const m = { el, onClose: null, close() { el.remove(); if (m.onClose) m.onClose(); } };
  el.addEventListener("mousedown", (e) => { if (e.target === el) m.close(); });
  el.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => m.close()));
  return m;
}

/* -- sign in to Proton */
async function openSignin() {
  const m = modal("Sign in to Proton Drive", `<div id="si">Starting sign-in…</div>`,
    `<button class="btn" data-close>Close</button>`);
  let stop = false;
  m.onClose = () => { stop = true; refresh(); };
  let s;
  try { s = await api("/api/proton/login", { method: "POST" }); } catch (e) { $("#si", m.el).innerHTML = `<div class="s-err">${esc(e.message)}</div>`; return; }
  const draw = (s) => {
    const box = $("#si", m.el);
    if (!box) return;
    if (s.state === "waiting" && s.url) {
      box.innerHTML = `<div class="signin-box">
        <img class="qr" src="/api/proton/login/qr.svg?t=${s.started_at}" alt="QR code">
        <div class="grow">
          <p><b>1.</b> Open the Proton sign-in link on any device (or scan the QR code with your phone).</p>
          <p><a class="btn primary" href="${esc(s.url)}" target="_blank" rel="noopener">Open Proton sign-in ↗</a></p>
          <div class="url-box">${esc(s.url)}</div>
          <p><b>2.</b> Sign in with your password and 2FA code on Proton's page.</p>
          <p class="muted small">This window updates automatically when sign-in is done. Keep it open. The link expires after 15 minutes.</p>
          <div class="row"><span class="pill s-run"><span class="dot"></span>Waiting for you to sign in…</span>
          <button class="btn sm" id="si-cancel">Cancel</button></div>
        </div></div>`;
      $("#si-cancel", m.el).onclick = async () => { await api("/api/proton/login/cancel", { method: "POST" }); m.close(); };
    } else if (s.state === "success") {
      box.innerHTML = `<div class="banner info" style="margin:0"><div class="grow"><b class="s-ok">✓ Signed in to Proton Drive.</b>
        <div class="small muted">Your session is stored encrypted in the app's config volume.</div></div></div>`;
      stop = true;
      setTimeout(() => m.close(), 1800);
    } else if (s.state === "error") {
      box.innerHTML = `<div class="s-err">Sign-in failed:</div><pre class="log">${esc(s.error || "")}</pre>
        <button class="btn" id="si-retry">Try again</button>`;
      $("#si-retry", m.el).onclick = () => { m.close(); openSignin(); };
    } else box.textContent = "Starting sign-in…";
  };
  draw(s);
  while (!stop) {
    await new Promise((r) => setTimeout(r, 2000));
    if (stop) break;
    try { s = await api("/api/proton/login"); draw(s); if (["success", "error", "idle"].includes(s.state)) { if (s.state !== "error") break; } } catch (e) { /* keep polling */ }
    if (s.state === "error") break;
  }
}

/* -- folder pickers */
function openPicker({ title, remote, start, onPick, allowFiles = false }) {
  const m = modal(title, `<div class="crumb" id="pk-path"></div><div class="picker" id="pk-list">Loading…</div>
     ${remote ? `<div class="row" style="margin-top:10px"><input type="text" id="pk-new" placeholder="New folder name (created on first sync)"><button class="btn sm" id="pk-add">Use new folder</button></div>` : ""}`,
    `<button class="btn" data-close>Cancel</button><button class="btn primary" id="pk-ok">Select this folder</button>`);
  let cur = start;
  const load = async (path) => {
    $("#pk-list", m.el).innerHTML = `<div class="file">Loading…</div>`;
    try {
      const r = await api(`/api/${remote ? "remote" : "local"}/browse?path=${encodeURIComponent(path)}`);
      cur = r.path;
      $("#pk-path", m.el).textContent = cur || "(choose a root)";
      const rows = [];
      if (r.parent !== null && r.parent !== undefined) rows.push(`<div data-p="${esc(r.parent)}">${ICON.up} ..</div>`);
      for (const e of r.entries) {
        if (remote) {
          const p = (r.path === "/" ? "" : r.path.replace(/\/$/, "")) + "/" + (e.path ? e.path.replace(/^\//, "") : e.name);
          if (e.type === "folder") rows.push(`<div data-p="${esc(p)}">${ICON.folder} ${esc(e.name)}</div>`);
          else rows.push(`<div class="file">${ICON.file} ${esc(e.name)} <span class="spacer"></span><span class="small">${fmtBytes(e.size)}</span></div>`);
        } else rows.push(`<div data-p="${esc(e.path)}">${ICON.folder} ${esc(e.name)}</div>`);
      }
      $("#pk-list", m.el).innerHTML = rows.join("") || `<div class="file">(empty folder)</div>`;
      m.el.querySelectorAll("[data-p]").forEach((d) => (d.onclick = () => load(d.dataset.p)));
    } catch (e) { $("#pk-list", m.el).innerHTML = `<div class="file s-err">${esc(e.message)}</div>`; }
  };
  load(start);
  $("#pk-ok", m.el).onclick = () => { if (!cur || cur === "/") return toast("Pick a folder", "err"); onPick(cur); m.close(); };
  if (remote) $("#pk-add", m.el).onclick = () => {
    const n = $("#pk-new", m.el).value.trim().replace(/\//g, "");
    if (!n) return;
    onPick(`${cur.replace(/\/$/, "")}/${n}`); m.close();
  };
}

/* -- task editor */
const PRESETS = [["Hourly", "0 * * * *"], ["Every 6h", "0 */6 * * *"], ["Daily 3am", "0 3 * * *"], ["Weekly Sun 3am", "0 3 * * 0"], ["Manual", "manual"]];

async function openTaskEditor(task) {
  if (!S.settings) S.settings = await api("/api/settings");
  const t = task || {
    name: "", local_path: "", remote_path: "/my-files/TrueNAS", schedule: "0 3 * * *", enabled: true,
    excludes: S.settings.default_excludes, file_strategy: "revision", skip_thumbnails: false, watch: false,
    watch_delay: 120, verify_days: 30, mirror_deletes: false, delete_guard_pct: 10,
  };
  const m = modal(task ? `Edit “${esc(t.name)}”` : "New sync task", `
    <label class="field"><span>Name</span><input type="text" id="f-name" value="${esc(t.name)}" placeholder="e.g. Photos"></label>
    <label class="field"><span>Local folder (on the NAS)</span><div class="input-btn">
      <input type="text" id="f-local" value="${esc(t.local_path)}" placeholder="/mnt/tank/photos"><button class="btn" id="f-local-b">Browse…</button></div></label>
    <label class="field"><span>Proton Drive folder</span><div class="input-btn">
      <input type="text" id="f-remote" value="${esc(t.remote_path)}"><button class="btn" id="f-remote-b">Browse…</button></div>
      <div class="hint">Missing folders are created automatically. Nothing on Proton is deleted unless you turn on Mirror deletions below.</div></label>
    <label class="field"><span>Schedule (cron)</span><input type="text" id="f-sched" value="${esc(t.schedule)}">
      <div class="presets">${PRESETS.map(([l, c]) => `<button class="btn sm" data-cron="${c}">${l}</button>`).join("")}</div>
      <div class="hint" id="f-sched-h"></div></label>
    <label class="check"><input type="checkbox" id="f-watch" ${t.watch ? "checked" : ""}><span>Live sync: also sync shortly after files change
      <small>Watches the folder with inotify and starts a sync after <input type="number" id="f-wdelay" value="${t.watch_delay}" min="10" style="width:80px;padding:2px 6px"> seconds of quiet. Best for small and medium folders. Very large trees use many inotify watches.</small></span></label>
    <div class="two">
      <label class="field"><span>When a file changes on the NAS</span><select id="f-strat">
        <option value="revision" ${t.file_strategy === "revision" ? "selected" : ""}>Upload as a new version (keeps history)</option>
        <option value="replace" ${t.file_strategy === "replace" ? "selected" : ""}>Replace (old copy goes to Proton trash)</option></select></label>
      <label class="field"><span>Full verify every N days (0 = never)</span><input type="number" id="f-verify" value="${t.verify_days}" min="0">
        <div class="hint">Re-checks every file against Proton, which catches files deleted on the Proton side.</div></label>
    </div>
    <div class="danger-box">
      <label class="check" style="margin-bottom:6px"><input type="checkbox" id="f-mirror" ${t.mirror_deletes ? "checked" : ""}><span><b>Mirror deletions</b> (off by default)
        <small>When a file or folder is deleted on the NAS, move it to Proton Drive's trash too. Only files this task uploaded or recognised are affected; anything else on Proton is never touched. Items go to Proton's trash, not straight to permanent deletion, so they can be restored from there while they remain in the trash.</small></span></label>
      <div id="f-mirror-opts" style="display:${t.mirror_deletes ? "block" : "none"}">
        <label class="field" style="margin:8px 0 0 26px"><span>Safety limit: hold back deletions when more than this % of the backed-up files disappear at once (0 = no limit)</span>
          <input type="number" id="f-guard" value="${t.delete_guard_pct ?? 10}" min="0" max="100" style="max-width:120px">
          <div class="hint">Protects you if a dataset isn't mounted or a folder is moved. Held-back deletions show a "Sync and allow deletions" button on the task.</div></label>
      </div>
    </div>
    <label class="check"><input type="checkbox" id="f-thumb" ${t.skip_thumbnails ? "checked" : ""}><span>Skip image thumbnails<small>Uploads go faster, but Proton shows no previews.</small></span></label>
    <label class="check"><input type="checkbox" id="f-en" ${t.enabled ? "checked" : ""}><span>Enabled</span></label>
    <label class="field"><span>Exclude patterns (one per line, gitignore-style)</span><textarea id="f-ex">${esc((t.excludes || []).join("\n"))}</textarea>
      <div class="hint"><code>*.iso</code> matches at any depth · <code>cache/**</code> matches from the task root · <code>**/node_modules/**</code></div></label>`,
    `${task ? `<button class="btn danger" id="f-del">Delete</button><button class="btn" id="f-reset" title="Forget which files were uploaded. The next sync re-checks everything.">Reset state</button><div class="spacer"></div>` : ""}
     <button class="btn" data-close>Cancel</button><button class="btn primary" id="f-save">${task ? "Save" : "Create task"}</button>`);
  const q = (s) => $(s, m.el);
  const updH = () => { const v = q("#f-sched").value.trim(); q("#f-sched-h").textContent = v === "manual" ? "Runs only when you click Sync now." : describeCron(v) === v ? "min hour day-of-month month day-of-week" : describeCron(v); };
  updH();
  q("#f-sched").oninput = updH;
  m.el.querySelectorAll("[data-cron]").forEach((b) => (b.onclick = (e) => { e.preventDefault(); q("#f-sched").value = b.dataset.cron; updH(); }));
  q("#f-local-b").onclick = () => openPicker({ title: "Choose local folder", remote: false, start: q("#f-local").value || "",
    onPick: (p) => { q("#f-local").value = p; if (!q("#f-name").value) q("#f-name").value = p.split("/").pop(); } });
  q("#f-remote-b").onclick = () => {
    if (S.state.auth.state !== "ok") return toast("Sign in to Proton first to browse. You can also type a path.", "err");
    openPicker({ title: "Choose Proton Drive folder", remote: true, start: "/my-files", onPick: (p) => (q("#f-remote").value = p) });
  };
  q("#f-mirror").onchange = (e) => {
    if (e.target.checked && !confirm("Turn on mirror deletions?\n\nFrom the next sync, anything you delete on the NAS is moved to Proton Drive's trash as well. Your Proton copy then no longer protects you against accidental deletions on the NAS, apart from what is still in Proton's trash.\n\nRun Preview after enabling to see what would be deleted.")) {
      e.target.checked = false;
    }
    q("#f-mirror-opts").style.display = e.target.checked ? "block" : "none";
  };
  q("#f-save").onclick = async () => {
    const body = {
      name: q("#f-name").value.trim(), local_path: q("#f-local").value.trim(), remote_path: q("#f-remote").value.trim(),
      schedule: q("#f-sched").value.trim(), enabled: q("#f-en").checked, file_strategy: q("#f-strat").value,
      skip_thumbnails: q("#f-thumb").checked, watch: q("#f-watch").checked, watch_delay: +q("#f-wdelay").value || 120,
      verify_days: +q("#f-verify").value || 0, excludes: q("#f-ex").value.split("\n"),
      mirror_deletes: q("#f-mirror").checked, delete_guard_pct: Math.max(0, Math.min(100, +q("#f-guard").value || 0)),
    };
    if (task && (task.local_path !== body.local_path || task.remote_path !== body.remote_path) &&
        !confirm("Changing the local or remote folder resets this task's sync state, so the next run re-checks every file. Continue?")) return;
    try {
      await api(task ? `/api/tasks/${task.id}` : "/api/tasks", { method: task ? "PUT" : "POST", body });
      toast(task ? "Saved" : "Task created. Click “Sync now” or wait for the schedule.", "ok");
      m.close(); refresh();
    } catch (e) { toast(e.message, "err"); }
  };
  if (task) {
    q("#f-del").onclick = async () => {
      if (!confirm(`Delete task “${task.name}”? Files already on Proton Drive are NOT touched.`)) return;
      try { await api(`/api/tasks/${task.id}`, { method: "DELETE" }); m.close(); refresh(); } catch (e) { toast(e.message, "err"); }
    };
    q("#f-reset").onclick = async () => {
      if (!confirm("Forget sync state? The next run hashes every file again. Proton skips identical files, so nothing is uploaded twice.")) return;
      try { await api(`/api/tasks/${task.id}/reset`, { method: "POST" }); toast("State reset", "ok"); } catch (e) { toast(e.message, "err"); }
    };
  }
}

/* -- restore */
function openRestore() {
  const st = S.state;
  const m = modal("Restore from Proton Drive", `
    <p class="muted small">Downloads a Proton Drive folder into the container's restore mount (<code>${esc(st.restore_root)}</code>), keeping file timestamps. Existing local files are skipped, never overwritten.</p>
    <label class="field"><span>Proton Drive folder</span><div class="input-btn"><input type="text" id="r-remote" value="${esc(st.tasks[0] ? st.tasks[0].remote_path : "/my-files")}"><button class="btn" id="r-remote-b">Browse…</button></div></label>
    <label class="field"><span>Restore into</span><div class="input-btn"><input type="text" id="r-local" value="${esc(st.restore_root)}"><button class="btn" id="r-local-b">Browse…</button></div></label>`,
    `<button class="btn" data-close>Cancel</button><button class="btn primary" id="r-go">Start restore</button>`);
  const q = (s) => $(s, m.el);
  q("#r-remote-b").onclick = () => openPicker({ title: "Choose Proton Drive folder", remote: true, start: "/my-files", onPick: (p) => (q("#r-remote").value = p) });
  q("#r-local-b").onclick = () => openPicker({ title: "Choose restore target", remote: false, start: st.restore_root, onPick: (p) => (q("#r-local").value = p) });
  q("#r-go").onclick = async () => {
    try {
      const r = await api("/api/restore", { method: "POST", body: { remote_path: q("#r-remote").value, local_target: q("#r-local").value } });
      toast(`Restore queued (run #${r.run_id})`, "ok"); m.close(); refresh();
    } catch (e) { toast(e.message, "err"); }
  };
}

/* ------------------------------------------------------------------ settings */
async function renderSettings() {
  const [s, st] = await Promise.all([api("/api/settings"), api("/api/state")]);
  S.settings = s; S.state = st;
  renderTop();
  const a = st.auth.state;
  $("#main").innerHTML = `
  <h2 style="margin-top:0">Proton account</h2>
  <div class="card">
    <div class="row"><div>${a === "ok" ? `<span class="pill s-ok"><span class="dot"></span>Connected</span>` : a === "logged_out" ? `<span class="pill s-err"><span class="dot"></span>Not signed in</span>` : `<span class="pill s-warn"><span class="dot"></span>${esc(a)}</span>`}
      <span class="muted small" style="margin-left:8px">last checked ${fmtTime(st.auth.checked_at)}</span></div>
      <div class="spacer"></div>
      <button class="btn" id="s-check">Check now</button>
      ${a === "ok" ? `<button class="btn danger" id="s-out">Sign out</button>` : `<button class="btn primary" id="s-in">Sign in</button>`}</div>
    <div class="small muted" style="margin-top:10px">Engine: ${esc(st.cli_version || "")} (Proton's official Drive CLI). Sign-in happens on proton.me with your password and 2FA, and the session refreshes itself automatically.</div>
  </div>
  <h2>Notifications</h2>
  <div class="card">
    <label class="field"><span>Webhook URL</span><input type="url" id="n-url" value="${esc(s.notify_url)}" placeholder="https://ntfy.sh/my-topic  ·  Discord webhook  ·  Gotify /message?token=…  ·  any JSON webhook"></label>
    <div class="row" style="margin-bottom:12px">
      <label class="check" style="margin:0"><input type="checkbox" id="n-fail" ${s.notify_on.failure ? "checked" : ""}><span>Failures</span></label>
      <label class="check" style="margin:0"><input type="checkbox" id="n-auth" ${s.notify_on.auth ? "checked" : ""}><span>Sign-in expired</span></label>
      <label class="check" style="margin:0"><input type="checkbox" id="n-ok" ${s.notify_on.success ? "checked" : ""}><span>Successful runs</span></label>
    </div>
    <div class="row"><button class="btn" id="n-test">Send test</button><button class="btn primary" id="n-save">Save</button></div>
  </div>
  <h2>Web UI password</h2>
  <div class="card">${s.password_from_env ? `<span class="muted">The password is set by the <code>WEB_PASSWORD</code> environment variable.</span>` : `
    <div class="row"><input type="password" id="p1" placeholder="New password" style="max-width:260px" autocomplete="new-password">
    <input type="password" id="p2" placeholder="Confirm" style="max-width:260px" autocomplete="new-password">
    <button class="btn" id="p-save">Change password</button></div>`}</div>
  <h2>About</h2>
  <div class="card small muted">ProtonSync v${esc(st.version)} · Source folders: ${st.source_roots.map((r) => `<code>${esc(r)}</code>`).join(", ")} · Restore folder: <code>${esc(st.restore_root)}</code></div>`;
  const nbody = () => ({ notify_url: $("#n-url").value.trim(), notify_on: { failure: $("#n-fail").checked, auth: $("#n-auth").checked, success: $("#n-ok").checked } });
  $("#n-save").onclick = async () => { try { await api("/api/settings", { method: "PUT", body: nbody() }); toast("Saved", "ok"); } catch (e) { toast(e.message, "err"); } };
  $("#n-test").onclick = async () => { try { await api("/api/settings/test-notify", { method: "POST", body: nbody() }); toast("Test sent", "ok"); } catch (e) { toast(e.message, "err"); } };
  $("#s-check").onclick = async () => { toast("Checking…"); await api("/api/proton/check", { method: "POST" }); renderSettings(); };
  if ($("#s-out")) $("#s-out").onclick = async () => {
    if (!confirm("Sign out of Proton Drive? Scheduled syncs stop until you sign in again.")) return;
    try { await api("/api/proton/logout", { method: "POST" }); renderSettings(); } catch (e) { toast(e.message, "err"); }
  };
  if ($("#s-in")) $("#s-in").onclick = openSignin;
  if ($("#p-save")) $("#p-save").onclick = async () => {
    if ($("#p1").value !== $("#p2").value) return toast("Passwords do not match", "err");
    try { await api("/api/settings/password", { method: "POST", body: { password: $("#p1").value } }); toast("Password changed", "ok"); $("#p1").value = $("#p2").value = ""; }
    catch (e) { toast(e.message, "err"); }
  };
}

boot();
