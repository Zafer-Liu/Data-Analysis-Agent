"""Opt-in review of per-entity snapshots. Never pick a timestamp or rewrite SQL."""
from __future__ import annotations

from collections import deque
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

from .candidate_contract import REPAIR_PREFIX
from .metric_binding import _MAX_SCOPES, _conjuncts, _projected, _source, _unwrap
from .query_diagnostics import _MAX_SQL_CHARS, _parse_query_statement
from .sql_layout import matches_sql_layout
from .time_predicate_review import _key


_ENTITY = re.compile(
    r"\b(?:each|every|per)\s+[\w-]+|"
    r"\b(?!(?:as|is|was|has|does|this|his|thus)\b)(?:[\w-]+s|people)\s+(?:whose|who|with|having)\b|"
    r"每(?:个|名|位|家|台|笔|条)?[一-鿿]|各(?:个|名|位|家|台)?[一-鿿]", re.I,
)
_LATEST = r"(?:latest|most recent|last)"
_RECORD = re.compile(
    rf"\b{_LATEST} (?:[\w-]+ ){{0,2}}(?:records?|rows?|visits?|observations?|entries|ratings?|status|state|grades?|updates?)\b|"
    r"(?:最新|最后|最近)(?:的|一次|一条|一笔|一份|一项|一版|那次){0,2}.{0,6}(?:记录|状态|评级|评分|就诊|随访|快照|余额)", re.I,
)
_VALID_FIRST = re.compile(
    rf"\b{_LATEST} (?:valid|available|eligible|qualifying|non[- ]?(?:null|empty|missing)|approved|successful|completed|failed)\b|"
    rf"\b{_LATEST} (?:record|row|visit) (?:with (?:a )?(?:valid|non[- ]?null)|that (?:qualifies|meets))\b|"
    r"(?:最新|最后|最近)(?:的|一次|一条){0,2}(?:有效|非空|有值|符合条件|合格|已通过|成功)(?:的)?"
    r"(?:一条|一次|记录|值|观测|测量|结果|报告|数据)", re.I,
)
_SHARED = re.compile(
    r"```|\b(?:example|same (?:day|date|time)|common (?:date|snapshot)|global (?:latest|snapshot)|"
    r"exactly on|latest (?:batch|reporting date)|most recent (?:batch|reporting date))\b|"
    r"示例|同一(?:天|日|时点|批次)|统一快照|全表最新|恰好在", re.I,
)
_AS_OF = re.compile(r"\b(?:as of|as at)\b|截至|截止到|截止至", re.I)
_STATE = re.compile(
    r"\b(?:rating|grade|score|balance|status|state|level|value|price|reading)\b|"
    r"状态|评级|评分|分数|金额|余额|等级|价格|读数|数值", re.I,
)
_TIME = re.compile(r"(?:^|_)(?:date|time|timestamp|datetime|ts|as_of|\w+_at)$|(?:日期|时间|时刻)$", re.I)
_IDENTIFIER = re.compile(r"(?:^|_)(?:id|key|code)$|(?:编号|编码|标识)$", re.I)
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?")


def latest_record_intent(request: str) -> str | None:
    """A latest measurement is not necessarily a measurement at the latest visit."""
    if not request or len(request) > 10_000:
        return None
    text = ' '.join(request.split())
    if (_SHARED.search(text) or not _ENTITY.search(text)
            or re.search(r'\b(?:last|latest|most recent) (?:\d+|two|three|few)\b|最近[两二三四五六七八九十\d]+[条次]', text, re.I)):
        return None
    if _VALID_FIRST.search(text):
        return 'qualified_first'
    # The cutoff must qualify a state, not e.g. an age in one sentence and
    # an unrelated score in another. Keep commas and dotted dates together.
    for clause in re.split(r'[;!?。！？；]|\.(?=\s|$)', text):
        if _AS_OF.search(clause) and (_STATE.search(clause) or _RECORD.search(clause)):
            return 'as_of'
    if _RECORD.search(text):
        return 'latest'
    return None


_GUIDANCE = (
    'For each entity, apply the requested time cutoff before choosing its latest record. '
    'Use that record to test the requested state, even if a value is missing or fails the test; '
    'do not silently fall back to an earlier qualifying record. Keep independent population filters. '
    'Respect timestamp precision and the requested tie policy; do not invent a tie-breaker.'
)
_ISSUES = {
    'state_filtered_before_latest': (
        'A state field is filtered before the per-entity descending time rank. '
        'This can substitute an older state for a newer one.'
    ),
    'shared_max_for_entity_snapshot': (
        'One uncorrelated maximum timestamp is applied to all entities. '
        'Entities whose last update was earlier may be omitted.'
    ),
    'fixed_time_for_entity_snapshot': (
        'Equality to a single date is not an as-of lookup unless a complete common snapshot is established.'
    ),
}


