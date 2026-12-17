"""Final-only review of requested display fields vs. intermediate SQL expressions."""
from __future__ import annotations

from collections import deque
import re

from .candidate_contract import MAX_CONTRACT_REQUEST_CHARS, REPAIR_PREFIX
from .query_diagnostics import _MAX_SQL_CHARS, _parse_query_statement
from .sql_layout import matches_sql_layout


PROJECTION_ROLES_MODE = "projection_roles"

# A mention in a predicate, ordering clause or example is not a display request.
_FULL_NAME = re.compile(
    r"\b(?:give|show|list|provide|return|output|display|tell|send|need|want)\b"
    r"(?:(?!\b(?:with|whose|where|by|known|documented|having|using|without|has|have|not)\b)[^.!?;\n]){0,90}"
    r"\bfull names?\b|(?:返回|显示|列出|给出|输出|提供)(?:(?!按|根据|具有|不含|不要|不需要)[^。！？；\n]){0,35}(?:全名|姓名)",
    re.I,
)
_SEPARATE = re.compile(
    r"\b(?:separate(?:ly)?|split|(?:two|individual|2) (?:columns|fields|parts)|"
    r"first names?|last names?|given names?|family names?|forenames?|surnames?)\b"
    r"|分别|拆[分开]|分列|单独|两列|姓和名|姓与名|姓、名", re.I,
)
_MORE_OUTPUTS = re.compile(
    r"\b(?:also|along with|together with|as well as|include|including|showing|reporting|plus|"
    r"additional|breakdown|per|each|group(?:ed)? by|numerators?|denominators?|with (?:their|its)|"
    r"and (?:their|its|the|how|what|which|give|return|show|list))\b"
    r"|同时|另外|以及|一并|并(?:给出|显示|返回|列出|提供)|分别|每[个种类]|各自|分组|明细|分子|分母", re.I,
)
_EXTREME = re.compile(
    r"^(?:list|show|which|who|find|give)\b.{1,140}\b(?:with|have|has|having) (?:the )?"
    r"(?:highest|lowest|fewest|most|least|largest|smallest)\b|"
    r"^(?:list|show|find|give) (?:the )?(?:top|bottom) \d+ .{1,60}\bby\b|"
    r"^(?:列出|给出|查询|显示|哪些|哪个|找出).{0,50}(?:最多|最少|最高|最低|前\d+名)", re.I,
)


def requested_role(request: str) -> str | None:
    """Recognize only narrow output intents; never infer a count from a whole prompt."""
    if not request or len(request) > MAX_CONTRACT_REQUEST_CHARS:
        return None
    text = re.sub(r"\s+", " ", request).strip()
    if re.search(
        r"```|\bexamples?\s*:|\b(?:exactly|only) \d+ (?:fields?|columns?)|示例[：:]|\d+\s*列|"
        r"\b(?:not|never|don['’]t) (?:show|list|give|output|display|return|include)\b|(?:不要|无需|不必)(?:显示|返回|列出|提供|输出)",
        text, re.I,
    ):
        return None
    if _FULL_NAME.search(text):
        # An instruction about the order *inside* the name is not a request for two fields.
        fields = re.sub(r"\((?:forename|first name|given name) then (?:surname|last name|family name)\)", "", text, flags=re.I)
        return None if _SEPARATE.search(fields) else "full_name"

    clauses = [s.strip() for s in re.split(r"[。！？；;]|[.?!](?=\s|$)", text) if s.strip()]
    if not clauses or len(clauses[0]) > 350:
        return None
    head, *rest = clauses
    head = re.sub(r"^(?:please |请)", "", head, flags=re.I)
    if _MORE_OUTPUTS.search(head):
        return None
    if not rest and re.search(
        r"\bwhich\b.+\b(?:more|fewer|less)\b.+\band by how (?:many|much)$|"
        r"(?:谁|哪个).{0,50}(?:更多|更少|更高|更低)[，, ]*(?:多|少|相差)多少$", head, re.I,
    ):
        if not re.search(r"\b(?:totals?|counts?|show|report|give|list|amounts?|numbers?)\b|总数|数量|金额", head, re.I):
            return "difference"
    if not rest and re.fullmatch(
        r"what (?:percentage|percent|proportion|fraction) of .+|.{1,60}(?:占比|百分比|比例)(?:是多少|为多少)?",
        head, re.I,
    ):
        if not re.search(r"\b(?:count|counts|totals?|numbers?|how many)\b|总数|数量|个数", head, re.I):
            return "share"
    head = re.sub(r",\s*(?:highest|lowest|largest|smallest) first$", "", head, flags=re.I)
    if _EXTREME.search(head) and not re.search(r"\band\b|\balongside\b|[,，、]|和|及其", head, re.I):
        tie_rule = (r"break .{0,50}ties by [\w -]+|include all .{1,60} tied for the (?:minimum|maximum)"
                    r"|包含所有并列项|并列的全部列出")
        if all(re.fullmatch(tie_rule, s, re.I) and not re.search(r"\band\b", s, re.I) for s in rest):
            return "extreme"
    return None


def _name_key(name: str) -> str:
    return re.sub(r"[ _-]", "", name.casefold())


