"""Lightweight Chinese Web UI for the Antigravity Sidecar sidebar."""

from __future__ import annotations

import json


def render_dashboard_html(bridge_token: str = "") -> str:
    """Return the self-contained Chinese HTML dashboard with an embedded IPC token."""
    token_literal = json.dumps(str(bridge_token or "")).replace("</", "<\\/")
    return _DASHBOARD_HTML_TEMPLATE.replace("__BRIDGE_TOKEN__", token_literal)


_DASHBOARD_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>QQ 机器人桥接</title>
  <style>
    :root {
      --bg: #0f131a;
      --card: rgba(255, 255, 255, 0.05);
      --border: rgba(255, 255, 255, 0.12);
      --text: #eef2f7;
      --muted: #98a4b8;
      --accent: #4f9cff;
      --ok: #34d399;
      --warn: #fbbf24;
      --err: #f87171;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 14px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
      background: var(--bg);
      color: var(--text);
      font-size: 13px;
      line-height: 1.5;
    }
    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 12px;
    }
    .title-row {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .title-wrap h1 {
      margin: 0;
      font-size: 15px;
      font-weight: 600;
    }
    .ver-pill {
      font-size: 10.5px;
      padding: 1px 6px;
      border-radius: 999px;
      background: rgba(79, 156, 255, 0.16);
      border: 1px solid rgba(79, 156, 255, 0.35);
      color: var(--accent);
      font-family: Consolas, "Cascadia Code", monospace;
    }
    .subtitle {
      font-size: 11px;
      color: var(--muted);
    }
    button {
      background: rgba(79, 156, 255, 0.16);
      color: var(--text);
      border: 1px solid rgba(79, 156, 255, 0.45);
      border-radius: 7px;
      padding: 4px 10px;
      font-size: 12px;
      cursor: pointer;
      transition: background 0.15s ease;
    }
    button:hover { background: rgba(79, 156, 255, 0.28); }
    button.ghost {
      background: transparent;
      border-color: var(--border);
      color: var(--muted);
    }
    button.ghost:hover { color: var(--text); border-color: var(--accent); }
    button.warn {
      background: rgba(251, 191, 36, 0.16);
      border-color: rgba(251, 191, 36, 0.5);
      color: var(--warn);
    }
    button.warn:hover { background: rgba(251, 191, 36, 0.28); }
    button.danger {
      background: rgba(248, 113, 113, 0.14);
      border-color: rgba(248, 113, 113, 0.45);
      color: var(--err);
    }
    button.danger:hover { background: rgba(248, 113, 113, 0.26); }
    button.sm {
      padding: 2px 8px;
      font-size: 11px;
      border-radius: 6px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 12px;
      margin-bottom: 10px;
    }
    .card-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 8px;
    }
    .card-header h2 { margin: 0; }
    .card-actions {
      display: flex;
      gap: 6px;
      align-items: center;
    }
    .sess-row {
      display: flex;
      flex-direction: column;
      gap: 6px;
      background: rgba(0, 0, 0, 0.22);
      border-radius: 7px;
      padding: 7px 9px;
    }
    .sess-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .sess-meta {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .log-box {
      margin: 0;
      padding: 8px 10px;
      background: rgba(0, 0, 0, 0.34);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 7px;
      max-height: 220px;
      overflow-y: auto;
      white-space: pre-wrap;
      word-break: break-all;
      font-family: Consolas, "Cascadia Code", monospace;
      font-size: 11px;
      line-height: 1.45;
      color: #cbd5e1;
    }
    .card h2 {
      margin: 0 0 8px 0;
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
    }
    .grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
    }
    .stat {
      background: rgba(0, 0, 0, 0.22);
      border-radius: 8px;
      padding: 8px 10px;
    }
    .stat-label { font-size: 11px; color: var(--muted); }
    .stat-val { font-size: 13px; font-weight: 600; margin-top: 2px; word-break: break-all; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-weight: 600;
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--muted);
      display: inline-block;
    }
    .dot.ok { background: var(--ok); }
    .dot.warn { background: var(--warn); }
    .dot.err { background: var(--err); }
    .list { display: flex; flex-direction: column; gap: 6px; }
    .row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      background: rgba(0, 0, 0, 0.22);
      border-radius: 7px;
      padding: 6px 8px;
    }
    .mono {
      font-family: Consolas, "Cascadia Code", monospace;
      font-size: 11.5px;
      word-break: break-all;
    }
    .muted { color: var(--muted); font-size: 12px; }
    ol { margin: 4px 0 0 18px; padding: 0; }
    ol li { margin-bottom: 4px; color: var(--muted); }
    .toast {
      position: fixed;
      bottom: 12px;
      right: 12px;
      background: #1f2937;
      border: 1px solid var(--accent);
      color: var(--text);
      padding: 6px 10px;
      border-radius: 8px;
      font-size: 12px;
      opacity: 0;
      pointer-events: none;
      transition: opacity 0.2s ease;
    }
    .toast.show { opacity: 1; }
  </style>
