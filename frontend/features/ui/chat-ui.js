import { registerUiIsland } from "../../core/ui-registry.js";
import { bindBubbleImages } from "../../legacy/msg.js";
import { renderMd } from "../../legacy/markdown.js";
import { scrollBottom } from "../../core/dom.js";
import { splitStableMarkdown } from "../markdown-stream.js";
import { createCompactEyeVNode } from "../../core/brand-eye.js";

// Progressive Vue island for the chat message list.
// It renders the outer message shell and now owns basic text-stream state.
// Charts, outline cards, and ask_user still use legacy DOM handlers.
export function mountChatUi() {
  window.BAA = window.BAA || {};

  const root = document.getElementById("chat-vue-root");
  const composerQueueRoot = document.getElementById("composer-queue-root");
  const Vue = window.Vue;
  if (!root || !Vue || !Vue.h || !Vue.render) {
    registerUiIsland("chat", null);
    return;
  }

  const { h, render, Fragment } = Vue;
  const messages = [];
  let seq = 0;
  let toolSeq = 0;
  let chartSeq = 0;
  let cardSeq = 0;
  let jobSeq = 0;
  const MIN_TOOL_VISIBLE_MS = 650;
  const ACTIVITY_KIND = "activity";
  const ACTIVITY_HIDE_DELAY_MS = 2000;
  const REASONING_RENDER_THROTTLE_MS = 60;

  const chartObserver = window.IntersectionObserver
    ? new IntersectionObserver((entries) => {
        entries.forEach(entry => {
          if (!entry.isIntersecting) return;
          const iframe = entry.target;
          if (!iframe.src) iframe.src = iframe.dataset.src;
          chartObserver.unobserve(iframe);
        });
      }, { rootMargin: "200px" })
    : null;

  function _assistantAvatar() {
    return createCompactEyeVNode(h);
  }

  function _messageNode(msg) {
    if (msg.kind === "system") {
      return h("div", {
        key: msg.id,
        class: "sys-msg",
        "data-vue-msg-id": msg.id,
        style: "text-align:center;font-size:12px;color:#94a3b8;padding:3px 0;",
      }, msg.text || "");
    }

    const classes = ["msg", msg.role];
    if (msg.variant) classes.push(`msg-${msg.variant}`);
    if (msg.thinking) classes.push("is-thinking");

    return h("div", {
      key: msg.id,
      class: classes.join(" "),
      "data-vue-msg-id": msg.id,
    }, [
      h("div", { class: "msg-avatar" }, [
        msg.role === "user" ? "👤" : _assistantAvatar(),
      ]),
      h("div", { class: "msg-body" }, [
        _renderTurnQueueState(msg),
        msg.skill ? h("div", { class: "msg-skill-badge" }, [
          h("span", { class: "msg-skill-icon" }, msg.skill.icon || "🧩"),
          h("span", { class: "msg-skill-name" }, msg.skill.name || ""),
        ]) : null,
        h("div", { class: "tool-steps" }),
        h("div", { class: "job-list" }),
        h("div", { class: "chart-list" }),
        h("div", { class: "msg-bubble" }),
        h("div", { class: "card-list" }),
      ]),
    ]);
  }

  function _queueText(key, fallback, params) {
    if (!window.t) return fallback;
    const value = t(key, params);
    return value && value !== key ? value : fallback;
  }

  function _renderTurnQueueState(msg) {
    if (!msg.queueStatus) return null;
    let label = _queueText("queue.processing", "Starting…");
    if (msg.queueStatus === "queued") {
      label = _queueText("queue.waiting", `Waiting · position ${msg.queuePosition}`, {
        position: msg.queuePosition,
      });
    } else if (msg.queueStatus === "canceled") {
      label = _queueText("queue.canceled", "Removed from queue");
    }
    const children = [
      h("span", { class: "turn-queue-icon", "aria-hidden": "true" }, msg.queueStatus === "queued" ? "⏳" : "·"),
      h("span", { class: "turn-queue-label" }, label),
    ];
    if (msg.queueStatus === "queued" && msg.queueCallbacks?.onCancel) {
      children.push(h("button", {
        type: "button",
        class: "turn-queue-cancel",
        onClick: () => msg.queueCallbacks.onCancel(),
      }, _queueText("queue.cancel", "Cancel queued message")));
    }
    return h("div", {
      class: `turn-queue-state turn-queue-${msg.queueStatus}`,
      role: "status",
      "aria-live": "polite",
    }, children);
  }

  function renderComposerQueue(items, callbacks) {
    if (!composerQueueRoot) return false;
    const queue = Array.isArray(items) ? items : [];
    if (!queue.length) {
      render(null, composerQueueRoot);
      return true;
    }
    const first = queue[0];
    const countText = _queueText("queue.count", `${queue.length} messages queued`, { count: queue.length });
    const icon = (paths) => h("svg", {
      viewBox: "0 0 24 24",
      width: "20",
      height: "20",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "1.9",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    }, paths.map(path => h("path", { d: path })));
    const children = [
      h("span", { class: "composer-queue-grip", "aria-hidden": "true" }, "⠿"),
      h("div", { class: "composer-queue-copy" }, [
        h("span", { class: "composer-queue-message" }, first.displayText || first.message || ""),
        h("span", { class: "composer-queue-count" }, countText),
      ]),
      h("div", { class: "composer-queue-actions" }, [
        h("button", {
          type: "button",
          class: "composer-queue-action composer-queue-send-now",
          title: _queueText("queue.send_now", "Append now and continue with this added context"),
          "aria-label": _queueText("queue.send_now", "Append now and continue with this added context"),
          onClick: () => callbacks?.onSendNow?.(first.id),
        }, [icon(["M5 4h14", "M12 20V8", "m7.5 12.5 4.5-4.5 4.5 4.5"])]),
        h("button", {
          type: "button",
          class: "composer-queue-action composer-queue-edit",
          title: _queueText("queue.edit", "Edit queued message"),
          "aria-label": _queueText("queue.edit", "Edit queued message"),
          onClick: () => callbacks?.onEdit?.(first.id),
        }, [icon(["M12 20h9", "M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4Z"])]),
        h("button", {
          type: "button",
          class: "composer-queue-action composer-queue-delete",
          title: _queueText("queue.delete", "Delete queued message"),
          "aria-label": _queueText("queue.delete", "Delete queued message"),
          onClick: () => callbacks?.onCancel?.(first.id),
        }, [icon(["M3 6h18", "M8 6V4h8v2", "M19 6l-1 14H6L5 6", "M10 11v5", "M14 11v5"])]),
      ]),
    ];
    render(h("div", {
      class: "composer-queue-bar",
      role: "status",
      "aria-live": "polite",
    }, children), composerQueueRoot);
    return true;
  }

  function _renderShells() {
    render(h("div", { class: "chat-vue-list" }, messages.map(_messageNode)), root);
  }

  function _render() {
    _renderShells();
    messages.forEach(_renderToolsFor);
    messages.forEach(_renderJobsFor);
    messages.forEach(_renderChartsFor);
    messages.forEach(_renderCardsFor);
  }

  function _find(id) {
    return root.querySelector(`[data-vue-msg-id="${id}"]`);
  }

  function _messageIdFrom(target) {
    if (!target) return "";
    if (typeof target === "string") return target;
    const node = target.closest ? target.closest("[data-vue-msg-id]") : null;
    return node ? node.dataset.vueMsgId : "";
  }

  function _stateFor(target) {
    const id = _messageIdFrom(target);
    if (!id) return null;
    return messages.find(m => m.id === id) || null;
  }

  function _bubbleFor(target) {
    const id = _messageIdFrom(target);
    const el = id ? _find(id) : null;
    return el ? el.querySelector(".msg-bubble") : null;
  }

  function _bodyFor(target) {
    const id = _messageIdFrom(target);
    const el = id ? _find(id) : null;
    return el ? el.querySelector(".msg-body") : null;
  }

  function _chartListFor(target) {
    const id = _messageIdFrom(target);
    const el = id ? _find(id) : null;
    return el ? el.querySelector(".chart-list") : null;
  }

  function _cardListFor(target) {
    const id = _messageIdFrom(target);
    const el = id ? _find(id) : null;
    return el ? el.querySelector(".card-list") : null;
  }

  function _jobListFor(target) {
    const id = _messageIdFrom(target);
    const el = id ? _find(id) : null;
    return el ? el.querySelector(".job-list") : null;
  }

  function _removeTyping(typing) {
    if (typing && typing.parentNode) typing.remove();
  }

  function _bindImages(bubble) {
    bindBubbleImages(bubble);
  }

  function _stepsFor(target) {
    const id = _messageIdFrom(target);
    const el = id ? _find(id) : null;
    return el ? el.querySelector(".tool-steps") : null;
  }

  function _toolSummary(ev) {
    return String(ev.display || ev.detail || "").replace(/\s+/g, " ").trim();
  }

  function _toolDetail(ev) {
    return String(ev.detail || ev.display || "");
  }

  function _toolContent(value) {
    if (value === null || value === undefined) return "";
    if (typeof value === "string") return value;
    try { return JSON.stringify(value, null, 2); }
    catch (_) { return String(value); }
  }

  function _activityText(text) {
    if (text) return String(text);
    if (window.t) return t("tool.next_step") || "正在思考下一步…";
    return "正在思考下一步…";
  }

  function _reasoningDuration(elapsedMs) {
    const totalSeconds = Math.max(1, Math.round(Math.max(0, Number(elapsedMs) || 0) / 1000));
    if (totalSeconds < 60) {
      return window.getLang?.() === "en" ? `${totalSeconds}s` : `${totalSeconds} 秒`;
    }
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return window.getLang?.() === "en"
      ? `${minutes}m ${seconds}s`
      : `${minutes} 分 ${seconds} 秒`;
  }

  function _reasoningLabel(item) {
    const key = item.finished ? "reasoning_toggle" : "reasoning_thinking";
    const fallback = item.finished ? "思考过程" : "正在思考";
    if (!window.t) return fallback;
    const translated = t(key);
    return translated && translated !== key ? translated : fallback;
  }

  function _reasoningDurationLabel(item) {
    const elapsed = item.finished
      ? item.elapsedMs
      : Date.now() - (item.startedAt || Date.now());
    return _reasoningDuration(elapsed);
  }

  function _toolDurationLabel(item) {
    if (item.showDuration === false) return "";
    if (!item.finished) return window.t ? (t("tool.running") || (window.getLang?.() === "en" ? "running" : "执行中")) : (window.getLang?.() === "en" ? "running" : "执行中");
    if (!Number.isFinite(item.elapsedMs)) return "";
    const elapsedMs = Math.max(0, Number(item.elapsedMs));
    if (elapsedMs < 1000) {
      const value = Math.max(1, Math.round(elapsedMs));
      return window.getLang?.() === "en" ? `${value}ms` : `${value} 毫秒`;
    }
    const seconds = elapsedMs / 1000;
    if (seconds < 10) {
      const value = seconds.toFixed(1).replace(/\.0$/, "");
      return window.getLang?.() === "en" ? `${value}s` : `${value} 秒`;
    }
    return _reasoningDuration(elapsedMs);
  }

  function _renderReasoning(item) {
    const classes = ["reasoning-trace", item.finished ? "is-finished" : "is-streaming"];
    return h("details", {
      key: item.id,
      class: classes.join(" "),
      open: item.open,
      onToggle: event => { item.open = event.currentTarget.open; },
    }, [
      h("summary", { class: "reasoning-trace-head" }, [
        h("span", { class: "reasoning-trace-dot", "aria-hidden": "true" }),
        h("span", { class: "reasoning-trace-label" }, _reasoningLabel(item)),
        h("span", { class: "reasoning-trace-duration" }, _reasoningDurationLabel(item)),
        h("span", { class: "reasoning-trace-chevron", "aria-hidden": "true" }),
      ]),
      h("div", {
        class: "reasoning-trace-body",
        role: "log",
        "aria-live": item.finished ? "off" : "polite",
      }, [
        h("div", { class: "reasoning-trace-copy" }, item.text || ""),
        item.finished ? null : h("span", { class: "reasoning-stream-caret", "aria-hidden": "true" }),
      ]),
    ]);
  }

  function _validationBadgeClass(status) {
    if (status === "passed") return "tool-step-badge badge-passed";
    if (status === "failed") return "tool-step-badge badge-failed";
    if (status === "degraded") return "tool-step-badge badge-degraded";
    return "tool-step-badge";
  }

  function _validationBadgeText(v) {
    const status = v && v.status;
    const en = window.getLang?.() === "en";
    if (status === "passed") return en ? "verified" : "验证通过";
    if (status === "failed") {
      // Execution-phase failures carry a stable label key localized here.
      if (v && v.label === "syntax_error") return en ? "syntax error" : "语法错误";
      if (v && v.label === "run_failed") return en ? "run failed" : "运行失败";
      // Back-compat: older backends sent raw Chinese labels.
      if (v && v.label === "语法错误") return en ? "syntax error" : "语法错误";
      if (v && v.label === "运行失败") return en ? "run failed" : "运行失败";
      return en ? "failed" : "验证失败";
    }
    // sqlglot environment problems surface with an error code (SQLG-001/002)
    // documented in the help center's 错误代码 section.
    if (status === "degraded") return en ? "sqlglot error" : "sqlglot 错误";
    return "";
  }

  function _renderValidationBadge(item) {
    const v = item.validation;
    if (!v || !v.status) return null;
    return h("span", {
      class: _validationBadgeClass(v.status),
      title: v.message || "",
    }, _validationBadgeText(v));
  }

  function _formatSql(sql) {
    const raw = String(sql || "").trim();
    if (!raw) return "";
    if (raw.includes("\n") && raw.split("\n").length >= 3) return raw;
    // Safely break before top-level SQL keywords outside single/double quotes
    const parts = [];
    let i = 0;
    let quote = "";
    let depth = 0;
    const kwRe = /^(WITH|SELECT|FROM|WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|UNION\s+ALL|UNION|LEFT\s+(?:OUTER\s+)?JOIN|RIGHT\s+(?:OUTER\s+)?JOIN|INNER\s+JOIN|FULL\s+(?:OUTER\s+)?JOIN|CROSS\s+JOIN|JOIN)\b/i;
    let buf = "";
    while (i < raw.length) {
      const ch = raw[i];
      if (quote) {
        buf += ch;
        if (ch === quote && raw[i - 1] !== "\\") quote = "";
        i += 1;
        continue;
      }
      if (ch === "'" || ch === '"' || ch === "`") {
        quote = ch;
        buf += ch;
        i += 1;
        continue;
      }
      if (ch === "(") { depth += 1; buf += ch; i += 1; continue; }
      if (ch === ")") { depth = Math.max(0, depth - 1); buf += ch; i += 1; continue; }
      if (depth === 0) {
        const rest = raw.slice(i);
        const match = rest.match(kwRe);
        const prev = i === 0 ? " " : raw[i - 1];
        if (match && /\s/.test(prev) && buf.trim()) {
          parts.push(buf.trim());
          buf = match[0];
          i += match[0].length;
          continue;
        }
      }
      buf += ch;
      i += 1;
    }
    if (buf.trim()) parts.push(buf.trim());
    return parts.join("\n");
  }

  function _parseToolDetail(item) {
    const raw = String(item.detail || "").trim();
    const normalizedSummary = String(item.summary || "").replace(/\s+/g, " ").trim();
    const res = { toolName: item.tool || "", sql: "", extraParams: null, plainText: "" };
    if (!raw) return res;

    // Extract tool name if listed as "工具: query_data" / "Tool: query_data"
    const toolMatch = raw.match(/(?:^|\n)\s*(?:工具|Tool)\s*[:：]\s*([^\n]+)/i);
    if (toolMatch) res.toolName = toolMatch[1].trim();

    // Locate JSON parameter block after "完整参数：" / "Arguments:" / "Parameters:"
    const paramMarker = raw.match(/(?:完整参数|参数|Arguments|Parameters)\s*[:：]\s*([\s\S]*)$/i);
    if (paramMarker) {
      const jsonCandidate = paramMarker[1].trim();
      let parsed = null;
      if (jsonCandidate.startsWith("{") || jsonCandidate.startsWith("[")) {
        try { parsed = JSON.parse(jsonCandidate); } catch (_) { parsed = null; }
      }
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const remaining = {};
        for (const [k, v] of Object.entries(parsed)) {
          if (k === "sql" && typeof v === "string" && v.trim()) {
            res.sql = v.trim();
            continue;
          }
          if (
            k === "purpose" &&
            typeof v === "string" &&
            v.trim() &&
            normalizedSummary.includes(v.trim())
          ) {
            continue;
          }
          remaining[k] = v;
        }
        if (Object.keys(remaining).length) res.extraParams = remaining;
        return res;
      }
      // Unparsed parameter block — keep only the marker tail if it differs from summary
      if (jsonCandidate) {
        res.extraParams = jsonCandidate;
        return res;
      }
    }

    // Fallback plain description (strip redundant leading line matching summary)
    const stripped = raw.replace(/^(?:.*\n+)?(?:工具|Tool)\s*[:：].*$/im, "").trim();
    const candidate = stripped || raw;
    if (candidate.replace(/\s+/g, " ").trim() !== normalizedSummary) {
      res.plainText = candidate;
    }
    return res;
  }

  function _parseFixedWidthTable(text) {
    const raw = String(text || "").trim();
    if (!raw) return null;
    const allLines = raw.split(/\r?\n/).map(l => l.trimEnd()).filter(l => l.trim().length > 0);
    if (allLines.length < 2) return null;

    // 1. Markdown pipe table
    const pipeLines = allLines.filter(l => l.includes("|"));
    if (pipeLines.length >= 2 && pipeLines.length >= allLines.length - 2) {
      const splitPipe = line =>
        line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
      const rows = pipeLines
        .filter(l => !/^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$/.test(l))
        .map(splitPipe);
      if (rows.length >= 2) {
        const colCount = rows[0].length;
        if (colCount >= 2 && colCount <= 16 && rows.slice(1).every(r => r.length === colCount)) {
          const headers = rows[0];
          const body = rows.slice(1);
          const numFlags = headers.map((_, ci) =>
            body.every(r => r[ci] === "" || /^-?\d[\d,]*(?:\.\d+)?%?$/.test(r[ci])),
          );
          return { headers, rows: body, numFlags, notesBefore: [], notesAfter: [] };
        }
      }
    }

    // 2. Pandas to_string() whitespace-aligned table
    const headerIdx = allLines.findIndex(line => {
      const tokens = line.trim().split(/\s+/);
      return tokens.length >= 2 && tokens.length <= 16;
    });
    if (headerIdx === -1 || headerIdx >= allLines.length - 1) return null;
    const headers = allLines[headerIdx].trim().split(/\s+/);
    const colCount = headers.length;
    const matchedRows = [];
    const notesAfter = [];
    let ended = false;
    for (let i = headerIdx + 1; i < allLines.length; i += 1) {
      const tokens = allLines[i].trim().split(/\s+/);
      if (!ended && tokens.length === colCount) {
        matchedRows.push(tokens);
      } else {
        ended = true;
        notesAfter.push(allLines[i].trim());
      }
    }
    const totalDataCandidates = allLines.length - headerIdx - 1;
    if (!matchedRows.length || matchedRows.length / totalDataCandidates < 0.8) {
      return null;
    }
    const numFlags = headers.map((_, ci) =>
      matchedRows.every(r => r[ci] === "" || /^-?\d[\d,]*(?:\.\d+)?%?$/.test(r[ci])),
    );
    return {
      headers,
      rows: matchedRows,
      numFlags,
      notesBefore: allLines.slice(0, headerIdx).map(s => s.trim()),
      notesAfter,
    };
  }

  function _copyButton(textToCopy, isEn) {
    const idleLabel = isEn ? "Copy" : "复制";
    const doneLabel = isEn ? "Copied" : "已复制";
    return h("button", {
      type: "button",
      class: "tool-copy-btn",
      onClick: (e) => {
        e.preventDefault();
        e.stopPropagation();
        const btn = e.currentTarget;
        const applyFeedback = () => {
          btn.textContent = doneLabel;
          btn.classList.add("is-copied");
          setTimeout(() => {
            btn.textContent = idleLabel;
            btn.classList.remove("is-copied");
          }, 1400);
        };
        if (navigator.clipboard?.writeText) {
          navigator.clipboard.writeText(textToCopy).then(applyFeedback).catch(() => {});
        }
      },
    }, idleLabel);
  }

  function _renderToolDetailContent(item) {
    const isEn = window.getLang?.() === "en";
    const parsed = _parseToolDetail(item);
    const sections = [];

    if (parsed.sql) {
      sections.push(h("div", { class: "tool-code-block" }, [
        h("div", { class: "tool-code-head" }, [
          h("span", { class: "tool-code-lang" }, "SQL"),
          parsed.toolName ? h("span", { class: "tool-code-tool" }, parsed.toolName) : null,
          _copyButton(parsed.sql, isEn),
        ]),
        h("pre", { class: "tool-code-pre" }, [h("code", null, _formatSql(parsed.sql))]),
      ]));
    }

    if (parsed.extraParams) {
      const paramText = typeof parsed.extraParams === "string"
        ? parsed.extraParams
        : JSON.stringify(parsed.extraParams, null, 2);
      sections.push(h("div", { class: "tool-code-block tool-code-block--params" }, [
        h("div", { class: "tool-code-head" }, [
          h("span", { class: "tool-code-lang tool-code-lang--muted" }, isEn ? "Params" : "参数"),
          !parsed.sql && parsed.toolName ? h("span", { class: "tool-code-tool" }, parsed.toolName) : null,
          _copyButton(paramText, isEn),
        ]),
        h("pre", { class: "tool-code-pre" }, [h("code", null, paramText)]),
      ]));
    }

    if (parsed.plainText) {
      sections.push(h("div", { class: "tool-step-description" }, parsed.plainText));
    }

    if (item.result || item.auditMeta) {
      const metaPills = String(item.auditMeta || "")
        .split("·")
        .map(s => s.trim())
        .filter(Boolean)
        .map(label => h("span", { class: "tool-meta-pill" }, label));

      const resultNodes = [
        h("div", { class: "tool-result-head" }, [
          h("span", { class: "tool-result-title" }, parsed.sql ? (isEn ? "Result" : "查询结果") : (isEn ? "Output" : "执行输出")),
          metaPills.length ? h("div", { class: "tool-meta-pills" }, metaPills) : null,
        ]),
      ];

      if (item.result) {
        const tbl = _parseFixedWidthTable(item.result);
        if (tbl) {
          if (tbl.notesBefore.length) {
            resultNodes.push(h("div", { class: "tool-result-note" }, tbl.notesBefore.join("\n")));
          }
          resultNodes.push(
            h("div", { class: "tool-result-table-wrap" }, [
              h("table", { class: "tool-result-table" }, [
                h("thead", null, [
                  h("tr", null, tbl.headers.map((col, ci) =>
                    h("th", { class: tbl.numFlags[ci] ? "is-num" : null }, col),
                  )),
                ]),
                h("tbody", null, tbl.rows.map(row =>
                  h("tr", null, row.map((cell, ci) =>
                    h("td", { class: tbl.numFlags[ci] ? "is-num" : null }, cell),
                  )),
                )),
              ]),
            ]),
          );
          if (tbl.notesAfter.length) {
            resultNodes.push(h("div", { class: "tool-result-note" }, tbl.notesAfter.join("\n")));
          }
        } else {
          resultNodes.push(h("pre", { class: "tool-result-pre" }, item.result));
        }
      }
      sections.push(h("div", { class: "tool-result-section" }, resultNodes));
    }

    if (!sections.length && item.detail) {
      sections.push(h("div", { class: "tool-step-description" }, item.detail));
    }
    return sections;
  }

  function _renderToolStep(item) {
    const iconClass = item.compaction ? "compaction-spin" : "spin";
    const doneClass = item.compaction ? "done-compaction" : "done";
    const classes = ["tool-step"];
    if (item.compaction) classes.push("tool-step-compaction");
    if (!item.finished) classes.push("running");
    if (item.finished) classes.push(doneClass);
    if (item.failed) classes.push("failed");
    const icon = item.finished ? (item.compaction ? "✦" : "✓") : "⟳";
    const attrs = {
      key: item.id,
      class: classes.join(" "),
      "data-tool": item.tool || "",
      "data-step-id": item.id,
    };
    if (item.finished) attrs["data-finished"] = "1";
    if (item.argsTitle) attrs.title = item.argsTitle;

    if (item.compaction) {
      const progress = item.progress === undefined || item.progress === null
        ? null
        : Math.max(0, Math.min(100, Number(item.progress) || 0));
      const hasProgress = progress !== null;
      const progressLabel = item.progressLabel || (hasProgress ? `压缩进度 ${progress}%` : "");
      const body = [h("div", { class: "compaction-step-head" }, [
        h("span", { class: "tool-step-text" }, item.detail),
        h("span", { class: "tool-step-duration" }, _toolDurationLabel(item)),
      ])];
      if (hasProgress) {
        body.push(h("div", { class: "compaction-progress-row" }, [
          h("div", {
            class: "job-progress compaction-progress",
            role: "progressbar",
            "aria-label": progressLabel || "对话压缩进度",
            "aria-valuemin": "0",
            "aria-valuemax": "100",
            "aria-valuenow": String(progress),
          }, [h("span", { class: "job-progress-fill", style: { transform: `scaleX(${progress / 100})` } })]),
          h("span", { class: "job-progress-value compaction-progress-value" }, `${progress}%`),
        ]));
      }
      return h("div", attrs, [
        h("span", { class: iconClass }, icon),
        h("div", { class: "compaction-progress-body" }, body),
      ]);
    }

    const detailParts = _renderToolDetailContent(item);

    return h("details", {
      ...attrs,
      open: item.open,
      onToggle: e => { item.open = e.currentTarget.open; },
    }, [
      h("summary", { class: "tool-step-head" }, [
        h("span", { class: iconClass }, icon),
        h("span", { class: "tool-step-text" }, item.summary),
        _renderValidationBadge(item),
        h("span", { class: "tool-step-duration" }, _toolDurationLabel(item)),
      ]),
      h("div", { class: "tool-step-detail" }, detailParts),
    ]);
  }

  function _renderActivity(item) {
    return h("div", {
      key: item.id,
      class: "tool-step tool-step-activity running",
      "data-step-id": item.id,
    }, [
      h("span", { class: "spin" }, "⟳"),
      h("span", { class: "tool-step-text" }, item.text),
    ]);
  }

  function _renderRefItem(ref) {
    const _refEn = window.getLang?.() === "en";
    const headChildren = [
      h("span", { class: "knowledge-ref-type" }, ref.type || (_refEn ? "source" : "来源")),
      h("span", { class: "knowledge-ref-title" }, ref.title || ref.source || (_refEn ? "unnamed source" : "未命名来源")),
    ];
    if (ref.source && ref.source !== ref.title) {
      headChildren.push(h("span", { class: "knowledge-ref-source-chip" }, ref.source));
    }
    if (ref.score !== "" && ref.score !== null && ref.score !== undefined) {
      headChildren.push(h("span", { class: "knowledge-ref-score" }, `score ${ref.score}`));
    }
    if (ref.rows !== null && ref.rows !== undefined) {
      headChildren.push(h("span", { class: "knowledge-ref-score" }, `${ref.rows} rows`));
    }
    const children = [
      h("div", { class: "knowledge-ref-head" }, headChildren),
    ];
    if (ref.snippet) children.push(h("div", { class: "knowledge-ref-snippet" }, ref.snippet));
    return h("div", { class: "knowledge-ref-item" }, children);
  }

  function _renderRefsPanel(item) {
    const refs = item.refs || [];
    const list = refs.length
      ? refs.map(_renderRefItem)
      : [h("div", { class: "knowledge-ref-empty" }, "本次知识库检索没有命中可引用条目。")];
    return h("details", {
      key: item.id,
      class: item.panelClass,
      "data-for-step": item.forStep || "",
      open: item.open,
      onToggle: e => { item.open = e.currentTarget.open; },
    }, [
      h("summary", null, item.title),
      h("div", { class: "knowledge-ref-list" }, list),
    ]);
  }

  function _renderAuditPanel(item) {
    const classes = ["tool-audit"];
    if (item.ok === false) classes.push("tool-audit-error");
    if (item.content) classes.push("tool-audit-has-summary");
    const attrs = {
      key: item.id,
      class: classes.join(" "),
      "data-tool": item.tool || "",
      "data-for-step": item.forStep || "",
      title: item.argsTitle || "",
    };
    const status = h(item.content ? "summary" : "span", { class: "tool-audit-status" }, item.status);
    const body = item.content
      ? h("div", { class: "tool-audit-summary" }, item.content)
      : null;
    if (item.content) {
      return h("details", {
        ...attrs,
        open: item.open,
        onToggle: e => { item.open = e.currentTarget.open; },
      }, [status, body]);
    }
    return h("div", attrs, [status]);
  }

  function _renderToolItem(item) {
    if (item.kind === ACTIVITY_KIND) return _renderActivity(item);
    if (item.kind === "reasoning") return _renderReasoning(item);
    if (item.kind === "step") return _renderToolStep(item);
    if (item.kind === "refs") return _renderRefsPanel(item);
    if (item.kind === "audit") return _renderAuditPanel(item);
    return null;
  }

  function _syncChartFrameHeight(iframe) {
    try {
      const doc = iframe.contentDocument;
      if (!doc?.body) return;

      const plotly = iframe.contentWindow?.Plotly;
      doc.querySelectorAll(".plotly-graph-div").forEach(plot => {
        if (plot.getBoundingClientRect().height < 240) {
          plot.style.minHeight = "360px";
        }
        if (plotly?.Plots?.resize && plot.classList.contains("js-plotly-plot")) {
          plotly.Plots.resize(plot);
        }
      });

      const contentHeight = Math.max(
        doc.body.scrollHeight,
        doc.documentElement?.scrollHeight || 0,
      );
      iframe.style.height = Math.max(420, contentHeight + 20) + "px";
    } catch (_) {}
  }

  function _mountChartIframe(iframe) {
    if (!iframe) return;
    if (chartObserver) {
      chartObserver.observe(iframe);
    } else if (!iframe.src) {
      iframe.src = iframe.dataset.src;
    }
  }

  function _renderChartFrame(item) {
    const children = [];
    if (item.title) {
      children.push(h("div", { class: "chart-frame-title" },
        item.chartType && item.title !== item.chartType
          ? `${item.title} · ${item.chartType}`
          : item.title
      ));
    }
    children.push(
      h("button", {
        class: "chart-expand-btn",
        type: "button",
        title: "在新标签页打开",
        onClick: () => window.open(`/api/chart/${item.chartId}`, "_blank"),
      }, "⛶"),
      h("iframe", {
        "data-src": `/api/chart/${item.chartId}`,
        sandbox: "allow-scripts allow-same-origin",
        referrerpolicy: "no-referrer",
        title: item.title || item.chartType || "分析图表",
        onVnodeMounted: vnode => _mountChartIframe(vnode.el),
        onLoad: e => {
          const iframe = e.currentTarget;
          requestAnimationFrame(() => _syncChartFrameHeight(iframe));
          setTimeout(() => _syncChartFrameHeight(iframe), 250);
        },
      }),
    );
    return h("div", {
      key: item.id,
      class: "chart-frame",
      "data-chart-id": item.chartId,
    }, children);
  }

  function _renderChartsFor(msg) {
    if (!msg || msg.kind !== "message") return;
    const list = _chartListFor(msg.id);
    if (!list) return;
    const charts = msg.charts || [];
    if (!charts.length) {
      render(null, list);
      return;
    }
    render(h(Fragment, null, charts.map(_renderChartFrame)), list);
  }

  function _jobText(key, fallback) {
    if (!window.t) return fallback;
    const value = t(key);
    return value && value !== key ? value : fallback;
  }

  function _artifactNode(artifact, index) {
    const typeName = {
      chart: "分析图表", file: "生成文件", export: "导出文件",
      tool_result: "完整工具结果", schema: "数据结构", report: "分析报告",
      tool_result_summary: "工具结果",
      ppt: "演示文稿", dashboard: "仪表盘", checkpoint: "工作目录检查点",
    }[String(artifact.type || "").toLowerCase()] || "任务结果";
    const name = artifact.filename || artifact.name || artifact.label || `${typeName} ${index + 1}`;
    const href = artifact.url || artifact.download_url || "";
    const attrs = { class: "job-artifact", key: `${name}-${index}` };
    if (href) {
      return h("a", { ...attrs, href, target: "_blank", rel: "noopener noreferrer" }, `↗ ${name}`);
    }
    return h("span", attrs, `✓ ${name}`);
  }

  function _renderJobCard(job) {
    const terminal = ["succeeded", "failed", "canceled"].includes(job.status);
    const canCancel = !terminal && job.status !== "canceling"
      && job.jobType !== "filehistory_rewind" && job.jobType !== "memory_extraction";
    const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
    const statusText = _jobText(`job.status.${job.status}`, job.status || "created");
    const children = [
      h("div", { class: "job-card-head" }, [
        h("div", { class: "job-card-title" }, [
          h("span", { class: "job-card-icon", "aria-hidden": "true" }, terminal ? (job.status === "succeeded" ? "✓" : "!") : "⟳"),
          h("span", null, job.label || job.jobType || _jobText("job.default_label", "Background job")),
        ]),
        h("span", { class: `job-status job-status-${job.status}` }, statusText),
      ]),
      h("div", {
        class: "job-progress",
        role: "progressbar",
        "aria-label": job.label || job.jobType || "Job progress",
        "aria-valuemin": "0",
        "aria-valuemax": "100",
        "aria-valuenow": String(progress),
      }, [h("span", { class: "job-progress-fill", style: { transform: `scaleX(${progress / 100})` } })]),
      h("div", { class: "job-card-meta" }, [
        h("span", { class: "job-progress-value" }, `${progress}%`),
        job.message ? h("span", { class: "job-message" }, job.message) : null,
      ]),
    ];
    if (job.artifacts.length) {
      children.push(h("div", { class: "job-artifacts" }, job.artifacts.map(_artifactNode)));
    }
    if (job.error) children.push(h("div", { class: "job-error", role: "alert" }, job.error));
    if (canCancel) {
      children.push(h("button", {
        type: "button",
        class: "job-cancel-btn",
        disabled: job.cancelPending,
        onClick: async () => {
          if (job.cancelPending || !job.callbacks?.onCancel) return;
          job.previousStatus = job.status;
          job.cancelPending = true;
          job.status = "canceling";
          _renderJobsFor(job._msg);
          try {
            await job.callbacks.onCancel(job.jobId);
          } catch (error) {
            job.cancelPending = false;
            job.status = job.previousStatus || "running";
            job.error = error?.message || _jobText("job.cancel_failed", "Could not cancel job");
            _renderJobsFor(job._msg);
          }
        },
      }, _jobText("job.cancel", "Cancel")));
    }
    return h("section", {
      key: job.id,
      class: `job-card job-card-${job.status}`,
      "data-job-id": job.jobId,
    }, children);
  }

  function _renderJobsFor(msg) {
    if (!msg || msg.kind !== "message") return;
    const list = _jobListFor(msg.id);
    if (!list) return;
    const jobs = msg.jobs || [];
    render(jobs.length ? h(Fragment, null, jobs.map(_renderJobCard)) : null, list);
  }

  function updateJob(target, ev, callbacks) {
    const msg = _stateFor(target);
    if (!msg || !ev || !ev.job_id) return false;
    msg.jobs = msg.jobs || [];
    let job = msg.jobs.find(item => item.jobId === ev.job_id);
    if (!job) {
      job = {
        id: `job-${++jobSeq}`,
        jobId: ev.job_id,
        jobType: ev.job_type || "",
        label: ev.label || "",
        status: ev.status || "created",
        progress: 0,
        message: "",
        artifacts: [],
        result: null,
        error: "",
        cancelPending: false,
        callbacks: callbacks || {},
        _msg: msg,
      };
      msg.jobs.push(job);
    }
    job.previousStatus = job.status;
    if (callbacks) job.callbacks = callbacks;
    if (ev.job_type) job.jobType = ev.job_type;
    if (ev.label) job.label = ev.label;
    if (ev.status) job.status = ev.status;
    if (ev.progress !== undefined) job.progress = ev.progress;
    if (ev.message !== undefined) job.message = ev.message || "";
    if (ev.type === "artifact_created" && ev.artifact) job.artifacts.push(ev.artifact);
    if (ev.type === "job_done") {
      job.status = ev.status || "succeeded";
      job.progress = 100;
      job.result = ev.result;
      job.cancelPending = false;
    }
    if (ev.type === "job_error") {
      job.status = ev.status || "failed";
      job.error = ev.error || "Job failed";
      job.cancelPending = false;
    }
    if (ev.type === "job_canceled") {
      job.status = ev.status || "canceled";
      job.cancelPending = false;
    }
    _renderJobsFor(msg);
    return true;
  }

  function _renderOutlineCard(item) {
    const children = [
      h("div", { class: "ppt-outline-header" }, [
        h("span", { class: "ppt-outline-icon" }, item.icon),
        h("span", null, item.headerTitle),
      ]),
      h("div", {
        class: "ppt-outline-content",
        innerHTML: renderMd(item.markdown || ""),
      }),
    ];

    if (item.editOpen) {
      children.push(h("div", { class: "ppt-outline-edit-wrap" }, [
        h("div", { class: "ppt-outline-edit-hint" }, "请说明希望如何修改："),
        h("textarea", {
          class: "ppt-outline-edit",
          rows: 3,
          placeholder: "例如：把第3张换成双栏文字，增加一张市场份额环形图…",
          value: item.editText,
          disabled: item.locked,
          onInput: e => { item.editText = e.currentTarget.value; },
          onKeydown: e => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              const txt = (e.currentTarget.value || "").trim();
              if (!txt || item.locked) return;
              item.locked = true;
              _renderCardsFor(item._msg);
              if (item.callbacks && item.callbacks.onRevise) item.callbacks.onRevise(txt);
            }
          },
        }),
      ]));
    }

    if (item.cancelled) {
      children.push(h("div", { class: "ppt-cancelled-note" }, "已取消。"));
    } else {
      children.push(h("div", { class: "ppt-outline-btns" }, [
        h("button", {
          class: "ppt-btn ppt-btn-confirm",
          type: "button",
          disabled: item.locked,
          onClick: () => {
            if (item.locked) return;
            item.locked = true;
            _renderCardsFor(item._msg);
            if (item.callbacks && item.callbacks.onConfirm) item.callbacks.onConfirm();
          },
        }, "✅ 确认生成"),
        h("button", {
          class: "ppt-btn ppt-btn-revise",
          type: "button",
          disabled: item.locked,
          onClick: () => {
            if (item.locked) return;
            item.editOpen = !item.editOpen;
            _renderCardsFor(item._msg);
          },
        }, "✏️ 修改大纲"),
        h("button", {
          class: "ppt-btn ppt-btn-cancel",
          type: "button",
          disabled: item.locked,
          onClick: () => {
            if (item.locked) return;
            item.locked = true;
            item.cancelled = true;
            _renderCardsFor(item._msg);
            if (item.callbacks && item.callbacks.onCancel) item.callbacks.onCancel();
          },
        }, "✕ 取消"),
      ]));
    }

    return h("div", { key: item.id, class: "ppt-outline-card" }, children);
  }

  function _renderAskUserCard(item) {
    const options = item.options || [];
    const allOpts = item.freeTextOnly ? [] : options.concat(["__other__"]);

    const chips = allOpts.map(opt => {
      const isOther = opt === "__other__";
      const selected = item.selected.includes(opt);
      const classes = ["ask-user-chip"];
      if (selected) classes.push("selected");
      return h("button", {
        key: opt,
        class: classes.join(" "),
        type: "button",
        disabled: item.locked,
        onClick: () => {
          if (item.locked) return;
          if (isOther) {
            item.otherOpen = !item.otherOpen;
            _renderCardsFor(item._msg);
            return;
          }
          if (item.multiSelect) {
            const idx = item.selected.indexOf(opt);
            if (idx >= 0) item.selected.splice(idx, 1);
            else item.selected.push(opt);
            _renderCardsFor(item._msg);
          } else {
            item.locked = true;
            _renderCardsFor(item._msg);
            if (item.callbacks && item.callbacks.onSubmit) item.callbacks.onSubmit(opt);
          }
        },
      }, isOther ? (window.t ? (t("ask_user.other") || "其他…") : "其他…") : opt);
    });

    const children = [h("div", { class: "ask-user-question" }, item.question || "")];
    if (chips.length) children.push(h("div", { class: "ask-user-chips" }, chips));

    if (item.otherOpen) {
      children.push(h("div", { class: "ask-user-other-wrap" }, [
        h("input", {
          type: "text",
          class: "ask-user-other-input",
          placeholder: window.t ? (t("ask_user.other_placeholder") || "请输入您的回答…") : "请输入您的回答…",
          value: item.otherText,
          disabled: item.locked,
          onInput: e => { item.otherText = e.currentTarget.value; },
          onKeydown: e => {
            if (e.key === "Enter") {
              e.preventDefault();
              const val = (e.currentTarget.value || "").trim();
              if (!val || item.locked) return;
              item.locked = true;
              _renderCardsFor(item._msg);
              if (item.callbacks && item.callbacks.onSubmit) item.callbacks.onSubmit(val);
            }
          },
        }),
        h("button", {
          type: "button",
          class: "ask-user-other-btn",
          disabled: item.locked,
          onClick: () => {
            const val = (item.otherText || "").trim();
            if (!val || item.locked) return;
            item.locked = true;
            _renderCardsFor(item._msg);
            if (item.callbacks && item.callbacks.onSubmit) item.callbacks.onSubmit(val);
          },
        }, window.t ? (t("ask_user.submit") || "提交") : "提交"),
      ]));
    }

    if (item.multiSelect) {
      children.push(h("button", {
        type: "button",
        class: "ask-user-submit-btn",
        disabled: item.locked,
        onClick: () => {
          if (item.locked) return;
          const vals = [...item.selected];
          if (item.otherOpen && item.otherText) vals.push(item.otherText.trim());
          if (!vals.length) return;
          item.locked = true;
          _renderCardsFor(item._msg);
          if (item.callbacks && item.callbacks.onSubmit) item.callbacks.onSubmit(vals.join("、"));
        },
      }, window.t ? (t("ask_user.confirm") || "确认选择") : "确认选择"));
    }

    return h("div", { key: item.id, class: "ask-user-card" }, children);
  }

  function _renderCard(item) {
    if (item.kind === "outline") return _renderOutlineCard(item);
    if (item.kind === "ask_user") return _renderAskUserCard(item);
    return null;
  }

  function _renderCardsFor(msg) {
    if (!msg || msg.kind !== "message") return;
    const list = _cardListFor(msg.id);
    if (!list) return;
    const cards = msg.cards || [];
    if (!cards.length) {
      render(null, list);
      return;
    }
    render(h(Fragment, null, cards.map(_renderCard)), list);
  }

  function _renderToolsFor(msg) {
    if (!msg || msg.kind !== "message") return;
    const steps = _stepsFor(msg.id);
    if (!steps) return;
    const items = msg.tools || [];
    if (!items.length) {
      render(null, steps);
      return;
    }
    render(h(Fragment, null, items.map(_renderToolItem)), steps);
  }

  function _latestStep(msg, toolName) {
    if (!msg || !Array.isArray(msg.tools)) return null;
    for (let i = msg.tools.length - 1; i >= 0; i--) {
      const item = msg.tools[i];
      if (item.kind === "step" && item.tool === toolName) return item;
    }
    return null;
  }

  function _findStepForEvent(msg, toolNames, ev, opts = {}) {
    if (!msg || !Array.isArray(msg.tools)) return null;
    const callId = ev && ev.call_id ? String(ev.call_id) : "";
    if (callId) {
      const exact = msg.tools.find(item => item.kind === "step" && item.callId === callId);
      if (exact) return exact;
    }
    const names = Array.isArray(toolNames)
      ? toolNames.filter(Boolean)
      : (toolNames ? [toolNames] : []);
    const matchesTool = item => !names.length || names.includes(item.tool);
    if (opts.preferUnaudited) {
      const firstUnaudited = msg.tools.find(item =>
        item.kind === "step" && !item.audited && matchesTool(item)
      );
      if (firstUnaudited) return firstUnaudited;
    }
    if (opts.preferUnfinished) {
      const firstUnfinished = msg.tools.find(item =>
        item.kind === "step" && !item.finished && !item.markedFinished && matchesTool(item)
      );
      if (firstUnfinished) return firstUnfinished;
    }
    if (opts.preferWithoutPanel) {
      const firstWithoutPanel = msg.tools.find(item =>
        item.kind === "step" &&
        matchesTool(item) &&
        !msg.tools.some(p =>
          p.kind === "refs" &&
          p.panelClass === opts.preferWithoutPanel &&
          p.forStep === item.id
        )
      );
      if (firstWithoutPanel) return firstWithoutPanel;
    }
    for (const name of names) {
      const found = _latestStep(msg, name);
      if (found) return found;
    }
    return null;
  }

  function _upsertPanel(msg, step, panel) {
    if (!msg || !step) return false;
    msg.tools = msg.tools || [];
    const idx = msg.tools.findIndex(item =>
      item.kind === panel.kind &&
      item.panelClass === panel.panelClass &&
      item.forStep === step.id
    );
    if (idx >= 0) msg.tools.splice(idx, 1);
    const stepIdx = msg.tools.findIndex(item => item.id === step.id);
    panel.forStep = step.id;
    msg.tools.splice(stepIdx + 1, 0, panel);
    _renderToolsFor(msg);
    return true;
  }

  function _pushMessage(role, text, options = {}) {
    const id = `m${++seq}`;
    messages.push({
      id,
      kind: "message",
      role,
      variant: options.variant || "",
      skill: options.skill || null,
      text: text || "",
      reasoning: [],
      tools: [],
      charts: [],
      cards: [],
      jobs: [],
      queueStatus: "",
      queuePosition: 0,
      queueCallbacks: null,
      error: "",
      stopped: false,
      stableRaw: "",
      stableHtml: "",
      renderTimer: 0,
      lastRenderTime: 0,
      textStarted: false,
    });
    return id;
  }

  function _fillMessage(el, text) {
    const bubble = el && el.querySelector(".msg-bubble");
    if (bubble && text !== null) {
      bubble.innerHTML = renderMd(text);
      _bindImages(bubble);
    }
    return el;
  }

  function appendMsg(role, text, options = {}) {
    const id = _pushMessage(role, text, options);
    _render();
    return _fillMessage(_find(id), text);
  }

  function appendHistory(history) {
    // Mount all empty shells in one Vue pass. Re-rendering every previous
    // message (and its tools, jobs, charts and cards) per row stalls the UI.
    const start = messages.length;
    for (const msg of history) _pushMessage(msg.role, msg.content, { variant: "restored" });
    _renderShells();
    const nodes = root.firstElementChild.children;
    return history.map((msg, index) => _fillMessage(nodes[start + index], msg.content));
  }

  function sysMsg(text) {
    const id = `m${++seq}`;
    messages.push({ id, kind: "system", text: text || "" });
    _render();
    return _find(id);
  }

  function clear() {
    messages.forEach(msg => {
      (msg.tools || []).forEach(item => {
        if (item.finishTimer) clearTimeout(item.finishTimer);
        if (item.renderTimer) clearTimeout(item.renderTimer);
        if (item.ticker) clearInterval(item.ticker);
        if (item.hideTimer) clearTimeout(item.hideTimer);
      });
    });
    messages.length = 0;
    _render();
  }

  function countMessages() {
    return messages.filter(m => m.kind === "message").length;
  }

  function setTurnQueueState(target, status, position, callbacks) {
    const msg = _stateFor(target);
    if (!msg || msg.kind !== "message") return false;
    msg.queueStatus = status || "";
    msg.queuePosition = Number(position) || 0;
    msg.queueCallbacks = callbacks || null;
    _render();
    return true;
  }

  function setMessageText(target, text) {
    const msg = _stateFor(target);
    if (!msg || msg.kind !== "message") return false;
    msg.text = String(text || "");
    _resetMarkdownCache(msg);
    _render();
    const bubble = _bubbleFor(msg.id);
    if (bubble) {
      bubble.innerHTML = renderMd(msg.text);
      _bindImages(bubble);
    }
    return true;
  }

  function setMessageThinking(target, thinking) {
    const msg = _stateFor(target);
    if (!msg || msg.kind !== "message") return false;
    const next = Boolean(thinking);
    if (Boolean(msg.thinking) === next) return true;
    msg.thinking = next;
    _render();
    return true;
  }

  function removeMessages(targets) {
    const ids = new Set((Array.isArray(targets) ? targets : [targets]).map(_messageIdFrom).filter(Boolean));
    if (!ids.size) return false;
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      if (ids.has(messages[index].id)) messages.splice(index, 1);
    }
    _render();
    return true;
  }

  const STREAM_RENDER_THROTTLE_MS = 120;

  function _resetMarkdownCache(msg) {
    msg.stableRaw = "";
    msg.stableHtml = "";
  }

  function _renderStreamMarkdown(msg) {
    const { stable, tail } = splitStableMarkdown(msg.text);
    if (!stable.startsWith(msg.stableRaw)) {
      _resetMarkdownCache(msg);
      return renderMd(msg.text);
    }

    if (stable.length > msg.stableRaw.length) {
      msg.stableHtml += renderMd(stable.slice(msg.stableRaw.length));
      msg.stableRaw = stable;
    }
    return msg.stableHtml + renderMd(tail);
  }

  function appendTextDelta(target, content, typing) {
    const msg = _stateFor(target);
    const bubble = _bubbleFor(target);
    if (!msg || !bubble) return false;
    finishReasoning(target);
    // Only hide tool activity on the first text delta for this message.
    if (!msg.textStarted) {
      hideToolActivity(target);
      _removeTyping(typing);
      msg.textStarted = true;
    }
    msg.text += String(content || "");
    // If a render is already scheduled, just accumulate text.
    if (msg.renderTimer) return true;
    // Throttle markdown re-renders to avoid full parse on every frame.
    const elapsed = msg.lastRenderTime ? Date.now() - msg.lastRenderTime : 0;
    const delay = elapsed >= STREAM_RENDER_THROTTLE_MS ? 0 : STREAM_RENDER_THROTTLE_MS - elapsed;
    msg.renderTimer = setTimeout(() => {
      msg.renderTimer = 0;
      msg.lastRenderTime = Date.now();
      const currentBubble = _bubbleFor(msg.id);
      if (!currentBubble) return;
      currentBubble.innerHTML = _renderStreamMarkdown(msg);
      _bindImages(currentBubble);
      scrollBottom();
    }, delay);
    return true;
  }

  function setMarkdown(target, markdownText, typing) {
    const msg = _stateFor(target);
    const bubble = _bubbleFor(target);
    if (!msg || !bubble) return false;
    collapseReasoning(target);
    hideToolActivity(target);
    _removeTyping(typing);
    if (msg.renderTimer) {
      clearTimeout(msg.renderTimer);
      msg.renderTimer = 0;
    }
    msg.textStarted = false;
    msg.text = String(markdownText || "");
    msg.error = "";
    _resetMarkdownCache(msg);
    bubble.innerHTML = renderMd(msg.text);
    _bindImages(bubble);
    return true;
  }

  function setError(target, message, typing) {
    const msg = _stateFor(target);
    const bubble = _bubbleFor(target);
    if (!msg || !bubble) return false;
    collapseReasoning(target);
    hideToolActivity(target);
    _removeTyping(typing);
    if (msg.renderTimer) { clearTimeout(msg.renderTimer); msg.renderTimer = 0; }
    msg.error = String(message || "");
    // Keep partial output visible: a network drop after streamed text should
    // not erase what the user has already read.
    bubble.innerHTML = _renderStreamMarkdown(msg);
    if (msg.text) _bindImages(bubble);
    const span = document.createElement("span");
    span.className = "stream-error";
    span.textContent = `⚠ ${msg.error}`;
    bubble.appendChild(span);
    const retryBtn = document.createElement("button");
    retryBtn.className = "stream-retry-btn";
    retryBtn.textContent = "↺ 重试";
    retryBtn.addEventListener("click", () => window.BAA.chatStream?.retryLast?.());
    bubble.appendChild(retryBtn);
    return true;
  }

  function _activeReasoning(msg) {
    if (!msg || !Array.isArray(msg.tools)) return null;
    for (let index = msg.tools.length - 1; index >= 0; index -= 1) {
      const item = msg.tools[index];
      if (item.kind === "reasoning") return item.finished ? null : item;
      if (item.kind === "step") return null;
    }
    return null;
  }

  function appendReasoningDelta(target, content, typing) {
    const msg = _stateFor(target);
    if (!msg) return false;
    _removeTyping(typing);
    const text = String(content || "");
    if (!text) return true;
    msg.reasoning.push(text);
    msg.tools = msg.tools || [];
    let item = _activeReasoning(msg);
    if (!item) {
      item = {
        id: `reasoning-${++toolSeq}`,
        kind: "reasoning",
        text: "",
        startedAt: Date.now(),
        elapsedMs: 0,
        finished: false,
        open: true,
        renderTimer: null,
        ticker: null,
      };
      msg.tools.push(item);
      item.ticker = setInterval(() => _renderToolsFor(msg), 1000);
      _renderToolsFor(msg);
    }
    item.text += text;
    if (!item.renderTimer) {
      item.renderTimer = setTimeout(() => {
        item.renderTimer = null;
        _renderToolsFor(msg);
      }, REASONING_RENDER_THROTTLE_MS);
    }
    return true;
  }

  function finishReasoning(target) {
    const msg = _stateFor(target);
    const item = _activeReasoning(msg);
    if (!msg || !item) return false;
    item.elapsedMs = Date.now() - (item.startedAt || Date.now());
    item.finished = true;
    if (item.renderTimer) {
      clearTimeout(item.renderTimer);
      item.renderTimer = null;
    }
    if (item.ticker) {
      clearInterval(item.ticker);
      item.ticker = null;
    }
    _renderToolsFor(msg);
    return true;
  }

  function collapseReasoning(target) {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    finishReasoning(target);
    let changed = false;
    msg.tools.forEach(item => {
      if (item.kind === "reasoning" && item.open) {
        item.open = false;
        changed = true;
      }
    });
    if (changed) _renderToolsFor(msg);
    return true;
  }

  function addReasoning(target, content, typing) {
    if (!appendReasoningDelta(target, content, typing)) return false;
    finishReasoning(target);
    return true;
  }

  function markStopped(target, noteText, typing) {
    const msg = _stateFor(target);
    const bubble = _bubbleFor(target);
    const body = _bodyFor(target);
    if (!msg || !bubble || !body) return false;
    collapseReasoning(target);
    hideToolActivity(target);
    _removeTyping(typing);
    if (msg.renderTimer) { clearTimeout(msg.renderTimer); msg.renderTimer = 0; }
    msg.stopped = true;
    const stopNote = document.createElement("div");
    stopNote.className = "stop-note";
    stopNote.textContent = noteText || "";
    bubble.before(stopNote);
    if (!bubble.textContent.trim()) bubble.remove();
    return true;
  }

  function finishFinishedTools(target) {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    let changed = false;
    msg.tools.forEach(item => {
      if (item.kind === "step" && item.markedFinished && !item.finished && !item.finishTimer) {
        if (_finishToolItem(msg, item)) changed = true;
      }
    });
    if (changed) _renderToolsFor(msg);
    return true;
  }

  function showToolActivity(target, text, options = {}) {
    const msg = _stateFor(target);
    if (!msg) return false;
    msg.tools = msg.tools || [];
    const hasActiveStep = msg.tools.some(item =>
      item.kind === "step" && !item.finished && !item.markedFinished
    );
    if (hasActiveStep && !options.force) return true;
    const existing = msg.tools.find(item => item.kind === ACTIVITY_KIND);
    if (existing) {
      if (existing.hideTimer) {
        clearTimeout(existing.hideTimer);
        existing.hideTimer = null;
      }
      existing.hiding = false;
      existing.text = _activityText(text);
      msg.tools = msg.tools.filter(item => item.kind !== ACTIVITY_KIND);
      msg.tools.push(existing);
    } else {
      msg.tools.push({
        id: `activity-${++toolSeq}`,
        kind: ACTIVITY_KIND,
        text: _activityText(text),
        startedAt: Date.now(),
        hiding: false,
        hideTimer: null,
      });
    }
    _renderToolsFor(msg);
    return true;
  }

  function _removeActivityItem(msg, activityId) {
    if (!msg || !Array.isArray(msg.tools)) return false;
    const before = msg.tools.length;
    msg.tools = msg.tools.filter(item => !(item.kind === ACTIVITY_KIND && item.id === activityId));
    if (msg.tools.length !== before) _renderToolsFor(msg);
    return msg.tools.length !== before;
  }

  function _scheduleActivityHide(msg, item, delayMs) {
    if (!msg || !item || item.kind !== ACTIVITY_KIND) return false;
    if (item.hideTimer) clearTimeout(item.hideTimer);
    item.hiding = true;
    item.hideTimer = setTimeout(() => {
      item.hideTimer = null;
      _removeActivityItem(msg, item.id);
    }, delayMs);
    return true;
  }

  function hideToolActivity(target, options = {}) {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    const activities = msg.tools.filter(item => item.kind === ACTIVITY_KIND);
    if (!activities.length) return true;
    const delayMs = Number.isFinite(options.delayMs)
      ? Math.max(0, Number(options.delayMs))
      : ACTIVITY_HIDE_DELAY_MS;
    if (delayMs <= 0) {
      activities.forEach(item => {
        if (item.hideTimer) clearTimeout(item.hideTimer);
      });
      const before = msg.tools.length;
      msg.tools = msg.tools.filter(item => item.kind !== ACTIVITY_KIND);
      if (msg.tools.length !== before) _renderToolsFor(msg);
      return true;
    }
    activities.forEach(item => _scheduleActivityHide(msg, item, delayMs));
    return true;
  }

  function finishAllTools(target) {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    let changed = false;
    msg.tools.forEach(item => {
      if (item.kind === "step" && !item.finished) {
        item.markedFinished = true;
        if (_finishToolItem(msg, item)) changed = true;
      }
    });
    if (changed) _renderToolsFor(msg);
    return true;
  }

  function _finishToolItem(msg, item) {
    if (!item || item.finished) return false;
    const elapsed = Date.now() - (item.startedAt || Date.now());
    const remaining = MIN_TOOL_VISIBLE_MS - elapsed;
    if (remaining > 0) {
      item.markedFinished = true;
      if (!item.finishTimer) {
        item.finishTimer = setTimeout(() => {
          item.finishTimer = null;
          if (!Number.isFinite(item.elapsedMs)) {
            item.elapsedMs = Date.now() - (item.startedAt || Date.now());
          }
          item.finished = true;
          item.markedFinished = true;
          _renderToolsFor(msg);
        }, remaining);
      }
      return false;
    }
    if (item.finishTimer) {
      clearTimeout(item.finishTimer);
      item.finishTimer = null;
    }
    item.elapsedMs = Date.now() - (item.startedAt || Date.now());
    item.finished = true;
    item.markedFinished = true;
    return true;
  }

  function startTool(target, ev) {
    const msg = _stateFor(target);
    if (!msg) return false;
    finishReasoning(target);
    msg.tools = msg.tools || [];
    hideToolActivity(target, { delayMs: 0 });
    msg.tools.forEach(item => {
      if (item.kind === "step" && item.markedFinished && !item.finished && !item.finishTimer) {
        _finishToolItem(msg, item);
      }
    });
    const tool = ev.tool || "";
    msg.tools.push({
      id: `tool-${++toolSeq}`,
      kind: "step",
      tool,
      callId: ev.call_id ? String(ev.call_id) : "",
      audited: false,
      compaction: tool === "compaction",
      summary: _toolSummary(ev),
      detail: _toolDetail(ev),
      purpose: ev.purpose || "",
      validation: ev.validation || null,
      progress: ev.progress === undefined ? null : Math.max(0, Math.min(100, Number(ev.progress) || 0)),
      progressLabel: ev.progress_label || ev.progressLabel || "",
      startedAt: Date.now(),
      elapsedMs: null,
      open: false,
      markedFinished: false,
      finished: false,
    });
    _renderToolsFor(msg);
    return true;
  }

  function updateToolProgress(target, ev) {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    const tool = ev.tool || "";
    const step = (ev.call_id ? _findStepForEvent(msg, tool, ev, { preferUnfinished: true }) : null)
      || (tool ? _latestStep(msg, tool) : null)
      || msg.tools.findLast?.(item => item.kind === "step" && !item.finished)
      || [...msg.tools].reverse().find(item => item.kind === "step" && !item.finished);
    if (!step) return false;
    if (ev.detail || ev.display) {
      step.detail = _toolDetail(ev);
      step.summary = _toolSummary(ev) || step.summary;
    }
    if (ev.progress !== undefined) {
      step.progress = Math.max(0, Math.min(100, Number(ev.progress) || 0));
    }
    if (ev.progress_label || ev.progressLabel) {
      step.progressLabel = ev.progress_label || ev.progressLabel;
    }
    _renderToolsFor(msg);
    return true;
  }

  function endTool(target, ev) {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    const tool = ev && ev.tool ? ev.tool : "";
    const callId = ev && ev.call_id ? String(ev.call_id) : "";
    const step = (callId ? msg.tools.find(item => item.kind === "step" && item.callId === callId) : null)
      || _findStepForEvent(msg, tool, ev, { preferUnfinished: true })
      || msg.tools.find(item => item.kind === "step" && !item.finished && !item.markedFinished);
    if (!step) return true;
    if (step.finished || step.markedFinished) return true;
    step.markedFinished = true;
    if (_finishToolItem(msg, step)) _renderToolsFor(msg);
    return true;
  }

  function failActiveTool(target, message = "") {
    const msg = _stateFor(target);
    if (!msg || !Array.isArray(msg.tools)) return false;
    const step = [...msg.tools].reverse().find(item =>
      item.kind === "step" &&
      !item.failed &&
      !["skill_match", "skill_activate"].includes(item.tool) &&
      (!item.finished || !!item.finishTimer)
    );
    if (!step) return false;
    if (step.finishTimer) {
      clearTimeout(step.finishTimer);
      step.finishTimer = null;
    }
    if (!Number.isFinite(step.elapsedMs)) {
      step.elapsedMs = Date.now() - (step.startedAt || Date.now());
    }
    step.finished = true;
    step.markedFinished = true;
    step.failed = true;
    const errorText = String(message || "").trim();
    step.auditMeta = errorText
      ? `${window.getLang?.() === "en" ? "Failed" : "执行失败"} · ${errorText}`
      : (window.getLang?.() === "en" ? "Failed" : "执行失败");
    _renderToolsFor(msg);
    return true;
  }

  function addSkillMatch(target, skills) {
    const msg = _stateFor(target);
    if (!msg) return false;
    const items = Array.isArray(skills) ? skills : [];
    const names = items.map(item => item?.name).filter(Boolean).join(", ");
    if (!names) return true;
    const description = items.length === 1
      ? String(items[0]?.description || "")
      : `${items.length} ${window.getLang?.() === "en" ? "candidates" : "个候选"}`;
    msg.tools = msg.tools || [];
    msg.tools.push({
      id: `skill-${++toolSeq}`,
      kind: "step",
      tool: "skill_match",
      summary: `${window.getLang?.() === "en" ? "Matched skills" : "匹配技能"}：${names}`,
      detail: description,
      startedAt: Date.now(),
      elapsedMs: null,
      showDuration: false,
      open: false,
      markedFinished: true,
      finished: true,
    });
    _renderToolsFor(msg);
    return true;
  }

  function activateSkill(target, name) {
    const msg = _stateFor(target);
    if (!msg) return false;
    const skillName = String(name || "");
    const step = _latestStep(msg, "load_analysis_skill");
    if (step) {
      step.summary = `${window.getLang?.() === "en" ? "Loading skill" : "加载技能"}：${skillName}`;
      _renderToolsFor(msg);
      return true;
    }
    msg.tools = msg.tools || [];
    msg.tools.push({
      id: `skill-${++toolSeq}`,
      kind: "step",
      tool: "skill_activate",
      summary: `${window.getLang?.() === "en" ? "Loaded skill" : "已加载技能"}：${skillName}`,
      detail: "",
      startedAt: Date.now(),
      elapsedMs: null,
      showDuration: false,
      open: false,
      markedFinished: true,
      finished: true,
    });
    _renderToolsFor(msg);
    return true;
  }

  function setKnowledgeRefs(target, ev) {
    const msg = _stateFor(target);
    const step = _findStepForEvent(msg, "query_knowledge", ev, { preferWithoutPanel: "knowledge-refs" });
    if (!step) return false;
    const refs = Array.isArray(ev.refs) ? ev.refs : [];
    return _upsertPanel(msg, step, {
      id: `panel-${++toolSeq}`,
      kind: "refs",
      panelClass: "knowledge-refs",
      refs,
      title: (() => {
        const en = window.getLang?.() === "en";
        if (en) return refs.length ? `Sources (${refs.length})` : "Sources (none)";
        return refs.length ? `引用来源（${refs.length} 条）` : "引用来源（未命中）";
      })(),
      open: false,
    });
  }

  function setDataRefs(target, ev) {
    const msg = _stateFor(target);
    const refs = Array.isArray(ev.refs) ? ev.refs : [];
    if (!refs.length) return true;
    const step = _findStepForEvent(
      msg,
      ev.tool ? [ev.tool] : ["query_data", "create_analysis_table", "run_analysis", "generate_chart"],
      ev,
      { preferWithoutPanel: "data-refs" },
    );
    if (!step) return false;
    return _upsertPanel(msg, step, {
      id: `panel-${++toolSeq}`,
      kind: "refs",
      panelClass: "data-refs",
      refs,
      title: `数据依据（${refs.length} 条）`,
      open: false,
    });
  }

  function setToolAudit(target, ev) {
    const msg = _stateFor(target);
    const tool = ev.tool || "";
    if (!tool) return false;
    const step = _findStepForEvent(msg, tool, ev, { preferUnaudited: true });
    if (!step) return false;
    step.audited = true;
    if (!step.finished) {
      step.markedFinished = true;
      _finishToolItem(msg, step);
    }
    if (ev.elapsed_seconds !== undefined && Number.isFinite(Number(ev.elapsed_seconds))) {
      step.elapsedMs = Math.max(0, Number(ev.elapsed_seconds) * 1000);
    }
    const sourceCount = Array.isArray(ev.sources) ? ev.sources.length : 0;
    const artifactCount = Array.isArray(ev.artifacts) ? ev.artifacts.length : 0;
    const _auditEn = window.getLang?.() === "en";
    const bits = [
      ev.parallel ? (_auditEn ? "parallel" : "并行") : "",
      sourceCount ? (_auditEn ? `sources ${sourceCount}` : `来源 ${sourceCount}`) : "",
      artifactCount ? (_auditEn ? `artifacts ${artifactCount}` : `产物 ${artifactCount}`) : "",
      ev.error ? (_auditEn ? `error ${ev.error}` : `错误 ${ev.error}`) : "",
    ].filter(Boolean);
    let argsTitle = "";
    if (ev.args_preview) {
      try { argsTitle = JSON.stringify(ev.args_preview, null, 2); } catch (_) {}
    }
    step.auditMeta = bits.join(" · ");
    step.result = _toolContent(ev.content ?? ev.data ?? ev.summary ?? "");
    step.argsTitle = argsTitle;
    step.failed = ev.ok === false || !!ev.error;
    if (ev.validation) {
      step.validation = ev.validation;
    }
    msg.tools = msg.tools.filter(item => !(item.kind === "audit" && item.forStep === step.id));
    _renderToolsFor(msg);
    return true;
  }

  function addChartRef(target, chartId, title = "", chartType = "") {
    const msg = _stateFor(target);
    if (!msg || !chartId) return false;
    hideToolActivity(target);
    msg.charts = msg.charts || [];
    if (msg.charts.some(item => item.chartId === chartId)) return true;
    msg.charts.push({
      id: `chart-${++chartSeq}`,
      chartId,
      title,
      chartType,
    });
    _renderChartsFor(msg);
    return true;
  }

  function addOutlineCard(target, data, callbacks) {
    const msg = _stateFor(target);
    if (!msg || !data) return false;
    hideToolActivity(target);
    msg.cards = msg.cards || [];
    const card = {
      id: `card-${++cardSeq}`,
      kind: "outline",
      icon: data.icon || "📄",
      headerTitle: data.headerTitle || "",
      markdown: data.markdown || "",
      editOpen: false,
      editText: "",
      locked: false,
      cancelled: false,
      callbacks: callbacks || {},
      _msg: msg,
    };
    msg.cards.push(card);
    _renderCardsFor(msg);
    return true;
  }

  function addAskUserCard(target, ev, callbacks) {
    const msg = _stateFor(target);
    if (!msg || !ev) return false;
    hideToolActivity(target);
    msg.cards = msg.cards || [];
    const card = {
      id: `card-${++cardSeq}`,
      kind: "ask_user",
      question: ev.question || "",
      options: (Array.isArray(ev.options) ? ev.options : [])
        .map(option => {
          if (typeof option === "string") return option.trim();
          if (!option || typeof option !== "object") return "";
          for (const key of ["label", "text", "title", "name", "value"]) {
            if (typeof option[key] === "string" && option[key].trim()) {
              return option[key].trim();
            }
          }
          return "";
        })
        .filter((option, index, all) => option && all.indexOf(option) === index)
        .slice(0, 6),
      multiSelect: !!ev.multi_select,
      freeTextOnly: !!ev.free_text_only,
      selected: [],
      otherOpen: !!ev.free_text_only,
      otherText: "",
      locked: false,
      callbacks: callbacks || {},
      _msg: msg,
    };
    msg.cards.push(card);
    _renderCardsFor(msg);
    return true;
  }

  registerUiIsland("chat", {
    appendMsg,
    appendHistory,
    sysMsg,
    clear,
    countMessages,
    setTurnQueueState,
    renderComposerQueue,
    setMessageText,
    setMessageThinking,
    removeMessages,
    appendTextDelta,
    setMarkdown,
    setError,
    appendReasoningDelta,
    finishReasoning,
    collapseReasoning,
    addReasoning,
    markStopped,
    finishFinishedTools,
    finishAllTools,
    showToolActivity,
    hideToolActivity,
    startTool,
    updateToolProgress,
    endTool,
    failActiveTool,
    addSkillMatch,
    activateSkill,
    setKnowledgeRefs,
    setDataRefs,
    setToolAudit,
    addChartRef,
    updateJob,
    addOutlineCard,
    addAskUserCard,
  });
}
