/* MCP Settings UI — loaded after dist/core.js (depends on window.openOverlay / closeOverlay / toast) */
import { getUiIsland } from "../core/ui-registry.js";
import { ensureUiIsland } from "./vue-app.js";
import { toast } from "../core/overlay.js";

let _mcpActiveTab = "local"; // "local" | "paste" | "presets" — smart-fill 区用
let _mcpPresets = null;      // cached /api/mcp/presets result

const _MCP_TABS = ["local", "paste", "presets"];

function switchMcpTab(tab) {
  if (!_MCP_TABS.includes(tab)) return;
  _mcpActiveTab = tab;
  for (const t of _MCP_TABS) {
    document.getElementById(`mcp-panel-${t}`)?.classList.toggle('hidden', t !== tab);
    document.getElementById(`mcp-tab-${t}`)?.classList.toggle("active", t === tab);
  }
  if (tab === "presets") ensureMcpPresets();
}

let _openMcpInFlight = false;

async function openMcpSettings() {
  if (_openMcpInFlight) return;
  _openMcpInFlight = true;
  try {
    await ensureUiIsland("mcp");
    installMcpPanel();
    await loadMcpServers();
    // Open the dedicated MCP side panel
    if (globalThis.openSidePanel) {
      globalThis.openSidePanel("mcp");
    } else if (window.BAA?.sidebar?.openPanel) {
      window.BAA.sidebar.openPanel("mcp");
    }
  } finally {
    _openMcpInFlight = false;
  }
}

function toggleMcpAddForm() {
  if (window.BAA && getUiIsland("mcp")) getUiIsland("mcp").toggleForm();
}

function openMcpEditForm(server) {
  if (window.BAA && getUiIsland("mcp")) {
    getUiIsland("mcp").openForm({ mode: "edit", editId: server.server_id, server });
  }
}

function onMcpTransportChange() {
  // Vue 路径下 transport 由 Vue @change 直接调 setTransport 管理
  // 此函数仅保留给 smart-fill 区 _legacyOpenMcpEditForm 内部调用（已删，留空壳防 HTML data-action 引用）
}

/* ── list ─────────────────────────────────────────────────────── */

async function loadMcpServers() {
  const vueMcp = getUiIsland("mcp");
  vueMcp?.setListStatus({ loading: true, err: "" });
  try {
    // The sidebar starts before the lazy settings panel. It only needs counts.
    const res = await fetch(vueMcp ? "/api/mcp/servers" : "/api/mcp/servers?summary=1");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const servers = data.servers || [];
    vueMcp?.setServers(servers);
    vueMcp?.setListStatus({ loading: false, err: "" });
    _updateMcpSidebarStatus(servers, data.bundled_resources_available !== false);
  } catch (e) {
    vueMcp?.setListStatus({ loading: false, err: e.message });
  }
}

function _updateMcpSidebarStatus(servers, bundledResourcesAvailable = true) {
  const dot      = document.getElementById("mcp-dot");
  const textEl   = document.getElementById("mcp-status-text");
  const hintEl   = document.getElementById("mcp-status-hint");
  if (!dot) return;
  const connected = servers.filter(s => s.status === "connected");
  // Only toggle the .on modifier so the dot keeps its base class (.sb-status-dot
  // in the new sidebar; was .source-dot in the legacy layout).
  if (connected.length > 0) {
    dot.classList.add("on");
    textEl.textContent = `${connected.length} 个服务器已连接`;
    const toolCount = connected.reduce((n, s) => n + (s.tool_count || 0), 0);
    hintEl.textContent = toolCount ? `共 ${toolCount} 个工具可用` : "点击管理 MCP 工具服务器";
  } else if (servers.length > 0) {
    dot.classList.remove("on");
    textEl.textContent = `${servers.length} 个服务器未连接`;
    hintEl.textContent = "点击管理 MCP 工具服务器";
  } else if (!bundledResourcesAvailable) {
    dot.classList.remove("on");
    textEl.textContent = window.t ? window.t("sidebar.mcp_not_bundled") : "内置 MCP 未随安装包提供";
    hintEl.textContent = window.t ? window.t("sidebar.mcp_external_hint") : "仍可配置外部 MCP 服务器";
  } else {
    dot.classList.remove("on");
    textEl.textContent = "未配置";
    hintEl.textContent = "点击管理 MCP 工具服务器";
  }
}

