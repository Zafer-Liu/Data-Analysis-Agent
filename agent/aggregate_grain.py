"""Bounded, advisory checks for the entity contributing to a requested aggregate.

Use only the current request, schema, routed SELECT and returned frame. Foreign
keys suggest possible fan-out, not actual duplicates. No query generation here.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope

from .coverage_review import _inner_join_keys, _root_scope
from .metric_binding import _conjuncts, _name, _projection_chain, _source, _unwrap
from .candidate_contract import REPAIR_PREFIX
from .sql_layout import matches_sql_layout
from .query_diagnostics import _MAX_CHECK_ROWS, _MAX_COLUMNS, _MAX_SQL_CHARS, _parse_query_statement
from .schema_selection import _CAMEL_BOUNDARY, _RELATIONSHIP


_HEADER = re.compile(r"Table: ([\w$]{1,64})(?: +\([0-9,]+ rows\))?(?: \[已缓存\])?")
_COLUMN = re.compile(r" {2,4}([\w$]{1,64})(?=\s|:|$)")
_ROW_WEIGHT = re.compile(
    r"\b(?:weighted by|weighted average|once (?:per|for each)|per (?:row|record|occurrence|transaction)|count (?:all |every )?(?:rows?|records?)|"
    r"(?:every|each) occurrence|including duplicates|count duplicates|distinct (?:amounts|values))\b|"
    r"逐笔|按(?:每)?(?:行|笔|记录|明细|次数)统计|按(?:行|次|笔|记录|明细)加权|加权平均|重复计入|不去重|保留重复|不同金额",
    re.I,
)
# Look ahead so that a second request inside the same clause is not hidden.
_COUNT = re.compile(r"(?=\b(?:number of|how many|count(?: of)?)\s+(?:the )?(?:different |distinct |unique )?([\w -]{1,65}))", re.I)
_PARTICIPANT = re.compile(r"\b(?:among|of) (?:the )?([\w-]+) who\b", re.I)
_MEASURE = re.compile(
    r"\b(average|mean|total|sum)\s+(?!number of\b)([\w -]{1,48}?)\s+"
    r"(?:of|across|over|on|for)\s+(?:all |the |those |these )*([\w -]{1,64})", re.I,
)
_GROUP = re.compile(
    r"\b(?:per|for each|for every|of each|(?:group(?:ed)? )?by)\s+([\w-]+)|"
    r"(?:每(?:个|名|位|家|笔)?|按)([一-鿿]{1,12})", re.I,
)
_STOP = re.compile(r"\b(?:who|whose|he|she|they|that|which|with|in|from|to|by|for|on|are|is|was|were|have|has|did|do|had|and|or|per|across|during|where)\b", re.I)


def _words(value: str) -> tuple[str, ...]:
    parts = re.findall(r"[a-z]+|[0-9]+|[一-鿿]+", _CAMEL_BOUNDARY.sub(r"\1 \2", value).lower())
    return tuple(w[:-3] + 'y' if w.endswith('ies') and len(w) > 4 else
                 w[:-1] if len(w) > 3 and w.endswith('s') and not w.endswith('ss') else w for w in parts)


def _schema(schema: str):
    tables, edges = {}, set()
    table = None
    for line in schema.splitlines():
        if line.startswith('Table:'):
            header = _HEADER.fullmatch(line)
            table = _name(header[1]) if header else None
            if table in tables or len(tables) >= 128:
                return {}, set(), False
            if table:
                tables[table] = set()
        elif table and line.startswith('  --'):
            table = None  # Samples are not schema evidence.
        elif table and line.startswith('  Relationships: '):
            for text in line.removeprefix('  Relationships: ').split('; '):
                match = _RELATIONSHIP.fullmatch(text)
                if match and _name(match[1]) == table:
                    edges.add(tuple(_name(v) for v in match.groups()))
        elif table and (col := _COLUMN.match(line)):
            tables[table].add(_name(col[1]))
    declared = bool(edges)
    if not declared:
        # For flat-file schemas use an unambiguous shared ID convention only
        # as a possible relationship. Do not infer uniqueness from names.
        owners = defaultdict(list)
        for parent, cols in tables.items():
            # Match invoiceId and invoice_id after case folding; keep the actual
            # SQL identifiers intact for binding and reject colliding owners.
            key = ''.join(_words(parent)) + 'id'
            pk = [c for c in cols if ''.join(_words(c)) == key or c == 'id']
            if len(pk) == 1 and key != 'id':
                owners[key].append((parent, pk[0]))
        for child, cols in tables.items():
            for col in cols:
                matches = owners.get(''.join(_words(col)), ())
                if len(matches) == 1:
                    edges.add((child, col, *matches[0]))
    return tables, {(c, fk, p, pk) for c, fk, p, pk in edges if c != p and p in tables}, declared


def _explicit_bridge(text, links, group_links, unique) -> bool:
    """Can the request name just one detail table with two distinct key roles?"""
    words = ' ' + ' '.join(_words(text)) + ' '
    candidates = set()
    for table, *_ in links:
        if re.search(r'[一-鿿]', table):
            named = table in text
        else:
            phrase = ' '.join(_words(table))
            named = bool(phrase) and f' {phrase} ' in words
        if named:
            candidates.add(table)
    if len(candidates) != 1:
        return False
    child, = candidates
    entities = {(t, fk) for t, fk, _, _ in links if t == child}
    groups = {key for key in group_links if key[0] == child}
    return (len(entities) == len(groups) == 1 and entities.isdisjoint(groups)
            and groups.isdisjoint(unique))


def _targets(phrase, names, *, allow_modifier=False):
    words = _words(_STOP.split(phrase, 1)[0])
    return {t for t in names if (key := _words(t)) and (
        words[-len(key):] == key or (allow_modifier and words[:len(key)] == key)
    )}


@dataclass(frozen=True)
class AggregateGrain:
    operation: str
    # child table, child key, referenced entity, referenced key
    links: frozenset[tuple[str, str, str, str]]
    # For a grouped total, inspect duplicates only when both keys are visible.
    group_links: frozenset[tuple[str, str]]
    grouped: bool
    # When a table name cannot be bound, only the literal measure name and
    # an observed join can justify an advisory after the query.
    measure: tuple[str, ...] = ()
    early_hint: bool = False
    participant: bool = False

    def guidance(self) -> str:
        if not self.early_hint:
            return ''
        if self.operation == 'count':
            return ('Before counting, distinguish the requested entity from its detail rows. Within each '
                    'group count distinct entity keys if records can repeat; keep row counts for event questions.')
        return ('Before aggregating, identify the group key and the entity that owns the measure. If details '
                'only qualify entities, use EXISTS or one row per (group, entity) before SUM/AVG. Do not '
                'deduplicate equal amounts or discard requested event weights.')


def plan_aggregate_grain(request: str, schema: str | None, *, single_keys=()) -> AggregateGrain | None:
    """Bind a single requested entity. Abstain for ambiguous roles or row weights."""
    if not request or not schema or len(request) > 10_000 or len(schema) > 500_000:
        return None
    text = ' '.join(request.split())
    if _ROW_WEIGHT.search(text) or re.search(r'```|\bexample\s*:|示例[：:]', text, re.I):
        return None
    tables, edges, declared = _schema(schema)
    unique = {(_name(t), _name(k)) for t, k in single_keys}
    repeating = {link for link in edges if link[:2] not in unique}
    parents = {edge[2] for edge in repeating}
    if not parents:
        return None
    groups = list(_GROUP.finditer(text))
    group_tables = set()
    explicit_groups = set()
    for match in groups:
        named = {t for t in tables if (
            _words(t) == _words(match[1] or '') or (match[2] and match[2].startswith(t))
        )}
        group_tables.update(named)
        # A bare "by" can indicate sorting, authorship or an explanation. Keep
        # those hints for SQL-side checks, not for proactive instructions.
        if match[0].lower().startswith('by '):
            continue
        if match[2] and re.search(r'排序|升序|降序', match[2]):
            continue
        explicit_groups.update(named)
    intents, measures = set(), set()
    counts = list(_COUNT.finditer(text))
    for match in counts:
        clause = _STOP.split(match[1], 1)[0].strip()
        if re.search(r'\b(rows?|records?|entries|occurrences?)$', clause, re.I):
            return None
        for table in _targets(clause, tables):
            intents.add(('count', table))
    for match in _MEASURE.finditer(text):
        op = 'avg' if match[1].lower() in ('average', 'mean') else 'sum'
        measure = _words(match[2])
        if measure:
            measures.add((op, measure))
        for table in _targets(match[3], tables, allow_modifier=True):
            intents.add((op, table))
    for table in parents:
        # Match the actual Chinese schema term, not arbitrary substrings of a sample.
        if table in group_tables or not re.search(r'[一-鿿]', table):
            continue
        name = re.escape(table)
        if re.search(rf'(?:多少|几)(?:个|名|位|场|次|条)?{name}|{name}(?:的)?(?:数量|个数|总数)', text):
            intents.add(('count', table))
        if re.search(rf'{name}[^，。！？；]{{0,12}}(?:合计|总额|总和|求和|总余额)|(?:汇总|合计|求和)[^，。！？；]{{0,8}}{name}', text):
            intents.add(('sum', table))
        if re.search(rf'{name}(?:的)?平均|平均[^，。！？；]{{0,8}}{name}', text):
            intents.add(('avg', table))
    # A role noun ("participants") can refer to a population already named
    # in the request. Require a grouped query joining that same population.
    participant = False
    if not intents and groups and counts and not measures:
        for noun in _PARTICIPANT.findall(text):
            for table in _targets(noun, parents):
                intents.add(('count', table))
                participant = True
    if not intents and len(measures) == 1 and not counts:
        op, measure = measures.pop()
        candidates = {t for t in parents if any(_words(c) == measure for c in tables[t])}
        links = frozenset(e for e in repeating if e[2] in candidates)
        if links:
            return AggregateGrain(op, links, frozenset(), bool(groups), measure=measure)
    if len(intents) != 1:
        return None
    op, entity = intents.pop()
    links = frozenset(link for link in repeating if link[2] == entity)
    if not links:
        return None
    group_links = frozenset((t, fk) for t, fk, p, _ in edges if p in group_tables and p != entity)
    # A sibling entity or a matching column name alone is not sufficient
    # evidence for a join. This decision must not turn off later observations.
    early = (declared and not participant and len(explicit_groups) == 1
             and explicit_groups == group_tables and entity not in group_tables
             and _explicit_bridge(text, links, group_links, unique))
    return AggregateGrain(op, links, group_links, bool(groups), early_hint=early, participant=participant)


def _physical(scope, col):
    table = _source(scope, col)
    if isinstance(table, exp.Table) and not table.db and not table.catalog:
        return _name(table.name), _name(col.name)
    return None


def _contribution_positions(scope: Scope, plan: AggregateGrain) -> list[int] | None:
    """Resolve a single, directly observable group/entity key in raw detail."""
    if plan.measure or plan.participant:
        return None
    select = scope.expression
    if any(select.args.get(k) for k in ('group', 'having', 'distinct', 'limit', 'offset', 'qualify')):
        return None
    # A join to an opaque CTE/subquery can introduce another contribution grain
    # (e.g. one row per historical snapshot). Do not infer its key from base IDs.
    if any(not isinstance(source, exp.Table) for _, source in scope.selected_sources.values()):
        return None
    columns = {}
    for idx, item in enumerate(select.expressions):
        col = _unwrap(item)
        if not isinstance(col, exp.Column):
            continue
        key = _physical(scope, col)
        if key in columns:
            return None
        if key:
            columns[key] = (idx, col.table)
    keys = []
    for child, fk, _, _ in plan.links:
        if (child, fk) not in columns:
            continue
        pos, alias = columns[child, fk]
        if plan.grouped:
            group = [columns[k][0] for k in plan.group_links if k[0] == child and k in columns and columns[k][1] == alias]
            if len(group) != 1:
                continue
            keys.append([*group, pos])
        else:
            keys.append([pos])
    return keys[0] if len(keys) == 1 else None


def _observed_repeats(scope, frame, plan):
    """Count repeated non-null keys in *this result only*, never infer coverage."""
    if not 1 < len(frame) <= _MAX_CHECK_ROWS or not frame.columns.is_unique:
        return None
    positions = _contribution_positions(scope, plan)
    if not positions:
        return None
    valid = frame.iloc[:, positions].dropna()
    extra = int(valid.duplicated().sum())
    if extra:
        return {'status': 'repeated_contribution_keys', 'checked_rows': len(valid), 'extra_rows': extra}
    return None


def _joins(scope: Scope, plan: AggregateGrain):
    for pair in _inner_join_keys(scope):
        for parent, child in (pair, pair[::-1]):
            p, c = _physical(scope, parent), _physical(scope, child)
            if p and c and (*c, *p) in plan.links:
                yield parent, child


def _measure_risk(scope, agg, plan):
    value = _unwrap(agg.this)
    distinct = isinstance(value, exp.Distinct)
    if distinct and len(value.expressions) == 1:
        value = _unwrap(value.expressions[0])
    if not isinstance(value, exp.Column) or not value.table:
        return None
    if plan.measure and _words(value.name) != plan.measure:
        return None
    for parent, child in _joins(scope, plan):
        if value.table != parent.table:
            continue
        if distinct:
            return 'distinct_values_not_entities'
        for item in scope.expression.expressions:
            other = _unwrap(item)
            if isinstance(other, exp.Count) and isinstance(other.this, exp.Distinct):
                if other.this.expressions in ([parent], [child]):
                    return 'distinct_count_unprotected_measure'
        return 'joined_entity_measure'
    return None


def _entity_is_fixed(scope: Scope, keys: set[tuple[str, str]], group_keys) -> bool:
    """A per-entity detail count is not an attempted count of distinct entities."""
    if keys.intersection(group_keys):
        return True
    where = scope.expression.args.get('where')
    if not where or not scope.is_correlated_subquery:
        return False
    # Exclude only a direct binding of THIS entity's key to the outer row.
    # A correlation on the group key still leaves multiple possible entities.
    for predicate in _conjuncts(where.this):
        if not isinstance(predicate, exp.EQ):
            continue
        pair = (_unwrap(predicate.this), _unwrap(predicate.expression))
        if all(isinstance(col, exp.Column) for col in pair):
            for local, outer in (pair, pair[::-1]):
                if outer.table and outer in scope.external_columns and _physical(scope, local) in keys:
                    return True
    return False


def _count_risk(scope, agg, plan):
    group = scope.expression.args.get('group')
    grouped = group is not None
    if grouped and not plan.grouped:
        return None
    value = _unwrap(agg.this)
    if not isinstance(value, (exp.Column, exp.Star)):
        return None  # COUNT(DISTINCT key) is not a row count.
    sources = [s for _, s in scope.selected_sources.values()
               if isinstance(s, exp.Table) and not (s.db or s.catalog)]
    matches = {(t.alias_or_name, fk) for t in sources for c, fk, _, _ in plan.links if _name(t.name) == c}
    if not matches:
        return None
    joins = list(_joins(scope, plan))
    if plan.participant and (not grouped or len(joins) != 1):
        return None
    child_keys = {link[:2] for link in plan.links}
    keys = child_keys | {_physical(scope, parent) for parent, _ in joins}
    group_keys = set()
    if group is not None:
        for item in group.expressions:
            col = _unwrap(item)
            if not isinstance(col, exp.Column) or not (key := _physical(scope, col)):
                return None
            group_keys.add(key)
    if _entity_is_fixed(scope, keys, group_keys):
        return None
    if isinstance(value, exp.Column):
        if _physical(scope, value) not in child_keys and not any(value == parent for parent, _ in joins):
            return None
    elif grouped and not group_keys.intersection(plan.group_links):
        # GROUP BY a detail attribute (e.g. language) can be a frequency probe.
        # A join alone is insufficient without a group on the entity side.
        children = {child for child, _ in child_keys}
        if not joins or all(table in children for table, _ in group_keys):
            return None
    if len(matches) == 1:
        return 'entity_count_uses_rows'
    # Two roles in a relationship table: do not choose an endpoint for the user.
    where = scope.expression.args.get('where')
    if (len(sources) == 1 and isinstance(value, exp.Star) and where
            and isinstance(_unwrap(where.this), exp.Or)):
        used = {_name(c.name) for c in scope.columns if c.find_ancestor(exp.Where) is where}
        if len({fk for _, fk in matches} & used) > 1:
            return 'relationship_rows_multiple_roles'
    return None


def _output_aggregates(root):
    # Follow only displayed expressions, not unrelated CTEs or WHERE probes.
    for output in root.expression.expressions:
        for scope, item in _projection_chain(root, output):
            node = _unwrap(item)
            if isinstance(node, exp.Subquery):
                child = next((s for s in scope.subquery_scopes if s.expression is node.this), None)
                if not child or not isinstance(child.expression, exp.Select) or len(node.this.expressions)!=1:
                    continue
                scope, node = child, _unwrap(node.this.expressions[0])
            if isinstance(node, (exp.Round, exp.Cast)):
                node = _unwrap(node.this)
            # MIN/MAX beside COUNT(*) is typically a range/volume probe. Keep
            # all direct aggregates so a row count is not mistaken for the target.
            if isinstance(node, exp.AggFunc):
                yield scope, node


def review_aggregate_grain(sql: str, dialect: str, frame, plan: AggregateGrain) -> dict | None:
    if dialect not in {'sqlite', 'duckdb'} or frame.empty or not 0 < len(frame.columns) <= _MAX_COLUMNS:
        return None
    statement = _parse_query_statement(sql, dialect)
    if (not isinstance(statement, exp.Select) or len(statement.expressions) != len(frame.columns)
            or any(x.is_star for x in statement.expressions)):
        return None
    try:
        root = _root_scope(statement)
        if root is None:
            return None
        aggregates = list(_output_aggregates(root))
        if not aggregates:
            return _observed_repeats(root, frame, plan)
        candidates = [(scope, node) for scope, node in aggregates if node.key == plan.operation]
        if len(candidates) != 1 or (plan.operation == 'count' and len(aggregates) > 1):
            return None
        scope, agg = candidates[0]
        status = _count_risk(scope, agg, plan) if plan.operation == 'count' else _measure_risk(scope, agg, plan)
        return {'status': status} if status else None
    except (SqlglotError, RecursionError, TypeError, ValueError):
        return None


GRAIN_HINTS = {
    'repeated_contribution_keys': 'The returned detail repeats non-null contribution keys. Check the filtered group and entity keys before aggregating, not the measure value.',
    'joined_entity_measure': 'Detail rows can repeat the joined entity measure. Verify one contribution per group and entity before summing or averaging; do not assume duplicates.',
    'distinct_values_not_entities': 'Different entities may have equal values. Deduplicate by the entity key, not the amount, unless distinct values are requested.',
    'distinct_count_unprotected_measure': 'DISTINCT in COUNT does not deduplicate the neighboring SUM/AVG. Check its input grain separately.',
    'entity_count_uses_rows': 'Counting detail rows may count multiple appearances of one entity. Verify the requested key within each group; count rows only if appropriate.',
    'relationship_rows_multiple_roles': 'A relationship row is not an endpoint. Check which roles qualify and count distinct target keys, not links, if the question asks for entities.',
}


_FINAL_GRAIN_GUIDANCE = {
    'joined_entity_measure': (
        'This aggregate still weights a joined measure by detail rows. If the detail only qualifies '
        'entities, use EXISTS or one row per group and entity before SUM/AVG. Do not collapse equal values.'
    ),
    'entity_count_uses_rows': (
        'This count still uses joined rows. If the request counts entities, count their distinct keys '
        'within each group, including in any comparison that selects winners. Preserve ties.'
    ),
}


class FinalGrainReview:
    """Turn-local evidence that the submitted aggregate itself received a warning."""

    def __init__(self, source, plan: AggregateGrain, *, joint: bool = False):
        self.source = source
        self.dialect = getattr(source, 'query_dialect', 'duckdb')
        self.plan = plan
        self._reads = deque(maxlen=64)
        self._scope = None
        if joint and self.dialect == 'sqlite' and plan.operation == 'count' and not (plan.grouped or plan.participant):
            from .count_scope import CountScope

            self._scope = CountScope(source, plan.links)

    def observe(self, source, sql: str, observation: dict | None, *, frame=None) -> None:
        if source is self.source and sql and len(sql) <= _MAX_SQL_CHARS:
            # Keep clean reads too: a later empty/unflagged execution supersedes
            # an older warning for the same statement. Never store a data frame.
            text = sql.strip().removesuffix(';').strip()
            fact = self._scope.summarize(text, frame, observation) if self._scope is not None else None
            self._reads.append((text, observation, fact))

    def unresolved(self, source, sql: str, shown: dict, *, joint: bool = False) -> str | None:
        if (source is not self.source or getattr(source, 'query_dialect', 'duckdb') != self.dialect
                or not sql or len(sql) > _MAX_SQL_CHARS or not _FINAL_GRAIN_GUIDANCE.keys() & shown.keys()):
            return None
        text = sql.strip().removesuffix(';').strip()
        statement = _parse_query_statement(text, self.dialect)
        if (not isinstance(statement, exp.Select) or text.endswith(';')
                or statement.find(exp.Parameter, exp.Placeholder)):
            return None
        risk = None
        latest = None
        for index in range(len(self._reads) - 1, -1, -1):
            executed, observation, fact = self._reads[index]
            if not matches_sql_layout(executed, text, statement, self.dialect, token_spacing=True):
                continue
            current = (observation or {}).get('status')
            if current not in _FINAL_GRAIN_GUIDANCE or (risk and risk != current):
                return None
            if not risk:
                latest = fact
            risk = current
            # The original in-memory finding is shared by the observer and tool
            # response. A suppressed finding on another query is not a notice.
            if shown.get(current) is observation:
                break
        else:
            return None

        root = _root_scope(statement)
        if root is None:
            return None
        inputs = [(scope, node) for scope, node in _output_aggregates(root) if node.key == self.plan.operation]
        if len(inputs) != 1:
            return None
        scope, node = inputs[0]
        joins = list(_joins(scope, self.plan))
        if len(joins) == 1:
            return risk
        # A row count without a direct entity join can only supplement an
        # existing presentation repair. It cannot spend another retry.
        if (joint and not joins and risk == 'entity_count_uses_rows' and self._scope is not None
                and latest is not None and latest == fact
                and self._scope.confirmed(root, scope, node, fact, list(self._reads)[:index], shown)):
            return 'scoped_duplicate_count'
        return None


def final_grain_feedback(status: str, *, role: str | None = None) -> str:
    if role:
        from .projection_roles import role_feedback

        issue = ('The detail for the same group repeated entity keys, but the subquery counts rows. '
                 'If the request is for distinct entities, count the corresponding distinct foreign key '
                 'within that group, not the number of detail records.'
                 if status == 'scoped_duplicate_count' else _FINAL_GRAIN_GUIDANCE[status])
        return role_feedback(role, grain_issue=issue)
    return (REPAIR_PREFIX + ' Recheck the grain of this previously flagged SQL. '
            + _FINAL_GRAIN_GUIDANCE[status] + ' Keep intentional row weighting or a verified one-to-one '
            'join. Preserve the requested filters and output. If revised, execute the new SQL before submitting.')
