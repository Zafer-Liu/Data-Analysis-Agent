"""Turn-local prerequisites for the verified Data360 catalog protocol."""
from __future__ import annotations

from dataclasses import dataclass


def prerequisites(grant):
    if not grant.data360_stage:
        return ()
    prefix = grant.name.rsplit('__', 1)[0]
    catalog = prefix + '__data360_search_indicators'
    if grant.data360_stage == 'dimensions':
        return (catalog,)
    return catalog, prefix + '__data360_get_disaggregation'


def _codes(grant, args):
    if grant.geo:
        return grant.geo.codes(args)
    field = 'required_country' if grant.data360_stage == 'dimensions' else 'country_code'
    code = args.get(field)
    if (field in grant.parameters and isinstance(code, str) and len(code) == 3
            and code.isascii() and code.isalpha() and code.isupper()):
        return (code,)
    return ()


def _series(catalog, database, indicator):
    if all(isinstance(s, str) and s.strip() and len(s) <= 400 for s in (database, indicator)):
        return catalog, database, indicator
    return None


@dataclass(frozen=True)
class _Coverage:
    countries: frozenset[str]
    years: frozenset[int]
    units: frozenset[str]

    @classmethod
    def from_pages(cls, grant, args, pages):
        requested = set(_codes(grant, args))
        countries, years, units = set(), set(), set()
        for page in pages:
            rows = page.get('dimensions') if isinstance(page, dict) else None
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                field = row.get('field_name')
                values = row.get('field_value')
                if field == 'REF_AREA':
                    flags = row.get('queried')
                    if isinstance(flags, dict):
                        countries.update(c for c in requested if flags.get(c) is True)
                elif isinstance(values, list):
                    if field == 'TIME_PERIOD':
                        years.update(int(str(v)) for v in values if len(str(v)) == 4 and str(v).isdecimal())
                    elif field == 'UNIT_MEASURE':
                        units.update(u for u in values if isinstance(u, str) and u.strip())
        if countries and years and units:
            return cls(frozenset(countries), frozenset(years), frozenset(units))
        return None

    def covers(self, code, args):
        if code not in self.countries:
            return False
        unit = args.get('unit_measure')
        if unit is not None and (not isinstance(unit, str) or unit not in self.units):
            return False
        start, end = args.get('start_year'), args.get('end_year')
        if start is None and end is None:
            return True
        start = min(self.years) if start is None else start
        end = max(self.years) if end is None else end
        return (type(start) is int and type(end) is int and 0 <= end - start < len(self.years)
                and self.years.issuperset(range(start, end + 1)))


class Data360Flow:
    """Only expose later stages after the model could inspect the previous response."""
    def __init__(self, grants):
        self.grants = dict(grants)
        self.required = {name: deps for name, grant in grants.items() if (deps := prerequisites(grant))}
        self.catalogs = {deps[0] for deps in self.required.values()}
        self.indicators = set()
        self.coverage = {}
        self.pending = []

    def advance(self):
        # Never let a sibling call in the same assistant reply consume new evidence.
        for series, coverage in self.pending:
            if coverage is None:
                self.indicators.add(series)
            else:
                self.coverage.setdefault(series, []).append(coverage)
        self.pending.clear()

    def eligible(self, live):
        def ready(name):
            deps = self.required.get(name)
            if not deps:
                return True
            if any(k not in self.grants or self.grants[k].role != 'data' or live.get(k) != self.grants[k]
                   for k in (*deps, name)):
                return False
            records = self.indicators if len(deps) == 1 else self.coverage
            return any(series[0] == deps[0] for series in records)
        return {k: grant for k, grant in live.items() if ready(k)}

    def check(self, grant, args):
        deps = self.required[grant.name]
        series = _series(deps[0], args.get('database_id'), args.get('indicator_id'))
        if series not in self.indicators:
            return 'mcp_catalog_required', '先从同一服务的指标目录中核对数据库和指标编号，不可猜测。'
        if len(deps) == 2:
            codes = _codes(grant, args)
            evidence = self.coverage.get(series, ())
            # Each country needs one complete witness; do not combine the years
            # of one region with a different region's coverage.
            if not codes or not all(any(row.covers(code, args) for row in evidence) for code in codes):
                return 'mcp_dimensions_required', '先核对同一指标的地区、期间和单位。只查询已确认的覆盖范围。'
        return None

    def observe(self, grant, args, pages, *, truncated):
        if grant.name in self.catalogs:
            # A catalog may have more pages. Only the rows actually seen count.
            for page in pages:
                rows = page.get('indicators') if isinstance(page, dict) else None
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, dict):
                            key = _series(grant.name, row.get('database_id'), row.get('idno'))
                            if key:
                                self.pending.append((key, None))
        elif len(self.required.get(grant.name, ())) == 1 and not truncated:
            coverage = _Coverage.from_pages(grant, args, pages)
            if coverage:
                key = _series(self.required[grant.name][0], args.get('database_id'), args.get('indicator_id'))
                self.pending.append((key, coverage))
                return True
            return False
        return None