def _terms(select):
    where = select.args.get('where')
    return list(_conjuncts(where.this)) if where else []


def _column(node):
    node = _unwrap(node)
    while isinstance(node, (exp.Cast, exp.Trim, exp.Lower, exp.Upper)):
        node = _unwrap(node.this)
    return node if isinstance(node, exp.Column) and not node.is_star else None


def _filter_column(term):
    """Only literal state tests, not joins, date arithmetic, OR branches or subqueries."""
    if isinstance(term, exp.Not):
        term = _unwrap(term.this)
    if isinstance(term, exp.Is) and isinstance(term.expression, exp.Null):
        return _column(term.this)
    if isinstance(term, exp.In) and term.expressions and all(isinstance(x, exp.Literal) for x in term.expressions):
        return _column(term.this)
    if isinstance(term, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        if isinstance(term.expression, exp.Literal):
            return _column(term.this)
        if isinstance(term.this, exp.Literal):
            return _column(term.expression)
    return None


def _top_column(term):
    if isinstance(term, exp.EQ):
        for column, value in ((term.this, term.expression), (term.expression, term.this)):
            if isinstance(column, exp.Column) and value == exp.Literal.number(1):
                return column
    return None


def _named(key, request_fields: str) -> bool:
    name = key[1].replace('_', ' ')
    if not name or not name.strip():
        return False
    if not name.isascii():
        return name in request_fields
    return bool(re.search(r'\b' + re.escape(name) + r'\b', request_fields))


def _prefiltered_state(outer: Scope, terms, request_fields: str) -> bool:
    for term in terms:
        top = _top_column(term)
        if top is None or not isinstance(ranked := _source(outer, top), Scope):
            continue
        window = _unwrap(_projected(ranked, top.name))
        if not isinstance(window, exp.Window) or not isinstance(window.this, (exp.RowNumber, exp.Rank, exp.DenseRank)):
            continue
        select = ranked.expression
        if len(ranked.selected_sources) != 1 or any(select.args.get(k) for k in ('group', 'having', 'offset', 'limit')):
            continue
        partition = window.args.get('partition_by') or []
        order = window.args.get('order')
        if not partition or not order or not order.expressions or not order.expressions[0].args.get('desc'):
            continue
        clock = _key(ranked, order.expressions[0].this)
        groups = {_key(ranked, p) for p in partition}
        if not clock or not _TIME.search(clock[1]) or None in groups or clock in groups:
            continue
        # Require the same attribute on both sides of the rank, or a state
        # attribute explicitly named in the question. A scope key is not a state.
        tested = set()
        for check in terms:
            col = _filter_column(check)
            if col is not None and col.table == top.table and _source(outer, col) is ranked:
                tested.add(_key(ranked, _column(_projected(ranked, col.name))))
        for predicate in _terms(select):
            field = _key(ranked, _filter_column(predicate))
            if not field or field in groups or field == clock or _TIME.search(field[1]) or _IDENTIFIER.search(field[1]):
                continue
            name = field[1].replace('_', ' ')
            if field in tested or (_STATE.search(name) and _named(field, request_fields)):
                return True
    return False


def _global_max(scope: Scope, value, clock) -> bool:
    if not isinstance(value, exp.Subquery):
        return False
    sub = next((s for s in scope.subquery_scopes if s.expression is value.this), None)
    query = value.this
    if (not sub or not isinstance(query, exp.Select) or len(query.expressions) != 1
            or len(sub.selected_sources) != 1 or any(query.args.get(k) for k in ('group', 'having', 'qualify', 'limit', 'offset'))):
        return False
    maximum = _unwrap(query.expressions[0])
    if not isinstance(maximum, exp.Max) or _key(sub, maximum.this) != clock:
        return False
    # A correlated equality on an entity key changes MAX to per-entity. Only
    # accept an unfiltered maximum or simple upper bounds on this same clock.
    return all(isinstance(t, (exp.LT, exp.LTE)) and _key(sub, t.this) == clock
               and isinstance(t.expression, exp.Literal) for t in _terms(query))


def _shared_timestamp(scope: Scope, terms, request_fields: str) -> str | None:
    select = scope.expression
    if len(scope.selected_sources) != 1 or any(select.args.get(k) for k in ('group', 'having', 'qualify', 'limit', 'offset')):
        return None
    if not any((key := _key(scope, _unwrap(e))) and _IDENTIFIER.search(key[1]) for e in select.expressions):
        return None
    for term in terms:
        if not isinstance(term, exp.EQ):
            continue
        for col, value in ((term.this, term.expression), (term.expression, term.this)):
            clock = _key(scope, col)
            if not clock or not _TIME.search(clock[1]):
                continue
            filters = [_key(scope, _filter_column(t)) for t in terms if t is not term]
            if any(not key or _IDENTIFIER.search(key[1]) for key in filters):
                continue
            fields = filters + [_key(scope, _unwrap(e)) for e in select.expressions]
            if not any(k and k != clock and not _IDENTIFIER.search(k[1]) and _named(k, request_fields)
                       for k in fields):
                continue
            if _global_max(scope, value, clock):
                return 'shared_max_for_entity_snapshot'
            if isinstance(value, exp.Literal) and value.is_string and _ISO_DATE.fullmatch(value.this):
                return 'fixed_time_for_entity_snapshot'
    return None


def _inspect(statement, intent, request_fields):
    if (not isinstance(statement, exp.Select) or statement.find(exp.Parameter, exp.Placeholder)
            or any(w.args.get('recursive') for w in statement.find_all(exp.With))):
        return None
    root = build_scope(statement)
    # Walk only contributing FROM/JOIN sources. Unused CTEs and unrelated
    # UNION branches must neither trigger a review nor consume its scope budget.
    pending = [root] if root else []
    visited = set()
    while pending:
        scope = pending.pop()
        if id(scope) in visited or not isinstance(scope.expression, exp.Select):
            continue
        visited.add(id(scope))
        if len(visited) > _MAX_SCOPES:
            return None
        terms = _terms(scope.expression)
        if _prefiltered_state(scope, terms, request_fields):
            return 'state_filtered_before_latest'
        status = _shared_timestamp(scope, terms, request_fields)
        if status and (intent == 'as_of' or status == 'shared_max_for_entity_snapshot'):
            return status
        pending.extend(src for _, src in scope.selected_sources.values() if isinstance(src, Scope))
    return None


class LatestRecordReview:
    """Bounded turn-local observations; no result rows or schema samples are retained."""

    def __init__(self, source, request: str, intent: str):
        self.source = source
        self.dialect = getattr(source, 'query_dialect', 'duckdb')
        self.intent = intent
        self._fields = ' '.join(request.casefold().replace('_', ' ').split())
        self._reads = deque(maxlen=64)

    def guidance(self) -> str:
        if self.intent == 'qualified_first':
            return ('When the request explicitly asks for the latest valid or qualifying record, '
                    'apply that validity rule and cutoff before selecting the latest record per entity. '
                    'Do not assume unrelated fields must be non-null.')
        return _GUIDANCE

    def observe(self, source, sql: str) -> str | None:
        if (self.intent == 'qualified_first' or source is not self.source or self.dialect not in {'sqlite', 'duckdb'}
                or getattr(source, 'query_dialect', 'duckdb') != self.dialect or not sql or len(sql) > _MAX_SQL_CHARS):
            return None
        text = sql.strip().removesuffix(';').strip()
        try:
            status = _inspect(_parse_query_statement(text, self.dialect), self.intent, self._fields)
        except (SqlglotError, RecursionError, ValueError, TypeError):
            status = None
        self._reads.append((text, status))
        return status

    def review(self, source, sql: str) -> str | None:
        if (source is not self.source or getattr(source, 'query_dialect', 'duckdb') != self.dialect
                or not self._reads or not sql or len(sql) > _MAX_SQL_CHARS):
            return None
        text = sql.strip().removesuffix(';').strip()
        parsed = _parse_query_statement(text, self.dialect)
        if not isinstance(parsed, exp.Select) or text.endswith(';'):
            return None
        for executed, status in reversed(self._reads):
            if matches_sql_layout(executed, text, parsed, self.dialect, token_spacing=True):
                return status
        return None


def latest_record_feedback(status: str) -> str:
    return (REPAIR_PREFIX + ' ' + _ISSUES[status] + ' ' + _GUIDANCE
            + ' If the original request explicitly uses a shared snapshot or latest qualifying record, keep it. '
              'Execute any revised SQL before submitting.')
