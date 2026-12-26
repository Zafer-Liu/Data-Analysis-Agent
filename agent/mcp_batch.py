"""Bounded geographic filters for approved public reads. Never infer outbound values from text."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby
import json
import re


MAX_CODES = 16
_DATA360 = 'https://maimcpext.worldbank.org/ext/data360/mcp'
_DATA360_FIELDS = {
    'data360_get_disaggregation': ('required_country', 'dimensions'),
    'data360_get_data': ('country_code', 'observations'),
}
_ARRAY_FIELDS = {'country_codes', 'region_codes', 'countries', 'iso3_codes'}
_PAGE_FIELDS = {'page', 'offset', 'cursor', 'page_token', 'pageToken', 'next_cursor', 'nextCursor'}
_SEPARATE = re.compile(
    r'逐国|逐个(?:国家|地区)|分国(?:家)?查询|分别(?:查|获|取)|(?:国家|地区)单独|不要合并|禁止合并|'
    r'one (?:country|region) at a time|separately|do not (?:batch|combine)', re.I,
)
_MULTI = re.compile(
    r'(?:多|两|[二三四五六七八九十]|[2-9])(?:个)?(?:国|地区|经济体)|各国|(?i:\b(?:countries|economies|regions)\b)|'
    r'\b[A-Z]{3}\s*[,;、，；/]\s*[A-Z]{3}\b|'
    r'[一-鿿]国\s*[,、，和及与]\s*[一-鿿]{2}|[,、，]\s*[一-鿿]{1,4}国'
)


def region_intent(request: str) -> str:
    """A cue can only request clarification, never supply or expand a filter."""
    request = re.sub(r'(?:不要|无需|避免|禁止|不必)(?:逐国|逐个(?:国家|地区)|分别)', '', str(request or ''))
    if _SEPARATE.search(request):
        return 'separate'
    return 'multiple' if _MULTI.search(request) else ''


@dataclass(frozen=True)
class GeoFilter:
    field: str
    stage: str
    limit: int

    def hint(self):
        form = 'one array of codes' if self.stage == 'array' else 'one semicolon-separated ISO3 string'
        return (f'For the same metric, period and filters, use {self.field} as {form} '
                f'for all requested regions together (max {self.limit}). ')

    def codes(self, args):
        raw = args.get(self.field)
        if self.stage != 'array' and isinstance(raw, str):
            raw = raw.split(';')
        elif self.stage != 'array':
            return ()
        if not isinstance(raw, list) or not 1 <= len(raw) <= self.limit:
            return ()
        pattern = r'[A-Z]{2,3}' if self.stage == 'array' else r'[A-Z]{3}'
        if not all(isinstance(c, str) and re.fullmatch(pattern, c) for c in raw):
            return ()
        return tuple(dict.fromkeys(raw))

    def key(self, args):
        """An explicit page, top-N or incompatible slice is not a unionable query."""
        if not self.codes(args) or _PAGE_FIELDS.intersection(args):
            return None
        if any(k in args for k in ('top', 'top_k', 'sort', 'order_by', 'aggregate', 'group_by')):
            return None
        if 'limit' in args and self.stage != 'observations':
            return None
        other = {k: v for k, v in args.items() if k != self.field}
        try:
            return json.dumps(other, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            return None

    def coverage(self, args, codes, pages):
        """Report actual returned regions separately from requested ones, never infer from count."""
        info = {'field': self.field, 'requested_codes': list(codes)}
        if self.stage == 'array':
            # A generic input schema says nothing about the response columns.
            info['coverage'] = 'unverified'
            return info
        found = set()
        periods = {code: set() for code in codes}
        for page in pages:
            if not isinstance(page, dict):
                continue
            rows = page.get('dimensions' if self.stage == 'dimensions' else 'data')
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if self.stage == 'dimensions':
                    flags = row.get('queried')
                    if row.get('field_name') == 'REF_AREA' and isinstance(flags, dict):
                        found.update(c for c in codes if flags.get(c) is True)
                elif row.get('REF_AREA') in codes and row.get('OBS_VALUE') not in ('', None):
                    found.add(row['REF_AREA'])
                    periods[row['REF_AREA']].add(str(row.get('TIME_PERIOD', '')))
        info['observed_codes'] = [c for c in codes if c in found]
        info['missing_codes'] = [c for c in codes if c not in found]
        start, end = args.get('start_year'), args.get('end_year')
        if (self.stage == 'observations' and found and type(start) is type(end) is int
                and 0 <= end - start < 50 and all(re.fullmatch(r'[0-9]{4}', p) for ps in periods.values() for p in ps)):
            years = {str(y) for y in range(start, end + 1)}
            info['missing_years'] = {c: sorted(years - ps) for c, ps in periods.items() if ps and years - ps}
        return info

    def fits(self, args, codes):
        if len(codes) > self.limit or len({len(c) for c in codes}) != 1:
            return False
        if 'limit' not in args:
            return True
        start, end, cap = (args.get(k) for k in ('start_year', 'end_year', 'limit'))
        return (all(type(n) is int for n in (start, end, cap)) and start <= end
                and cap >= (end - start + 1) * len(codes))


def _variant(prop, kind):
    """Accept a single typed alternative, optionally nullable, not free-form descriptions."""
    if not isinstance(prop, dict):
        return None
    choices = prop.get('anyOf', prop.get('oneOf', [prop]))
    if not isinstance(choices, list) or not all(isinstance(c, dict) for c in choices):
        return None
    values = [c for c in choices if c.get('type') != 'null']
    if len(values) != 1 or values[0].get('type') != kind:
        return None
    return {**prop, **values[0]}


def data360_stage(cfg, tool) -> str:
    """A schema change can turn off batching, but must not turn off prerequisites."""
    if cfg.transport == 'sse' and (cfg.url or '').rstrip('/') == _DATA360:
        return _DATA360_FIELDS.get(tool['name'], ('', ''))[1]
    return ''


def geo_filter(cfg, tool) -> GeoFilter | None:
    """Only a verified endpoint has a string-list convention. Never guess delimiters."""
    props = (tool.get('inputSchema') or {}).get('properties', {})
    if data360_stage(cfg, tool):
        field, stage = _DATA360_FIELDS[tool['name']]
        prop = _variant(props.get(field), 'string')
        if not prop or any(k in prop for k in ('enum', 'const', 'pattern')):
            return None
        cap = prop.get('maxLength', 4 * MAX_CODES)
        if type(cap) is int and cap >= 7:
            return GeoFilter(field, stage, min(MAX_CODES, (cap + 1) // 4))
        return None
    fields = _ARRAY_FIELDS.intersection(props)
    if len(fields) != 1:
        return None
    field = fields.pop()
    prop = _variant(props[field], 'array')
    if (not prop or not _variant(prop.get('items'), 'string') or
            any(k in prop for k in ('prefixItems', 'contains', 'const', 'enum'))):
        return None
    cap = prop.get('maxItems', MAX_CODES)
    if type(cap) is int and cap > 1 and prop.get('minItems', 0) in (0, 1):
        return GeoFilter(field, 'array', min(MAX_CODES, cap))
    return None


@dataclass
class SharedRead:
    args: dict
    count: int
    result: dict | None = None


def plan_reads(calls, grants):
    """Group adjacent approved calls only. Keep every original call ID and execution order."""
    def key(item):
        _, (_, name, args) = item
        grant = grants.get(name)
        if grant and grant.role == 'data' and grant.geo:
            filters = grant.geo.key(args)
            if filters is not None:
                return name, filters
        return None

    plan = {}
    for group_key, group in groupby(enumerate(calls), key=key):
        if group_key is None:
            continue
        spec = grants[group_key[0]].geo
        # Split only BETWEEN logical calls: never fragment an individual filter
        # or raise a model-supplied limit to accommodate a larger union.
        members = list(group)
        start = 0
        while start < len(members):
            args = members[start][1][2]
            codes = list(spec.codes(args))
            end = start + 1
            while end < len(members):
                union = list(dict.fromkeys([*codes, *spec.codes(members[end][1][2])]))
                if not spec.fits(args, union):
                    break
                codes = union
                end += 1
            if end - start > 1:
                value = codes if spec.stage == 'array' else ';'.join(codes)
                shared = SharedRead({**args, spec.field: value}, end - start)
                for index, _ in members[start:end]:
                    plan[index] = shared
            start = end
    return plan
