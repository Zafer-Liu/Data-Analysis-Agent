"""Advisory checks for joins on a requested complete population."""
from __future__ import annotations

from dataclasses import dataclass
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .metric_binding import _MAX_DEPTH, _MAX_SCOPES, _name, _projected, _source, _unwrap
from .schema_selection import _RELATIONSHIP, _terms


_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SCOPE_CHANGING_CLAUSES = ("where", "having", "qualify", "limit", "offset", "sample")
_POPULATION = re.compile(
    r"(?:\b(?:all(?:\s+of)?(?:\s+(?:the|our))?|every|each)\s+|(?:所有|全部|每个|每家|每一条)\s*)"
    r"([\w$]{1,64}(?:[ \t]+[\w$]{1,64}){0,2}?)"
    r"(?=\s*(?:[,.:;!?，。；：、]|\Z|\b(?:by|including|regardless|even|and\s+(?:each|every|all))\b))",
    re.IGNORECASE,
)
_TABLE = re.compile(r"Table: ([\w$]{1,64})(?: +\(([0-9]{1,12}) rows\))?")
_ROWS = re.compile(r"  Rows: ([0-9]{1,12})")


@dataclass(frozen=True)
class PopulationEvidence:
    table: str
    rows: int
    # (referencing table, foreign key, referenced column)
    references: frozenset[tuple[str, str, str]]


def requested_population(request: str, schema: str | None) -> PopulationEvidence | None:
    """Resolve an explicit full-set phrase against a single active schema snapshot.

    No data access, prompt interpolation, or guesses from table order. A declared
    relationship supports counting distinct keys even when detail rows multiply.
    """
    if not request or not schema or len(request) > 10_000 or len(schema) > 500_000:
        return None
    if re.search(r"\b(?:not|except|excluding|only|top\s+\d+)\b|不含|排除|仅限", request, re.I):
        return None
    phrases = [_terms(match[1]) for match in _POPULATION.finditer(request)]
    if not any(phrases):
        return None
    tables = {}
    links = []
    current = None
    for line in schema.splitlines():
        if line.startswith("Table:"):
            header = _TABLE.fullmatch(line)
            current = _name(header[1]) if header else None
            if current:
                if current in tables:
                    return None
                tables[current] = int(header[2]) if header[2] else None
        elif current and (count := _ROWS.fullmatch(line)):
            if tables[current] is not None:
                return None
            tables[current] = int(count[1])
        elif current and line.startswith("  Relationships: "):
            for relation in line.removeprefix("  Relationships: ").split("; "):
                match = _RELATIONSHIP.fullmatch(relation)
                if match and _name(match[1]) == current:
                    links.append(tuple(_name(item) for item in match.groups()))
    candidates = [name for name in tables if (terms := _terms(name)) and terms in phrases]
    if len(candidates) != 1:
        return None
    table = candidates[0]
    rows = tables[table]
    if not rows or rows > 10_000:
        return None
    refs = frozenset((child, fk, pk) for child, fk, parent, pk in links if parent == table and child != table)
    return PopulationEvidence(table, rows, refs)


def _key_projection(scope: Scope, name: str):
    projection = _projected(scope, name)
    if projection is not None:
        return _unwrap(projection)

    # A single input's unchanged wildcard can forward keys through a CTE.
    projections = scope.expression.expressions
    stars = [item for item in projections if item.is_star]
    if len(stars) != 1 or len(scope.selected_sources) != 1 or any(
        _name(item.output_name) == _name(name) for item in projections if not item.is_star
    ):
        return None
    star = stars[0]
    if isinstance(star, exp.Column) and not (star.db or star.catalog) and not any(star.this.args.values()):
        return exp.column(name, table=star.table)
    if isinstance(star, exp.Star) and not any(star.args.values()):
        return exp.column(name)
    return None


def _inner_join_keys(scope: Scope):
    """Yield unambiguous equalities between two physical table columns."""
    for join in scope.expression.args.get("joins") or ():
        predicate = _unwrap(join.args.get("on"))
        if join.side or join.method or join.kind not in {"", "INNER"} or not isinstance(predicate, exp.EQ):
            continue
        columns = (_unwrap(predicate.this), _unwrap(predicate.expression))
        if not all(isinstance(column, exp.Column) and column.table for column in columns):
            continue
        aliases = {_name(column.table) for column in columns}
        if len(aliases) != 2 or _name(join.this.alias_or_name) not in aliases:
            continue
        if all(isinstance(_source(scope, column), exp.Table) for column in columns):
            yield columns


