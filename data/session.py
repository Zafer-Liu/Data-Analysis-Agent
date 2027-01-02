#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""In-memory session management for the business analyst agent."""
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field, fields, MISSING
from datetime import datetime
from typing import List, Dict, Any, Optional, TYPE_CHECKING

log = logging.getLogger(__name__)

DISCOVERED_TOOL_TTL_TURNS = 3
MAX_ACTIVE_DISCOVERED_TOOLS = 20

if TYPE_CHECKING:
    from agent.jobs import JobRunner
    from data.jobs_store import JobsStore


def _unique_objects(objects) -> tuple:
    seen: set[int] = set()
    result = []
    for obj in objects:
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        result.append(obj)
    return tuple(result)


class DataSourceSnapshot:
    """Immutable active-source view leased for one conversation parent task."""

    def __init__(
        self, session: "ChatSession", entries: List[Dict[str, Any]],
        combined_schema: str, merged_source=None,
    ) -> None:
        self._session = session
        self.entries = tuple({"id": item["id"], "source": item["source"]} for item in entries)
        self.sources = tuple(item["source"] for item in self.entries)
        self.primary = self.sources[0] if self.sources else None
        self.combined_schema = combined_schema
        self.merged_source = merged_source
        self._leased_objects = _unique_objects([
            *self.sources,
            *([merged_source] if merged_source is not None else []),
        ])
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._session._release_data_source_objects(self._leased_objects)