function renderMcpServerList(servers) {
  if (window.BAA && getUiIsland("mcp")) getUiIsland("mcp").setServers(servers);
}

/* ── tool detail expand ───────────────────────────────────────── */

async function toggleMcpTools(serverId, _btn) {
  if (!window.BAA || !getUiIsland("mcp")) return;
  const vueMcp = getUiIsland("mcp");
  const server = vueMcp.getServer(serverId);
  if (!server) return;
  const willOpen = !server.toolsOpen;
  vueMcp.toggleToolsOpen(serverId);
  if (!willOpen) return; // 收起，不加载
  vueMcp.setToolsLoading(serverId, true);
  try {
    const res  = await fetch(`/api/mcp/servers/${encodeURIComponent(serverId)}/tools`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "读取工具失败");
    vueMcp.setTools(serverId, data.tools || []);
  } catch (e) {
    vueMcp.setToolsErr(serverId, e.message);
  }
}

async function saveMcpRead(serverId, tool, role) {
  const ui = getUiIsland("mcp");
  const policy = tool.acquisition;
  if (!policy?.editable || ui.getServer(serverId)?.savingGrant) return;
  const terms = policy.terms ?? policy.keywords.join("、");
  const keywords = role === "data" ? terms.split(/[,，、]/).map(v => v.trim()).filter(Boolean) : [];
  if (role && !await window.BAA.ui?.confirm?.({
    title: "授权自动查询公开数据？",
    message: `请核实 ${serverId} / ${tool.name} 只读且可信。授权后，本机对话可自动向该服务发送查询参数或公开链接，可能产生服务费用。不要授权写入、执行或访问私有数据的工具。`,
  })) return;
  ui.updateServer(serverId, { savingGrant: tool.name });
  try {
    const res = await fetch(`/api/mcp/servers/${encodeURIComponent(serverId)}/acquisition`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool: tool.name, role, keywords, fingerprint: policy.fingerprint, confirm_read_only: !!role }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "请重新加载工具列表");
    Object.assign(policy, { role: data.role, keywords: data.keywords, draft: data.role, terms: data.keywords.join("、") });
    toast(role ? "已授权自动只读查询" : "已撤销自动查询授权", "info");
  } catch (error) {
    toast(`授权未更新：${error.message}`, "error");
  } finally {
    ui.updateServer(serverId, { savingGrant: "" });
  }
}

/* ── add / edit ───────────────────────────────────────────────── */

async function addMcpServer() {
  if (!window.BAA || !getUiIsland("mcp")) return;
  const vueMcp = getUiIsland("mcp");
  const v = vueMcp.getFormValues();
  const fs = vueMcp.getFormState();
  const isEdit = fs.mode === "edit";
  const editId = fs.editId;

  vueMcp.setFormErr("");
  vueMcp.setFormOk("");

  if (!v.label)                           { vueMcp.setFormErr("请填写服务器名称"); return; }
  if (!isEdit && !v.id)                   { vueMcp.setFormErr("请填写服务器 ID");  return; }
  if (!isEdit && (!/^[a-zA-Z0-9_-]+$/.test(v.id) || v.id.includes("__"))) {
    vueMcp.setFormErr("服务器 ID 只能包含字母、数字、短横线和单下划线"); return;
  }

  const payload = { label: v.label, description: v.desc, transport: v.transport };

  if (v.transport === "stdio") {
    if (!v.command) { vueMcp.setFormErr("请填写命令"); return; }
    payload.command = v.command;
    payload.args    = v.args ? v.args.split(/\s+/).filter(Boolean) : [];
    payload.env     = _parseKV(v.env, "=");
  } else {
    if (!v.url) { vueMcp.setFormErr("请填写 SSE 端点 URL"); return; }
    payload.url     = v.url;
    payload.headers = _parseKV(v.headers, ":");
  }

  vueMcp.setFormBusy(true);
  try {
    let res;
    if (isEdit) {
      res = await fetch(`/api/mcp/servers/${encodeURIComponent(editId)}`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
    } else {
      payload.server_id = v.id;
      res = await fetch("/api/mcp/servers", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      });
    }
    const data = await res.json();
    if (!res.ok) { vueMcp.setFormErr(data.error || (isEdit ? "更新失败" : "添加失败")); return; }
    vueMcp.setFormOk(isEdit ? "已更新，正在重连…" : "已保存，正在尝试连接…");
    setTimeout(() => {
      if (vueMcp.getFormState().open) vueMcp.closeForm();
      _clearMcpForm();
      loadMcpServers();
    }, 800);
  } catch (e) {
    vueMcp.setFormErr("请求失败: " + e.message);
  } finally {
    vueMcp.setFormBusy(false);
  }
}

