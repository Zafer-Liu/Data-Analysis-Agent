"""Conservative, opt-in coverage checks for an executed output. Never fill rows or rewrite SQL."""
from __future__ import annotations

from dataclasses import dataclass
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope

from .aggregate_grain import _COUNT, _ROW_WEIGHT, _physical, _targets, _words
from .candidate_contract import REPAIR_PREFIX
from .coverage_review import PopulationEvidence, _root_scope, requested_population, review_population_shortfall
from .metric_binding import _conjuncts, _name, _projected, _source, _unwrap
from .query_diagnostics import _MAX_CHECK_ROWS, _MAX_COLUMNS, _parse_query_statement


_GROUP_UNIVERSE = re.compile(
    r'\bfor (?:each|every) ([\w-]+)(?: [\w-]+)? (?:present (?:in|among) [^,.;?]{1,48}|'
    r'in (?:the |this )?(?:whole |entire )?(?:database|catalog|dataset|collection)), (?:how many|count)\b|'
    r'(?:对|列出)(?:库中|数据集中)(?:每个|所有)([一-鿿]{1,10})[，,](?:统计|有多少)', re.I,
)

# Only catalogue-declared single-column FK relationships. An edge proves a role,
# not that any particular person was omitted or counted twice.
_Edge = tuple[str, str, str, str]
_ALL = re.compile(r'\b(?:all|each|every) (?:of )?(?:the )?([\w-]+)|(?:所有|每个|全部)([一-鿿]+)', re.I)
_ONLY_POSITIVE = re.compile(
    r'\b(?:at least one|one or more|non[- ]?zero|positive counts?|only those|who have|having any)\b|'
    r'\b(?:every|each|all) [\w-]+ (?:that |who )?(?:with (?!no\b|zero\b|fewer than\b|less than\b|at most\b)|having|has|have)\b|至少一|非零|只统计有', re.I)
_NO_DETAIL = re.compile(r'\b(?:inclu\w+|even|also)\b[^.!?;]{0,60}\b(?:without|with no|zero|none)\b|包括[^。]{0,20}(?:没有|无|零)|没有[^。]{0,20}也', re.I)
_THRESHOLD = re.compile(r'\b(?:fewer|less) than\b|\bat most\b|少于|不足|不超过', re.I)
_AVERAGE = re.compile(r'\b(?:average|mean|avg)\b|平均|均值', re.I)
_CODES = re.compile(r'\b([\w-]{1,32})\s*\(\s*([A-Z0-9]{1,12})\s+(?:and|or)\s+([A-Z0-9]{1,12})\s*\)')
_PAIR = re.compile(r"\b([a-z]+)['’]s (?:percentage|share|proportion) of (?:the )?(?:[\w-]+['’]s )?([a-z]+) and ([a-z]+)\b", re.I)


@dataclass(frozen=True)
class PopulationRequest:
    all_links: frozenset[_Edge]
    counted_links: frozenset[_Edge]
    upper_count: bool
    average: bool
    include_missing: bool
    codes: tuple[str, str, str] | None
    paired_denominator: bool
    category: str | None
    complete: PopulationEvidence | None