def _key_joins(root: Scope, key_name: str):
    scope = root
    for _ in range(_MAX_DEPTH):
        select = scope.expression
        if not isinstance(select, exp.Select) or scope.outer_columns or any(
            select.args.get(clause) for clause in _SCOPE_CHANGING_CLAUSES
        ) or any(node.args.get("sample") for node, _ in scope.selected_sources.values()):
            return
        key = _key_projection(scope, key_name)
        if not isinstance(key, exp.Column):
            return
        source = _source(scope, key)
        if isinstance(source, exp.Table):
            for columns in _inner_join_keys(scope):
                if any(
                    (_name(column.table), _name(column.name)) == (_name(key.table), _name(key.name))
                    for column in columns
                ):
                    yield scope, columns
            return
        if not isinstance(source, Scope) or len(scope.selected_sources) != 1:
            return
        scope, key_name = source, key.name


def _root_scope(statement: exp.Select) -> Scope | None:
    if any(node.args.get("recursive") for node in statement.find_all(exp.With)):
        return None
    scopes = traverse_scope(statement)
    if scopes and len(scopes) <= _MAX_SCOPES and scopes[-1].expression is statement:
        return scopes[-1]
    return None


def review_population_join(statement: exp.Expression, dialect: str, population_key: object) -> str | None:
    """Flag a direct inner join on a key for an explicitly requested full population.

    The caller supplies the parsed, executed candidate and its unique output key
    from a frozen contract. The finding identifies a possible loss of coverage.
    """
    if dialect not in {"sqlite", "duckdb"} or not isinstance(statement, exp.Select):
        return None
    if not isinstance(population_key, str) or not _KEY.fullmatch(population_key):
        return None
    try:
        root = _root_scope(statement)
        if root is not None and next(_key_joins(root, population_key), None) is not None:
            return "population_inner_join_risk"
    except (SqlglotError, RecursionError):
        return None
    return None


def review_population_shortfall(statement, dialect: str, frame, evidence: PopulationEvidence) -> dict | None:
    """Compare a projected join key with the requested source's existing row count.

    Only a single, declared reference supports counting distinct projected keys.
    Otherwise fewer returned rows are a hint only, never a reason to force repair.
    """
    if dialect not in {"sqlite", "duckdb"} or not isinstance(statement, exp.Select):
        return None
    labels = list(frame.columns)
    if not 0 < len(frame) <= 10_000 or not 0 < len(labels) <= 16 or len(labels) != len(statement.expressions):
        return None
    if not all(isinstance(label, str) for label in labels) or len({_name(label) for label in labels}) != len(labels):
        return None
    if any(item.is_star for item in statement.expressions):
        return None
    try:
        root = _root_scope(statement)
        if root is None:
            return None
        candidates = set()
        for pos, label in enumerate(labels):
            if _name(statement.expressions[pos].output_name) != _name(label):
                continue
            for scope, (left, right) in _key_joins(root, label):
                for parent, child in ((left, right), (right, left)):
                    src, other = _source(scope, parent), _source(scope, child)
                    if src.db or src.catalog or other.db or other.catalog:
                        continue
                    if _name(src.name) != evidence.table or _name(other.name) == evidence.table:
                        continue
                    refs = {edge for edge in evidence.references if edge[0] == _name(other.name)}
                    if refs and refs != {(_name(other.name), _name(child.name), _name(parent.name))}:
                        continue
                    candidates.add((pos, bool(refs)))
        if len(candidates) != 1:
            return None
        pos, known_reference = candidates.pop()
        observed = int(frame.iloc[:, pos].nunique(dropna=True)) if known_reference else len(frame)
        if observed >= evidence.rows:
            return None
        return {
            "status": "population_key_shortfall_observed" if known_reference else "population_row_shortfall_observed",
            "expected_count": evidence.rows, "actual_count": observed,
        }
    except (SqlglotError, RecursionError, TypeError, ValueError):
        return None
