"""Check requested final decimal precision against observed cells, never against a gold result."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
from numbers import Integral, Real
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import build_scope

from .candidate_contract import REPAIR_PREFIX
from .metric_binding import _projection_chain, _unwrap
from .query_diagnostics import _MAX_CHECK_ROWS, _MAX_COLUMNS, _parse_query_statement


_WORDS = dict(zip('zero one two three four five six seven eight nine'.split(), range(10)))
_WORDS.update(zip('零一二三四五六七八九', range(10)))
_WORDS['两'] = 2
_PLACES = re.compile(
    r'\b(?:to|at|with) (\d{1,2}|[a-z]+) (?:decimals|decimal (?:places?|digits?))\b'
    r'|(?:四舍五入(?:到|至)?|保留|精确到)\s*(?:小数点后)?\s*([零一二两三四五六七八九]|\d{1,2})\s*位(?:小数)?', re.I,
)
_EXCLUDE = re.compile(
    r"\b(?:without|no|not|never|don['’]t) (?:(?:any|be|being|ever|further|additional) ){0,2}round|"
    r"\b(?:floor|ceil(?:ing)?|truncat\w*|"
    r"round(?:ed|ing)? (?:up|down)|half[- ]?(?:way|up|down|even)|ties? (?:to|away)|significant (?:figures?|digits?)|"
    r"formatted|format(?:ting)? as|as (?:a )?(?:string|text)|trailing zero\w*|leading zero\w*|decimal degrees?)\b|"
    r'不(?:要|用|许)?(?:取整|舍入|四舍五入|保留)|向[上下]取整|有效数字|截断|格式化|文本|字符串|补零|```', re.I,
)
_FORMAT = re.compile(r'%\.\d{1,2}f')
_FIXED = re.compile(r'[+-]?\d+(?:\.\d+)?')


@dataclass(frozen=True)
class NumericRequest:
    digits: int
    average: bool


def numeric_request(question: str) -> NumericRequest | None:
    if not question or len(question) > 10_000:
        return None
    text = ' '.join(question.lower().split())
    if _EXCLUDE.search(text):
        return None
    places = list(_PLACES.finditer(text))
    # Multiple instructions may apply to different outputs or intermediate values.
    if len(places) != 1 or re.match(r'\s*(?:before|prior to|然后|后再)', text[places[0].end():]):
        return None
    raw = places[0][1] or places[0][2]
    digits = int(raw) if raw.isdecimal() else _WORDS.get(raw)
    if digits is None or not 0 <= digits <= 10:
        return None
    # Require a local modifier on an average before mapping a multi-column
    # result. An earlier mention in a separate clause is not enough.
    average = bool(re.search(
        r'\b(?:average|mean)\b(?: (?!(?:and|or|then)\b)[\w-]+){0,2},? (?:rounded )?$|'
        r'平均(?:数|值)?[^，。和、；]{0,4}$', text[:places[0].start()],
    ))
    return NumericRequest(digits, average)


def _is_formatter(node) -> bool:
    if isinstance(node, exp.Anonymous) and node.name.lower() in {'printf', 'format'}:
        args = node.expressions
        return len(args) == 2 and args[0].is_string and bool(_FORMAT.fullmatch(args[0].this))
    if isinstance(node, exp.Cast) and node.is_type('TEXT', 'VARCHAR', 'CHAR'):
        return isinstance(_unwrap(node.this), (exp.Round, exp.Avg, exp.Sum, exp.Div, exp.Mul))
    return False


def _projection(query, request: NumericRequest):
    """Do not check keys, time fields, or unrelated columns by pandas dtype."""
    if any(col.is_star for col in query.expressions):
        return None
    scope = build_scope(query)
    if not scope:
        return None
    matches = []
    for index, col in enumerate(query.expressions):
        node = _unwrap(col)
        for _, projected in _projection_chain(scope, col, stop_at_outer_join=False):
            node = _unwrap(projected)
        if len(query.expressions) == 1:
            return index, node
        # Multiple columns: only bind a unique explicitly requested average.
        if request.average and isinstance(node, (exp.Avg, exp.Round, exp.Cast, exp.Anonymous)):
            if node.find(exp.Avg) is not None:
                matches.append((index, node))
    return matches[0] if len(matches) == 1 else None


def _excess(value, digits: int) -> bool:
    # Ignore representation noise within two floating point ULPs, not an arbitrary
    # percentage of the value (which could hide genuine cents on large amounts).
    if isinstance(value, Integral):
        return False
    if isinstance(value, Decimal):
        parts = value.as_tuple()
        extra = -parts.exponent - digits
        return extra > 0 and any(parts.digits[-extra:])
    number = float(value)
    rounded = round(number, digits)
    return abs(number - rounded) > 2 * math.ulp(number)


def inspect_numeric_output(request: NumericRequest, sql: str, frame, dialect: str) -> dict:
    """Audit only an unambiguous returned measure. Do not infer the rounding formula."""
    unknown = {'status': 'numeric_output_unknown'}
    if (request is None or dialect not in {'sqlite', 'duckdb'} or frame.empty
            or len(frame) > _MAX_CHECK_ROWS or len(frame.columns) > _MAX_COLUMNS):
        return unknown
    try:
        query = _parse_query_statement(sql, dialect)
        if not isinstance(query, exp.Select) or len(query.expressions) != len(frame.columns):
            return unknown
        match = _projection(query, request)
        if match is None:
            return unknown
        pos, node = match
        formatted = _is_formatter(node)
        values = frame.iloc[:, pos].dropna()
        if values.empty:
            return unknown
        excess = 0
        for value in values:
            if formatted:
                if not isinstance(value, str) or not _FIXED.fullmatch(value):
                    return unknown
            elif (isinstance(value, bool) or not isinstance(value, (Real, Decimal))
                  or not math.isfinite(value)):
                return unknown
            elif _excess(value, request.digits):
                excess += 1
        status = ('numeric_output_text' if formatted else
                  'numeric_precision_exceeded' if excess else 'numeric_precision_satisfied')
        return {'status': status, 'position': pos + 1, 'digits': request.digits,
                'values_checked': len(values), 'excess_values': excess}
    except (InvalidOperation, OverflowError, ValueError, TypeError, RecursionError, SqlglotError):
        return unknown


def numeric_feedback(review: dict) -> str:
    reason = {
        'numeric_output_text': 'The final calculation was formatted as text instead of a number.',
        'numeric_precision_exceeded': 'Some returned numbers have more decimal places than requested.',
    }.get(review.get('status'))
    if not reason:
        return ''
    return (f"{REPAIR_PREFIX} Output column {review['position']}: {reason} "
            f"Check the requested {review['digits']} decimal places on the final numeric output, "
            'not intermediate rows. Preserve the population, units, ranking and other outputs. '
            'Keep text only if explicitly requested. Execute any revised SQL before submitting.')