def _helper_for_rank(statement, measure) -> bool:
    """The same projected aggregate must actually choose the winners."""
    from sqlglot import exp

    expr = measure.unalias()
    if not isinstance(expr, (exp.Count, exp.Avg, exp.Sum, exp.Min, exp.Max)):
        return False
    order = statement.args.get("order")
    if order and statement.args.get("limit") and order.expressions:
        first = order.expressions[0].this
        if first == expr or (
            isinstance(first, exp.Column) and not first.table and measure.alias
            and first.name.casefold() == measure.alias.casefold()
        ):
            return True
    having = statement.args.get("having")
    if not having or not isinstance(having.this, exp.EQ) or having.this.this != expr:
        return False
    other = having.this.expression
    return isinstance(other, exp.Subquery) and isinstance(other.this, exp.Select) and (
        len(other.this.expressions) == 1 and isinstance(other.this.expressions[0].unalias(), (exp.Min, exp.Max))
    )


def _conflict(role: str, statement) -> str | None:
    from sqlglot import exp

    outputs = statement.expressions
    fields = [item.unalias() for item in outputs]
    if role == "full_name":
        parts = [field for field in fields if isinstance(field, exp.Column)]
        if any(_name_key(item.alias_or_name) in {"fullname", "姓名", "全名"} for item in outputs):
            return None
        first = [col for col in parts if _name_key(col.name) in {"firstname", "givenname", "forename", "名"}]
        last = [col for col in parts if _name_key(col.name) in {"lastname", "familyname", "surname", "姓"}]
        if len(first) != 1 or len(last) != 1 or first[0].table != last[0].table:
            return None
        if not first[0].table and statement.args.get("joins"):
            return None
        # A composed display value can use any alias, not just 'full_name'.
        for field in fields:
            names = {col.name for col in field.find_all(exp.Column)}
            if {first[0].name, last[0].name} <= names:
                return None
        return "split_full_name"
    elif role == "share" and len(fields) in (2, 3) and not statement.args.get("group"):
        ratios = [field for field in fields if isinstance(field, exp.Div)]
        if len(ratios) == 1:
            ratio = ratios[0]
            if not ratio.find(exp.Subquery, exp.Window) and all(
                isinstance(field, (exp.Sum, exp.Count)) and any(node == field for node in ratio.walk())
                for field in fields if field is not ratio
            ):
                return "share_components_exposed"
    elif role == "difference" and len(fields) == 3:
        entity, value, gap = fields
        if (isinstance(entity, exp.Column) and isinstance(value, (exp.Column, exp.Count, exp.Sum))
                and isinstance(gap, exp.Sub) and value in (gap.this, gap.expression)):
            return "comparison_input_exposed"
    elif role == "extreme" and len(fields) == 2 and isinstance(fields[0], exp.Column):
        if _helper_for_rank(statement, outputs[1]):
            return "ranking_measure_exposed"
    return None


_GUIDANCE = {
    "split_full_name": (
        "The request asks for a full name, but the query returns given and family names separately. "
        "Return one full-name field in the requested order, preserving identity, missing parts and all other requested fields."
    ),
    "share_components_exposed": (
        "The request asks for a share. Its numerator or denominator is also returned separately. "
        "Keep the calculation and scale, but omit intermediate counts unless explicitly requested."
    ),
    "comparison_input_exposed": (
        "The request asks which entity and by how much. Keep the entity and difference; "
        "do not expose the input total unless separately requested."
    ),
    "ranking_measure_exposed": (
        "The aggregate used to select the winners is also returned. Keep the measure in the ranking logic "
        "and preserve ties and population, but omit it from the display unless explicitly requested."
    ),
}


def role_feedback(status: str, *, grain_issue: str = "") -> str:
    issue = _GUIDANCE.get(status)
    if not issue:
        return ""
    if grain_issue:
        return (REPAIR_PREFIX + " Check both issues on this same candidate against the original request. "
                + issue + " Also recheck the previously flagged aggregate. " + grain_issue
                + " Preserve the requested population, filters, ties and any intentional row weighting. "
                "If needed, make both changes together and execute the revised SQL before submitting it.")
    return (REPAIR_PREFIX + " " + issue + " Check the original request first. If a change is needed, "
            "execute the revised SQL before submitting it. Do not change other details.")


class ProjectionRoleReview:
    """Turn-local successful reads only. No result values or SQL enter feedback or audit."""

    def __init__(self, source, role: str):
        self.source = source
        self.role = role
        # One iteration may dispatch multiple reads. Keep a bounded history
        # without limiting the candidate to the most recent exploration.
        self._reads = deque(maxlen=64)

    def observe(self, source, sql: str, width: int) -> None:
        if source is self.source and sql and len(sql) <= _MAX_SQL_CHARS:
            self._reads.append((sql.strip().removesuffix(";").strip(), width))

    def review(self, sql: str) -> str | None:
        # Match the query tool's local DuckDB default. Calling get_capabilities()
        # here could reconcile mounts while reviewing an already-finished read.
        dialect = getattr(self.source, "query_dialect", "duckdb")
        if not self._reads or not sql or len(sql) > _MAX_SQL_CHARS or dialect not in {"sqlite", "duckdb"}:
            return None
        submitted = sql.strip().removesuffix(";").strip()
        statement = _parse_query_statement(submitted, dialect)
        if statement is None:
            return None
        from sqlglot import exp
        if (not isinstance(statement, exp.Select) or not statement.args.get("from_")
                or any(item.is_star for item in statement.expressions)):
            return None
        for executed, width in reversed(self._reads):
            if matches_sql_layout(executed, submitted, statement, dialect):
                if not width or width != len(statement.expressions):
                    return None
                return _conflict(self.role, statement) or "no_projection_role_conflict"
        return None
