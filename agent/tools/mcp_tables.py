"""Turn-local, budgeted MCP acquisition. The model never supplies transport results."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import time

from agent.execution import ExecutionStopped
from agent.mcp_access import PublicArgumentError
from agent.mcp_batch import plan_reads, region_intent
from agent.mcp_flow import Data360Flow
from infrastructure.public_web import public_link
from .web import _PageTextExtractor, candidate_links

MAX_CALLS = 6
MAX_PAGES = 3
MAX_BYTES = 3 * 1024 * 1024


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


class _NoMatches(ValueError):
    """An empty catalog search is not a broken connection or a revoked grant."""


def payload(response):
    if isinstance(response, dict):
        if response.get('isError') or response.get('error') or response.get('ok') is False:
            raise ValueError('MCP 返回错误')
        if response.get('structuredContent') is not None:
            body = response['structuredContent']
            if response.get('nextCursor') and isinstance(body, (dict, list)):
                body = dict(body) if isinstance(body, dict) else {'rows': body}
                body.setdefault('nextCursor', response['nextCursor'])
            response = body
        elif isinstance(response.get('content'), list):
            parts = [c.get('text') or c.get('uri') for c in response['content']
                     if isinstance(c, dict) and c.get('type') in {'text', 'resource_link'}]
            response = '\n'.join(p for p in parts if isinstance(p, str))
    if isinstance(response, str):
        response = response.strip()
        if response.startswith('```') and response.endswith('```'):
            response = response.partition('\n')[2][:-3].strip()
        if response.startswith(('{', '[')):
            try:
                response = json.loads(response)
            except ValueError:
                pass
    if (isinstance(response, dict) and response.get('count') == 0
            and any(response.get(k) == [] for k in ('results', 'indicators', 'items', 'rows', 'data'))
            and not response.get('isError') and response.get('success') is not False
            and response.get('ok') is not False):
        raise _NoMatches()
    if isinstance(response, dict) and (response.get('error') or response.get('ok') is False
                                      or response.get('success') is False or response.get('isError')):
        raise ValueError('该来源没有返回可用数据')
    if not response or not isinstance(response, (str, list, dict)):
        raise ValueError('该来源没有返回可用数据')
    return response


def _links(value, base=''):
    if isinstance(value, list):
        for item in value[:100]:
            yield from _links(item, base)
    elif isinstance(value, dict):
        label = str(value.get('title') or value.get('name') or '')[:140]
        for key, item in value.items():
            if isinstance(item, str) and key.lower() in {'url','href','link','uri','download_url','downloadurl','source_url'}:
                yield label or 'Source', item
            elif isinstance(item, (list, dict)) or key in {'content','text','html','markdown'}:
                yield from _links(item, base)
    elif isinstance(value, str):
        if '<a ' in value.lower():
            parser = _PageTextExtractor()
            parser.feed(value)
            yield from parser.anchors
        for match in re.finditer(r'https?://[^\s<>"\'\]\)]+', value):
            yield 'Source', match.group().rstrip('.,;。，')


def next_args(page, args, parameters):
    """Only follow declared scalar pagination fields on this very tool."""
    if not isinstance(page, dict):
        return None, False
    meta = page.get('pagination') if isinstance(page.get('pagination'), dict) else page
    for field, candidates in [('nextCursor', ('cursor',)), ('next_cursor', ('cursor',)),
                              ('next_page_token', ('page_token', 'pageToken')),
                              ('nextPageToken', ('pageToken', 'page_token')), ('next_page', ('page',))]:
        token = meta.get(field)
        if token in ('', None, False):
            continue
        param = next((n for n in candidates if n in parameters), None)
        if not param or type(token) not in (str, int) or token == args.get(param):
            return None, True
        return {**args, param: token}, False
    more = bool(meta.get('has_more') or meta.get('hasMore') or meta.get('next'))
    current, total = meta.get('page', args.get('page')), meta.get('total_pages')
    if type(current) is int and type(total) is int:
        more = current < total
    if more and type(current) is int and 'page' in parameters:
        return {**args, 'page': current + 1}, False
    return None, more


class MCPIntake:
    def __init__(self, web, manager, checkpoint, *, request='', grants=None):
        self.flow = Data360Flow(grants or {})
        self.web = web
        self.manager = manager
        self.checkpoint = checkpoint
        self.failed = set()
        self.reformulated = set()
        self.seen = set()
        self.spent = 0.0
        self.last_pages = []
        self.region_mode = region_intent(request)
        self._region_checks = set()
        self._batch_previews = {}

    @property
    def remaining_calls(self):
        return 0 if self.exhausted else MAX_CALLS - len(self.seen)

    def plan(self, parsed, grants, hooks=None):
        if not grants or len(parsed) < 2 or self.web.intent != 'data' or self.region_mode == 'separate':
            return {}
        # A hook may reject a combination even if each individual request passed.
        # Preserve original invocations whenever a pre-dispatch rule is installed.
        if hooks and getattr(hooks, 'enabled', True):
            rules = getattr(hooks, 'hooks', None)
            if rules is None or any(h.enabled and h.event == 'pre_tool_use' for h in rules):
                return {}
        return plan_reads(parsed, grants)

    @property
    def exhausted(self):
        return len(self.seen) >= MAX_CALLS or self.spent >= 60

    def live(self, grants):
        if not grants or self.exhausted:
            return {}
        try:
            return self.flow.eligible(self.manager.acquisition_grants())
        except Exception:
            return {}

    def _pages(self, grant, args):
        pages, partial, size = [], False, 0
        while args is not None:
            request = (grant.name, _json(args))
            if self.exhausted or len(pages) >= MAX_PAGES or request in self.seen:
                if pages:
                    return pages, True
                raise ValueError('重复请求或本轮 MCP 查询已达上限')
            self.checkpoint()
            self.seen.add(request)
            started = time.monotonic()
            try:
                reply = self.manager.read_public(grant, args, self.web.urls, timeout=min(20, 60 - self.spent))
            finally:
                self.spent += time.monotonic() - started
            self.checkpoint()
            size += len(_json(reply).encode('utf-8'))
            if size > MAX_BYTES:
                raise ValueError('响应过大，请请求更小范围')
            value = payload(reply)
            pages.append(value)
            if grant.role != 'data':
                break
            args, partial = next_args(value, args, grant.parameters)
        return pages, partial

    def _reuse(self, grant, previous):
        self.checkpoint()
        try:
            authorized = self.manager.acquisition_grants().get(grant.name) == grant
        except Exception:
            authorized = False
        if not authorized:
            self.failed.add(grant.name)
            return {'ok': False, 'error': 'mcp_grant_changed', 'message': 'MCP 只读授权已失效。'}, []
        # One response per tool_call_id, but only the first response carries the
        # full preview, evidence artifact and data_refs event for this shared read.
        batch = {**previous.get('batch', {}), 'attempts': 0, 'remaining_calls': self.remaining_calls}
        if not previous.get('preview_only'):
            return {**previous, 'reused': True, 'batch': batch}, []
        summary = {k: previous[k] for k in ('ok', 'preview_only', 'registered', 'source', 'table_names',
                   'truncated', 'evidence_id') if k in previous}
        return {**summary, 'reused': True, 'batch': batch,
                'message': '复用同一批地区的联合预览，不是另一张单地区表。请按来源句柄选表一次。'}, []

    def call(self, grant, args, *, shared=None, solo=True):
        self.last_pages = []
        if grant.name in self.flow.required:
            # Visibility alone cannot enforce the chosen series or the merged
            # region filter. Verify both before any transport, cache or budget use.
            problem = self.flow.check(grant, args)
            if problem:
                return {'ok': False, 'error': problem[0], 'message': problem[1],
                        'network_calls': 0, 'retry_with_new_query': True}, []
            try:
                live = self.flow.eligible(self.manager.acquisition_grants())
            except Exception:
                live = {}
            if live.get(grant.name) != grant:
                self.failed.add(grant.name)
                return {'ok': False, 'error': 'mcp_grant_changed', 'network_calls': 0,
                        'message': '本轮取数所需的只读授权已变更。'}, []
        if shared is not None and shared.result is not None:
            return self._reuse(grant, shared.result)
        spec = grant.geo if grant.role == 'data' and self.web.intent == 'data' else None
        codes = spec.codes(args) if spec else ()
        filters = spec.key(args) if codes else None
        key = (grant, filters, frozenset(codes))
        if filters is not None and self.region_mode != 'separate':
            previous = self._batch_previews.get(key)
            if previous and previous['source'] in self.web.mcp_previews:
                return self._reuse(grant, previous)
            # A later model turn cannot be coalesced retrospectively. Give the
            # model one chance to group regions without guessing any extra codes.
            if grant.name not in self._region_checks:
                self._region_checks.add(grant.name)
                if solo and len(codes) == 1 and self.region_mode == 'multiple' and shared is None:
                    return {'ok': False, 'error': 'mcp_batch_suggested', 'retry_with_new_query': True,
                            'network_calls': 0, 'remaining_calls': self.remaining_calls,
                            'message': '尚未联网。疑似多地区请求。' + spec.hint() +
                            '仅合并指标、时间和筛选条件相同的公开地区。确需单查时可原样重试。'}, []

        before = len(self.seen)
        result, refs = self._read(grant, args)
        if result.get('ok'):
            verified = self.flow.observe(grant, args, self.last_pages, truncated=result.get('truncated'))
            if verified is False:
                result['message'] = '未核实地区、年份或单位。请核对 required_country 和指标范围，不可直接查询观测值。'
        if len(codes) > 1 or shared is not None:
            info = spec.coverage(args, codes, self.last_pages)
            info.update(logical_calls=shared.count if shared else 1, remaining_calls=self.remaining_calls,
                        attempts=len(self.seen) - before)
            result['batch'] = info
            if info.get('missing_codes') or info.get('missing_years') or result.get('truncated'):
                info['notice'] = '覆盖不足或返回被截断，不可视为完整数据。先核对缺失范围，再按需缩小查询。'
            if (filters is not None and result.get('preview_only') and not info.get('notice')
                    and info.get('coverage') != 'unverified' and self.region_mode != 'separate'):
                self._batch_previews[key] = result
        if shared is not None:
            shared.result = result
        return result, refs

    def _read(self, grant, args):
        try:
            pages, partial = self._pages(grant, args)
            raw = _json(pages)
            digest = sha256(raw.encode('utf-8')).hexdigest()
            _, server, tool = grant.name.split('__', 2)
            handle = f'mcp://{server}/{tool}/{digest[:24]}'
            fetched = datetime.now(timezone.utc).isoformat()
            base = next((v for val in args.values() for v in (val if isinstance(val, list) else [val])
                         if isinstance(v, str) and v in self.web.urls), '')
            links = candidate_links(base, _links(pages, base))
            self.web.urls.update(link['url'] for link in links)
            ref = {'type': 'MCP', 'source': handle, 'title': f'{server} / {tool}', 'fetched_at': fetched,
                   'sha256': digest, 'pages': len(pages), 'truncated': partial}
            if base:
                ref['url'] = base
            result = {'ok': True, 'provider': grant.name, 'role': grant.role, 'pages': len(pages),
                      'truncated': partial, 'source': handle, 'links': links}
            if grant.role != 'search' and self.web.intent == 'data':
                from data.mcp_extract import merge_pages
                grids = merge_pages(pages)
                if grids:
                    for grid in grids:
                        grid['truncated'] = partial
                    preview = self.web.offer_mcp(handle, fetched, ref['title'], grids)
                    self.last_pages = pages
                    ref['truncated'] = result['truncated'] = preview['truncated']
                    return {**preview, **result}, [ref]
                page = pages[0]
                if isinstance(page, dict):
                    page = next((page.get(k) for k in ('text', 'markdown', 'content')
                                 if isinstance(page.get(k), str)), '')
                if isinstance(page, str) and page and not public_link('', page):
                    self.web.mcp_text = (handle, fetched, ref['title'], page[:50000])
                    result['extraction'] = 'Use fetch_table with this source handle and evidence_rows of exact quotes only.'
            if not links and (grant.role == 'search' or pages[0] in ({'results': []}, {'data': []}, {'rows': []})):
                self.failed.add(grant.name)
                result['notice'] = 'No accessible links or data. Try another approved source.'
            result['content'] = pages[0] if len(raw) <= 3000 else raw[:3000]
            result['content_truncated'] = len(raw) > 3000
            self.last_pages = pages
            return result, [ref]
        except ExecutionStopped:
            raise
        except (_NoMatches, PublicArgumentError) as exc:
            invalid = isinstance(exc, PublicArgumentError)
            retry = (grant.name not in self.reformulated and not self.exhausted and
                     (invalid or any(args.get(k) for k in ('query', 'queries', 'q', 'keywords'))))
            if retry:
                self.reformulated.add(grant.name)
            else:
                self.failed.add(grant.name)
            hint = ('本地参数校验未通过。仅提供必要的公开筛选条件，省略可选对象、空值和未声明参数。'
                    if invalid else '没有匹配项。保留数据库、地区等筛选条件，只缩短主题词重查一次。勿重复原参数或猜测指标编号。')
            return {'ok': False, 'error': 'mcp_invalid_arguments' if invalid else 'mcp_no_matches',
                    'retry_with_new_query': retry,
                    'message': hint if retry else '请换用其他获准来源或说明缺口。'}, []
        except Exception as exc:
            # Never reflect provider exceptions, which can contain credentials or headers.
            self.failed.add(grant.name)
            return {'ok': False, 'error': 'mcp_read_failed', 'reason': type(exc).__name__,
                    'message': '本次只读查询不可用，请改用下一获准来源。若无来源，向用户说明缺口。'}, []