</head>
<body>
  <div class="header">
    <div class="title-wrap">
      <div class="title-row">
        <h1>QQ 机器人桥接</h1>
        <span id="val-version" class="ver-pill">v1.0.0</span>
      </div>
      <div class="subtitle">Antigravity 桌面端本地桥接面板</div>
    </div>
  </div>

  <div class="card">
    <h2>运行状态</h2>
    <div class="grid">
      <div class="stat">
        <div class="stat-label">连接状态</div>
        <div class="stat-val" id="val-conn">-</div>
      </div>
      <div class="stat">
        <div class="stat-label">机器人名称</div>
        <div class="stat-val" id="val-bot">-</div>
      </div>
      <div class="stat">
        <div class="stat-label">白名单人数</div>
        <div class="stat-val" id="val-wl">0</div>
      </div>
      <div class="stat">
        <div class="stat-label">出口代理</div>
        <div class="stat-val mono" id="val-proxy">-</div>
      </div>
      <div class="stat" style="grid-column: 1 / -1;">
        <div class="stat-label">当前工作区锁定模型</div>
        <div class="stat-val mono" id="val-model">-</div>
      </div>
    </div>
    <div id="val-error" class="mono" style="display:none;margin-top:8px;color:var(--err);"></div>
  </div>

  <div class="card">
    <h2>最近拦截的未授权 openid（点击可复制）</h2>
    <div id="unauth-list" class="list"></div>
  </div>

  <div class="card">
    <h2>活跃 QQ 会话</h2>
    <div id="session-list" class="list"></div>
  </div>

  <div class="card">
    <h2>跨工作区跟进任务</h2>
    <div id="task-list" class="list"></div>
  </div>

  <div class="card">
    <div class="card-header">
      <h2>最近日志（30 行）</h2>
      <div class="card-actions">
        <button id="btn-logs-refresh" class="ghost sm">刷新</button>
        <button id="btn-logs-copy" class="sm">复制日志</button>
      </div>
    </div>
    <pre id="log-preview" class="log-box">暂无日志输出。</pre>
  </div>

  <div class="card">
    <h2>快速联调步骤</h2>
    <ol id="guide-steps">
      <li>在插件设置页填写 QQ AppID、AppSecret 和 Default Workspace，allowed_openids 首次保持默认 none。</li>
      <li>在 QQ 中给机器人发一句「你好」，在上方列表点击复制你的 openid。</li>
      <li>把 openid 填回插件设置的 allowed_openids 并保存，发 /ping 测试连通，发 /help 查看全部命令（含 /status、/cd、/clear、/new）。</li>
    </ol>
  </div>

  <div id="toast" class="toast"></div>

  <script>
    const BRIDGE_TOKEN = __BRIDGE_TOKEN__;
    const TEXT = {
      proxyDirect: "直连（未启用代理）",
      logsCopied: "已复制最近日志",
      logsEmpty: "暂无日志输出。",
      unlockBtn: "强制解锁",
      resetBtn: "重置会话",
      detachBtn: "断开直连",
      unwatchBtn: "移除",
      unlockedOk: "已强制解锁会话并清空队列",
      resetOk: "已重置会话绑定",
      detachedOk: "已退出直连跟进，切回主控会话",
      unwatchedOk: "已移除跟进任务",
      opFailed: "操作失败，请重试",
      queuedPrefix: "排队 ",
      connReady: "已连接 QQ 网关",
      connConnecting: "正在连接 QQ 网关...",
      connMissing: "待填写 AppID / AppSecret",
      noUnauth: "暂无未授权记录。首次使用时给机器人发一条消息，你的 openid 会出现在这里。",
      noSessions: "暂无活跃会话。",
      noTasks: "暂无跨工作区跟进任务。通过 QQbot 派发其他工作区会话后会自动出现在这里。",
      copy: "复制",
      copied: "已复制 openid",
      busy: "处理中",
      idle: "空闲",
      taskRunning: "运行中",
      taskCompleted: "已完成",
      taskFailed: "异常"
    };

    let latestLogText = "";

    function showToast(msg) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.classList.add("show");
      setTimeout(() => el.classList.remove("show"), 1800);
    }

    function renderState(data) {
      const connEl = document.getElementById("val-conn");
      let dotClass = "warn";
      let connText = TEXT.connConnecting;
      if (!data.credentials_configured) {
        dotClass = "err";
        connText = TEXT.connMissing;
      } else if (data.bot_ready) {
        dotClass = "ok";
        connText = TEXT.connReady;
      }
      connEl.innerHTML = `<span class="badge"><span class="dot ${dotClass}"></span>${connText}</span>`;
      if (data.version) {
        document.getElementById("val-version").textContent = `v${data.version}`;
      }
      document.getElementById("val-bot").textContent = data.robot_name || "-";
      document.getElementById("val-wl").textContent = String(data.allowed_count ?? 0);
      document.getElementById("val-proxy").textContent = data.proxy_url ? data.proxy_url : TEXT.proxyDirect;
      const modelEl = document.getElementById("val-model");
      if (modelEl) {
        modelEl.textContent = data.default_model_display || data.default_model || "-";
      }

      const errEl = document.getElementById("val-error");
      if (data.last_error) {
        errEl.textContent = data.last_error;
        errEl.style.display = "block";
      } else {
        errEl.textContent = "";
        errEl.style.display = "none";
      }

      const unauthWrap = document.getElementById("unauth-list");
      unauthWrap.innerHTML = "";
      const unauthItems = data.recent_unauthorized || [];
      if (unauthItems.length === 0) {
        unauthWrap.innerHTML = `<div class="muted">${TEXT.noUnauth}</div>`;
      } else {
        for (const item of unauthItems) {
          const row = document.createElement("div");
          row.className = "row";
          const info = document.createElement("div");
          info.className = "mono";
          info.textContent = `${item.openid} (${item.chat_type})`;
          const btn = document.createElement("button");
          btn.textContent = TEXT.copy;
          btn.onclick = async () => {
            try {
              await navigator.clipboard.writeText(item.openid);
              showToast(TEXT.copied);
            } catch {
              showToast(item.openid);
            }
          };
          row.appendChild(info);
          row.appendChild(btn);
          unauthWrap.appendChild(row);
        }
      }

      const sessWrap = document.getElementById("session-list");
      sessWrap.innerHTML = "";
      const sessions = data.sessions || [];
      if (sessions.length === 0) {
        sessWrap.innerHTML = `<div class="muted">${TEXT.noSessions}</div>`;
      } else {
        for (const s of sessions) {
          const row = document.createElement("div");
          row.className = "sess-row";

          const top = document.createElement("div");
          top.className = "sess-top";
          const left = document.createElement("div");
          left.className = "mono";
          left.textContent = s.qq_key;
          const status = document.createElement("span");
          status.className = "muted";
          const qSize = Number(s.queue_size || 0);
          let stText = s.busy ? TEXT.busy : TEXT.idle;
          if (qSize > 0) {
            stText += ` (${TEXT.queuedPrefix}${qSize})`;
          }
          status.textContent = stText;
          top.appendChild(left);
          top.appendChild(status);

          const meta = document.createElement("div");
          meta.className = "sess-meta";
          const conv = document.createElement("div");
          conv.className = "mono muted";
          let convLine = `conv: ${s.conversation_id || "-"}`;
          if (s.attached_conversation_id) {
            convLine += ` | 直连: ${s.attached_title || s.attached_conversation_id.slice(0, 8)}`;
          }
          if (Number(s.handoff_count || 0) > 0) {
            convLine += ` | 待注入交接: ${s.handoff_count}`;
          }
          conv.textContent = convLine;

          const actions = document.createElement("div");
          actions.className = "card-actions";

          if (s.attached_conversation_id) {
            const detachBtn = document.createElement("button");
            detachBtn.className = "sm";
            detachBtn.textContent = TEXT.detachBtn;
            detachBtn.onclick = () => sessionAction("/api/sessions/detach", s.qq_key, TEXT.detachedOk);
            actions.appendChild(detachBtn);
          }

          const unlockBtn = document.createElement("button");
          unlockBtn.className = (s.busy || qSize > 0) ? "warn sm" : "ghost sm";
          unlockBtn.textContent = TEXT.unlockBtn;
          unlockBtn.onclick = () => sessionAction("/api/sessions/unlock", s.qq_key, TEXT.unlockedOk);

          const resetBtn = document.createElement("button");
          resetBtn.className = "danger sm";
          resetBtn.textContent = TEXT.resetBtn;
          resetBtn.onclick = () => sessionAction("/api/sessions/reset", s.qq_key, TEXT.resetOk);

          actions.appendChild(unlockBtn);
          actions.appendChild(resetBtn);
          meta.appendChild(conv);
          meta.appendChild(actions);

          row.appendChild(top);
          row.appendChild(meta);
          sessWrap.appendChild(row);
        }
      }

      const taskWrap = document.getElementById("task-list");
      if (taskWrap) {
        taskWrap.innerHTML = "";
        const tasks = data.watched_tasks || [];
        if (tasks.length === 0) {
          taskWrap.innerHTML = `<div class="muted">${TEXT.noTasks}</div>`;
        } else {
          for (const task of tasks) {
            const row = document.createElement("div");
            row.className = "sess-row";

            const top = document.createElement("div");
            top.className = "sess-top";
            const left = document.createElement("div");
            left.className = "mono";
            const wsName = task.workspace_name || task.workspace_path || "(未知工作区)";
            const title = task.title || String(task.conversation_id || "").slice(0, 8);
            left.textContent = `#${task.id} ${wsName} · ${title}`;

            const status = document.createElement("span");
            status.className = "badge";
            let dotCls = "warn";
            let stLabel = TEXT.taskRunning;
            if (task.status === "completed") {
              dotCls = "ok";
              stLabel = TEXT.taskCompleted;
            } else if (task.status === "failed") {
              dotCls = "err";
              stLabel = TEXT.taskFailed;
            }
            status.innerHTML = `<span class="dot ${dotCls}"></span><span class="muted">${stLabel}</span>`;
            top.appendChild(left);
            top.appendChild(status);

            const meta = document.createElement("div");
            meta.className = "sess-meta";
            const info = document.createElement("div");
            info.className = "mono muted";
            const shortId = String(task.conversation_id || "").slice(0, 8);
            const preview = task.last_summary ? ` | ${String(task.last_summary).split("\n")[0].slice(0, 48)}` : "";
            info.textContent = `id: ${shortId}${preview}`;

            const actions = document.createElement("div");
            actions.className = "card-actions";
            const rmBtn = document.createElement("button");
            rmBtn.className = "ghost sm";
            rmBtn.textContent = TEXT.unwatchBtn;
            rmBtn.onclick = () => taskAction("/api/tasks/unwatch", String(task.id), TEXT.unwatchedOk);
            actions.appendChild(rmBtn);

            meta.appendChild(info);
            meta.appendChild(actions);
            row.appendChild(top);
            row.appendChild(meta);
            taskWrap.appendChild(row);
          }
        }
      }
    }

    function apiFetch(url, options = {}) {
      const headers = Object.assign({}, options.headers || {});
      if (BRIDGE_TOKEN) {
        headers["X-Bridge-Token"] = BRIDGE_TOKEN;
      }
      return fetch(url, Object.assign({}, options, { headers }));
    }

    async function taskAction(endpoint, ref, okMsg) {
      try {
        const res = await apiFetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ref })
        });
        if (res.ok) {
          showToast(okMsg);
          fetchStatus();
        } else {
          showToast(TEXT.opFailed);
        }
      } catch {
        showToast(TEXT.opFailed);
      }
    }

    async function sessionAction(endpoint, qqKey, okMsg) {
      try {
        const res = await apiFetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ qq_key: qqKey })
        });
        if (res.ok) {
          showToast(okMsg);
          fetchStatus();
          fetchLogs();
        } else {
          showToast(TEXT.opFailed);
        }
      } catch {
        showToast(TEXT.opFailed);
      }
    }

    async function fetchLogs() {
      try {
        const res = await apiFetch("/api/logs?lines=30");
        if (!res.ok) return;
        const data = await res.json();
        latestLogText = data.text || "";
        const logEl = document.getElementById("log-preview");
        const nearBottom = (logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight) < 28;
        logEl.textContent = latestLogText || TEXT.logsEmpty;
        if (nearBottom) {
          logEl.scrollTop = logEl.scrollHeight;
        }
      } catch {}
    }

    async function fetchStatus() {
      try {
        const res = await apiFetch("/api/status");
        if (!res.ok) return;
        const data = await res.json();
        renderState(data);
      } catch {}
    }

    document.getElementById("btn-logs-refresh").onclick = () => {
      fetchLogs();
    };
    document.getElementById("btn-logs-copy").onclick = async () => {
      try {
        await navigator.clipboard.writeText(latestLogText || "");
        showToast(TEXT.logsCopied);
      } catch {
        showToast(TEXT.opFailed);
      }
    };

    fetchStatus();
    fetchLogs();
    setInterval(() => {
      fetchStatus();
      fetchLogs();
    }, 4000);
  </script>
</body>
</html>
"""