def population_request(question: str, schema: str | None, *, foreign_keys=(), single_keys=()) -> PopulationRequest | None:
    """Bind a denominator or count unit from explicit language, not the candidate or its score."""
    if not question or len(question) > 10_000 or re.search(r'```|\bexample\s*:|示例[：:]', question, re.I):
        return None
    text = ' '.join(question.split())
    edges = {tuple(map(_name, edge)) for edge in (foreign_keys or ())
             if len(edge) == 4 and all(isinstance(p, str) and p for p in edge) and edge[0] != edge[2]}
    unique = {(_name(t), _name(c)) for t, c in (single_keys or ())}
    parents = {p for _, _, p, _ in edges}
    full = set()
    for m in _ALL.finditer(text):
        full.update(t for t in parents if (m[1] and _words(t) == _words(m[1])) or (m[2] and m[2].startswith(t)))
    missing = bool(_NO_DETAIL.search(text))
    upper = bool(_THRESHOLD.search(text))
    average = bool(_AVERAGE.search(text))
    if (not (missing or upper or average) or _ONLY_POSITIVE.search(text)
            or re.search(r'\b(?:exclude|excluding|ignore) (?:zero|empty|missing)\b|排除空|忽略零', text, re.I)):
        full.clear()
    # "across every account, all transactions" can name multiple parents. Keep
    # all possible relationships, then require one exact key binding in SQL.
    all_links = frozenset(e for e in edges if e[2] in full)
    counted = set()
    if not _ROW_WEIGHT.search(text):
        for match in _COUNT.finditer(text):
            # Prefer an explicit noun directly following the count. A second
            # entity in a location clause need not be a second count target.
            noun = re.split(r'\b(?:at|into|through|across)\b', match[1], maxsplit=1, flags=re.I)[0]
            for part in re.split(r'\b(?:and|or)\b', noun, flags=re.I):
                counted.update(_targets(part, parents, allow_modifier=True))
        for t in parents:
            if re.search(r'[一-鿿]', t) and re.search(rf'(?:多少|几)(?:个|名|位)?{re.escape(t)}|{re.escape(t)}(?:数|人数|数量)', text):
                counted.add(t)
    counted_links = frozenset(e for e in edges if e[2] in counted and len(counted) == 1 and e[:2] not in unique)
    # A pair of codes must be named in the request, never taken from a sample.
    code = _CODES.findall(text)
    codes = code[0] if (len(code) == 1 and code[0][1] != code[0][2]
                        and re.search(r'\b(?:only|nothing else|just|exactly)\b', text, re.I)) else None
    pair = _PAIR.findall(text.lower())
    paired = len(pair) == 1 and pair[0][0] in pair[0][1:] and pair[0][1] != pair[0][2]
    groups = _GROUP_UNIVERSE.findall(text)
    category = None
    if len(groups) == 1 and not re.search(r'\bonly (?:return|include|list|show|groups|categories)|\bexclude zero|只列出|排除零', text, re.I):
        category = groups[0][0] or groups[0][1]
    complete = requested_population(text, schema)
    if complete and not complete.references:
        complete = None
    if not (all_links or counted_links or codes or paired or category or complete):
        return None
    return PopulationRequest(all_links, counted_links, upper, average, missing, codes, paired, category, complete)


def _single_table(scope):
    if not isinstance(scope, Scope) or not isinstance(scope.expression, exp.Select) or len(scope.selected_sources) != 1:
        return None
    obj = next(iter(scope.selected_sources.values()))[1]
    return obj if isinstance(obj, exp.Table) and not (obj.db or obj.catalog) else None


def _one_group(scope):
    table = _single_table(scope)
    if table is None:
        return None
    group = scope.expression.args.get('group')
    if not group or len(group.expressions) != 1 or any(v for k, v in group.args.items() if k != 'expressions'):
        return None
    col = _unwrap(group.expressions[0])
    return _physical(scope, col) if isinstance(col, exp.Column) else None


def _outputs(root):
    """Follow only the actual outputs through simple derived columns and null defaults."""
    for item in root.expression.expressions:
        scope = root
        for _ in range(8):
            item = _unwrap(item)
            if isinstance(item, (exp.Round, exp.Cast, exp.Coalesce)):
                item = item.this
                continue
            yield scope, item
            if not isinstance(item, exp.Column):
                break
            src = _source(scope, item)
            if not isinstance(src, Scope):
                break
            item = _projected(src, item.name)
            if item is None:
                break
            scope = src


def _detail_average(scope, node, links):
    if not isinstance(node, exp.Avg) or not isinstance(node.this, exp.Column) or len(scope.selected_sources) != 1:
        return False
    sub = _source(scope, node.this)
    key = _one_group(sub)
    if not key or not any(e[:2] == key for e in links):
        return False
    # The denominator consists of existing groups only, not the named parent table.
    total = _unwrap(_projected(sub, node.this.name))
    return (isinstance(total, (exp.Sum, exp.Count)) and not sub.expression.args.get('having')
            and not scope.expression.args.get('where'))


def _child_threshold(root, term, edges):
    if not isinstance(term, exp.In) or not isinstance(term.this, exp.Column):
        return False
    sub = term.args.get('query')
    if not isinstance(sub, exp.Subquery):
        return False
    child = next((s for s in root.subquery_scopes if s.expression is sub.this), None)
    key = _one_group(child)
    parent = _physical(root, term.this)
    if not (key and parent and (*key, *parent) in edges):
        return False
    select = child.expression
    if len(select.expressions) != 1 or _unwrap(select.expressions[0]) != _unwrap(select.args['group'].expressions[0]):
        return False
    having = select.args.get('having')
    bound = _unwrap(having.this) if having else None
    # COUNT < positive limit, or <= a non-negative limit: zero is eligible.
    return (isinstance(bound, (exp.LT, exp.LTE)) and isinstance(bound.this, exp.Count)
            and isinstance(bound.expression, exp.Literal) and bound.expression.is_int
            and len(bound.expression.this) <= 12 and int(bound.expression.this) >= int(isinstance(bound, exp.LT)))