@dataclass
class ChatSession:
    session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    owner_user_id: str = ""             # Cloud-mode user isolation
    # Assigned by the server only; never restored from browser snapshots.
    remote_only: bool = field(default=False, init=False)
    workspace_id: str = ""
    history: List[Dict[str, str]] = field(default_factory=list)
    # Bound only after this live conversation has written an autosave.
    autosave_filename: str = ""
    autosave_name: str = ""
    # ── Multi-source support ───────────────────────────────────────────────────
    # Each entry: {"id": str, "source": DataSource}
    # Multiple sources can be active simultaneously; `_active_ids` is a set.
    _sources: List[Dict[str, Any]] = field(default_factory=list)
    _active_ids: List[str] = field(default_factory=list)   # ordered, all active
    model_provider: str = ""         # Selected LLM provider key
    # Token usage tracking
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    last_prompt_tokens: int = 0      # most recent call's prompt size (for context bar)
    total_cached_input_tokens: int = 0
    total_cache_write_tokens: int = 0
    unavailable_usage_calls: int = 0
    usage_breakdowns: List[Dict[str, Any]] = field(default_factory=list)
    # Bounded, content-free Slash Command execution telemetry.
    command_metrics: List[Dict[str, Any]] = field(default_factory=list)
    # Mutable, session-owned auto-compaction circuit state. BusinessAgent keeps
    # a reference to this dict so failures survive across user turns.
    compaction_state: Dict[str, Any] = field(default_factory=lambda: {
        "consecutive_failures": 0,
        "last_failure_type": "",
        "circuit_open": False,
        "last_attempt_at": 0.0,
        "last_success_at": 0.0,
    })
    # Cancellation flag — set by POST /api/session/<sid>/stop
    cancel_requested: bool = False
    # IDs of every chart generated in this session (appended by api/chat.py)
    chart_ids: List[str] = field(default_factory=list)
    # PPT color scheme — persisted so it survives multiple PPT requests
    ppt_color_scheme: str = "mckinsey"
    # ── Temporary per-session prompt ───────────────────────────────────────────
    # A free-form instruction the user sets for THIS conversation only. When
    # enabled, it is appended to the system prompt on every turn (see agent.run).
    # `temp_prompt` holds the processed text that will be injected;
    # `temp_prompt_enabled` is the on/off switch.
    temp_prompt: str = ""
    temp_prompt_enabled: bool = False
    # TTL tracking — updated on every access
    last_accessed: datetime = field(default_factory=datetime.now)
    # Set when a saved session older than 24h is restored (stale-data hint).
    restored_saved_at: str = ""
    # Last turn's reasoning chain summary — injected into the next turn's messages
    last_reasoning: str = ""
    # ── JobRunner (A6) ──────────────────────────────────────────────────────────
    # Lazily initialized via the `job_runner` property. Each session gets its own
    # ThreadPoolExecutor; the underlying JobsStore is a process-wide singleton.
    _job_runner: Optional["JobRunner"] = None
    # Cached merged schema string — cleared whenever data sources change so we
    # don't serve a stale schema after upload/connect/disconnect.
    _combined_schema_cache: Optional[str] = None
    # Cached MergedDataSource — rebuilt whenever data sources change.
    # Only populated when ≥2 sources are active.
    _merged_source_cache: Optional[object] = None
    # B6 durable active-context index. Full result bytes live in workspace/global
    # artifact stores; the session only keeps bounded metadata and recent SQL.
    recent_sql: List[str] = field(default_factory=list)
    recent_artifacts: List[Dict[str, Any]] = field(default_factory=list)
    # Typed activation audit, kept outside LLM message history so provider
    # payloads never receive application-only fields.
    turn_activations: List[Dict[str, Any]] = field(default_factory=list)
    # D6: low-frequency built-in tools stay active for the latest three user
    # turns only. ``discovered_tools`` is the flattened compatibility view;
    # ``discovered_tool_turns`` retains the turn boundary needed for TTL.
    discovered_tools: List[str] = field(default_factory=list)
    discovered_tool_turns: List[List[str]] = field(default_factory=list)
    # Phase 2: bounded MCP full-schema discovery cache. Names are ordered from
    # least to most recently discovered/used.
    discovered_mcp_tools: List[str] = field(default_factory=list)
    mcp_tool_last_used: Dict[str, float] = field(default_factory=dict)
    mcp_catalog_version: str = ""
    # C4.0 source lifecycle. Removed/switched sources remain usable by the
    # conversation snapshots that leased them, then close at the last release.
    _source_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False,
    )
    _source_lease_counts: Dict[int, int] = field(default_factory=dict, repr=False)
    _retired_sources: Dict[int, Any] = field(default_factory=dict, repr=False)
    _usage_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False,
    )
    # One-shot Skill continuation for headless Feishu ask_user replies. Web and
    # desktop clients carry current-turn activation in their request payload;
    # this value must never become a general cross-turn default.
    auto_loaded_skill: str = ""
    # Optional conversation-scoped Feishu bridge.  These fields deliberately
    # contain only a group identifier and display label; application credentials
    # remain in the OS credential store managed by feishu_bot_store.
    feishu_bot_enabled: bool = False
    feishu_chat_id: str = ""
    feishu_chat_name: str = ""
    # Browser clients keep their own SSE stream for Web-originated turns.  A
    # small, bounded event feed bridges completed turns that originated from a
    # Feishu mobile/desktop client back into the currently open Web chat.
    feishu_inbound_revision: int = 0
    feishu_inbound_events: List[Dict[str, Any]] = field(default_factory=list)
    _feishu_turn_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False,
    )
    _feishu_event_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False,
    )

    # ── Multi-source API ───────────────────────────────────────────────────────

    @property
    def data_source(self):
        """Backward-compat: return first active DataSource (or None)."""
        active = self._active_entries()
        return active[0]["source"] if active else None

    @data_source.setter
    def data_source(self, source):
        """Backward-compat setter: replaces entire list with one source (old code)."""
        with self._source_lock:
            previous = [entry.get("source") for entry in self._sources]
            if source is None:
                self._sources = []
                self._active_ids = []
            else:
                sid = str(uuid.uuid4())[:8]
                self._sources = [{"id": sid, "source": source}]
                self._active_ids = [sid]
            self._combined_schema_cache = None
            self._invalidate_merged_source()
            for old_source in previous:
                if old_source is not None and old_source is not source:
                    self._retire_data_source(old_source)

    # ── JobRunner (A6) ──────────────────────────────────────────────────────────

    @property
    def job_runner(self):
        """Lazily create a per-session JobRunner backed by the global JobsStore."""
        if self._job_runner is None:
            from agent.jobs import JobRunner
            self._job_runner = JobRunner(self.session_id, get_global_jobs_store())
        return self._job_runner

    def shutdown_job_runner(self) -> None:
        """Release the runner's thread pool. Called on session removal/TTL eviction."""
        if self._job_runner is not None:
            try:
                self._job_runner.shutdown(wait=False)
            except Exception:
                log.exception("[session] job_runner shutdown error")
            self._job_runner = None
        self._invalidate_merged_source()

    def close_sources(self) -> None:
        """Close session-owned connections before releasing its workspace lease."""
        with self._source_lock:
            sources = [entry.get("source") for entry in self._sources]
            self._sources = []
            self._active_ids = []
            self._combined_schema_cache = None
            self._invalidate_merged_source()
            for source in sources:
                if source is not None:
                    self._retire_data_source(source)

    def _active_entries(self) -> List[Dict[str, Any]]:
        """Ordered list of active source entries."""
        with self._source_lock:
            id_set = set(self._active_ids)
            return [e for e in self._sources if e["id"] in id_set]

    def add_source(self, source) -> str:
        """Append a new data source and activate it. Returns its internal ID."""
        sid = str(uuid.uuid4())[:8]
        with self._source_lock:
            self._sources.append({"id": sid, "source": source})
            if sid not in self._active_ids:
                self._active_ids.append(sid)
            self._combined_schema_cache = None
            self._invalidate_merged_source()
        log.info("[session] source added  session=%s  source=%s  id=%s  total=%d",
                 self.session_id, getattr(source, "name", "?"), sid, len(self._sources))
        return sid

    def remove_source(self, source_id: str) -> bool:
        with self._source_lock:
            before = len(self._sources)
            removed = next((e for e in self._sources if e["id"] == source_id), None)
            self._sources = [e for e in self._sources if e["id"] != source_id]
            self._active_ids = [i for i in self._active_ids if i != source_id]
            removed_ok = len(self._sources) < before
            if removed_ok:
                name = getattr(removed["source"], "name", "?") if removed else "?"
                self._combined_schema_cache = None
                self._invalidate_merged_source()
                self._retire_data_source(removed["source"])
                log.info("[session] source removed  session=%s  source=%s  id=%s  remaining=%d",
                         self.session_id, name, source_id, len(self._sources))
        return removed_ok

    def toggle_source(self, source_id: str) -> bool:
        """Toggle a source's active state. Returns new active state."""
        entry = next((e for e in self._sources if e["id"] == source_id), None)
        if not entry:
            return False
        if source_id in self._active_ids:
            self._active_ids = [i for i in self._active_ids if i != source_id]
            new_state = False
        else:
            self._active_ids.append(source_id)
            new_state = True
        self._combined_schema_cache = None
        self._invalidate_merged_source()
        log.info("[session] source toggled  session=%s  source=%s  id=%s  active=%s",
                 self.session_id, getattr(entry["source"], "name", "?"), source_id, new_state)
        return new_state

    def list_sources(self) -> List[Dict[str, Any]]:
        """Return [{id, name, type, active}] for the frontend."""
        active_set = set(self._active_ids)
        return [
            {
                "id": e["id"],
                "name": getattr(e["source"], "name", "未命名"),
                "type": type(e["source"]).__name__.replace("DataSource", "").lower(),
                **({"origin": "mcp"} if str(getattr(e["source"], "source_url", "")).startswith("mcp://") else {}),
                "active": e["id"] in active_set,
                "capabilities": e["source"].get_capabilities() if callable(getattr(e["source"], "get_capabilities", None)) else {},
                "snapshot_id": str(getattr(getattr(e["source"], "handle", None), "snapshot_id", "") or ""),
            }
            for e in self._sources
        ]

    def get_combined_schema(self) -> str:
        """Merged schema from all ACTIVE sources.

        Use ``src{N}__`` (1-based) for collisions and public supplements. A
        cross-source JOIN requires both prefixes even for distinct names.
        Single-source behaviour is unchanged.

        The prefix is understood by ``BusinessAgent._route_query`` and
        ``_tool_query_data`` / ``_tool_create_analysis_table``, which strip it
        before passing the SQL to the individual DataSource.
        """
        active = self._active_entries()
        if not active:
            # Fallback: use all sources if none activated
            active = self._sources
        if not active:
            return ""
        if len(active) == 1:
            return active[0]["source"].get_schema()

        # Collect all table names across sources to detect collisions.
        all_table_names: list[str] = []
        src_tables: list[list[str]] = []
        for entry in active:
            try:
                tables = entry["source"].list_tables()
            except Exception:
                tables = []
            src_tables.append(tables)
            all_table_names.extend(tables)

        collision = len(all_table_names) != len(set(all_table_names))
        qualify = collision or any(getattr(e["source"], "source_url", "") for e in active)

        parts = []
        for idx, entry in enumerate(active, start=1):
            src = entry["source"]
            raw_schema = src.get_schema()
            if qualify:
                # Prefix every "Table: <name>" line with src{N}__ so the LLM
                # (and the router) can tell tables apart across sources.
                import re as _re
                def _add_prefix(m):
                    return f"Table: src{idx}__{m.group(1)}"
                raw_schema = _re.sub(r"Table:\s+(\S+)", _add_prefix, raw_schema)
                note = (
                    f"  [NOTE: prefix all table names with src{idx}__ when writing SQL, "
                    f"e.g. SELECT * FROM \"src{idx}__<table_name>\"]"
                )
            else:
                note = ""
            header = f"=== 数据源 {idx}: {getattr(src, 'name', '未命名')} ==="
            parts.append(f"{header}{note}\n{raw_schema}")
        return "\n\n".join(parts)

    # ── Merged source (cross-source JOIN support) ──────────────────────────────

    def _invalidate_merged_source(self) -> None:
        """Close and drop the cached MergedDataSource.

        Must be called whenever the active source list changes so the merged
        connection is rebuilt with up-to-date data on next access.
        """
        with self._source_lock:
            ms = getattr(self, "_merged_source_cache", None)
            if ms is not None:
                self._merged_source_cache = None
                self._retire_data_source(ms)

    @staticmethod
    def _close_data_source_object(source) -> None:
        close = getattr(source, "close", None)
        invalidate = getattr(source, "invalidate", None)
        try:
            if callable(close):
                close()
            elif callable(invalidate):
                invalidate()
        except Exception:
            log.exception("[session] data source close error")

    def _retire_data_source(self, source) -> None:
        """Remove ownership now; defer physical close while snapshots use it."""
        key = id(source)
        if self._source_lease_counts.get(key, 0) > 0:
            self._retired_sources[key] = source
        else:
            self._close_data_source_object(source)

    def _release_data_source_objects(self, sources) -> None:
        to_close = []
        with self._source_lock:
            for source in sources:
                key = id(source)
                count = self._source_lease_counts.get(key, 0)
                if count <= 1:
                    self._source_lease_counts.pop(key, None)
                    retired = self._retired_sources.pop(key, None)
                    if retired is not None:
                        to_close.append(retired)
                else:
                    self._source_lease_counts[key] = count - 1
        for source in to_close:
            self._close_data_source_object(source)

    def acquire_data_source_snapshot(self) -> DataSourceSnapshot:
        """Freeze and lease the active source graph for one parent task."""
        with self._source_lock:
            entries = self._active_entries()
            combined_schema = self.get_combined_schema() if entries else ""
            merged_source = self.get_merged_source() if len(entries) >= 2 else None
            leased = _unique_objects([
                *(entry["source"] for entry in entries),
                *([merged_source] if merged_source is not None else []),
            ])
            for source in leased:
                key = id(source)
                self._source_lease_counts[key] = self._source_lease_counts.get(key, 0) + 1
            return DataSourceSnapshot(self, entries, combined_schema, merged_source)

    def get_merged_source(self):
        """Return a MergedDataSource covering all active sources.

        The object is created on first call and cached until the source list
        changes.  Returns None when fewer than 2 sources are active (no merge
        needed) or when construction fails.
        """
        active = self._active_entries()
        if len(active) < 2:
            return None

        if self._merged_source_cache is not None:
            return self._merged_source_cache

        try:
            from data.merged_source import MergedDataSource
            src_list = [e["source"] for e in active]
            ms = MergedDataSource(src_list)
            self._merged_source_cache = ms
            log.info(
                "[session] MergedDataSource built  session=%s  sources=%s",
                self.session_id,
                [getattr(s, "name", "?") for s in src_list],
            )
            return ms
        except Exception as exc:
            log.warning("[session] MergedDataSource build failed: %s", exc)
            return None

    def add_user(self, text: str):
        self.history.append({"role": "user", "content": text})

    # Maximum characters kept per tool result in history.
    # Large query results are truncated here so they don't bloat the prompt on
    # subsequent turns.  800 chars ≈ 230 tokens — enough for the Agent to know
    # what was queried and what the key values were.
    _TOOL_RESULT_HISTORY_CAP = 800

    def add_tool_messages(self, messages: list) -> None:
        """Store tool call / tool result messages from one agent turn.

        Tool results are truncated to _TOOL_RESULT_HISTORY_CAP chars so that
        large query outputs don't cause prompt bloat on subsequent turns.
        The Agent can always re-run the same query if it needs the full data.
        """
        _KEEP_ROLES = {"assistant", "tool"}
        for m in messages:
            if m.get("role") not in _KEEP_ROLES:
                continue
            if m.get("role") == "assistant":
                if not m.get("tool_calls"):
                    continue   # intermediate assistant text — skip
                entry = {"role": "assistant", "tool_calls": m["tool_calls"], "content": ""}
            else:
                # role == "tool" — truncate large results
                raw = m.get("content", "")
                cap = self._TOOL_RESULT_HISTORY_CAP
                from agent.tools.results import truncate_tool_result_preserving_refs
                content = truncate_tool_result_preserving_refs(raw, cap)
                entry = {
                    "role":         "tool",
                    "tool_call_id": m.get("tool_call_id", ""),
                    "content":      content,
                }
            self.history.append(entry)

    def record_tool_audit(self, event: Dict[str, Any]) -> None:
        """Update the bounded recovery index from a completed tool call."""
        recovery = event.get("recovery") or {}
        sql = str(recovery.get("sql") or "").strip()
        if sql:
            self.recent_sql = [item for item in self.recent_sql if item != sql]
            self.recent_sql.append(sql[:4000])
            self.recent_sql = self.recent_sql[-5:]
        for artifact in event.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            artifact_id = str(artifact.get("artifact_id") or "")
            uri = str(artifact.get("uri") or "")
            key = artifact_id or uri or str(artifact.get("url") or "")
            if not key:
                continue
            self.recent_artifacts = [
                item for item in self.recent_artifacts
                if (item.get("artifact_id") or item.get("uri") or item.get("url")) != key
            ]
            self.recent_artifacts.append({
                k: artifact.get(k) for k in (
                    "type", "artifact_id", "name", "uri", "url", "size_bytes", "sha256",
                    "workspace_id", "session_id",
                ) if artifact.get(k) not in (None, "")
            })
            self.recent_artifacts = self.recent_artifacts[-20:]

    def record_activation(self, activation, message: str, job_id: str = "") -> None:
        from datetime import datetime
        record = activation.to_record()
        record.update({
            "message": (message or "")[:500],
            "job_id": job_id,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        })
        self.turn_activations.append(record)
        self.turn_activations = self.turn_activations[-100:]

    def record_discovered_tools(self, message: str) -> List[str]:
        from agent.tools.exposure import discover_tool_names_for_query

        discovered = sorted(discover_tool_names_for_query(message))
        previous = set(self.discovered_tools or [])
        turns = [
            [str(name) for name in turn if str(name)]
            for turn in list(self.discovered_tool_turns or [])[-(DISCOVERED_TOOL_TTL_TURNS - 1):]
            if isinstance(turn, list)
        ]
        turns.append(discovered)
        self.discovered_tool_turns = turns[-DISCOVERED_TOOL_TTL_TURNS:]

        # Least-recent to most-recent LRU order. Rediscovery moves a tool to
        # the end, so the global visibility cap can prefer fresh intent.
        active: List[str] = []
        for turn in self.discovered_tool_turns:
            for tool in turn:
                if tool in active:
                    active.remove(tool)
                active.append(tool)
        self.discovered_tools = active[-MAX_ACTIVE_DISCOVERED_TOOLS:]
        added = [tool for tool in discovered if tool not in previous]
        return added

    def record_discovered_mcp_tools(
        self,
        names,
        catalog_version: str,
        *,
        used: bool = False,
    ) -> List[str]:
        """Synchronize MCP catalog identity and update the 10-name LRU."""
        version = str(catalog_version or "")
        with self._usage_lock:
            if version != self.mcp_catalog_version:
                self.discovered_mcp_tools = []
                self.mcp_tool_last_used = {}
                self.mcp_catalog_version = version
            existing = list(self.discovered_mcp_tools or [])
            added: List[str] = []
            now = time.time()
            for raw_name in names or ():
                name = str(raw_name or "")
                if not name.startswith("mcp__"):
                    continue
                if name in existing:
                    existing.remove(name)
                else:
                    added.append(name)
                existing.append(name)
                if used:
                    self.mcp_tool_last_used[name] = now
            self.discovered_mcp_tools = existing[-10:]
            retained = set(self.discovered_mcp_tools)
            self.mcp_tool_last_used = {
                name: value for name, value in self.mcp_tool_last_used.items()
                if name in retained
            }
            return added

    def build_recovery_context(self, workspace_status: Optional[Dict[str, Any]] = None) -> str:
        """Build a small system context that survives compaction and reload."""
        lines: List[str] = []
        if workspace_status and workspace_status.get("mounted"):
            lines.append(
                "Workspace: mounted; permission="
                f"{workspace_status.get('permission', 'read_only')}; "
                f"workdir={workspace_status.get('workdir', '')}"
            )
        active = [item for item in self.list_sources() if item.get("active")]
        if active:
            lines.append("Active data sources: " + ", ".join(
                f"{item.get('name')} ({item.get('type')})" for item in active
            ))
        if self.recent_sql:
            lines.append("Recent SQL (newest last):\n" + "\n".join(
                f"- {sql}" for sql in self.recent_sql[-3:]
            ))
        if self.recent_artifacts:
            lines.append("Recent recoverable artifacts:\n" + "\n".join(
                f"- {item.get('name', item.get('artifact_id', 'artifact'))}: "
                f"{item.get('uri') or item.get('url', '')}"
                for item in self.recent_artifacts[-8:]
            ))
        if self.restored_saved_at:
            lines.append(
                f"Restored from a session saved at {self.restored_saved_at} (more than "
                "24h ago). Data sources, files, and previews may have changed since; "
                "re-verify source status before relying on earlier previews or results."
            )
        return "\n".join(lines)[:6000]

    def add_assistant(self, text: str, reasoning: str = "", chart_ids: list = None):
        from agent.reasoning import split_reasoning_tags
        text, embedded_reasoning = split_reasoning_tags(text or "")
        reasoning = "\n\n".join(
            part for part in ((reasoning or "").strip(), embedded_reasoning) if part
        )
        msg = {"role": "assistant", "content": text}
        if reasoning:
            msg["reasoning"] = reasoning
        # Record the charts produced in this turn so they can be restored when
        # the conversation is reloaded from disk.
        if chart_ids:
            msg["chart_ids"] = list(chart_ids)
        self.history.append(msg)
        self.last_reasoning = reasoning

    def record_feishu_inbound_event(self, role: str, content: str) -> None:
        """Expose a completed Feishu-originated message to the linked Web UI.

        This is intentionally separate from ``history``: regular Web turns are
        already painted by their request SSE stream and must not be duplicated
        by the browser poller.  Event content is bounded and remains only for
        the lifetime of the active session, matching the existing bridge.
        """
        if role not in {"user", "assistant"}:
            return
        text = str(content or "").strip()
        if not text:
            return
        with self._feishu_event_lock:
            self.feishu_inbound_revision += 1
            self.feishu_inbound_events.append({
                "revision": self.feishu_inbound_revision,
                "role": role,
                "content": text[:24_000],
            })
            self.feishu_inbound_events = self.feishu_inbound_events[-120:]

    def feishu_inbound_events_after(self, revision: int) -> tuple[int, List[Dict[str, Any]]]:
        """Return a safe incremental snapshot for the linked browser client."""
        cursor = max(0, int(revision or 0))
        with self._feishu_event_lock:
            return self.feishu_inbound_revision, [
                dict(event) for event in self.feishu_inbound_events
                if int(event.get("revision") or 0) > cursor
            ]

    def clear_history(self):
        self.history.clear()
        self.autosave_filename = ""
        self.autosave_name = ""
        with self._feishu_event_lock:
            self.feishu_inbound_revision = 0
            self.feishu_inbound_events.clear()
        self.last_reasoning = ""
        self.restored_saved_at = ""
        self.chart_ids.clear()
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.last_prompt_tokens = 0
        self.total_cached_input_tokens = 0
        self.total_cache_write_tokens = 0
        self.unavailable_usage_calls = 0
        self.usage_breakdowns.clear()
        self.command_metrics.clear()
        self.compaction_state = {
            "consecutive_failures": 0,
            "last_failure_type": "",
            "circuit_open": False,
            "last_attempt_at": 0.0,
            "last_success_at": 0.0,
        }
        self.recent_sql.clear()
        self.recent_artifacts.clear()
        self.turn_activations.clear()
        self.discovered_tools.clear()
        self.discovered_tool_turns.clear()
        self.discovered_mcp_tools.clear()
        self.mcp_tool_last_used.clear()
        self.mcp_catalog_version = ""

    def capture_rewind_state(self) -> Dict[str, Any]:
        """Return the conversation-owned state restored by file history."""
        import copy
        return copy.deepcopy({
            "history": self.history,
            "last_reasoning": self.last_reasoning,
            "chart_ids": self.chart_ids,
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "last_prompt_tokens": self.last_prompt_tokens,
            "total_cached_input_tokens": self.total_cached_input_tokens,
            "total_cache_write_tokens": self.total_cache_write_tokens,
            "unavailable_usage_calls": getattr(self, "unavailable_usage_calls", 0),
            "usage_breakdowns": self.usage_breakdowns,
            "command_metrics": self.command_metrics,
            "compaction_state": self.compaction_state,
            "recent_sql": self.recent_sql,
            "recent_artifacts": self.recent_artifacts,
            "turn_activations": self.turn_activations,
            "discovered_tools": self.discovered_tools,
            "discovered_tool_turns": self.discovered_tool_turns,
            "discovered_mcp_tools": self.discovered_mcp_tools,
            "mcp_tool_last_used": self.mcp_tool_last_used,
            "mcp_catalog_version": self.mcp_catalog_version,
        })

    def restore_rewind_state(self, state: Dict[str, Any]) -> None:
        """Restore conversation state without changing models or data sources."""
        import copy
        self.history = copy.deepcopy(list(state.get("history") or []))
        self.last_reasoning = str(state.get("last_reasoning") or "")
        self.chart_ids = list(state.get("chart_ids") or [])
        self.total_input_tokens = int(state.get("total_input_tokens") or 0)
        self.total_output_tokens = int(state.get("total_output_tokens") or 0)
        self.last_prompt_tokens = int(state.get("last_prompt_tokens") or 0)
        self.total_cached_input_tokens = int(
            state.get("total_cached_input_tokens") or 0
        )
        self.total_cache_write_tokens = int(
            state.get("total_cache_write_tokens") or 0
        )
        self.unavailable_usage_calls = max(0, int(state.get("unavailable_usage_calls") or 0))
        self.usage_breakdowns = copy.deepcopy(
            list(state.get("usage_breakdowns") or [])
        )[-100:]
        self.command_metrics = copy.deepcopy(
            list(state.get("command_metrics") or [])
        )[-200:]
        self.compaction_state = copy.deepcopy(dict(state.get("compaction_state") or {
            "consecutive_failures": 0,
            "last_failure_type": "",
            "circuit_open": False,
            "last_attempt_at": 0.0,
            "last_success_at": 0.0,
        }))
        self.recent_sql = copy.deepcopy(list(state.get("recent_sql") or []))[-5:]
        self.recent_artifacts = copy.deepcopy(list(state.get("recent_artifacts") or []))[-20:]
        self.turn_activations = copy.deepcopy(list(state.get("turn_activations") or []))[-100:]
        raw_turns = copy.deepcopy(list(state.get("discovered_tool_turns") or []))
        if raw_turns:
            self.discovered_tool_turns = [
                [str(name) for name in turn if str(name)]
                for turn in raw_turns[-DISCOVERED_TOOL_TTL_TURNS:]
                if isinstance(turn, list)
            ]
        else:
            legacy = [
                str(name) for name in list(state.get("discovered_tools") or [])
                if str(name)
            ]
            self.discovered_tool_turns = [
                legacy[-MAX_ACTIVE_DISCOVERED_TOOLS:]
            ] if legacy else []
        self.discovered_tools = []
        for turn in self.discovered_tool_turns:
            for name in turn:
                if name in self.discovered_tools:
                    self.discovered_tools.remove(name)
                self.discovered_tools.append(name)
        self.discovered_tools = self.discovered_tools[-MAX_ACTIVE_DISCOVERED_TOOLS:]
        self.discovered_mcp_tools = copy.deepcopy(
            list(state.get("discovered_mcp_tools") or [])
        )[-10:]
        self.mcp_tool_last_used = {
            str(name): float(value or 0)
            for name, value in dict(state.get("mcp_tool_last_used") or {}).items()
            if str(name) in self.discovered_mcp_tools
        }
        self.mcp_catalog_version = str(state.get("mcp_catalog_version") or "")

    def record_usage(
        self,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        *,
        breakdown: Optional[Dict[str, Any]] = None,
        cached_input_tokens: int | None = 0,
        cache_write_tokens: int | None = 0,
        update_last_prompt: bool = True,
    ):
        available = prompt_tokens is not None and completion_tokens is not None
        if isinstance(breakdown, dict):
            available = available and breakdown.get("usage_available", True) is not False
        # The live counters are sums of known usage. Missing usage does not
        # reset the context anchor or become a provider-reported zero call.
        prompt_count = max(0, int(prompt_tokens or 0)) if available else 0
        completion_count = max(0, int(completion_tokens or 0)) if available else 0
        with self._usage_lock:
            self.total_input_tokens += prompt_count
            self.total_output_tokens += completion_count
            if update_last_prompt and available:
                self.last_prompt_tokens = prompt_count
            self.total_cached_input_tokens += max(0, int(cached_input_tokens or 0)) if available else 0
            self.total_cache_write_tokens += max(0, int(cache_write_tokens or 0)) if available else 0
            if not available:
                self.unavailable_usage_calls = int(getattr(self, "unavailable_usage_calls", 0)) + 1
            if isinstance(breakdown, dict):
                recorded = dict(breakdown)
                recorded["usage_available"] = available
                if not available:
                    recorded.update(actual_prompt_tokens=None, actual_completion_tokens=None,
                                    cached_input_tokens=None, cache_write_tokens=None, usage_source="unavailable")
                self.usage_breakdowns.append(recorded)
                self.usage_breakdowns = self.usage_breakdowns[-100:]

    def record_command_metric(
        self,
        *,
        command: str,
        command_type: str,
        outcome: str,
        duration_ms: int = 0,
        error_code: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
        compression_ratio: float | None = None,
    ) -> None:
        """Record bounded command telemetry without arguments or Prompt text."""
        item = {
            "command": str(command or "")[:80],
            "command_type": str(command_type or "")[:20],
            "outcome": str(outcome or "")[:20],
            "duration_ms": max(0, min(int(duration_ms or 0), 86_400_000)),
            "error_code": str(error_code or "")[:80],
            "input_tokens": max(0, int(input_tokens or 0)),
            "output_tokens": max(0, int(output_tokens or 0)),
            "cached_input_tokens": max(0, int(cached_input_tokens or 0)),
            "recorded_at": time.time(),
        }
        if compression_ratio is not None:
            item["compression_ratio"] = round(
                max(0.0, min(float(compression_ratio), 1.0)),
                4,
            )
        with self._usage_lock:
            self.command_metrics.append(item)
            self.command_metrics = self.command_metrics[-200:]

    def _ensure_fields(self):
        """Backfill any dataclass field missing on objects created by an
        older code version (e.g. surviving a hot-reload). Keeps old in-memory
        sessions usable after a field is added to ChatSession."""
        for f in fields(self):
            if not hasattr(self, f.name):
                if f.default is not MISSING:
                    setattr(self, f.name, f.default)
                elif f.default_factory is not MISSING:  # type: ignore[misc]
                    setattr(self, f.name, f.default_factory())
                else:
                    setattr(self, f.name, None)
        # Migrate sessions that had old single-source _active_source_id field
        if hasattr(self, "_active_source_id") and not self._active_ids:
            old_id = getattr(self, "_active_source_id", "")
            if old_id and any(e["id"] == old_id for e in self._sources):
                self._active_ids = [old_id]