/* ── remove ───────────────────────────────────────────────────── */

async function removeMcpServer(serverId) {
  if (!window.BAA || !getUiIsland("mcp")) return;
  if (!await window.BAA.ui?.confirm?.({
    title: "删除 MCP 服务器",
    message: `确定要删除服务器“${serverId}”吗？`,
    danger: true,
  })) return;
  const vueMcp = getUiIsland("mcp");
  vueMcp.removeServer(serverId); // 乐观删除
  try {
    const res = await fetch(`/api/mcp/servers/${encodeURIComponent(serverId)}`, { method: "DELETE" });
    if (!res.ok) {
      const data = await res.json();
      toast(data.error || "删除失败", "error");
      loadMcpServers(); // 回滚
      return;
    }
    loadMcpServers(); // 刷新 sidebar 状态
  } catch (e) {
    toast("请求失败: " + e.message, "error");
    loadMcpServers(); // 回滚
  }
}

/* ── connect ──────────────────────────────────────────────────── */

async function connectMcpServer(serverId) {
  if (window.BAA && getUiIsland("mcp")) getUiIsland("mcp").updateServer(serverId, { busy: true });
  try {
    await fetch(`/api/mcp/servers/${encodeURIComponent(serverId)}/connect`, { method: "POST" });
    toast("正在连接…", "info");
    setTimeout(loadMcpServers, 1500);
  } catch (e) {
    toast("连接请求失败: " + e.message, "error");
    if (window.BAA && getUiIsland("mcp")) getUiIsland("mcp").updateServer(serverId, { busy: false });
  }
}

/* ── enable/disable ───────────────────────────────────────────── */

async function toggleMcpEnabled(serverId, enabled) {
  if (!window.BAA || !getUiIsland("mcp")) return;
  const vueMcp = getUiIsland("mcp");
  // 乐观更新：先翻转 enabled
  vueMcp.updateServer(serverId, { enabled });
  const action = enabled ? "enable" : "disable";
  try {
    const res = await fetch(`/api/mcp/servers/${encodeURIComponent(serverId)}/${action}`, { method: "POST" });
    if (!res.ok) throw new Error((await res.json()).error || "设置未生效");
    vueMcp.updateServer(serverId, { tools: [], toolsOpen: false });
    await loadMcpServers();
  } catch (e) {
    // 回滚
    vueMcp.updateServer(serverId, { enabled: !enabled });
    toast("操作失败: " + e.message, "error");
  }
}

/* ── helpers ──────────────────────────────────────────────────── */

function _esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _parseKV(raw, sep) {
  if (!raw) return {};
  return Object.fromEntries(
    raw.split(",")
       .map(s => s.trim())
       .filter(Boolean)
       .map(s => {
         const idx = s.indexOf(sep);
         if (idx === -1) return [s.trim(), ""];
         return [s.slice(0, idx).trim(), s.slice(idx + sep.length).trim()];
       })
  );
}

function _clearMcpForm() {
  if (!window.BAA || !getUiIsland("mcp")) return;
  // Vue 路径：重置 Vue state
  getUiIsland("mcp").resetForm();
  // 同时清 smart-fill 区旧 DOM（不在 Vue 挂载点内）
  _clearSmartFillDom();
}

function _clearSmartFillDom() {
  // 清 smart-fill 区 DOM（smart-fill 区 Vue 不接管）
  const sp = document.getElementById("mcp-scan-path");
  if (sp) sp.value = "";
  const sc = document.getElementById("mcp-scan-status");
  if (sc) { sc.textContent = ""; sc.style.color = ""; sc.innerHTML = ""; }
  const scw = document.getElementById("mcp-scan-warnings");
  if (scw) scw.classList.add('hidden');
  const si = document.getElementById("mcp-smart-input");
  if (si) si.value = "";
  const ss = document.getElementById("mcp-smart-status");
  if (ss) { ss.textContent = ""; ss.style.color = ""; }
  const ps = document.getElementById("mcp-preset-status");
  if (ps) { ps.textContent = ""; ps.style.color = ""; }
  const sw = document.getElementById("mcp-smart-warnings");
  if (sw) sw.classList.add('hidden');
  const sh = document.getElementById("mcp-smart-llm-hint");
  if (sh) sh.classList.add('hidden');
  // Reset smart-fill tab to local
  if (typeof switchMcpTab === "function") switchMcpTab("local");
}

