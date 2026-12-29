/* Gemini Bridge Studio — Frontend Controller (Zero-build ES2022) */

const state = {
  view: "overview",
  consoleTab: "logs",
  taskFilter: "",
  taskSearch: "",
  logSource: "",
  logs: [],
  tasks: [],
  health: null,
  gemini: null,
  settings: null,
  activeTaskId: null,
  ws: null,
  wsRetryMs: 1000,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = `toast${isError ? " err" : ""}`;
  el.textContent = msg;
  $("#toast-root").appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = { ok: false, error: `HTTP ${res.status}` };
  }
  if (!res.ok) {
    throw new Error(data?.error || data?.detail || `HTTP ${res.status}`);
  }
  return data;
}

/* ---------------- Navigation & Tabs ---------------- */
function setView(name) {
  state.view = name;
  $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${name}`));
  if (name === "tasks") loadTasks();
  if (name === "composer") loadGeminiHistory();
  if (name === "settings") loadSettings();
}

function setConsoleTab(tab) {
  state.consoleTab = tab;
  $$("[data-console-tab]").forEach((b) => b.classList.toggle("active", b.dataset.consoleTab === tab));
  $("#tab-logs").classList.toggle("hidden", tab !== "logs");
  $("#tab-outbox").classList.toggle("hidden", tab !== "outbox");
  $("#tab-reply").classList.toggle("hidden", tab !== "reply");
  $("#log-toolbar").classList.toggle("hidden", tab !== "logs");
  if (tab === "outbox") loadLatestOutbox();
}

/* ---------------- Renderers ---------------- */
function renderHealth(h) {
  if (!h) return;
  state.health = h;
  const c = h.counts || {};
  $("#cnt-inbox").textContent = c.inbox ?? 0;
  $("#cnt-queue").textContent = c.queue ?? 0;
  $("#cnt-running").textContent = c.running ?? 0;
  $("#cnt-done").textContent = c.done ?? 0;
  $("#cnt-blocked").textContent = c.blocked ?? 0;
  $("#cnt-failed").textContent = c.failed ?? 0;

  if (h.root_dir && $("#tc-cwd") && !$("#tc-cwd").value) {
    $("#tc-cwd").value = h.root_dir;
  }

  const badge = $("#nav-blocked-badge");
  const blockedN = Number(c.blocked || 0);
  badge.textContent = blockedN;
  badge.classList.toggle("hidden", blockedN <= 0);

  const svcs = h.services || {};
  ["watcher", "executor", "auto_wake"].forEach((k) => {
    const on = Boolean(svcs[k]);
    const chk = $(`#chk-${k}`);
    const dot = $(`#dot-${k}`);
    if (chk) chk.checked = on;
    if (dot) dot.className = `status-dot ${on ? "ok" : "idle"}`;
  });
  const anyOn = Boolean(svcs.watcher || svcs.executor || svcs.auto_wake);
  $("#btn-toggle-all").textContent = anyOn ? "全部停止" : "全部启动";
}

function renderGeminiStatus(g) {
  if (!g) return;
  state.gemini = g;
  const running = Boolean(g.running);
  $("#gemini-dot").className = `status-dot ${running ? (g.is_generating ? "warn" : "ok") : "idle"}`;
  $("#gemini-gen-tag").classList.toggle("hidden", !g.is_generating);
  $("#gemini-title").textContent = running ? (g.title || "Google Gemini") : "桌面 Gemini 未运行";

  const modelText = (g.model || "").replace("打开模式选择器，当前模式为", "").trim();
  const modelEl = $("#gemini-model");
  modelEl.textContent = modelText;
  modelEl.classList.toggle("hidden", !modelText);

  const folders = Array.isArray(g.connected_folders)
    ? g.connected_folders.join(", ")
    : (g.connected_folders || "");
  const folderEl = $("#gemini-folders");
  folderEl.textContent = folders;
  folderEl.classList.toggle("hidden", !folders);

  const perms = g.permission_prompts || [];
  const alertEl = $("#gemini-perm-alert");
  if (perms.length > 0) {
    alertEl.textContent = `等待权限确认：${perms.join(" / ")}`;
    alertEl.classList.remove("hidden");
  } else {
    alertEl.classList.add("hidden");
  }
}

