"""Public data acquisition scoped to one agent run, never shared across sessions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json

from infrastructure.public_web import public_link, validate_public_url


def _payload(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


@dataclass
class _Snapshot:
    tool: str
    requested_url: str
    source_url: str
    fetched_at: str
    title: str
    tables: dict
    meta: dict

    def previews(self, selected):
        import pandas as pd

        items = []
        for entry in self.meta["tables"]:
            if entry["name"] not in selected:
                continue
            frame = self.tables[entry["name"]]
            sample = frame.iloc[:3, :24]
            items.append({
                **entry, "columns": list(frame.columns),
                "sample_rows": [["" if pd.isna(v) else str(v)[:120] for v in row]
                                for row in sample.itertuples(index=False, name=None)],
            })
        return items


class WebTableIntake:
    """Keep one web preview and a bounded set of independent, turn-local MCP results."""

    MAX_MCP_PREVIEWS = 3  # A catalog, its dimensions and the observations may all be needed.

    def __init__(self, intent: str):
        self.intent = intent
        self.urls = set()
        self.page_url = ""
        self.snapshot = None
        self.mcp_previews: dict[str, _Snapshot] = {}
        self.imported = {}
        self.searches = 0
        self.reads = 0
        self.only_mcp = False
        self.mcp_text = None
        self.static_attempts = set()
        self.prefer_static = False
        self.observed_only = intent == 'data'

    def before(self, tool: str, args: dict):
        if tool in {"browser_navigate", "browser_search", "browser_close", "browser_fill", "browser_click"}:
            self.page_url = ""
            if self.snapshot and self.snapshot.tool == "browser_extract_tables":
                self.snapshot = None
        if self.only_mcp and tool != 'browser_close':
            raise ValueError('本轮仅允许 MCP 数据来源')
        if not self.observed_only:
            return
        if tool == "browser_search":
            query = str(args.get("query") or "").strip()
            if not query or len(query) > 300 or "\n" in query or "\t" in query:
                raise ValueError("请使用简短的公开搜索关键词，不要发送表格内容")
            if self.searches >= 3:
                raise ValueError("搜索预算已用完，请使用已有来源或说明缺口")
            self.searches += 1
        if tool in {"browse_webpage", "browser_navigate", "fetch_table"}:
            url = public_link("", args.get("url"))
            if not url or url not in self.urls:
                raise ValueError("只能使用本轮搜索结果或已读取页面中返回的真实链接")
            if tool == "fetch_table" and self._has_snapshot(tool, url):
                return
            if tool == 'browser_navigate' and self.prefer_static and url not in self.static_attempts:
                raise ValueError('先用 browse_webpage 或 fetch_table 读取此链接；只有动态内容才需要浏览器')
            if self.reads >= 8:
                raise ValueError("已达本轮原表查找上限，请使用已预览的表或说明缺口")
            if tool in {'browse_webpage', 'fetch_table'}:
                self.static_attempts.add(url)
            self.reads += 1
        if tool in {"browser_extract", "browser_extract_tables"} and not self.page_url:
            raise ValueError("请先用 browser_navigate 打开本轮已找到的页面")

    def observe(self, tool: str, raw):
        """Only returned search hits and actual anchors can extend the URL set."""
        data = _payload(raw)
        if data.get("error") or data.get("verification_needed"):
            return {"ok": False, "error": data.get("error") or "verification_required"}
        if self.intent not in {"data", "read"} or not data:
            return raw
        current = public_link("", data.get("url"))
        if tool == "browser_navigate":
            self.page_url = current
        if tool == "browser_extract" and self.observed_only and current != self.page_url:
            return {"ok": False, "error": "页面已切换，请重新打开目标网页"}
        if current:
            self.urls.add(current)
        key = "results" if tool == "browser_search" else "links"
        for link in data.get(key, []):
            url = public_link("", link.get("url"))
            if url:
                self.urls.add(url)
        return raw

    def _has_snapshot(self, tool, url):
        snap = self.snapshot
        return snap is not None and snap.tool == tool and url in {snap.requested_url, snap.source_url}

    def _load(self, tool, url, args, extract_browser):
        from data.table_extract import TableExtractError, fetch_table_document, normalize_grids

        title = ""
        if tool == "fetch_table":
            grids, final_url = fetch_table_document(url, timeout=args.get("timeout", 30))
        else:
            page = _payload(extract_browser())
            if page.get("error"):
                raise ValueError(page["error"])
            final_url = validate_public_url(page.get("url", ""))
            if self.intent == "data" and final_url != self.page_url:
                raise ValueError("目标页面已切换，请重新打开后预览")
            title = str(page.get("title") or "")[:200]
            grids = page.get("tables") or []
        tables, meta = normalize_grids(grids)
        if not tables:
            raise TableExtractError("FETCH-001", "未找到可用表格，请检查附件链接或使用浏览器读取动态表格。")
        self.urls.add(final_url)
        return _Snapshot(tool, url, final_url, datetime.now(timezone.utc).isoformat(), title, tables, meta)

    def _select(self, snap: _Snapshot, name, preview, source_name, register):
        if name and name not in snap.tables:
            raise ValueError('请选择预览中实际返回的 table_name')
        selected = {name: snap.tables[name]} if name else snap.tables
        result = {
            'ok': True, 'registered': False, 'source_url': snap.source_url,
            'requested_url': snap.requested_url, 'fetched_at': snap.fetched_at,
            'table_names': list(selected), 'dropped_tables': snap.meta['dropped'],
            'truncated': any(t['truncated'] for t in snap.meta['tables'] if t['name'] in selected),
        }
        if preview or (self.intent == 'data' and not name):
            return {**result, 'preview_only': True,
                    'message': '仅预览，未导入。核对口径后用原请求地址和准确的 table_name 导入，省略 preview_only。',
                    'tables': snap.previews(selected)}
        key = (snap.source_url, tuple(selected))
        if key in self.imported:
            return {**result, **self.imported[key], 'registered': True, 'reused': True}
        previews = snap.previews(selected)
        info = register(selected, source_name or snap.title or snap.source_url, snap.source_url, snap.fetched_at)
        self.imported[key] = {**info, 'fetched_at': snap.fetched_at}
        message = '已接入当前会话，请继续 get_schema 和 query_data。'
        if snap.source_url.startswith('mcp://'):
            message = ('已注册为当前会话的补充表。请直接用返回的完整表名和原始列进行关联。'
                       '整理字段请用 SELECT 别名或 CTE，不要为同一批数据再建一张副本。')
        return {**result, 'registered': True, 'message': message,
                'source_id': info['source_id'], 'source_name': info['source_name'],
                'tables': previews, 'schema': info['schema']}

    def offer_mcp(self, handle, fetched_at, title, grids):
        """An MCP response may create a preview, never a session source by itself."""
        from data.table_extract import normalize_grids

        tables, meta = normalize_grids(grids)
        if not tables or self.intent != 'data':
            raise ValueError('未获得可用的结构化数据')
        snap = _Snapshot('fetch_table', handle, handle, fetched_at, title, tables, meta)
        preview = self._select(snap, '', True, '', None)
        self.mcp_previews.pop(handle, None)
        self.mcp_previews[handle] = snap
        if len(self.mcp_previews) > self.MAX_MCP_PREVIEWS:
            del self.mcp_previews[next(iter(self.mcp_previews))]
        return preview

    def execute(self, tool: str, args: dict, *, extract_browser, register) -> dict:
        from data.table_extract import TableExtractError

        try:
            if self.intent in {'offline', 'read'}:
                raise ValueError('本轮不允许导入外部表格')
            raw_url = str(args.get('url') or '')
            name = str(args.get('table_name') or '').strip()
            preview = args.get('preview_only', False)
            if not isinstance(preview, bool):
                raise ValueError('preview_only 必须是布尔值')
            if tool == 'fetch_table' and raw_url.startswith('mcp://'):
                if self.intent != 'data':
                    raise ValueError('本轮未启用 MCP 数据采集')
                if 'evidence_rows' in args:
                    from data.mcp_extract import quoted_grid
                    if not self.mcp_text or self.mcp_text[0] != raw_url:
                        raise ValueError('找不到本轮来源原文')
                    handle, fetched, title, text = self.mcp_text
                    return self.offer_mcp(handle, fetched, title, quoted_grid(text, args['evidence_rows']))
                snap = self.mcp_previews.get(raw_url)
                if snap is None:
                    raise ValueError('本轮没有此 MCP 预览或已过期，请使用本轮仍有效的原始 source 句柄')
            else:
                if 'evidence_rows' in args:
                    raise ValueError('原文摘录仅支持本轮 MCP 原文')
                self.before(tool, args)
                url = public_link('', raw_url) if tool == 'fetch_table' else self.page_url
                if not self._has_snapshot(tool, url):
                    if name:
                        raise ValueError('该表的预览已失效，请先用 preview_only=true 重新预览')
                    self.snapshot = self._load(tool, url, args, extract_browser)
                snap = self.snapshot
            return self._select(snap, name, preview, args.get('source_name'), register)
        except (TableExtractError, ValueError) as exc:
            return {"ok": False, "registered": False, "error_code": getattr(exc, "code", "FETCH-001"),
                    "error": str(exc), "message": str(exc)}
