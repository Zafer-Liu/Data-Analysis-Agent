"""Qualify an executed candidate's column-count review against the user request."""
from __future__ import annotations

from dataclasses import dataclass
import re


_LEADING_EXACT_COUNT = re.compile(
    r"(?:(?:please[ \t]+)?(?:return|output)[ \t]+exactly[ \t]+"
    r"(?P<english>[1-9][0-9]?)[ \t]+columns?"
    r"|(?:请[ \t]*)?(?:只|仅)(?:返回|输出)[ \t]*(?P<chinese>[1-9][0-9]?)[ \t]*列)"
    r"(?=[ \t]*(?:[.:。：\r\n]|\Z))",
    re.IGNORECASE,
)


def explicit_projection_column_count(request_text: str) -> int | None:
    """Recognize a leading exact column-count instruction in user text."""
    match = _LEADING_EXACT_COUNT.match(request_text.lstrip())
    if match is None:
        return None
    return int(match.group("english") or match.group("chinese"))


@dataclass(frozen=True)
class ProjectionEvidence:
    """Bounded evidence from the actual request, not the planner or returned data."""

    exact_count: int | None = None
    listed_count: int | None = None
    open_ended: bool = False


_DISPLAY_CLAUSE = re.compile(
    r"^(?:(?:please\s+)?(?:show|list|display|return|output|provide)\s+|(?:请)?(?:列出|显示|返回|输出)\s*)(.+)$",
    re.IGNORECASE,
)
_OPEN_LIST = re.compile(
    r"\b(?:containing|including|such as|at least|among others|for example|etc)\b|包含|包括|至少|例如|等(?:字段|列)?$",
    re.IGNORECASE,
)
_AMBIGUOUS_LIST = re.compile(
    r"\b(?:or|between|if|otherwise|where|with|sort(?:ed)? by|order(?:ed)? by|rank(?:ed)? by|"
    r"group(?:ed)? by|top\s+\d+|as well as|per table|at most|labels?|values? of|"
    r"(?:ratio|difference|sum|average|mean|product|correlation) (?:of|between))\b"
    r"|或者|以及其他|不超过|排序|排名|之间|[\[\]{}:：;；'\"`/]|\.\.\.",
    re.IGNORECASE,
)
_LIST_SEPARATOR = re.compile(r"\s*(?:[,，、](?:\s*and\b)?|\band\b|以及|和)\s*", re.IGNORECASE)


def projection_request_evidence(request_text: str) -> ProjectionEvidence:
    """A simple display enumeration can corroborate a plan, never create a hard limit.

    Work only on a single imperative output clause. Don't count the words in
    filters, examples, label definitions, or a separate ordering instruction.
    """
    if not request_text or len(request_text) > 10_000:
        return ProjectionEvidence()
    exact = explicit_projection_column_count(request_text)
    if exact is not None:
        return ProjectionEvidence(exact_count=exact)
    if re.search(r"```|\bexamples?\s*:|示例[：:]", request_text, re.I):
        return ProjectionEvidence()
    clauses = [
        match[1] for sentence in re.split(r"[。！？\r\n]|[.!?](?=\s|$)", request_text)
        if (match := _DISPLAY_CLAUSE.fullmatch(sentence.strip()))
    ]
    if len(clauses) != 1 or len(clauses[0]) > 1024:
        return ProjectionEvidence()
    clause = clauses[0]
    if _OPEN_LIST.search(clause):
        return ProjectionEvidence(open_ended=True)
    # Parenthesized abbreviations are part of a name, not additional fields.
    clause = re.sub(r"\([A-Za-z][A-Za-z0-9_]{0,15}\)", "", clause)
    if _AMBIGUOUS_LIST.search(clause) or any(ch in clause for ch in "()（）"):
        return ProjectionEvidence()
    items = _LIST_SEPARATOR.split(clause)
    if not 2 <= len(items) <= 16 or any(not item.strip() for item in items):
        return ProjectionEvidence()
    return ProjectionEvidence(listed_count=len(items))


def is_scalar_profile(statement, labels, requested: list[str]) -> bool:
    """Recognize a narrow count/range result with no requested output names."""
    from sqlglot import exp

    if not isinstance(statement, exp.Select) or not statement.args.get("from_"):
        return False
    if any(statement.args.get(key) is not None for key in (
        "group", "having", "qualify", "limit", "offset", "windows", "distinct",
    )):
        return False
    if len(statement.expressions) != len(labels) or not 0 < len(labels) < len(requested):
        return False
    if not all(isinstance(name, str) and name.strip() for name in labels):
        return False
    observed = {name.strip().casefold() for name in labels}
    if len(observed) != len(labels) or not observed.isdisjoint(name.strip().casefold() for name in requested):
        return False
    for item in statement.expressions:
        node = item.this if isinstance(item, exp.Alias) else item
        # Multi-argument MIN/MAX can be scalar functions in SQLite.
        if not isinstance(node, (exp.Count, exp.Min, exp.Max)) or node.expressions:
            return False
    return True


def query_review_for_model(shape: dict) -> dict | None:
    """Defer presentation-only hints for scalar probes; leave the full audit intact."""
    review = shape.get("output_review")
    if not review or not shape.get("reviewed_statement_key"):
        return review
    columns = review.get("columns", {})
    if (
        not columns.get("scalar_profile") or columns.get("status") != "column_count_mismatch"
        or columns["actual_count"] >= columns["expected_count"]
    ):
        return review
    visible = dict(review)
    del visible["columns"]
    if visible.get("order_by", {}).get("status") == "missing_order_by":
        del visible["order_by"]
    return visible or None


def qualify_projection_review(
    review: dict, *, explicit_column_count: int | None = None,
    evidence: ProjectionEvidence | None = None, protect_unknown: bool = True,
) -> dict:
    """Keep independent diagnostics intact when a frozen column list is unreliable."""
    columns = review.get("columns", {})
    if columns.get("status") != "column_count_mismatch":
        return review

    evidence = evidence or ProjectionEvidence(exact_count=explicit_column_count)
    expected, actual = columns["expected_count"], columns["actual_count"]
    if evidence.exact_count is not None:
        if evidence.exact_count == expected:
            return review
        if evidence.exact_count != actual:
            # The explicit request, not the model's estimate, determines the correction.
            return {**review, "columns": {**columns, "expected_count": evidence.exact_count}}
        status = "projection_count_conflicts_with_request"
    elif actual <= expected:
        return review  # Preserve missing outputs, including a separately requested rank.
    elif evidence.open_ended:
        status = "unknown_projection_scope"
    elif evidence.listed_count == expected:
        return review
    elif evidence.listed_count is not None and evidence.listed_count >= actual:
        status = "projection_count_conflicts_with_request"
    elif protect_unknown:
        status = "unknown_projection_scope"
    else:
        return review

    return {**review, "columns": {**columns, "status": status}}