function renderLogs() {
  const box = $("#tab-logs");
  const filter = state.logSource;
  const rows = filter ? state.logs.filter((l) => l.source === filter) : state.logs;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  box.innerHTML = rows
    .slice(-300)
    .map((l) => {
      const ts = (l.ts || "").slice(11, 19) || l.ts || "";
      const lvl = (l.level || "").toLowerCase();
      const cls = lvl === "error" || lvl === "warn" ? " error" : "";
      return `<div class="log-line${cls}"><span class="log-ts">${esc(ts)}</span><span class="log-src ${esc(l.source || "system")}">[${esc(l.source || "sys")}]</span>${esc(l.message)}</div>`;
    })
    .join("");
  if (atBottom) box.scrollTop = box.scrollHeight;
}

function statusPill(st) {
  const labels = {
    inbox: "待审",
    queued: "排队",
    running: "执行中",
    done: "完成",
    blocked: "拦截",
    failed: "失败",
  };
  return `<span class="pill ${esc(st)}">${esc(labels[st] || st)}</span>`;
}

function renderTasks() {
  const tbody = $("#task-tbody");
  const q = state.taskSearch.trim().toLowerCase();
  const filtered = state.tasks.filter((t) => {
    if (state.taskFilter === "active") {
      if (!["inbox", "queued", "running"].includes(t.status)) return false;
    } else if (state.taskFilter && t.status !== state.taskFilter) {
      return false;
    }
    if (q) {
      const hay = `${t.task_id} ${t.title} ${t.filename}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty-cell">暂无任务</td></tr>`;
    return;
  }

  tbody.innerHTML = filtered
    .map((t) => {
      const dur = typeof t.duration_s === "number" && t.duration_s > 0 ? `${t.duration_s.toFixed(1)}s` : "—";
      const updated = (t.updated_at || t.created_at || "").replace("T", " ").slice(0, 19);
      const kindBadge = (t.kind || "json").toLowerCase() === "md" ? `<span class="task-kind-tag">MD</span>` : "";
      return `<tr data-task-id="${esc(t.task_id)}">
        <td>${statusPill(t.status)}</td>
        <td>
          <span class="task-title-main">${esc(t.title || t.task_id)}</span>${kindBadge}
        </td>
        <td class="mono">${dur}</td>
        <td class="mono" style="color:var(--text-muted);font-size:13px;">${esc(updated)}</td>
      </tr>`;
    })
    .join("");
}

/* ---------------- Data Fetchers ---------------- */
async function loadHealth() {
  try {
    renderHealth(await api("/api/health"));
  } catch (e) {
    console.warn("health error", e);
  }
}

async function loadGeminiStatus(force = false) {
  try {
    const qs = force ? "?force=1" : "";
    renderGeminiStatus(await api(`/api/gemini/status${qs}`));
  } catch (e) {
    toast(`探测失败: ${e.message}`, true);
  }
}

async function loadLatestOutbox() {
  try {
    const d = await api("/api/outbox/latest");
    $("#tab-outbox").textContent = d.content || "暂无回执。";
  } catch (e) {
    $("#tab-outbox").textContent = `读取失败: ${e.message}`;
  }
}

async function loadTasks() {
  try {
    const d = await api("/api/tasks?limit=150");
    state.tasks = d.items || [];
    renderTasks();
  } catch (e) {
    toast(`加载失败: ${e.message}`, true);
  }
}

async function loadGeminiHistory() {
  try {
    const d = await api("/api/gemini/history?limit=30");
    const items = d.items || [];
    const box = $("#gemini-history-list");
    if (!items.length) {
      box.innerHTML = `<div class="empty-cell">暂无记录</div>`;
      return;
    }
    box.innerHTML = items
      .map(
        (it) => `<div class="history-item">
          <div class="history-meta">
            <span>${esc(it.status || it.direction || "")}</span>
            <span>${esc((it.ts || "").replace("T", " ").slice(0, 19))}</span>
          </div>
          <div class="history-prompt">${esc(it.prompt || "(读取回复)")}</div>
          ${it.reply ? `<div class="history-reply">${esc(it.reply)}</div>` : ""}
        </div>`
      )
      .join("");
  } catch (e) {
    toast(`加载失败: ${e.message}`, true);
  }
}

async function loadSettings() {
  try {
    const s = await api("/api/settings");
    state.settings = s;
    $("#set-auto-wake").checked = Boolean(s.auto_wake_enabled);
    $("#set-allow-dup").checked = Boolean(s.allow_duplicates);
    $("#set-agent-cmd").value = s.agent_cmd || "";
    $("#set-wake-tpl").value = s.wake_template || "";
    $("#set-w-int").value = s.watcher_interval_s ?? 1.0;
    $("#set-busy-to").value = s.wake_busy_timeout_s ?? 120;
    $("#set-def-to").value = s.default_timeout_s ?? 600;
    renderRules();
    loadAgyStatus();
  } catch (e) {
    toast(`加载配置失败: ${e.message}`, true);
  }
}

function renderAgyStatus(st) {
  if (!st) return;
  const ruleEl = $("#agy-rule-pill");
  const hookEl = $("#agy-hook-pill");
  if (!ruleEl || !hookEl) return;

  if (!st.agy_detected) {
    ruleEl.className = "pill";
    ruleEl.textContent = "未安装";
    hookEl.className = "pill";
    hookEl.textContent = "未安装";
    return;
  }
  ruleEl.className = `pill ${st.rule_installed && st.rule_path_match ? "done" : (st.rule_installed ? "blocked" : "")}`;
  ruleEl.textContent = st.rule_installed ? (st.rule_path_match ? "已同步" : "待更新") : "未注入";

  hookEl.className = `pill ${st.hook_installed && st.hook_path_match ? "done" : (st.hook_installed ? "blocked" : "")}`;
  hookEl.textContent = st.hook_installed ? (st.hook_path_match ? "已启用" : "待更新") : "未启用";
}

async function loadAgyStatus() {
  try {
    const d = await api("/api/agy/status");
    renderAgyStatus(d.status || d);
  } catch (e) {
    console.warn("agy status error", e);
  }
}

function renderRules() {
  const rules = state.settings?.danger_rules || [];
  const box = $("#rules-list");
  if (!rules.length) {
    box.innerHTML = `<div class="empty-cell">暂无规则</div>`;
    return;
  }
  box.innerHTML = rules
    .map(
      (r, idx) => `<div class="rule-row">
        <input type="checkbox" class="switch rule-toggle" data-idx="${idx}" ${r.enabled !== false ? "checked" : ""} />
        <span>${esc(r.label)}</span>
        <span class="rule-pattern" title="${esc(r.pattern)}">${esc(r.pattern)}</span>
        <button type="button" class="btn btn-ghost btn-sm rule-del" data-idx="${idx}">删除</button>
      </div>`
    )
    .join("");
}

/* ---------------- Task Drawer ---------------- */
async function openTaskDrawer(taskId) {
  state.activeTaskId = taskId;
  $("#drawer-backdrop").classList.remove("hidden");
  $("#task-drawer").classList.remove("hidden");
  $("#drawer-title").textContent = "加载中…";
  $("#drawer-id").textContent = taskId;
  $("#drawer-payload").textContent = "";
  $("#drawer-result").textContent = "";
  $("#drawer-actions").innerHTML = "";
  $("#drawer-block-box").classList.add("hidden");

  try {
    const t = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
    $("#drawer-status-row").innerHTML = statusPill(t.status);
    $("#drawer-title").textContent = t.title || t.task_id;
    $("#drawer-id").textContent = t.task_id;
    $("#drawer-payload").textContent = t.payload || "(空)";
    $("#drawer-result").textContent = t.result_md || "(暂无输出)";

    if (t.block_reason) {
      $("#drawer-block-box").textContent = t.block_reason;
      $("#drawer-block-box").classList.remove("hidden");
    }

    const acts = [];
    if (t.status === "blocked") {
      acts.push(`<button id="act-approve" class="btn btn-primary btn-sm" type="button">放行</button>`);
    }
    if (t.status === "running") {
      acts.push(`<button id="act-cancel" class="btn btn-danger-outline btn-sm" type="button">中止</button>`);
    }
    if (["done", "failed"].includes(t.status)) {
      acts.push(`<button id="act-replay" class="btn btn-secondary btn-sm" type="button">重跑</button>`);
    }
    if (t.cwd) {
      acts.push(`<button id="act-open-cwd" class="btn btn-ghost btn-sm" type="button">打开目录</button>`);
    }
    if (t.status !== "running") {
      acts.push(`<button id="act-delete" class="btn btn-danger-outline btn-sm" type="button" style="margin-left:auto;">删除</button>`);
    }
    $("#drawer-actions").innerHTML = acts.join("");

    $("#act-open-cwd")?.addEventListener("click", async () => {
      try {
        await api("/api/system/open-folder", { method: "POST", body: JSON.stringify({ target: t.cwd }) });
        toast("已打开目录");
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("#act-approve")?.addEventListener("click", async () => {
      try {
        await api(`/api/tasks/${encodeURIComponent(taskId)}/approve`, { method: "POST" });
        toast("已放行至队列");
        closeDrawer();
        loadTasks();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("#act-cancel")?.addEventListener("click", async () => {
      try {
        await api(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
        toast("已发送中止信号");
        openTaskDrawer(taskId);
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("#act-replay")?.addEventListener("click", async () => {
      try {
        await api(`/api/tasks/${encodeURIComponent(taskId)}/replay`, { method: "POST" });
        toast("已重新投递");
        closeDrawer();
        loadTasks();
      } catch (e) {
        toast(e.message, true);
      }
    });

    $("#act-delete")?.addEventListener("click", async () => {
      try {
        await api(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" });
        toast("已删除任务");
        closeDrawer();
        loadTasks();
      } catch (e) {
        toast(e.message, true);
      }
    });
  } catch (e) {
    toast(`读取失败: ${e.message}`, true);
  }
}

function closeDrawer() {
  state.activeTaskId = null;
  $("#drawer-backdrop").classList.add("hidden");
  $("#task-drawer").classList.add("hidden");
}

/* ---------------- WebSocket Live Stream ---------------- */
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  state.ws = ws;

  ws.onopen = () => {
    state.wsRetryMs = 1000;
    $("#ws-dot").className = "status-dot ok";
    $("#ws-dot").title = "已连接";
  };

  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === "snapshot") {
        if (msg.data.health) renderHealth(msg.data.health);
        if (msg.data.gemini) renderGeminiStatus(msg.data.gemini);
        if (Array.isArray(msg.data.logs)) {
          state.logs = msg.data.logs;
          renderLogs();
        }
      } else if (msg.type === "log") {
        state.logs.push(msg.data);
        if (state.logs.length > 500) state.logs = state.logs.slice(-400);
        renderLogs();
      } else if (msg.type === "logs_cleared") {
        state.logs = [];
        renderLogs();
      } else if (msg.type === "state") {
        renderHealth(msg.data);
        if (state.view === "tasks") loadTasks();
        if (state.consoleTab === "outbox") loadLatestOutbox();
      } else if (msg.type === "gemini") {
        if (msg.data?.status && typeof msg.data.status === "object") {
          renderGeminiStatus(msg.data.status);
        } else if (typeof msg.data?.running === "boolean") {
          renderGeminiStatus(msg.data);
        }
        if (state.view === "composer") loadGeminiHistory();
      } else if (msg.type === "task") {
        if (state.view === "tasks") loadTasks();
      }
    } catch (e) {
      console.warn("ws parse err", e);
    }
  };

  ws.onclose = () => {
    $("#ws-dot").className = "status-dot err";
    $("#ws-dot").title = "连接断开，重连中";
    setTimeout(connectWS, state.wsRetryMs);
    state.wsRetryMs = Math.min(8000, state.wsRetryMs * 1.5);
  };
}

/* ---------------- Event Bindings ---------------- */
function bindEvents() {
  $$(".nav-item").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
  $$("[data-console-tab]").forEach((b) => b.addEventListener("click", () => setConsoleTab(b.dataset.consoleTab)));

  $$(".metric-cell").forEach((cell) => {
    cell.addEventListener("click", () => {
      const st = cell.dataset.jumpStatus;
      state.taskFilter = ["inbox", "queued", "running"].includes(st) ? "active" : st;
      $$("#task-status-tabs .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.status === state.taskFilter));
      setView("tasks");
    });
  });

  ["watcher", "executor", "auto_wake"].forEach((name) => {
    $(`#chk-${name}`).addEventListener("change", async (e) => {
      const action = e.target.checked ? "start" : "stop";
      try {
        renderHealth(await api(`/api/services/${name}/${action}`, { method: "POST" }));
        toast(`${name} 已${action === "start" ? "启动" : "停止"}`);
      } catch (err) {
        e.target.checked = !e.target.checked;
        toast(err.message, true);
      }
    });
  });

  $("#btn-toggle-all").addEventListener("click", async () => {
    const svcs = state.health?.services || {};
    const anyOn = Boolean(svcs.watcher || svcs.executor || svcs.auto_wake);
    const action = anyOn ? "stop" : "start";
    try {
      renderHealth(await api(`/api/services/all/${action}`, { method: "POST" }));
      toast(anyOn ? "服务已停止" : "服务已启动");
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-open-root")?.addEventListener("click", async () => {
    try {
      await api("/api/system/open-folder", { method: "POST", body: JSON.stringify({ target: "root" }) });
      toast("已打开项目目录");
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-prepare-ws")?.addEventListener("click", async () => {
    const btn = $("#btn-prepare-ws");
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "挂载中…";
    try {
      const d = await api("/api/gemini/prepare-workspace", {
        method: "POST",
        body: JSON.stringify({ new_chat: true, inject_protocol: false }),
      });
      if (d.status) renderGeminiStatus(d.status);
      toast(d.ok ? "已切任务模式并挂载工作目录" : (d.error || "挂载失败"), !d.ok);
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  $("#btn-init-protocol")?.addEventListener("click", async () => {
    const btn = $("#btn-init-protocol");
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = "注入中…";
    try {
      const d = await api("/api/gemini/init-protocol", {
        method: "POST",
        body: JSON.stringify({ wait: false }),
      });
      if (d.ok) {
        toast("已注入桥接协议");
      } else {
        toast(d.result?.error || "注入失败", true);
      }
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  $("#btn-open-gemini").addEventListener("click", async () => {
    try {
      const d = await api("/api/gemini/open", { method: "POST" });
      renderGeminiStatus(d.status || d);
      toast("已唤起桌面 Gemini");
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-gemini-refresh").addEventListener("click", () => loadGeminiStatus(true));

  $("#btn-gemini-read").addEventListener("click", async () => {
    try {
      const d = await api("/api/gemini/read", { method: "POST" });
      $("#tab-reply").textContent = d.reply || "(空)";
      setConsoleTab("reply");
      toast(`已读取（${(d.reply || "").length} 字）`);
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#quick-send-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("#quick-send-input");
    const prompt = input.value.trim();
    if (!prompt) return;
    const wait = $("#quick-send-wait").checked;
    input.disabled = true;
    try {
      toast(wait ? "已发送，等待回复…" : "发送中…");
      const d = await api("/api/gemini/send", {
        method: "POST",
        body: JSON.stringify({ prompt, wait, timeout_s: 300 }),
      });
      input.value = "";
      const replyText = d.result?.reply || d.record?.reply || d.reply || "";
      if (wait && replyText) {
        $("#tab-reply").textContent = replyText;
        setConsoleTab("reply");
        toast("已收到回复");
      } else {
        toast("已发送");
      }
    } catch (err) {
      toast(err.message, true);
    } finally {
      input.disabled = false;
      input.focus();
    }
  });

  $("#btn-quick-check").addEventListener("click", async () => {
    try {
      const stamp = new Date().toTimeString().slice(0, 8).replace(/:/g, "");
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          id: `studio_check_${stamp}`,
          title: `系统体检 (${stamp})`,
          kind: "json",
          commands: ["python --version", "hostname"],
          bypass_dedup: true,
        }),
      });
      toast("已投递体检任务");
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-demo-danger").addEventListener("click", async () => {
    try {
      const stamp = new Date().toTimeString().slice(0, 8).replace(/:/g, "");
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          id: `studio_danger_${stamp}`,
          title: `高危拦截演练 (${stamp})`,
          kind: "json",
          commands: ["rm -rf /"],
          bypass_dedup: true,
        }),
      });
      toast("已投递测试任务");
      setTimeout(loadTasks, 1200);
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-purge-tasks").addEventListener("click", async () => {
    try {
      const d = await api("/api/tasks/purge", {
        method: "POST",
        body: JSON.stringify({ statuses: ["done", "failed"] }),
      });
      toast(`已清理 ${d.deleted || 0} 条任务`);
      loadTasks();
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#log-source-filter").addEventListener("change", (e) => {
    state.logSource = e.target.value;
    renderLogs();
  });

  $("#btn-clear-logs").addEventListener("click", async () => {
    try {
      await api("/api/logs", { method: "DELETE" });
      state.logs = [];
      renderLogs();
      toast("日志已清空");
    } catch (e) {
      state.logs = [];
      renderLogs();
    }
  });

  $$("#task-status-tabs .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      state.taskFilter = b.dataset.status;
      $$("#task-status-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      renderTasks();
    });
  });
  $("#task-search").addEventListener("input", (e) => {
    state.taskSearch = e.target.value;
    renderTasks();
  });
  $("#btn-refresh-tasks").addEventListener("click", loadTasks);
  $("#task-tbody").addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-task-id]");
    if (tr) openTaskDrawer(tr.dataset.taskId);
  });

  $("#btn-close-drawer").addEventListener("click", closeDrawer);
  $("#drawer-backdrop").addEventListener("click", closeDrawer);

  $$("#composer-mode-tabs .seg-btn").forEach((b) => {
    b.addEventListener("click", () => {
      const m = b.dataset.mode;
      $$("#composer-mode-tabs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
      $("#composer-gemini").classList.toggle("hidden", m !== "gemini");
      $("#composer-task").classList.toggle("hidden", m !== "task");
    });
  });

  $("#tc-kind").addEventListener("change", (e) => {
    const isMd = e.target.value === "md";
    $("#tc-json-fields").classList.toggle("hidden", isMd);
    $("#tc-md-fields").classList.toggle("hidden", !isMd);
  });

  $("#gemini-compose-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const prompt = $("#gc-prompt").value.trim();
    if (!prompt) return toast("请输入提示词", true);
    const wait = $("#gc-wait").checked;
    const timeout_s = Number($("#gc-timeout").value || 300);
    const btn = $("#btn-gc-submit");
    btn.disabled = true;
    btn.textContent = wait ? "等待中…" : "发送中…";
    try {
      const d = await api("/api/gemini/send", {
        method: "POST",
        body: JSON.stringify({ prompt, wait, timeout_s }),
      });
      toast(wait ? "已收到回复" : "已发送");
      const replyText = d.result?.reply || d.record?.reply || d.reply || "";
      if (replyText) $("#tab-reply").textContent = replyText;
      loadGeminiHistory();
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "发送";
    }
  });

  $("#btn-refresh-history").addEventListener("click", loadGeminiHistory);

  $("#task-compose-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const kind = $("#tc-kind").value;
    const payload = {
      id: $("#tc-id").value.trim() || undefined,
      title: $("#tc-title").value.trim(),
      kind,
      cwd: $("#tc-cwd").value.trim() || undefined,
      timeout_s: Number($("#tc-timeout").value || 300),
      stop_on_error: $("#tc-stop-err").checked,
      bypass_dedup: $("#tc-bypass-dedup").checked,
    };
    if (kind === "json") {
      payload.commands = $("#tc-commands")
        .value.split("\n")
        .map((s) => s.trim())
        .filter(Boolean);
      if (!payload.commands.length) return toast("请填写命令", true);
    } else {
      payload.markdown = $("#tc-markdown").value.trim();
      if (!payload.markdown) return toast("请填写正文", true);
    }
    try {
      const d = await api("/api/tasks", { method: "POST", body: JSON.stringify(payload) });
      const tid = d.task?.task_id || d.task_id || "";
      toast(`已投递 ${tid}`);
      $("#tc-id").value = "";
      $("#tc-title").value = "";
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("#rules-list").addEventListener("change", (e) => {
    if (e.target.classList.contains("rule-toggle")) {
      const idx = Number(e.target.dataset.idx);
      if (state.settings?.danger_rules?.[idx]) {
        state.settings.danger_rules[idx].enabled = e.target.checked;
      }
    }
  });
  $("#rules-list").addEventListener("click", (e) => {
    if (e.target.classList.contains("rule-del")) {
      const idx = Number(e.target.dataset.idx);
      state.settings?.danger_rules?.splice(idx, 1);
      renderRules();
    }
  });
  $("#add-rule-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const label = $("#new-rule-label").value.trim();
    const pattern = $("#new-rule-pattern").value.trim();
    if (!label || !pattern) return;
    if (!state.settings) state.settings = { danger_rules: [] };
    state.settings.danger_rules.push({
      id: `custom_${Date.now()}`,
      label,
      pattern,
      enabled: true,
    });
    $("#new-rule-label").value = "";
    $("#new-rule-pattern").value = "";
    renderRules();
  });

  $("#btn-agy-install")?.addEventListener("click", async () => {
    try {
      const d = await api("/api/agy/install", { method: "POST" });
      renderAgyStatus(d.status);
      toast("已同步到 agy");
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-agy-uninstall")?.addEventListener("click", async () => {
    try {
      const d = await api("/api/agy/uninstall", { method: "POST" });
      renderAgyStatus(d.status);
      toast("已移除 agy 注入");
    } catch (e) {
      toast(e.message, true);
    }
  });

  $("#btn-save-settings").addEventListener("click", async () => {
    const body = {
      ...(state.settings || {}),
      auto_wake_enabled: $("#set-auto-wake").checked,
      allow_duplicates: $("#set-allow-dup").checked,
      agent_cmd: $("#set-agent-cmd").value.trim(),
      wake_template: $("#set-wake-tpl").value.trim(),
      watcher_interval_s: Number($("#set-w-int").value || 1.0),
      wake_busy_timeout_s: Number($("#set-busy-to").value || 120),
      default_timeout_s: Number($("#set-def-to").value || 600),
    };
    try {
      state.settings = await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
      toast("配置已保存");
    } catch (e) {
      toast(e.message, true);
    }
  });
}

/* ---------------- Boot ---------------- */
bindEvents();
connectWS();
loadHealth();
loadLatestOutbox();
setTimeout(() => loadGeminiStatus(false), 400);
