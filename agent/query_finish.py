"""Turn-local reminders about the remaining SQL work. Never select or execute an answer."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from hashlib import sha256
import re

from .query_diagnostics import _parse_query_statement


# These are advisory thresholds, not a change to the loop or query limits.
_RESERVE_ROUNDS = 4
_RESERVE_SECONDS = 45
_CLAIM = re.compile(r'ec_[a-f0-9]{32}')
_CATALOG = re.compile(r'^(sqlite_|pragma_|duckdb_|information_schema$|pg_catalog$)', re.I)


@dataclass(frozen=True)
class _Read:
    claim: str
    digest: str
    rows: int
    columns: int
    report: bytes
    groups: bytes | None
    rounded: bytes | None
    can_page: bool
    execution: int | None
    page_outline: bytes | None
    count_only: bool


def _fingerprint(tree):
    # A shortlist for an advisory reminder only. Preserve predicates, literals
    # and source definitions. Never keep the query itself in the guide.
    return sha256(tree.sql().encode('utf-8')).digest()


def _report_key(select):
    """A rank page can wrap the report in a CTE and rename its projections."""
    report = select.copy()
    report.set('order', None)
    report.set('expressions', [e.unalias() for e in report.expressions])
    return _fingerprint(report)


def _page_outline(select):
    """Advisory only: same ordered list, not necessarily the same population.

    Compare consecutive pages with the *full* predicate via _page(). This
    weaker outline may point to an earlier read to inspect, never to bind.
    """
    from sqlglot import exp

    if (not select.args.get('order') or not isinstance(select.args['from_'].this, exp.Table)
            or any(select.args.get(k) for k in ('with_', 'joins', 'group', 'having', 'qualify'))):
        return None
    outline = select.copy()
    outline.set('where', None)
    return _fingerprint(outline)


def _metric_key(select, *, formatted):
    """Only compare ROUND(x, d) with printf('%.df', x) on the same input."""
    from sqlglot import exp

    if len(select.expressions) != 1:
        return None
    expression = select.expressions[0].unalias()
    if formatted:
        if not (isinstance(expression, exp.Anonymous) and expression.name.lower() == 'printf'
                and len(expression.expressions) == 2):
            return None
        fmt, value = expression.expressions
        digits = re.fullmatch(r'%\.(\d{1,2})f', fmt.this) if fmt.is_string else None
        if not digits:
            return None
        metric = select.copy()
        metric.set('expressions', [exp.Round(this=value.copy(), decimals=exp.Literal.number(digits[1]))])
    elif isinstance(expression, exp.Round):
        metric = select.copy()
        metric.set('expressions', [expression.copy()])
    else:
        return None
    return _fingerprint(metric)


def _integer(node):
    from sqlglot import exp

    return isinstance(node, exp.Literal) and node.is_int and len(node.this) <= 12


def _page(select):
    """Identify ordered OFFSET pages or ranges of an explicitly ranked CTE.

    Ignore only the outer page bounds. This key is never an execution proof.
    """
    from sqlglot import exp

    if not select.args.get('order'):
        return None
    limit, offset = select.args.get('limit'), select.args.get('offset')
    if limit and _integer(limit.expression) and (not offset or _integer(offset.expression)):
        size = int(limit.expression.this)
        start = int(offset.expression.this) if offset else 0
        if size:
            select.set('offset', None)
            select.set('limit', None)
            return _fingerprint(select), start, start + size - 1, _report_key(select)
    where = select.args.get('where')
    if not where or limit or offset or select.args.get('joins'):
        return None
    bounds = where.this
    if not isinstance(bounds, exp.Between) or not isinstance(bounds.this, exp.Column):
        return None
    lo, hi = bounds.args.get('low'), bounds.args.get('high')
    if not (_integer(lo) and _integer(hi) and 0 < int(lo.this) <= int(hi.this)):
        return None
    table = select.args['from_'].this
    if not isinstance(table, exp.Table) or table.db or table.catalog:
        return None
    if bounds.this.table and bounds.this.table != table.alias_or_name:
        return None
    if not select.ctes or select.args['with_'].args.get('recursive'):
        return None
    cte = select.ctes[-1]
    if (cte.alias != table.name or cte.alias_column_names or not isinstance(cte.this, exp.Select)
            or cte.this.args.get('with_') or cte.this.args.get('limit') or cte.this.args.get('offset')):
        return None
    named = [e for e in cte.this.expressions if e.alias == bounds.this.name]
    if len(named) != 1 or not isinstance(named[0].this, exp.Window) or not isinstance(
        named[0].this.this, (exp.Rank, exp.DenseRank, exp.RowNumber)
    ):
        return None
    select.set('where', None)
    report = cte.this.copy()
    if len(select.ctes) > 1:
        report.set('with_', exp.With(expressions=[e.copy() for e in select.ctes[:-1]]))
    return _fingerprint(select), int(lo.this), int(hi.this), _report_key(report)


def ordered_page_family(sql: str, dialect: str) -> bytes | None:
    """Only for eviction within the same page family, never for execution binding."""
    from sqlglot import exp

    if not re.search(r'\b(?:offset|between)\b', sql, re.I):
        return None
    statement = _parse_query_statement(sql, dialect)
    if not isinstance(statement, exp.Select) or not statement.args.get('from_'):
        return None
    if statement.args.get('limit') and not statement.args.get('offset'):
        return None  # A standalone top-N is not a disposable page.
    page = _page(statement)
    return page[0] if page else None


class QueryFinishGuide:
    """A few pointers to prior observations, not SQL, data, permissions or correctness labels."""

    def __init__(self, source, session_id, workspace_id, request):
        text = request[:10000] if len(request) <= 10000 else ''
        self._all_groups = bool(re.search(r'\b(?:for each|for every)\b|每[个种位]|各[项类]', text, re.I)
                                and not re.search(r'\b(?:top|most|least|highest|lowest|maximum|minimum)\b|最[高低多少大]|前\s*\d+', text, re.I))
        self._rounding = bool(re.search(r'\b(?:rounded|round|decimal places?)\b|保留.{0,6}小数|四舍五入', text, re.I)
                              and not re.search(r'\b(?:text|string|printf|format(?:ted)?)\b|文本|字符串|格式化', text, re.I))
        self._single_count = bool(
            re.search(r'\b(?:how many|count|number of)\b|多少|计数|数量', text, re.I)
            and re.search(r'\b(?:one|single) (?:whole )?(?:number|integer|count)\b|(?:只|仅).{0,8}(?:一个|单个)(?:数字|整数|数量)', text, re.I)
            and not re.search(r'\b(?:per|each|every|separately|breakdown|not (?:a )?single)\b|每[个种位]|分别|分组', text, re.I)
        )
        self._pages_requested = bool(re.search(
            r'\b(?:pages?|paging|paginate[ds]?|pagination|offsets?|batches)\b|分页|分批|逐页|第\s*\d+\s*页', text, re.I,
        ))
        self._page_streak = 0
        self.source = source
        self.dialect = getattr(source, 'query_dialect', 'duckdb')
        self.session = session_id
        self.workspace = workspace_id or ''
        self.reads = deque(maxlen=8)
        self.report_numbers: tuple[int, ...] = ()
        self._previous_page = None
        self._pending = None
        self._sent = set()

    def _in_scope(self, ref):
        return (self.session and isinstance(ref, dict) and ref.get('type') == 'evidence_claim'
                and ref.get('session_id') == self.session
                and (ref.get('workspace_id') or '') == self.workspace
                and _CLAIM.fullmatch(str(ref.get('claim_id') or '')))

    def observe(self, sql, shape, artifacts):
        """Called only after a successful, unchanged, single-source read and tool envelope."""
        from sqlglot import exp
        from data.sources.base import MAX_DISPLAY_COLUMNS, MAX_DISPLAY_ROWS

        prev, self._previous_page = self._previous_page, None
        self._pending = None  # A later read in a batch may have resolved the contrast.
        if not shape.get('rows_returned') or not shape.get('column_count'):
            return
        sql_hash = sha256(sql.encode('utf-8')).hexdigest()
        ref = next((a for a in artifacts if self._in_scope(a) and a.get('sql_hash') == sql_hash
                    and a.get('sha256')), None)
        if not ref:
            return
        select = _parse_query_statement(sql, self.dialect)
        if not isinstance(select, exp.Select) or not select.args.get('from_') or select.find(
            exp.DML, exp.DDL, exp.Into, exp.Command, exp.Parameter, exp.Placeholder
        ):
            return
        aliases = {cte.alias.casefold() for cte in select.find_all(exp.CTE)}
        tables = set()
        for table in select.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier) or any(_CATALOG.match(p.name) for p in table.parts):
                return
            if table.db or table.name.casefold() not in aliases:
                tables.add('.'.join(p.name.casefold() for p in table.parts))
        if not tables:
            return
        rows, width = shape['rows_returned'], shape['column_count']
        offset_page = select.args.get('limit') is not None
        page = _page(select)
        if page:
            if self._pages_requested:
                return
            self._previous_page = page
            key, start, end, report = page
            contiguous = prev and prev[0] == key and start == prev[2] + 1
            self._page_streak = self._page_streak + 1 if contiguous else 1
            if prev and prev[0] == key and (prev[2] < start or end < prev[1]):
                prior = next((r for r in reversed(self.reads)
                              if r.report == report and r.can_page and r.rows > rows), None)
                if prior:
                    self._pending = ('pages', prior)
                elif offset_page and self._page_streak >= 3 and (outline := _page_outline(select)):
                    # A burst of adjacent slices of one query is visible even if
                    # the earlier unpaged report chose its filter differently.
                    prior = next((r for r in reversed(self.reads)
                                  if r.page_outline == outline and r.can_page and r.rows > end), None)
                    if prior:
                        self._pending = ('page_burst', prior)
            return
        if select.args.get('limit') or select.args.get('offset'):
            return

        groups = rounded = None
        if self._all_groups and select.args.get('group'):
            # A post-aggregation filter can drop whole groups. Match the group
            # expressions, output, source tables and predicates, not just width.
            having = select.args.get('having')
            base = select.copy()
            base.set('having', None)
            key = (sorted(tables), [e.sql() for e in base.expressions], base.args['group'].sql(),
                   [e.sql() for e in base.find_all(exp.Where, exp.Join)])
            signature = sha256(repr(key).encode('utf-8')).digest()
            if not having:
                groups = signature
            elif having.find(exp.Subquery) and having.find(exp.Max, exp.Min):
                prior = next((r for r in reversed(self.reads) if r.groups == signature
                              and r.columns == width and r.rows > rows), None)
                if prior:
                    self._pending = ('groups', prior)
        if self._rounding and rows == width == 1 and shape.get('columns'):
            kind = shape['columns'][0].get('kind')
            if kind in ('number', 'integer'):
                rounded = _metric_key(select, formatted=False)
            elif kind in ('text', 'object'):
                key = _metric_key(select, formatted=True)
                prior = key and next((r for r in reversed(self.reads) if r.rounded == key), None)
                if prior:
                    self._pending = ('format', prior)
        can_page = (rows <= MAX_DISPLAY_ROWS and width <= MAX_DISPLAY_COLUMNS
                    and not shape.get('source_preview_limited'))
        count_only = (self._single_count and rows == 1 and not select.args.get('group')
                      and width == len(select.expressions)
                      and all(isinstance(e.unalias(), exp.Count) for e in select.expressions))
        self.reads.append(_Read(ref['claim_id'], ref['sha256'], rows, width, _report_key(select),
                                groups, rounded, can_page, shape.get('execution_number'),
                                _page_outline(select) if rows > 1 and can_page else None, count_only))

    def hint(self, *, rounds, seconds, grants, can_read):
        """One comparison, one budget reminder and at most one last-call reminder per turn."""
        if not self.reads or rounds < 1 or seconds <= 0:
            return None
        pending, self._pending = self._pending, None
        urgent = rounds <= _RESERVE_ROUNDS or seconds <= _RESERVE_SECONDS
        if not urgent and not pending:
            return None
        allowed = {a['claim_id']: a['sha256'] for a in grants if self._in_scope(a) and a.get('sha256')}
        available = [r for r in reversed(self.reads) if allowed.get(r.claim) == r.digest]
        if not available:
            return None
        # A multi-count probe is not an executed one-column answer. Spend the
        # existing comparison slot while there is still time for a real query.
        count = next((r for r in available if r.count_only), None)
        probe = count if count and count.columns > 1 else None
        if rounds == 2 and probe and not pending:
            pending = ('prepare', probe)
        if rounds == 1:
            key = 'last'
        elif urgent and 'budget' not in self._sent:
            key = 'budget'
        elif pending:
            key = 'compare'
        else:
            return None
        if key in self._sent:
            return None
        compare = pending and pending[1] in available and 'compare' not in self._sent
        if key == 'compare' and not compare:
            return None
        parts = [f'[QUERY FINISH] At most {rounds} model turn(s) including this one; about {int(seconds)}s left.']
        # Two consecutive scalar checks should not displace a recent report.
        # No preference is used to select, execute, or validate a final answer.
        refs = available[:2]
        if len(refs) == 2 and refs[0].rows == refs[1].rows == 1:
            refs[1] = next((r for r in available if r.rows > 1), refs[1])
        if probe and key == 'budget' and probe not in refs:
            refs = [probe, available[0]]
        reason = key
        if compare:
            reason, prior = pending
            refs = [prior] if reason in {'pages', 'page_burst', 'prepare'} else [prior, available[0]]
            parts.append({
                'pages': 'Repeated page queries detected. Check whether a prior result already covers the requested rows.',
                'page_burst': 'Several consecutive pages of one query. Avoid another batch just to inspect rows. '
                              'The earlier list may have DIFFERENT filters. Verify its scope; never treat a page as the full result.',
                'prepare': 'Only one number was requested. A multi-count probe is not a single-count submission. '
                           'Check the requested counting unit; keep only the requested measure, not diagnostic columns.',
                'groups': 'Fewer groups after an extreme-value filter. Check whether the request wants every group or only the extremes.',
                'format': 'A numeric result may now be formatted text. Check the requested output type.',
            }[reason])
            self._sent.add('compare')
        if can_read:
            parts.append('Earlier reads (returned rows x columns, not proof of correctness or coverage): ' +
                         '; '.join(f'{r.claim} {r.rows}x{r.columns}' for r in refs) + '.')
        if rounds == 1:
            parts.append('No later turn for delivery. Answer now from sufficient verified evidence or state what is missing. '
                         'Never present a new projection as an executed query. Do not guess.')
        elif rounds == 2:
            parts.append('Last opportunity to execute a change and still submit. If the exact answer query has already '
                         'succeeded, finish explicitly with it. Otherwise run the complete answer query via query_data '
                         'now, not another probe or page; reserve the next turn for explicit delivery. Do not guess.')
        else:
            if can_read:
                parts.append('Use read_tool_result (section sql or result) for stored pages. Check for truncation before relying on them.')
            parts.append('If a successful query already satisfies the request, finish explicitly with it. '
                         'Otherwise run only necessary checks, execute any corrected SQL and leave a turn to answer. Never guess.')
        self._sent.add(key)
        self.report_numbers = tuple(
            r.execution for r in refs if can_read and r.can_page and r.rows > 1
            and type(r.execution) is int and r.execution > 0
        )
        return ' '.join(parts), {'reason': reason, 'rounds_left': rounds, 'seconds_left': int(seconds),
                                 'references': len(refs) if can_read else 0}