def _positive_child(root, term, links):
    if not isinstance(term, exp.Exists):
        return False
    child = next((s for s in root.subquery_scopes if s.expression is term.this), None)
    table = _single_table(child)
    if table is None or not (where := child.expression.args.get('where')):
        return False
    if any(isinstance(n, exp.AggFunc) for n in child.expression.expressions):
        return False
    for eq in _conjuncts(where.this):
        if not isinstance(eq, exp.EQ) or not all(isinstance(v, exp.Column) and v.table for v in (eq.this, eq.expression)):
            continue
        for local, outer in ((eq.this, eq.expression), (eq.expression, eq.this)):
            if outer not in child.external_columns:
                continue
            detail, parent = _physical(child, local), _physical(root, outer)
            if detail and parent and (*detail, *parent) in links:
                return True
    return False


def _row_count(scope, node, links):
    if not isinstance(node, exp.Count) or not isinstance(node.this, (exp.Star, exp.Column)):
        return False
    # Direct joins to the counted parent are already handled by aggregate_grain.
    sources = [s for _, s in scope.selected_sources.values()]
    # Without a join, a detail table can already have one row per target in
    # this slice. A repeating FK alone is insufficient for a final warning.
    if len(sources) < 2 or any(not isinstance(t, exp.Table) or t.db or t.catalog for t in sources):
        return False
    names = {_name(t.name) for t in sources}
    candidates = [e for e in links if e[0] in names and e[2] not in names]
    if len(candidates) != 1 or len(names) != len(sources) or any(j.side for j in scope.expression.args.get('joins') or []):
        return False
    detail = candidates[0][:2]
    if isinstance(node.this, exp.Column) and _physical(scope, node.this) != detail:
        return False
    group = scope.expression.args.get('group')
    if group and any(not isinstance(c, exp.Column) or _physical(scope, c) in (None, detail) for c in group.expressions):
        return False
    where = scope.expression.args.get('where')
    if where and any(_physical(scope, c) == detail for c in where.find_all(exp.Column)):
        return False
    return True


def _unrestricted_denominator(scope, node):
    """One conditional numerator over an unqualified whole-table COUNT(*)."""
    if not isinstance(node, exp.Div) or not _single_table(scope) or scope.expression.args.get('group'):
        return False
    denominator = _unwrap(node.expression)
    if not isinstance(denominator, exp.Count) or not isinstance(denominator.this, exp.Star):
        return False
    cases = list(node.this.find_all(exp.Case))
    if len(cases) != 1 or len(cases[0].args['ifs']) != 1 or not node.this.find(exp.Sum):
        return False
    cond = cases[0].args['ifs'][0].this
    if not (isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column) and cond.expression.is_string):
        return False
    where = scope.expression.args.get('where')
    return not where or not any(_name(c.name) == _name(cond.this.name) for c in where.find_all(exp.Column))


def _empty_group_risk(root, request):
    """Distinguish a catalogue of groups from conditions on members of a group."""
    query = root.expression
    group = query.args.get('group')
    if (not group or len(group.expressions) != 1 or query.args.get('having') or query.args.get('limit')
            or not isinstance(group.expressions[0], exp.Column)):
        return None
    key = group.expressions[0]
    physical = _physical(root, key)
    if not physical or not any(_unwrap(e) == key for e in query.expressions):
        return None
    counts = [_unwrap(c) for c in query.expressions if isinstance(_unwrap(c), exp.Count)]
    if len(counts) != 1:
        return None
    value = counts[0].this
    joins = query.args.get('joins') or []
    if (request.include_missing and isinstance(value, exp.Star) and len(joins) == 1
            and joins[0].side == 'LEFT' and not query.args.get('where')):
        on = _unwrap(joins[0].args.get('on'))
        if isinstance(on, exp.EQ) and all(isinstance(c, exp.Column) for c in (on.this, on.expression)):
            for detail, parent in ((on.this, on.expression), (on.expression, on.this)):
                child_key = _physical(root, detail)
                if (child_key and _physical(root, parent) == physical and (*child_key, *physical) in request.all_links
                        and detail.table == joins[0].this.alias_or_name):
                    return 'population_outer_count_star'
    where = query.args.get('where')
    if (not request.category or _words(request.category) != _words(key.name) or not where
            or not isinstance(value, (exp.Star, exp.Column, exp.Distinct))
            or value.find(exp.If, exp.Case) is not None):
        return None
    # Positive membership tests or required predicates on a joined detail
    # remove rows before COUNT. A parent-only population filter is not enough.
    aliases = {j.this.alias_or_name for j in joins if not j.side and j.kind in {'', 'INNER'}}
    for term in _conjuncts(where.this):
        if isinstance(term, exp.Exists):
            child = next((s for s in root.subquery_scopes if s.expression is term.this), None)
            if child and any(c.table and c.table == key.table for c in child.external_columns):
                return 'population_member_filter'
        if (isinstance(term, (exp.EQ, exp.GT, exp.LT, exp.GTE, exp.LTE)) and isinstance(term.this, exp.Column)
                and term.this.table in aliases and term.this.table != key.table and isinstance(term.expression, exp.Literal)):
            return 'population_member_filter'
    return None