/* ── command preview ──────────────────────────────────────────── */

function updateMcpCmdPreview() {
  // Vue 路径下命令预览由 _renderForm computed 自动渲染，此函数保留为空壳防 HTML data-action 引用
}

/* ── built-in presets ─────────────────────────────────────────── */

async function ensureMcpPresets() {
  if (_mcpPresets) { renderMcpPresets(); return _mcpPresets; }
  const listEl = document.getElementById("mcp-preset-list");
  try {
    const res  = await fetch("/api/mcp/presets");
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "加载失败");
    _mcpPresets = data.presets || [];
  } catch (e) {
    if (listEl) listEl.innerHTML = `<div style="font-size:11px;color:#ef4444">预设加载失败: ${_esc(e.message)}</div>`;
    return [];
  }
  renderMcpPresets();
  return _mcpPresets;
}

function renderMcpPresets() {
  const listEl = document.getElementById("mcp-preset-list");
  if (!listEl || !_mcpPresets) return;
  if (!_mcpPresets.length) {
    listEl.innerHTML = `<div style="font-size:11px;color:var(--color-text-dim)">暂无可用预设</div>`;
    return;
  }
  listEl.innerHTML = _mcpPresets.map(p => {
    const needKey = Object.keys(p.env || {}).length > 0;
    const badge = needKey ? `<span class="mcp-preset-badge">需 API Key</span>` : "";
    const note = p.note ? `<div class="mcp-preset-note">${_esc(p.note)}</div>` : "";
    return `
      <div class="mcp-preset-item">
        <div class="mcp-preset-info">
          <div class="mcp-preset-name">${_esc(p.label)} ${badge}</div>
          <div class="mcp-preset-desc">${_esc(p.description)}</div>
          ${note}
        </div>
        <button class="btn-sm btn-sm-primary" data-action="applyMcpPreset:${_esc(p.id)}">${p.needs_input ? "填充" : "一键安装"}</button>
      </div>`;
  }).join("");
}

