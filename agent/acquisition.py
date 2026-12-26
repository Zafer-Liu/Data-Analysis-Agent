"""One turn's data acquisition order. No network IO or persistent permissions here."""
from __future__ import annotations

import re

from infrastructure.public_web import public_link
from .web_intent import WEB_TOOLS, allows_mcp, mcp_only, supplied_urls
from .mcp_discovery import search_mcp_catalog
from .mcp_flow import prerequisites


# These are routing suggestions only. They never grant execution access.
_TOPICS = (
    ('汇率', '外汇', '汇兑', 'forex', 'exchange rate', 'fx'),
    ('行情', '股价', '股票', 'stock', 'equity'),
    ('论文', '文献', '学术', 'paper', 'scholar', 'arxiv'),
    ('天气', '气温', '降水', 'weather', 'forecast'),
    ('宏观', '通胀', '经济数据', 'gdp', 'inflation', 'macro'),
)


def related_data_tools(request, catalog, grants):
    data = [item for item in catalog if grants[item['name']].role == 'data']
    matches = [item['name'] for item in search_mcp_catalog(data, request)]
    text = request.casefold()
    for item in data:
        name = item['name']
        terms = grants[name].keywords
        haystack = (name.replace('_', ' ') + ' ' + item['summary']).casefold()
        if any(term in text for term in terms):
            if name in matches:
                matches.remove(name)
            matches.insert(0, name)
        elif name not in matches and any(
            any(term in text for term in topic) and any(term in haystack for term in topic)
            for topic in _TOPICS
        ):
            matches.append(name)
    return matches[:5]


# Only contradict an explicit capability denial, not a request for missing
# business inputs or a valid answer from data already present in the session.
_TOOL_DENIAL = re.compile(
    r'(?:没有|缺少|未提供|不具备|无法使用|无法调用|未启用|无权使用|仅有|只有).{0,32}'
    r'(?:工具|联网能力|查询能力|取数能力|表结构检查|MCP|权限)|'
    r'(?:工具|联网能力|查询能力|取数能力|MCP|权限).{0,24}(?:不可用|未启用|受限|阻断|只有|不足)|'
    r'(?:不能|无法|不支持)(?:直接)?(?:联网|访问外部数据)|'
    r'\b(?:no|only|lack|cannot|can.t|unable to|do not have|don.t have)\b.{0,48}\b(?:tools?|mcp|web access|internet access)\b|'
    r'\b(?:tools?|mcp|web access)\b.{0,24}\b(?:unavailable|disabled|not available)\b', re.I,
)


