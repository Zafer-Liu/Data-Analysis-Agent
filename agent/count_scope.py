"""Optional evidence for a displayed, correlated COUNT(*) without an entity join.

A repeated key in a different group is irrelevant. Bind a prior filtered
read to the outer owner via a projected primary key or a proven top-one
selection. No result rows, names or values are added to the tool audit.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from numbers import Integral
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .coverage_review import _inner_join_keys, _root_scope
from .metric_binding import _conjuncts, _name, _projected, _source, _unwrap
from .query_diagnostics import _MAX_CHECK_ROWS, _MAX_COLUMNS, _parse_query_statement
from .sql_layout import stable_sqlite_select


def _fingerprint(value: int) -> bytes:
    return sha256(str(int(value)).encode('ascii')).digest()


def _plain(select, *allowed):
    return isinstance(select, exp.Select) and not any(
        value and key not in ('expressions', 'from_', 'where', *allowed) for key, value in select.args.items()
    )


def _base(table):
    if isinstance(table, exp.Table) and not (table.db or table.catalog or table.alias_column_names):
        return _name(table.name)
    return None


def _column(scope, col):
    if isinstance(col, exp.Column) and col.table:
        return _base(_source(scope, col)), _name(col.name)
    return None


def _equality(scope):
    where = scope.expression.args.get('where')
    if where and isinstance(predicate := _unwrap(where.this), exp.EQ):
        for col, other in ((predicate.this, predicate.expression), (predicate.expression, predicate.this)):
            key = _column(scope, col)
            if key and key[0]:
                return key, other
    return None, None


@dataclass(frozen=True)
class _Leader:
    key: tuple[str, str]
    identity: bytes
    order_mask: str


@dataclass(frozen=True)
class _Detail:
    group: tuple[str, str]
    identity: bytes
    rows: int


@dataclass(frozen=True)
class _Count:
    rows: int
    identity: bytes | None


def _leader(root, frame, keys):
    """Keep a key fingerprint only for a strictly separated first sort value."""
    select = root.expression
    if not _plain(select, 'order', 'limit') or not (order := select.args.get('order')) or len(frame) < 2:
        return None
    first = order.expressions[0].this
    if not isinstance(first, exp.Column) or not first.table:
        return None
    columns = [_unwrap(e) for e in select.expressions]
    if columns.count(first) != 1 or any(not isinstance(c, exp.Column) for c in columns):
        return None
    ids = [(i, k) for i, c in enumerate(columns) if (k := _column(root, c)) in keys]
    if len(ids) != 1:
        return None
    pos, key = ids[0]
    pk = frame.iat[0, pos]
    a, b = frame.iloc[:2, columns.index(first)]
    if not isinstance(pk, Integral) or type(a) is not type(b) or a == b:
        return None
    # Only numeric sort values and simple digit-delimited text. A mask can
    # prove narrow format guards without retaining the original sort value.
    if isinstance(a, str) and all(re.fullmatch(r'[0-9./: -]{1,64}', x) and x.strip() for x in (a, b)):
        mask = re.sub('[0-9]', '[0-9]', a)
    elif isinstance(a, Integral):
        mask = ''
    else:
        return None
    return _Leader(key, _fingerprint(pk), mask)


def _same_leader(previous, owner, fact):
    """A stricter filter preserves the winner only if that row passes every added guard."""
    if previous.args.get('from_') != owner.args.get('from_') or previous.args.get('order') != owner.args.get('order'):
        return False
    def conditions(select):
        where = select.args.get('where')
        return set(_conjuncts(where.this)) if where else set()

    earlier, now = conditions(previous), conditions(owner)
    if not earlier <= now:
        return False
    leading = previous.args['order'].expressions[0].this
    for test in now - earlier:
        if isinstance(test, exp.Not) and isinstance(test.this, exp.Is) and test.this.this == leading and isinstance(test.this.expression, exp.Null):
            continue
        if fact.order_mask and isinstance(test, exp.Glob) and test.this == leading and test.expression == exp.Literal.string(fact.order_mask):
            continue
        if (fact.order_mask and isinstance(test, exp.NEQ) and isinstance(test.this, exp.Trim)
                and test.this.this == leading and not any(v for k, v in test.this.args.items() if k != 'this')
                and test.expression == exp.Literal.string('')):
            continue
        return False
    return True


class CountScope:
    """Use the turn's FK metadata and existing bounded read history, not name guesses."""

    def __init__(self, source, links):
        self.source = source
        self.stamp = self._snapshot()
        self.keys = {tuple(map(_name, key)) for key in getattr(source, 'single_column_primary_keys', ())}
        self.edges = {tuple(map(_name, edge)) for edge in getattr(source, 'single_column_foreign_keys', ())}
        self.links = links

    def _snapshot(self):
        read = getattr(self.source, 'layout_snapshot', None)
        return read() if callable(read) else None

    def summarize(self, sql, frame, observation):
        if (self.stamp is None or not self.edges or frame is None or frame.empty or not frame.columns.is_unique
                or len(frame) > _MAX_CHECK_ROWS or len(frame.columns) > _MAX_COLUMNS):
            return None
        status = (observation or {}).get('status')
        if status is None and ('order' not in sql.lower() or len(frame) < 2):
            return None
        try:
            select = stable_sqlite_select(sql)
            if (select is None or len(select.expressions) != len(frame.columns)
                    or (root := _root_scope(select)) is None):
                return None
            if status == 'repeated_contribution_keys' and observation['checked_rows'] == len(frame):
                return self._detail(root, frame)
            if status == 'entity_count_uses_rows' and len(frame) == 1:
                return self._count(root, frame)
            if not status:
                return _leader(root, frame, self.keys)
        except (SqlglotError, AttributeError, IndexError, KeyError, RecursionError, ValueError, TypeError):
            return None  # Optional evidence must not suppress the normal observations.
        return None

    def _detail(self, root, frame):
        select = root.expression
        group, literal = _equality(root)
        if (not group or not isinstance(literal, exp.Literal) or not literal.is_int
                or not _plain(select, 'joins', 'order') or len(root.selected_sources) > 2):
            return None
        targets = [link for link in self.links if link[0] == group[0]]
        if len(targets) != 1 or targets[0] not in self.edges:
            return None
        child, parent = targets[0][:2], targets[0][2:]
        if (child == group or parent not in self.keys
                or sum(edge[:2] == child for edge in self.edges) != 1
                or sum(edge[0] == child[0] and edge[2] == parent[0] for edge in self.edges) != 1):
            return None
        # A further join can manufacture repeats; only the counted key's own
        # one-to-one PK lookup is permitted. Never reuse an inferred relation.
        if select.args.get('joins'):
            joins = list(_inner_join_keys(root))
            if len(joins) != 1 or {_column(root, c) for c in joins[0]} != {child, parent}:
                return None
        positions = [i for i, e in enumerate(select.expressions) if _column(root, _unwrap(e)) == child]
        if len(positions) != 1 or frame.dtypes.iloc[positions[0]].kind not in 'iu':
            return None
        return _Detail(group, _fingerprint(int(literal.this)), len(frame))

    def _count(self, root, frame):
        scalars = [(i, c) for i, e in enumerate(root.expression.expressions)
                   if isinstance(c := _unwrap(e), exp.Subquery)]
        if len(scalars) != 1:
            return None
        pos, scalar = scalars[0]
        rows = frame.iat[0, pos]
        if not isinstance(rows, Integral) or not _plain(scalar.this):
            return None
        # A projected owner key can bind this result directly, without a probe.
        scope = next((s for s in root.subquery_scopes if s.expression is scalar.this), None)
        if not scope:
            return None
        _, outer = _equality(scope)
        if not isinstance(outer, exp.Column) or outer not in scope.external_columns:
            return None
        ids = [i for i, e in enumerate(root.expression.expressions) if _unwrap(e) == outer]
        identity = None
        if ids:
            if len(ids) != 1 or not isinstance(value := frame.iat[0, ids[0]], Integral):
                return None
            identity = _fingerprint(value)
        return _Count(int(rows), identity)

    def confirmed(self, root, scope, node, count, history, shown) -> bool:
        if (not isinstance(count, _Count) or not isinstance(node.this, exp.Star)
                or scope.parent is not root or not scope.is_correlated_subquery
                or not _plain(scope.expression) or self.stamp is None or self.stamp != self._snapshot()):
            return False
        group, outer = _equality(scope)
        if not group or not isinstance(outer, exp.Column) or outer not in scope.external_columns:
            return False
        parents = [edge[2:] for edge in self.edges if edge[:2] == group]
        if len(parents) != 1 or parents[0] not in self.keys:
            return False
        parent = parents[0]
        owner = _source(root, outer)
        if isinstance(owner, exp.Table):
            if _column(root, outer) != parent:
                return False
        elif (owner is None or _column(owner, _unwrap(_projected(owner, outer.name))) != parent):
            return False
        for i, (_, notice, detail) in enumerate(history):
            if (not isinstance(detail, _Detail) or notice is not shown.get('repeated_contribution_keys')
                    or detail.group != group or detail.rows != count.rows):
                continue
            if count.identity is not None:
                return count.identity == detail.identity
            if isinstance(owner, exp.Table) or not _plain(owner.expression, 'order', 'limit'):
                return False
            select = owner.expression
            limit = select.args.get('limit')
            if (not limit or limit.expression != exp.Literal.number(1) or not select.args.get('order')
                    or any(not isinstance(e, exp.Column) for e in select.expressions)):
                return False
            # Exclude CTE shadowing: the two selectors must read the same tables.
            names = {_name(c.alias) for c in root.expression.find_all(exp.CTE)}
            if any(_name(t.name) in names for t in select.find_all(exp.Table)):
                return False
            for sql, _, leader in history[:i]:
                if isinstance(leader, _Leader) and leader.key == parent and leader.identity == detail.identity:
                    if _same_leader(_parse_query_statement(sql, 'sqlite'), select, leader):
                        return True
        return False