async function applyMcpPreset(presetId) {
  const statusEl = document.getElementById("mcp-preset-status");
  if (!_mcpPresets) await ensureMcpPresets();
  const p = (_mcpPresets || []).find(x => x.id === presetId);
  if (!p) return;
  // Presets that need user input (API keys, paths) → fill the form for editing
  if (p.needs_input) {
    if (!window.BAA || !getUiIsland("mcp")) return;
    const vueMcp = getUiIsland("mcp");
    if (!vueMcp.getFormState().open) vueMcp.openForm({ mode: "add" });
    _applyMcpConfig({
      transport: "stdio",
      server_id: p.id,
      label: p.label,
      description: p.description,
      command: p.command,
      args: p.args,
      env: p.env,
    }, { overwriteLabel: true });
    if (statusEl) {
      const needKey = Object.keys(p.env || {}).length > 0;
      statusEl.textContent = needKey
        ? "✓ 已填充，请在下方补全 API Key 后保存"
        : "✓ 已填充，请检查目录路径等参数后保存";
      statusEl.style.color = "#10b981";
    }
    document.getElementById("mcp-label")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    return;
  }

  // Presets that don't need input → directly add + connect (auto-download via npx/uvx)
  if (statusEl) {
    statusEl.textContent = "正在添加并下载…";
    statusEl.style.color = "#64748b";
  }
  try {
    const res = await fetch("/api/mcp/servers", {
      method:  "POST",
      headers: { "Content-Type": "application/json" },
      body:    JSON.stringify({
        server_id:   p.id,
        label:       p.label,
        description:  p.description,
        transport:   "stdio",
        command:     p.command,
        args:        p.args,
        env:         p.env,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      // Server already exists → offer to connect instead
      if (data.error && data.error.includes("已存在")) {
        await fetch(`/api/mcp/servers/${encodeURIComponent(p.id)}/connect`, { method: "POST" });
        if (statusEl) {
          statusEl.textContent = "该服务器已存在，正在重新连接…";
          statusEl.style.color = "#10b981";
        }
      } else {
        if (statusEl) {
          statusEl.textContent = data.error || "添加失败";
          statusEl.style.color = "#ef4444";
        }
        return;
      }
    } else {
      if (statusEl) {
        statusEl.textContent = "✓ 已添加，正在下载并连接…（首次可能需要 1-3 分钟）";
        statusEl.style.color = "#10b981";
      }
    }
    // Switch to server list tab so user can see progress
    switchMcpTab("local");
    loadMcpServers();
    // Poll for status updates (download + connect can take a while)
    setTimeout(loadMcpServers, 5000);
    setTimeout(loadMcpServers, 15000);
    setTimeout(loadMcpServers, 30000);
  } catch (e) {
    if (statusEl) {
      statusEl.textContent = "请求失败: " + e.message;
      statusEl.style.color = "#ef4444";
    }
  }
}

/* ── local scan ───────────────────────────────────────────────── */

async function scanLocalMcp() {
  const pathEl  = document.getElementById("mcp-scan-path");
  const statusEl = document.getElementById("mcp-scan-status");
  const warnEl   = document.getElementById("mcp-scan-warnings");
  const btn      = document.getElementById("mcp-scan-btn");

  const path = (pathEl?.value || "").trim();
  if (!path) {
    statusEl.textContent = "请先填写目录路径";
    statusEl.style.color = "#ef4444";
    return;
  }

  statusEl.textContent = "扫描中…";
  statusEl.style.color = "#64748b";
  warnEl.classList.add('hidden');
  btn.disabled = true;

  try {
    const res  = await fetch("/api/mcp/scan-local", {
      method:  "POST",
      headers: { "Content-Type": "application/json" },
      body:    JSON.stringify({ path }),
    });
    const data = await res.json();

    if (!res.ok) {
      statusEl.textContent = data.error || "扫描失败";
      statusEl.style.color = "#ef4444";
      if (data.hint) {
        warnEl.innerHTML = `💡 ${_esc(data.hint)}`;
        warnEl.style.color = "#64748b";
        warnEl.style.background = "#f8fafc";
        warnEl.classList.remove('hidden');
      }
      return;
    }

    _applyMcpConfig(data.config);

    // Show confidence badge in status
    const pct = data.confidence ?? 0;
    const confColor = pct >= 80 ? "#10b981" : pct >= 50 ? "#f59e0b" : "#ef4444";
    statusEl.innerHTML =
      `✓ 已识别 <strong style="color:${confColor}">${_esc(data.pkg_name)}</strong>` +
      `（置信度 ${pct}%）— 请检查命令预览`;
    statusEl.style.color = "#475569";

    if (data.warnings && data.warnings.length) {
      warnEl.style.color = "#f59e0b";
      warnEl.style.background = "#fef3c7";
      warnEl.innerHTML = "⚠️ 注意：<br>" +
        data.warnings.map(w => `• ${_esc(w)}`).join("<br>");
      warnEl.classList.remove('hidden');
    }

  } catch (e) {
    statusEl.textContent = "请求失败: " + e.message;
    statusEl.style.color = "#ef4444";
  } finally {
    btn.disabled = false;
  }
}

function _applyMcpConfig(cfg, { overwriteLabel = true } = {}) {
  if (!window.BAA || !getUiIsland("mcp")) return;
  // 桥接：写入 Vue state
  const vueMcp = getUiIsland("mcp");
  const fs = vueMcp.getFormState();
  const out = {};
  if (cfg.transport) out.transport = cfg.transport;
  // server_id only fillable in add mode (immutable when editing)
  if (fs.mode === "add" && cfg.server_id) {
    const cur = vueMcp.getFormValues();
    if (!cur.id) out.id = cfg.server_id;
  }
  if (overwriteLabel) {
    if (cfg.label != null) out.label = cfg.label;
    if (cfg.description != null) out.desc = cfg.description;
  } else {
    const cur = vueMcp.getFormValues();
    if (!cur.label && cfg.label != null) out.label = cfg.label;
    if (!cur.desc && cfg.description != null) out.desc = cfg.description;
  }
  if (cfg.transport === "stdio") {
    if (cfg.command != null) out.command = cfg.command;
    if (cfg.args != null) out.args = (cfg.args || []).join(" ");
    if (cfg.env != null) out.env = Object.entries(cfg.env || {}).map(([k, v]) => `${k}=${v}`).join(", ");
  } else {
    if (cfg.url != null) out.url = cfg.url;
    if (cfg.headers != null) out.headers = Object.entries(cfg.headers || {}).map(([k, v]) => `${k}:${v}`).join(", ");
  }
  // setFields 需要支持部分写入，用 setField 逐个写
  Object.entries(out).forEach(([k, v]) => vueMcp.setField(k, v));
}

/* ── smart parse ──────────────────────────────────────────────── */

async function parseMcpConfig() {
  const text     = (document.getElementById("mcp-smart-input")?.value || "").trim();
  const statusEl = document.getElementById("mcp-smart-status");
  const warnEl   = document.getElementById("mcp-smart-warnings");
  const hintEl   = document.getElementById("mcp-smart-llm-hint");
  const btn      = document.getElementById("mcp-smart-btn");

  if (!text) {
    statusEl.textContent = "请先粘贴配置内容";
    statusEl.style.color = "#ef4444";
    return;
  }

  // reset UI
  statusEl.textContent = "解析中…";
  statusEl.style.color = "#64748b";
  warnEl.classList.add('hidden');
  hintEl.classList.add('hidden');
  btn.disabled = true;

  try {
    const res  = await fetch("/api/mcp/parse", {
      method:  "POST",
      headers: { "Content-Type": "application/json" },
      body:    JSON.stringify({ text }),
    });
    const data = await res.json();

    if (!res.ok) {
      statusEl.textContent = data.error || "解析失败";
      statusEl.style.color = "#ef4444";
      // If LLM not configured, show hint
      if (res.status === 503) {
        hintEl.textContent = "💡 请先在「模型设置」中配置 LLM，再使用智能填充功能";
        hintEl.classList.remove('hidden');
      }
      return;
    }

    _applyMcpConfig(data.config, { overwriteLabel: false });

    // Show warnings if any
    if (data.warnings && data.warnings.length) {
      warnEl.innerHTML = "⚠️ 注意：<br>" +
        data.warnings.map(w => `• ${_esc(w)}`).join("<br>");
      warnEl.classList.remove('hidden');
    }

    statusEl.textContent = "✓ 已填充，请检查并补全标红的必填项";
    statusEl.style.color = "#10b981";

    // Scroll form into view so user sees the filled fields
    document.getElementById("mcp-label")?.scrollIntoView({ behavior: "smooth", block: "nearest" });

  } catch (e) {
    statusEl.textContent = "请求失败: " + e.message;
    statusEl.style.color = "#ef4444";
  } finally {
    btn.disabled = false;
  }
}

// ── Vue island callbacks 注入 ──────────────────────────────────
export function installMcpPanel() {
  // Install the panel-open observer unconditionally so it fires even on first
  // open (before the island was mounted). The observer re-syncs callbacks each
  // time the panel becomes visible, guaranteeing they are always current.
  const panelEl = document.getElementById("sb-panel-mcp");
  if (panelEl && !panelEl.__mcpPanelObserved) {
    panelEl.__mcpPanelObserved = true;
    const obs = new MutationObserver(() => {
      if (!panelEl.classList.contains("collapsed")) {
        // Re-inject callbacks every time the panel opens so they are always
        // fresh regardless of which code path triggered the open.
        _syncMcpCallbacks();
        loadMcpServers();
      }
    });
    obs.observe(panelEl, { attributes: true, attributeFilter: ["class"] });
  }

  // Sync callbacks immediately if the island is already mounted.
  _syncMcpCallbacks();
}

function _syncMcpCallbacks() {
  if (!window.BAA || !getUiIsland("mcp")) return;
  getUiIsland("mcp").sync({
    onToggleEnabled: (id, enabled) => toggleMcpEnabled(id, enabled),
    onToggleTools:   (id) => toggleMcpTools(id, null),
    onSaveRead: saveMcpRead,
    onOpenEdit: (id) => {
      const s = getUiIsland("mcp").getServer(id);
      if (s) openMcpEditForm(s);
    },
    onConnect: (id) => connectMcpServer(id),
    onRemove:  (id) => removeMcpServer(id),
    onCancel:  () => _clearMcpForm(),
  });
}

export const mcp = Object.freeze({
  switchMcpTab,
  openMcpSettings,
  toggleMcpAddForm,
  openMcpEditForm,
  onMcpTransportChange,
  loadMcpServers,
  renderMcpServerList,
  toggleMcpTools,
  addMcpServer,
  removeMcpServer,
  connectMcpServer,
  toggleMcpEnabled,
  updateMcpCmdPreview,
  scanLocalMcp,
  parseMcpConfig,
  applyMcpPreset,
  ensureMcpPresets,
});