def _extra_groups(root, frame, codes):
    field, *allowed = codes
    group = root.expression.args.get('group')
    if not group or len(group.expressions) != 1 or not isinstance(group.expressions[0], exp.Column):
        return False
    key = group.expressions[0]
    if _name(key.name) != _name(field):
        return False
    positions = [i for i,e in enumerate(root.expression.expressions) if _unwrap(e) == key]
    if len(positions) != 1:
        return False
    labels = frame.iloc[:, positions[0]].dropna()
    if not all(isinstance(x, str) for x in labels):
        return False
    seen = set(labels)
    return set(allowed) <= seen and bool(seen.difference(allowed))


def inspect_population_scope(request: PopulationRequest, sql: str, frame, dialect: str) -> dict | None:
    if (not request or dialect not in {'sqlite', 'duckdb'} or len(frame) > _MAX_CHECK_ROWS
            or not 0 < len(frame.columns) <= _MAX_COLUMNS):
        return None
    query = _parse_query_statement(sql, dialect)
    if (not isinstance(query, exp.Select) or len(query.expressions) != len(frame.columns)
            or any(c.is_star for c in query.expressions) or query.args.get('offset')):
        return None
    try:
        root = _root_scope(query)
        if not root:
            return None
        if request.codes and _extra_groups(root, frame, request.codes):
            return {'status': 'population_extra_groups'}
        if request.complete:
            finding = review_population_shortfall(query, dialect, frame, request.complete)
            if finding and finding['status'] == 'population_key_shortfall_observed':
                return finding
        if request.category or request.include_missing:
            risk = _empty_group_risk(root, request)
            if risk:
                return {'status': risk}
        where = query.args.get('where')
        if request.all_links and where and _single_table(root) is not None:
            terms = list(_conjuncts(where.this))
            if request.upper_count and any(_child_threshold(root, term, request.all_links) for term in terms):
                return {'status': 'population_zero_threshold'}
            if request.include_missing and any(_positive_child(root, term, request.all_links) for term in terms):
                return {'status': 'population_extra_qualification'}
        outputs = list(_outputs(root))
        if request.average and request.all_links and any(_detail_average(s, n, request.all_links) for s, n in outputs):
            return {'status': 'population_detail_average'}
        if request.paired_denominator and any(_unrestricted_denominator(s, n) for s, n in outputs):
            return {'status': 'population_whole_denominator'}
        counts = [(s, n) for s,n in outputs if isinstance(n, exp.Count)]
        if request.counted_links and len(counts) == 1 and _row_count(*counts[0], request.counted_links):
            return {'status': 'population_count_detail'}
    except (SqlglotError, RecursionError, TypeError, ValueError):
        return None
    return None


_REASONS = {
    'population_key_shortfall_observed': 'Fewer distinct parent keys were returned than the schema row count for the requested full population. Check coverage and source limits before changing the join.',
    'population_outer_count_star': 'COUNT(*) counts the null-extended row of a LEFT JOIN. Check whether an unmatched parent needs a zero count of non-null child keys.',
    'population_member_filter': 'A detail qualification is applied before grouping. For each requested category, check whether a conditional count should preserve groups with zero qualifying members.',
    'population_extra_groups': 'The result includes groups outside the explicitly requested pair of codes. Check the category filter.',
    'population_zero_threshold': 'The count threshold admits zero but the IN subquery starts from grouped details. Check parents without a matching detail.',
    'population_detail_average': 'The average includes only groups present in the detail table. Check whether the requested population includes parents with zero matching details. Missing amounts are not automatically zero.',
    'population_extra_qualification': 'The population explicitly includes missing details, but a positive correlated EXISTS requires a match. Check that this additional eligibility test is actually requested.',
    'population_whole_denominator': 'The numerator tests a category, but COUNT(*) can include categories beyond the named pair. Verify the denominator without presuming a binary domain.',
    'population_count_detail': 'The count uses detail records for an entity named in the request. Check whether its foreign key repeats within each output group; count distinct entity keys only if appropriate.',
}


def population_feedback(review: dict | None) -> str:
    reason = _REASONS.get((review or {}).get('status'))
    if not reason:
        return ''
    return (REPAIR_PREFIX + ' ' + reason + ' Keep any explicitly requested restrictions and row weights. '
            'Do not change a verified population. Execute any revised SQL before submitting.')
