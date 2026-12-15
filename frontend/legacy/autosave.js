// Standalone desktop commits completed turns in the SSE producer. Other
// editions save here at the end of the stream, before the next queued turn.
import { appendHistory, updateTokenBar } from "./msg.js";
import { loadSavedSession } from "./sessions.js";
import { $, hideWelcome } from "../core/dom.js";
import { toast } from "../core/overlay.js";
import { getLocalSession, isBrowserLocalMode, saveLocalSession } from "../core/local-data-store.js";

const state = window.BAA.state;
let browserAutosave = "";

export function resetAutosave() {
  browserAutosave = "";
  $("autosave-status")?.classList.add("hidden");
  $("autosave-restore-banner")?.remove();
}

export async function triggerAutosave(sid, serverSave) {
  if (!sid || state.SID !== sid) return;
  let timeout;
  try {
    let result = serverSave;
    if (!result) {
      const controller = new AbortController();
      timeout = setTimeout(() => controller.abort(), 10000);
      const browser = isBrowserLocalMode();
      const name = state.loadedSessionFilename ? state.sessionName : "";
      const r = await fetch(`/api/session/${sid}/${browser ? "snapshot" : "autosave"}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, autosave: true }),
        keepalive: true,
        signal: controller.signal,
      });
      result = await r.json();
      if (!r.ok) throw new Error("autosave failed");
      if (browser) {
        if (state.SID !== sid || result.payload?.session_id !== sid) return;
        // A loaded manual record is a snapshot, not an autosave destination.
        let filename = browserAutosave || `autosave_${sid}.json`;
        if (!browserAutosave && (await getLocalSession(filename))) filename = "";
        const record = await saveLocalSession({
          filename,
          name: result.payload.name,
          payload: result.payload,
          isAutosave: true,
        });
        if (state.SID !== sid) return;
        browserAutosave = record.filename;
        result = { ok: true, saved_at: record.saved_at };
      }
    }
    if (state.SID !== sid || result.reason === "empty") return;
    if (!result.ok) throw new Error("autosave failed");
    updateStatusLabel(result.saved_at);
  } catch (_) {
    if (state.SID === sid) toast("自动保存失败，请在关闭前手动保存对话。", "err");
  } finally {
    clearTimeout(timeout);
  }
}

function updateStatusLabel(isoStr) {
  const el = $("autosave-status");
  if (!el) return;
  const time = isoStr ? isoStr.slice(11, 16) : "";
  el.textContent = time ? `自动保存 ${time}` : "已自动保存";
  el.title = isoStr ? `上次自动保存于 ${isoStr.replace("T", " ")}` : "";
  el.classList.remove("hidden");
}

// Repaint live memory only into an untouched view. A disk snapshot is always
// offered for confirmation, never pushed over new input or an active stream.
export async function checkAutosaveOnLoad(sid, records = []) {
  const untouched = () => sid && state.SID === sid && !state.isStreaming &&
    !state.sessionSwitching && !$("messages")?.querySelector(".msg");
  if (!untouched()) return;
  const autosaves = records.filter((item) => item.is_autosave && item.msg_count > 0);
  const current = autosaves.find((item) => item.session_id === sid);
  try {
    const r = await fetch(`/api/session/${sid}/load-current`, { cache: "no-store" });
    if (r.status === 401 || r.status === 403) return;
    const d = r.ok ? await r.json() : null;
    if (!untouched()) return;
    if (Array.isArray(d?.history) && appendHistory(d.history) > 0) {
      hideWelcome();
      window.BAA.sidebar?.setSessionName?.("当前会话", "");
      state.tokenState = {
        promptTokens: 0,
        totalInput: d.total_input || 0,
        totalOutput: d.total_output || 0,
        contextWindow: state.tokenState?.contextWindow || null,
      };
      updateTokenBar();
      if (current?.saved_at) updateStatusLabel(current.saved_at);
      return;
    }
  } catch (_) {
    if (untouched()) toast("当前会话读取失败，可在历史对话中重新打开存档。", "err");
  }

  if (!untouched()) return;
  // Browser records have already been filtered by the authenticated owner.
  // Only the standalone desktop server may suggest a different disk SID.
  const candidate = isBrowserLocalMode()
    ? current || autosaves[0]
    : autosaves.find((item) => item.offer_restore) || current;
  if (candidate) showRestoreBanner(candidate);
}

function showRestoreBanner(meta) {
  const messages = $("messages");
  if (!messages) return;
  $("autosave-restore-banner")?.remove();
  const time = String(meta.saved_at || "").slice(0, 16).replace("T", " ");
  const banner = document.createElement("div");
  banner.id = "autosave-restore-banner";
  banner.className = "autosave-banner";
  banner.innerHTML = `
      <span class="autosave-banner-text"></span>
      <button type="button" class="autosave-banner-btn autosave-banner-restore" id="autosave-restore-btn">恢复对话</button>
      <button type="button" class="autosave-banner-btn autosave-banner-dismiss" id="autosave-dismiss-btn">忽略</button>
    `;
  banner.querySelector(".autosave-banner-text").textContent =
    `发现自动保存（${time}，共 ${meta.msg_count} 条消息）`;
  banner.querySelector("#autosave-restore-btn").addEventListener("click", () => {
    loadSavedSession(meta.filename, meta.name || `自动保存 ${time}`);
  });
  banner.querySelector("#autosave-dismiss-btn").addEventListener("click", () => banner.remove());
  messages.prepend(banner);
}