_SESSION_TTL = 7200      # seconds before an idle session is evicted
_CLEANUP_INTERVAL = 1800  # how often the daemon thread wakes to prune

# ── Global JobsStore singleton (A6) ──────────────────────────────────────────
# One SQLite DB shared by all sessions. JobRunner instances are per-session,
# but they all write to this single store.
_global_jobs_store: Optional["JobsStore"] = None
_jobs_store_lock = __import__("threading").Lock()


def get_global_jobs_store() -> "JobsStore":
    """Return the process-wide JobsStore singleton (lazily created)."""
    global _global_jobs_store
    if _global_jobs_store is None:
        with _jobs_store_lock:
            if _global_jobs_store is None:
                from data.jobs_store import JobsStore
                _global_jobs_store = JobsStore()
                log.info("[session] global JobsStore initialized at %s",
                         _global_jobs_store.path)
    return _global_jobs_store


class SessionManager:
    def __init__(self):
        self._store: Dict[str, ChatSession] = {}
        self._start_cleanup_daemon()

    def create(self, owner_user_id: str = "") -> ChatSession:
        s = ChatSession(owner_user_id=owner_user_id)
        self._store[s.session_id] = s
        return s

    def get(self, sid: str) -> Optional[ChatSession]:
        s = self._store.get(sid)
        if s:
            s._ensure_fields()
            s.last_accessed = datetime.now()
        return s

    def get_or_create(self, sid: str) -> ChatSession:
        if sid and sid in self._store:
            s = self._store[sid]
            s._ensure_fields()
            s.last_accessed = datetime.now()
            return s
        s = ChatSession(session_id=sid) if sid else ChatSession()
        self._store[s.session_id] = s
        return s

    def find_feishu_chat(self, chat_id: str) -> Optional[ChatSession]:
        """Return the active conversation explicitly linked to a Feishu group."""
        target = str(chat_id or "").strip()
        if not target:
            return None
        for session in list(self._store.values()):
            session._ensure_fields()
            if session.feishu_bot_enabled and session.feishu_chat_id == target:
                session.last_accessed = datetime.now()
                return session
        return None

    def remove(self, sid: str):
        s = self._store.pop(sid, None)
        if s is not None:
            self._release(sid, s)

    @staticmethod
    def _release(sid: str, session: ChatSession) -> None:
        session.shutdown_job_runner()
        session.close_sources()
        # Local import avoids coupling ChatSession construction to workspace
        # initialization while still releasing the C1 session reference.
        try:
            from data.workspace import workspace_manager
            from agent.workflows.runtime import workflow_runtime_manager
            workflow_runtime_manager.close_session(sid)
            workspace_manager.release_workflow_session(sid)
            workspace_manager.unmount(sid)
        except Exception:
            log.exception("[session] workspace release error sid=%s", sid)

    def _cleanup_expired(self):
        cutoff = datetime.now()
        expired = [
            sid for sid, s in list(self._store.items())
            if (cutoff - s.last_accessed).total_seconds() > _SESSION_TTL
            and not (
                s._job_runner is not None
                and s._job_runner.list_jobs(active_only=True, limit=1)
            )
        ]
        for sid in expired:
            s = self._store.pop(sid, None)
            if s is not None:
                self._release(sid, s)
        if expired:
            log.info("[session] TTL cleanup  removed=%d  remaining=%d",
                     len(expired), len(self._store))
        # Keep the durable Job event log bounded even when the application runs
        # continuously for weeks without restarting.
        if _global_jobs_store is not None:
            _global_jobs_store.cleanup_events()

    def _start_cleanup_daemon(self):
        import threading

        def _loop():
            import time
            while True:
                time.sleep(_CLEANUP_INTERVAL)
                try:
                    self._cleanup_expired()
                except Exception:
                    pass

        t = threading.Thread(target=_loop, daemon=True, name="session-cleanup")
        t.start()
