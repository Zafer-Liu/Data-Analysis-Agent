"""Advisory temporal checks on the WHERE of an executed read, not a SQL rewriter."""
from __future__ import annotations

from dataclasses import dataclass
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .metric_binding import _MAX_SCOPES, _conjuncts, _name, _source, _unwrap


_PERIOD = r"([1-9][0-9]{0,4})\s*(days?|weeks?|months?|years?)\b"
_LOOKBACK = re.compile(r"\b(?:last|past|previous)\s+" + _PERIOD, re.I)
_CN_LOOKBACK = re.compile(r"(?:过去|最近|近)\s*([1-9][0-9]{0,4})\s*个?\s*([天日周月年])")
_UNITS = {"天": "day", "日": "day", "周": "week", "月": "month", "年": "year"}
_ELAPSED = re.compile(
    r"\b(?:elapsed|since\s+(?:the\s+)?(?:last|previous)|overdue|due\s+for)\b|距上次|自上次|距上一次|已过|逾期", re.I,
)
_TRIGGER = re.compile(r"\btriggers?\b|触发", re.I)
_NEEDED = re.compile(r"\b(?:needs?|requires?)\s+([a-z]{3,32})\b", re.I)
_PLAN = re.compile(r"\b(?:planned|scheduled)\b|计划|预定|排期", re.I)
_INTERVAL = re.compile(r"\b(?:cycle|interval|period|frequency|cadence)\b|间隔|周期|频次", re.I)
_DATE = re.compile(r"\b(?:date|timestamp|datetime|time)\b|时间|日期", re.I)
_LAST = re.compile(r"\b(?:last|previous)\b|上次|最近一次", re.I)
_Key = tuple[str, str]
_Period = tuple[int, str]


@dataclass(frozen=True)
class TimeEvidence:
    lookback: _Period | None
    planned: frozenset[_Key]
    previous: frozenset[_Key]

    def guidance(self) -> str:
        # Keep all schema and request text out of system instructions.
        notes = []
        if self.lookback:
            notes.append(
                "For a lookback, bound the same event field at both ends using one justified cutoff. "
                "lookback_upper_bound_not_observed: check for records beyond that cutoff, preserving date/time "
                "precision and the requested inclusivity. lookback_self_max_cutoff: the event's own maximum "
                "already bounds it; verify whether that date is intended. Do not assume MAX means today."
            )
        if self.planned or self.previous:
            notes.append(
                "scheduled_interval_threshold_observed: a planned interval is not elapsed time. For a time-since "
                "trigger compare the last actual event with the appropriate as-of date; keep independent triggers. "
                "elapsed_reference_order_unverified: check chronology before subtraction. A missing or later event "
                "does not establish elapsed time. Use applicable history or report unknown, not ABS or zero."
            )
        return " ".join(notes) + " Clarify an ambiguous reference date rather than choosing one to fit the result."


def time_predicate_evidence(request: str, schema: str | None) -> TimeEvidence | None:
    """Use only the task and single active schema. Ignore samples and column values."""
    if not request or len(request) > 10_000:
        return None
    periods = {(int(n), unit.lower().rstrip("s")) for n, unit in _LOOKBACK.findall(request)}
    periods.update((int(n), _UNITS[unit]) for n, unit in _CN_LOOKBACK.findall(request))
    lookback = next(iter(periods)) if len(periods) == 1 else None
    planned, previous = set(), set()
    elapsed = _ELAPSED.search(request)
    trigger = _TRIGGER.search(request)
    needed = set(_NEEDED.findall(request.lower())) - {"the", "for", "all", "some", "more"}
    if schema and len(schema) <= 500_000 and (elapsed or trigger or needed) and not _PLAN.search(request):
        table = None
        for line in schema.splitlines():
            if line.startswith("Table:"):
                header = re.fullmatch(r"Table: ([\w$]{1,64})(?: +\([0-9]+ rows\))?", line)
                table = _name(header[1]) if header else None
            elif line.startswith("  --"):
                table = None
            elif table and (column := re.fullmatch(r" {2,4}([\w$]{1,64})(?: +|: *)(.*)", line)):
                key = (table, _name(column[1]))
                role = (column[1] + " " + column[2].split("[values:", 1)[0][:512]).replace("_", " ")
                if _PLAN.search(role) and _INTERVAL.search(role):
                    if elapsed or trigger or needed.intersection(re.findall(r"[a-z]+", role.lower())):
                        planned.add(key)
                elif _LAST.search(role) and _DATE.search(role):
                    previous.add(key)
    if not elapsed:
        # A generic request for a trigger does not make every historical date relevant.
        tables = {table for table, _ in planned}
        previous = {key for key in previous if key[0] in tables}
    if not (lookback or planned or previous):
        return None
    return TimeEvidence(lookback, frozenset(planned), frozenset(previous))


def _key(scope: Scope, column) -> _Key | None:
    if not isinstance(column, exp.Column):
        return None
    table = _source(scope, column)
    if isinstance(table, exp.Table) and isinstance(table.this, exp.Identifier) and not (
        table.db or table.catalog or table.alias_column_names
    ):
        return _name(table.name), _name(column.name)
    return None


def _lower_comparison(node):
    if isinstance(node, (exp.GT, exp.GTE)):
        return _unwrap(node.this), _unwrap(node.expression)
    if isinstance(node, (exp.LT, exp.LTE)):
        return _unwrap(node.expression), _unwrap(node.this)
    return None, None


