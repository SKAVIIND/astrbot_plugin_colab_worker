const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

let context = null;
let busy = false;
let pollTimer = null;
let lastLogTask = null;
let oauthFlowId = "";
let oauthAuthUrl = "";
let authInfo = {};
let driveAuthUrl = "";
let driveInfo = {};

function fmtTime(ts) {
  if (!ts) return "-";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "-";
  return d.toLocaleString();
}

function fmtDuration(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const m = Math.floor(s / 60);
  const h = Math.floor(m / 60);
  if (h > 0) return `${h}h ${m % 60}m`;
  if (m > 0) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

function setText(id, value) {
  const el = $(id);
  if (el) el.textContent = value === null || value === undefined || value === "" ? "-" : String(value);
}

function setAuthMessage(message, kind) {
  const el = $("auth-message");
  if (!el) return;
  if (!message) {
    el.textContent = "";
    el.className = "auth-msg hidden";
    return;
  }
  el.textContent = String(message);
  el.className = "auth-msg" + (kind ? " " + kind : "");
  try {
    const card = $("auth-card");
    if (card && typeof card.scrollIntoView === "function") {
      card.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  } catch (err) {
    // ignore scroll errors
  }
}

function authError(prefix, err) {
  const raw = err && err.message ? err.message : String(err || "未知错误");
  setAuthMessage(prefix + "：" + raw, "bad");
  const wrapped = err instanceof Error ? err : new Error(raw);
  wrapped._authHandled = true;
  return wrapped;
}

function setDriveMessage(message, kind) {
  const el = $("drive-message");
  if (!el) return;
  if (!message) {
    el.textContent = "";
    el.className = "auth-msg hidden";
    return;
  }
  el.textContent = String(message);
  el.className = "auth-msg" + (kind ? " " + kind : "");
  try {
    const card = $("drive-card");
    if (card && typeof card.scrollIntoView === "function") {
      card.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  } catch (err) {
    // ignore
  }
}

function driveError(prefix, err) {
  const raw = err && err.message ? err.message : String(err || "未知错误");
  setDriveMessage(prefix + "：" + raw, "bad");
  const wrapped = err instanceof Error ? err : new Error(raw);
  wrapped._authHandled = true;
  return wrapped;
}

function pill(el, text, cls) {
  if (!el) return;
  el.textContent = text;
  el.className = "pill " + (cls || "neutral");
}

function showError(msg) {
  const box = $("error-box");
  if (!box) return;
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.textContent = msg;
  box.classList.remove("hidden");
}

function setBanner(msg, isError = false) {
  const el = $("banner");
  if (!el) return;
  if (!msg) {
    el.classList.add("hidden");
    return;
  }
  el.textContent = msg;
  el.classList.remove("hidden");
  el.className = "banner" + (isError ? " error" : "");
}

async function apiGet(endpoint, params) {
  return await bridge.apiGet(endpoint, params);
}

async function apiPost(endpoint, body) {
  return await bridge.apiPost(endpoint, body || {});
}

function renderStatus(data) {
  const state = data.state || "STOPPED";
  const statePill = $("state-pill");
  let cls = "neutral";
  if (state === "READY") cls = "ok";
  else if (state === "BUSY" || state === "STARTING" || state === "STOPPING") cls = "warn";
  else if (state === "ERROR") cls = "bad";
  pill(statePill, state, cls);
  setText("v-state", state);
  setText("session-name", data.session_name || "-");
  setText("v-mode", data.execution_mode);
  setText("v-connection", data.connection);
  setText("v-cwd", data.cwd);
  setText("v-idle", state === "READY" ? fmtDuration(data.idle_expires_in_seconds) : "-");
  setText("v-bg", data.background_tasks ?? 0);
  setText("v-security", data.security_mode);
  setText("v-uptime", fmtDuration(data.uptime_seconds));
  showError(data.last_error || "");

  const healthy = data.heartbeat_failures === 0 && data.last_health && state !== "STOPPED" && state !== "ERROR";
  if (state === "STOPPED") pill($("health-pill"), "已停止", "neutral");
  else if (healthy) pill($("health-pill"), "健康", "ok");
  else if (state === "ERROR") pill($("health-pill"), "异常", "bad");
  else pill($("health-pill"), "未知/待检查", "warn");

  const cli = data.colab_cli || {};
  const cliState = cli.state || "unknown";
  setText("cli-state", cliState);
  setText("cli-path", cli.path || "-");
  setText("cli-version", cli.version || "-");
  setText("cli-updated", fmtTime(cli.updated_at));
  setText("cli-message", cli.message || "");
  const cliPill = $("cli-pill");
  if (cli.available) pill(cliPill, "可用", "ok");
  else if (cliState === "installing") pill(cliPill, "安装中", "warn");
  else if (cliState === "failed") pill(cliPill, "失败", "bad");
  else if (cliState === "missing") pill(cliPill, "缺失", "warn");
  else pill(cliPill, "检测中", "neutral");
  const out = $("cli-output");
  if (cli.output) {
    out.textContent = cli.output;
    out.classList.remove("hidden");
  }

  const config = data.config || {};
  const cfgBox = $("config-summary");
  if (cfgBox) {
    cfgBox.innerHTML = "";
    const rows = [
      ["CLI 路径", config.colab_cli_path],
      ["会话名", config.session_name],
      ["GPU", config.gpu_type || "CPU"],
      ["认证", config.auth_mode],
      ["服务账号", config.service_account_key_configured ? "已配置" : "未配置"],
      ["执行通道", config.execution_mode],
      ["Daemon", `${config.service_host}:${config.service_port}`],
      ["API Key", config.service_api_key_configured ? "已配置" : "未配置"],
      ["隧道", config.tunnel_mode],
      ["心跳", `${config.keepalive_interval_seconds}s`],
      ["空闲回收", `${config.idle_timeout_minutes}m`],
      ["最大时长", `${config.max_session_minutes}m`],
      ["最大并发", config.max_concurrent_commands],
      ["输出上限", config.max_output_chars],
      ["自动安装 CLI", config.auto_install_colab ? "开" : "关"],
      ["CLI 代理", config.proxy_enabled ? (config.proxy_configured ? "开（已配置）" : "开（未填写地址）") : "关"],
      ["自动挂载 Drive", config.auto_mount_drive ? "开" : "关"],
      ["Drive 路径", config.drive_mount_path || "/content/drive"],
      ["数据目录", config.data_dir],
    ];
    for (const [k, v] of rows) {
      const div = document.createElement("div");
      const span = document.createElement("span");
      span.textContent = k;
      const strong = document.createElement("strong");
      strong.textContent = v === undefined || v === null || v === "" ? "-" : String(v);
      div.appendChild(span);
      div.appendChild(strong);
      cfgBox.appendChild(div);
    }
  }

  renderApprovals(data.pending_approvals_list || []);
  setBanner("", false);
}

function renderTasks(data) {
  const body = $("tasks-body");
  if (!body) return;
  body.innerHTML = "";
  const tasks = data.tasks || [];
  if (!tasks.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 6;
    td.className = "empty";
    td.textContent = "暂无任务";
    tr.appendChild(td);
    body.appendChild(tr);
    return;
  }
  for (const task of tasks) {
    const tr = document.createElement("tr");
    const cells = [
      task.task_id,
      task.status,
      task.background ? "后台" : "前台",
      task.command,
      task.exit_code === null || task.exit_code === undefined ? "-" : String(task.exit_code),
    ];
    cells.forEach((value, idx) => {
      const td = document.createElement("td");
      if (idx === 3) td.className = "cmd";
      td.textContent = value === undefined || value === null ? "-" : String(value);
      tr.appendChild(td);
    });
    const ops = document.createElement("td");
    const logBtn = document.createElement("button");
    logBtn.className = "btn";
    logBtn.textContent = "日志";
    logBtn.addEventListener("click", () => loadLogs(task.task_id));
    ops.appendChild(logBtn);
    if (task.background && (task.status === "running" || task.status === "queued")) {
      const killBtn = document.createElement("button");
      killBtn.className = "btn danger";
      killBtn.style.marginLeft = "6px";
      killBtn.textContent = "终止";
      killBtn.addEventListener("click", () => killTask(task.task_id));
      ops.appendChild(killBtn);
    }
    tr.appendChild(ops);
    body.appendChild(tr);
  }
}

function renderApprovals(list) {
  pill($("approval-count"), String(list.length), list.length ? "warn" : "neutral");
  const box = $("approvals-list");
  if (!box) return;
  box.innerHTML = "";
  if (!list.length) {
    const div = document.createElement("div");
    div.className = "empty";
    div.textContent = "没有待审批命令";
    box.appendChild(div);
    return;
  }
  for (const item of list) {
    const div = document.createElement("div");
    div.className = "list-item";
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = `${item.approval_id} · ${item.sender_name || item.sender_id || "未知"} · ${fmtTime(item.created_at)}`;
    const cmd = document.createElement("div");
    cmd.className = "cmd";
    cmd.textContent = item.command;
    const reason = document.createElement("div");
    reason.className = "meta";
    reason.textContent = "原因: " + ((item.reasons || []).join("; ") || "-");
    const row = document.createElement("div");
    row.className = "row wrap";
    row.style.marginTop = "8px";
    const approve = document.createElement("button");
    approve.className = "btn primary";
    approve.textContent = "批准";
    approve.addEventListener("click", () => decideApproval(item.approval_id, true));
    const deny = document.createElement("button");
    deny.className = "btn danger";
    deny.textContent = "拒绝";
    deny.addEventListener("click", () => decideApproval(item.approval_id, false));
    row.appendChild(approve);
    row.appendChild(deny);
    div.appendChild(meta);
    div.appendChild(cmd);
    div.appendChild(reason);
    div.appendChild(row);
    box.appendChild(div);
  }
}

function renderAudit(data) {
  const body = $("audit-body");
  if (!body) return;
  body.innerHTML = "";
  const rows = data.rows || [];
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty";
    td.textContent = "暂无审计记录";
    tr.appendChild(td);
    body.appendChild(tr);
    return;
  }
  for (const row of rows.slice().reverse()) {
    const tr = document.createElement("tr");
    const summary = row.command || row.message || row.remote_path || row.local_path || row.error || row.task_id || "-";
    const result = row.error_code || (row.allowed === false ? "denied" : row.exit_code !== undefined && row.exit_code !== null ? `exit ${row.exit_code}` : (row.ok === false ? "failed" : "ok"));
    const cells = [
      row.timestamp || fmtTime(row.ts),
      row.action || "-",
      row.actor_name || row.actor_id || row.admin || "-",
      String(summary),
      String(result),
    ];
    cells.forEach((value, idx) => {
      const td = document.createElement("td");
      if (idx === 3) td.className = "cmd";
      td.textContent = value;
      tr.appendChild(td);
    });
    body.appendChild(tr);
  }
}

async function refreshStatus() {
  if (busy) return;
  try {
    const data = await apiGet("status");
    renderStatus(data);
    if (data && data.drive) {
      renderDrive(data.drive);
    }
  } catch (err) {
    setBanner("加载状态失败: " + (err.message || err), true);
  }
}

async function refreshTasks() {
  try {
    const data = await apiGet("tasks");
    renderTasks(data);
  } catch (err) {
    setBanner("加载任务失败: " + (err.message || err), true);
  }
}

async function refreshAudit() {
  try {
    const data = await apiGet("audit", { tail: 80 });
    renderAudit(data);
  } catch (err) {
    setBanner("加载审计失败: " + (err.message || err), true);
  }
}

function renderAuth(data) {
  authInfo = data || {};
  const mode = data.auth_mode || "-";
  const loggedIn = Boolean(data.oauth_logged_in);
  const pillEl = $("auth-pill");
  if (loggedIn) pill($("auth-pill"), "OAuth 已登录", "ok");
  else if (mode === "adc" || mode === "service_account") pill($("auth-pill"), "使用 " + mode, "primary");
  else pill($("auth-pill"), "OAuth 未登录", "warn");

  setText("auth-mode", mode);
  setText("auth-login-state", loggedIn ? ("已保存（" + (data.oauth_token_source || "token") + "）") : "未登录");
  setText("auth-adc-state", data.adc_configured ? "已配置" : "未配置");
  setText("auth-proxy-state", data.proxy_enabled ? "开" : "关");

  let note = "";
  if (!data.oauth_available) {
    note = "当前缺少 google-colab-cli / google-auth-oauthlib，请先在上面安装 Colab CLI。";
  } else if (mode !== "oauth2") {
    note = `当前 auth_mode=${mode}。完成网页登录后，请在插件配置中把 auth_mode 改为 oauth2 并加载，插件才会使用 OAuth 凭据。`;
  } else {
    note = "当前 auth_mode=oauth2；点击按钮生成 Google 授权链接，授权后把 Google 显示的授权码粘贴回页面提交。";
  }
  setText("auth-note", note);
}

async function refreshAuth() {
  try {
    const data = await apiGet("auth/status");
    renderAuth(data);
  } catch (err) {
    setBanner("加载登录授权状态失败: " + (err.message || err), true);
  }
}

function showDriveUrl(authUrl) {
  driveAuthUrl = authUrl || "";
  const box = $("drive-url-box");
  const link = $("drive-link");
  const text = $("drive-url-text");
  if (!driveAuthUrl) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  link.href = driveAuthUrl;
  text.value = driveAuthUrl;
}

function renderDrive(data) {
  driveInfo = data || {};
  const state = data.state || "idle";
  const map = {
    idle: ["未挂载", "neutral"],
    mounting: ["挂载中", "warn"],
    waiting_auth: ["等待授权", "warn"],
    mounted: ["已挂载", "ok"],
    failed: ["挂载失败", "bad"],
    cancelled: ["已取消", "neutral"],
  };
  const [label, cls] = map[state] || [state, "neutral"];
  pill($("drive-pill"), label, cls);
  setText("drive-mount-state", data.mounted ? "已挂载" : "未挂载");
  setText("drive-path", data.mount_path || "/content/drive");
  setText("drive-flow-state", state);
  setText("drive-last-error", data.last_error || "-");
  showDriveUrl(data.auth_url || "");
  const input = $("drive-path-input");
  if (input && data.mount_path && !input.dataset.touched) {
    input.value = data.mount_path;
  }
  if (state === "waiting_auth" && data.auth_url) {
    setDriveMessage(
      "Google Drive 需要授权：请打开下方授权链接，完成授权后点击“已完成授权，继续挂载”。",
      "warn",
    );
  }
}

async function refreshDrive() {
  try {
    const data = await apiGet("drive/status");
    renderDrive(data);
  } catch (err) {
    setBanner("加载 Drive 状态失败: " + (err.message || err), true);
  }
}

async function refreshAll() {
  await Promise.allSettled([refreshStatus(), refreshTasks(), refreshAudit(), refreshAuth(), refreshDrive()]);
}

function showAuthUrl(authUrl, flowId) {
  oauthFlowId = flowId || "";
  oauthAuthUrl = authUrl || "";
  const box = $("auth-url-box");
  const link = $("auth-link");
  const text = $("auth-url-text");
  if (!oauthAuthUrl) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  link.href = oauthAuthUrl;
  text.value = oauthAuthUrl;
}

async function copyAuthUrl() {
  if (!oauthAuthUrl) return;
  try {
    await navigator.clipboard.writeText(oauthAuthUrl);
    setAuthMessage("授权链接已复制到剪贴板。", "ok");
  } catch (err) {
    const text = $("auth-url-text");
    text.focus();
    text.select();
    try {
      document.execCommand("copy");
      setAuthMessage("授权链接已复制到剪贴板。", "ok");
    } catch (e2) {
      setAuthMessage("请手动复制上面的授权链接。", "warn");
    }
  }
}

async function startOAuth() {
  await runAction(async () => {
    setAuthMessage("正在生成 Google 授权链接...", "warn");
    let popup = null;
    try {
      // Open synchronously during the click gesture, then navigate after API returns.
      popup = window.open("about:blank", "_blank");
    } catch (err) {
      popup = null;
    }
    let data;
    try {
      data = await apiPost("auth/start", {});
    } catch (err) {
      if (popup && !popup.closed) popup.close();
      throw authError("生成授权链接失败", err);
    }
    showAuthUrl(data.auth_url, data.flow_id);
    let opened = false;
    if (popup && !popup.closed) {
      try {
        popup.opener = null;
        popup.location.href = data.auth_url;
        opened = true;
      } catch (err) {
        opened = false;
      }
    }
    if (opened) {
      setAuthMessage("授权链接已生成并打开新标签页。完成 Google 授权后，把授权码粘贴到下方并提交。", "ok");
    } else {
      setAuthMessage(
        "授权链接已生成，但新标签页被拦截。请复制下方授权链接到浏览器打开，授权后把授权码粘贴到下方提交。",
        "warn",
      );
    }
  });
}

async function submitOAuthCode() {
  const code = String($("auth-code-input").value || "").trim();
  if (!oauthFlowId) {
    setAuthMessage("请先点击“跳转 Google 授权登录”生成授权链接。", "warn");
    return;
  }
  if (!code) {
    setAuthMessage("请粘贴 Google 返回的授权码。", "warn");
    return;
  }
  await runAction(async () => {
    setAuthMessage("正在兑换授权码（通过插件代理访问 Google）...", "warn");
    let data;
    try {
      data = await apiPost("auth/callback", { flow_id: oauthFlowId, code });
    } catch (err) {
      throw authError("授权码提交失败", err);
    }
    $("auth-code-input").value = "";
    let msg = data.message || "Google 授权成功。";
    if (data.note) msg += " " + data.note;
    setAuthMessage("提交成功：" + msg, "ok");
    showAuthUrl("", "");
    await refreshAuth();
  });
}

async function mountDrive() {
  const path = String($("drive-path-input").value || "/content/drive").trim() || "/content/drive";
  await runAction(async () => {
    setDriveMessage("正在启动 Google Drive 挂载流程...", "warn");
    let data;
    try {
      data = await apiPost("drive/mount", { path });
    } catch (err) {
      throw driveError("启动 Drive 挂载失败", err);
    }
    renderDrive(data);
    if (data.ok === false) {
      throw driveError("启动 Drive 挂载失败", new Error(data.error || data.message || "未知错误"));
    }
    if (data.state === "mounted") {
      setDriveMessage("Google Drive 挂载成功：" + (data.mount_path || path), "ok");
    } else if (data.state === "waiting_auth") {
      const popup = null;
      setDriveMessage(
        "需要 Google Drive 授权：请复制下方授权链接到浏览器打开，授权完成后点击“已完成授权，继续挂载”。",
        "warn",
      );
    } else if (data.state === "failed") {
      setDriveMessage("Drive 挂载失败：" + (data.last_error || "未知错误"), "bad");
    } else {
      setDriveMessage("Drive 挂载流程进行中，请稍候刷新状态。", "warn");
    }
  });
}

async function confirmDrive() {
  const jobId = (driveInfo && driveInfo.job_id) || "";
  await runAction(async () => {
    setDriveMessage("正在确认并继续挂载 Google Drive...", "warn");
    let data;
    try {
      data = await apiPost("drive/confirm", { job_id: jobId });
    } catch (err) {
      throw driveError("确认 Drive 授权失败", err);
    }
    renderDrive(data);
    if (data.ok === false) {
      throw driveError("确认 Drive 授权失败", new Error(data.error || data.message || "未知错误"));
    }
    if (data.state === "mounted") {
      setDriveMessage("Google Drive 挂载成功：" + (data.mount_path || "/content/drive"), "ok");
    } else if (data.state === "failed") {
      setDriveMessage("Drive 挂载失败：" + (data.last_error || "未知错误"), "bad");
    } else {
      setDriveMessage("已发送确认，当前状态：" + (data.state || "未知"), "warn");
    }
  });
}

async function cancelDrive() {
  await runAction(async () => {
    let data;
    try {
      data = await apiPost("drive/cancel", {});
    } catch (err) {
      throw driveError("取消 Drive 挂载失败", err);
    }
    renderDrive(data);
    setDriveMessage("已取消 Drive 挂载流程。", "ok");
  });
}

async function copyDriveUrl() {
  if (!driveAuthUrl) return;
  try {
    await navigator.clipboard.writeText(driveAuthUrl);
    setDriveMessage("Drive 授权链接已复制到剪贴板。", "ok");
  } catch (err) {
    const text = $("drive-url-text");
    text.focus();
    text.select();
    try {
      document.execCommand("copy");
      setDriveMessage("Drive 授权链接已复制到剪贴板。", "ok");
    } catch (e2) {
      setDriveMessage("请手动复制上面的 Drive 授权链接。", "warn");
    }
  }
}

async function logoutOAuth() {
  if (!window.confirm("确认清除插件保存的 Google OAuth 登录凭据？")) return;
  await runAction(async () => {
    let data;
    try {
      data = await apiPost("auth/logout", {});
    } catch (err) {
      throw authError("清除 OAuth 登录失败", err);
    }
    setAuthMessage(data.message || "已清除 OAuth 登录。", "ok");
    showAuthUrl("", "");
    await refreshAuth();
  });
}

async function runAction(fn) {
  if (busy) return;
  busy = true;
  try {
    await fn();
  } catch (err) {
    if (!(err && err._authHandled)) {
      setBanner("操作失败: " + (err.message || err), true);
    }
  } finally {
    busy = false;
    await refreshAll();
  }
}

async function loadLogs(taskId) {
  try {
    const data = await apiGet("logs", { task_id: taskId, tail: 300 });
    lastLogTask = taskId;
    const view = $("log-view");
    view.classList.remove("hidden");
    view.textContent = `[${taskId}] ${data.status || ""} exit=${data.exit_code ?? "-"}\n\n${data.logs || "(空)"}`;
  } catch (err) {
    setBanner("读取日志失败: " + (err.message || err), true);
  }
}

async function killTask(taskId) {
  if (!window.confirm(`确认终止任务 ${taskId}？`)) return;
  await runAction(async () => {
    const res = await apiPost("task/kill", { task_id: taskId });
    if (res.ok === false) throw new Error(res.error || res.message || "终止失败");
  });
}

async function decideApproval(approvalId, approve) {
  await runAction(async () => {
    const res = await apiPost(approve ? "approval/approve" : "approval/deny", { approval_id: approvalId });
    if (res.ok === false) throw new Error(res.error || res.message || "操作失败");
  });
}

function bindEvents() {
  $("refresh-btn").addEventListener("click", () => runAction(async () => {}));
  $("tasks-refresh-btn").addEventListener("click", () => runAction(async () => {}));
  $("audit-refresh-btn").addEventListener("click", () => runAction(async () => {}));
  $("health-btn").addEventListener("click", () => runAction(async () => {
    const res = await apiGet("health");
    if (res.ok === false) throw new Error(res.message || "健康检查失败");
  }));
  $("start-btn").addEventListener("click", () => runAction(async () => {
    const gpu = $("gpu-select").value;
    const res = await apiPost("start", { gpu_type: gpu, force: $("force-check").checked });
    if (res.ok === false) throw new Error(res.error || res.message || "启动失败");
  }));
  $("restart-btn").addEventListener("click", () => runAction(async () => {
    const res = await apiPost("restart", { force: $("force-check").checked });
    if (res.ok === false) throw new Error(res.error || res.message || "重启失败");
  }));
  $("stop-btn").addEventListener("click", () => runAction(async () => {
    if (!window.confirm("确认停止 Colab 会话？")) return;
    const res = await apiPost("stop", { force: $("force-check").checked });
    if (res.ok === false) throw new Error(res.error || res.message || "停止失败，可能存在运行中任务");
  }));
  $("check-cli-btn").addEventListener("click", () => runAction(async () => {
    const res = await apiPost("install", { action: "check" });
    if (res.ok === false) throw new Error(res.error || res.message || "检查失败");
  }));
  $("install-cli-btn").addEventListener("click", () => runAction(async () => {
    const res = await apiPost("install", { action: "install" });
    if (res.ok === false) throw new Error(res.error || res.message || "安装失败");
  }));
  $("oauth-start-btn").addEventListener("click", () => startOAuth());
  $("oauth-callback-btn").addEventListener("click", () => submitOAuthCode());
  $("oauth-submit-code-btn").addEventListener("click", () => submitOAuthCode());
  $("oauth-copy-btn").addEventListener("click", () => copyAuthUrl());
  $("oauth-logout-btn").addEventListener("click", () => logoutOAuth());
  $("drive-mount-btn").addEventListener("click", () => mountDrive());
  $("drive-confirm-btn").addEventListener("click", () => confirmDrive());
  $("drive-cancel-btn").addEventListener("click", () => cancelDrive());
  $("drive-copy-btn").addEventListener("click", () => copyDriveUrl());
  $("drive-path-input").addEventListener("input", (e) => {
    e.target.dataset.touched = "1";
  });
}

function applyI18n() {
  const t = (key, fallback) => (bridge && typeof bridge.t === "function" ? bridge.t(key, fallback) : fallback);
  document.title = t("views.colab.title", "Colab 工作节点");
  setText("heading", t("views.colab.heading", "Colab 工作节点"));
  setText("subtitle", t("views.colab.subtitle", "远程 Bash、文件传输、后台任务与生命周期管理"));
}

async function main() {
  if (!bridge) {
    setBanner("AstrBotPluginView bridge 不可用，请从 AstrBot 插件详情页打开此视图。", true);
    return;
  }
  try {
    context = await bridge.ready();
  } catch (err) {
    setBanner("bridge ready 失败: " + (err.message || err), true);
  }
  applyI18n();
  if (bridge && typeof bridge.onContext === "function") {
    bridge.onContext(applyI18n);
  }
  bindEvents();
  await refreshAll();
  pollTimer = window.setInterval(refreshStatus, 4000);
  window.setInterval(() => {
    if (!document.hidden) {
      refreshTasks();
    }
  }, 8000);
  window.addEventListener("beforeunload", () => {
    if (pollTimer) window.clearInterval(pollTimer);
  });
}

main();