class AcquisitionRoute:
    def __init__(self, request, web, *, has_sources, inspect_workspace, enabled):
        self.web = web
        self.request = request
        self.active = enabled and web.intent in {"data", "read"}
        self.use_mcp = self.active and allows_mcp(request)
        self.only_mcp = self.active and mcp_only(request)
        self.local = []
        if self.active and web.intent == "data":
            if has_sources:
                self.local.append("get_schema")
            if inspect_workspace:
                self.local.append("workspace_status")
        self.attempted = set()
        self.grants = {}
        self.preferred = []
        self.selected = []
        self.exhausted = False
        self.has_sources = has_sources
        self.mcp_available = False
        web.only_mcp = self.only_mcp
        if self.only_mcp:
            web.urls.update(url for raw in supplied_urls(request) if (url := public_link('', raw)))
        if self.active and not supplied_urls(request):
            web.observed_only = True
            web.prefer_static = not re.search(r'动态(?:表格|网页)|浏览器|javascript|rendered|browser', request, re.I)

    def bind(self, catalog, grants):
        self.grants = {item['name']: grants[item['name']] for item in catalog} if self.use_mcp else {}
        matches = related_data_tools(self.request, catalog, self.grants) if self.grants else []
        # A keyword can match just the observations tool. Rank its already
        # authorized prerequisites too, without expanding the grant set.
        self.preferred = list(dict.fromkeys(
            item for name in matches for item in (*prerequisites(self.grants[name]), name)
            if item in self.grants and self.grants[item].role == 'data'
        ))

    def select(self, discovered, failed, available):
        """Select up to five *live* tools. Discovery/recency does not authorize a call."""
        self.selected = []
        self.mcp_available = False
        if self.next_local() or not self.use_mcp or self.exhausted:
            return []
        live = {name: grant for name, grant in self.grants.items()
                if name not in failed and available.get(name) == grant}
        self.mcp_available = any(g.role != 'reader' or self.web.urls for g in live.values())
        ranked = list(dict.fromkeys([*self.preferred, *reversed(discovered)]))
        data = [n for n in ranked if n in live and live[n].role == 'data']
        search = [n for n in live if live[n].role == 'search']
        readers = [n for n in live if live[n].role == 'reader'] if self.web.urls else []
        # Try a relevant specialist before general search, and a reader only on observed links.
        untried = [n for n in data if n not in self.attempted]
        if untried:
            # Keep the catalog tool selectable when a candidate page lacks the
            # requested series. Argument deduplication and the call budget still apply.
            self.selected = (untried + [n for n in data if n in self.attempted])[:5]
        else:
            self.selected = list(dict.fromkeys([*readers[:2], *search[:2], *data, *readers, *search]))[:5]
        return self.selected

    def prepare(self, schemas, blocked, *, remaining_calls=None, batch=True):
        visible = []
        for schema in schemas:
            fn = schema['function']
            name = fn['name']
            if name in blocked:
                continue
            if name in self.selected:
                grant = self.grants[name]
                hint = f'[Approved public read: {grant.role}] '
                if remaining_calls is not None:
                    hint += f'MCP budget: {remaining_calls} requests left, including pages. '
                if batch and grant.geo and self.web.intent == 'data':
                    hint += grant.geo.hint()
                # Descriptions are turn-specific; never edit the connection's cached schema.
                schema = {**schema, 'function': {**fn, 'description': hint + fn.get('description', '')}}
            visible.append(schema)
        return visible

    def next_local(self):
        return next((name for name in self.local if name not in self.attempted), None)

    def record(self, name):
        self.attempted.add(name)

    def recovery_candidate(self, visible, successful):
        """A retry can only choose a matching, actually offered public read."""
        if (not self.use_mcp or self.web.intent != 'data' or self.exhausted or self.next_local()
                or self.web.imported or self.web.snapshot or self.web.mcp_previews or self.web.mcp_text
                or (self.has_sources and 'get_schema' not in successful)):
            return None
        inspections = {'get_schema', 'get_table_detail', 'query_knowledge', 'workspace_status', 'search_mcp_tools'}
        if self.attempted - inspections or successful - inspections:
            return None
        return next((name for name in self.selected if name in visible and name in self.preferred), None)

    def false_denial(self, text, candidate, live):
        return bool(candidate and _TOOL_DENIAL.search(text) and live.get(candidate) == self.grants[candidate])

    def needs_input(self):
        # Do not force a question when a local answer or a usable preview remains.
        if not self.active or self.web.intent != 'data' or self.next_local() or self.has_sources:
            return False
        if (self.web.snapshot or self.web.mcp_previews or self.web.imported
                or self.web.mcp_text or self.mcp_available):
            return False
        return self.only_mcp or (self.web.searches >= 3 and not self.web.urls) or (
            self.web.reads >= 8 and not self.web.page_url
        )

    def blocked(self):
        if self.next_local():
            return WEB_TOOLS | {"search_mcp_tools"}
        denied = set()
        if not self.grants or self.exhausted or not self.mcp_available:
            denied.add('search_mcp_tools')
        if self.only_mcp:
            denied.update(WEB_TOOLS - {'fetch_table'})
        if self.active:
            untried = {self.grants[name].role for name in self.selected if name not in self.attempted}
            if untried & {'data', 'search'} or self.web.searches >= 3:
                denied.add('browser_search')
            if self.web.observed_only:
                if not self.web.urls or self.web.reads >= 8:
                    denied.update({'browser_navigate', 'browse_webpage'})
                if not self.web.page_url:
                    denied.update({'browser_extract', 'browser_extract_tables'})
                if self.web.prefer_static and not self.web.static_attempts:
                    denied.add('browser_navigate')
            if 'reader' in untried:
                denied.update({'browser_navigate', 'browse_webpage'})
        return frozenset(denied)