def _cutoff(node, dialect: str, period: _Period):
    """Match only a single backwards shift of the requested quantity and unit."""
    if dialect == "sqlite":
        if isinstance(node, exp.Date) and not node.expressions:
            base, offset = node.this, node.args.get("zone")
        elif isinstance(node, exp.Anonymous) and node.name.lower() == "datetime" and len(node.expressions) == 2:
            base, offset = node.expressions
        else:
            return None
        if isinstance(offset, exp.Literal) and offset.is_string:
            match = re.fullmatch("-" + _PERIOD, offset.this.strip(), re.I)
            if match and (int(match[1]), match[2].lower().rstrip("s")) == period:
                return _unwrap(base)
    elif isinstance(node, exp.Sub) and isinstance(node.expression, exp.Interval):
        interval = node.expression
        unit = interval.args.get("unit")
        if isinstance(interval.this, exp.Literal) and unit and (
            interval.this.this, unit.name.lower().rstrip("s")
        ) == (str(period[0]), period[1]):
            return _unwrap(node.this)
    return None


def _might_bound(scope: Scope, predicate, key: _Key) -> bool:
    if predicate is None:
        return False
    condition = _unwrap(predicate.this) if isinstance(predicate, exp.Not) else predicate
    if isinstance(condition, exp.Is) and isinstance(condition.expression, exp.Null):
        return False
    return any(_key(scope, col) == key for col in predicate.find_all(exp.Column))


def _window_status(root: Scope, scopes: list[Scope], terms: list, dialect: str, period: _Period):
    for term in terms:
        event, shifted = _lower_comparison(term)
        anchor = _cutoff(shifted, dialect, period)
        if anchor is None:
            continue
        if isinstance(event, exp.Date) and not event.args.get("zone") and not event.expressions:
            event = _unwrap(event.this)
        key = _key(root, event)
        if not key:
            continue
        # A second use could bound this event even through a wrapper, a reversed
        # comparison, or a join. Abstain rather than claiming the bound is absent.
        other = [t for t in terms if t is not term]
        other.extend(j.args.get("on") for j in root.expression.args.get("joins") or ())
        other.extend(root.expression.args.get(clause) for clause in ("having", "qualify"))
        if any(_might_bound(root, t, key) for t in other):
            continue
        if isinstance(anchor, exp.Subquery):
            query = anchor.this
            scope = next((s for s in scopes if s.expression is query), None)
            if not scope or not isinstance(query, exp.Select) or len(query.expressions) != 1 or any(
                query.args.get(k) for k in ("joins", "where", "group", "having", "qualify", "limit", "offset")
            ):
                continue
            maximum = _unwrap(query.expressions[0])
            if not isinstance(maximum, exp.Max) or maximum.expressions:
                continue
            source = _key(scope, maximum.this)
            if not source:
                continue
            if source == key:
                return "lookback_self_max_cutoff"
        else:
            if isinstance(anchor, exp.Cast):
                anchor = _unwrap(anchor.this)
            now = isinstance(anchor, exp.Anonymous) and anchor.name.lower() == "now" and not anchor.expressions
            if not now and not isinstance(anchor, (exp.CurrentDate, exp.CurrentTimestamp, exp.Literal, exp.Placeholder)):
                continue
        return "lookback_upper_bound_not_observed"
    return None


def _elapsed_pair(node, dialect: str):
    if dialect == "duckdb" and isinstance(node, exp.DateDiff):
        return node.this, node.expression
    if dialect == "sqlite" and isinstance(node, exp.Sub):
        args = (node.this, node.expression)
        if all(isinstance(x, exp.Anonymous) and x.name.lower() == "julianday" and len(x.expressions) == 1 for x in args):
            return args[0].expressions[0], args[1].expressions[0]
    return None, None


def _elapsed_status(root: Scope, terms: list, dialect: str, evidence: TimeEvidence):
    # Independent triggers can be alternatives. Only inspect positive comparisons,
    # never a projection, a negation, or a comparison inside a nested SELECT.
    for term in terms:
        for predicate in term.flatten() if isinstance(term, exp.Or) else (term,):
            value, threshold = _lower_comparison(predicate)
            if not isinstance(threshold, exp.Literal) or threshold.is_string:
                continue
            if _key(root, value) in evidence.planned:
                return "scheduled_interval_threshold_observed"
            end, start = _elapsed_pair(value, dialect)
            if _key(root, start) not in evidence.previous or not _key(root, end):
                continue
            if not any(_lower_comparison(t) == (end, start) for t in terms):
                return "elapsed_reference_order_unverified"
    return None


def review_time_predicates(statement, dialect: str, evidence: TimeEvidence) -> dict:
    """Report structural evidence, never inferred counts or automatic corrections."""
    if dialect not in {"sqlite", "duckdb"} or not isinstance(statement, exp.Select):
        return {}
    where = statement.args.get("where")
    if not where or any(w.args.get("recursive") for w in statement.find_all(exp.With)):
        return {}
    try:
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return {}
        terms = list(_conjuncts(where.this))
        result = {}
        if evidence.lookback:
            status = _window_status(scopes[-1], scopes, terms, dialect, evidence.lookback)
            if status:
                result["time_window"] = {"status": status}
        if evidence.planned or evidence.previous:
            status = _elapsed_status(scopes[-1], terms, dialect, evidence)
            if status:
                result["elapsed_filter"] = {"status": status}
        return result
    except (SqlglotError, RecursionError):
        return {}
