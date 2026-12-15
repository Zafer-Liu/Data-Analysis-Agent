# -*- coding: utf-8 -*-
"""Question-aware schema compaction with foreign-key bridge preservation."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass


_TABLE_HEADER = re.compile(r"(?m)^Table:\s+(\S+)\s*$")
_RELATIONSHIP = re.compile(
    r"([A-Za-z_][\w$]*)\.([A-Za-z_][\w$]*)\s*->\s*"
    r"([A-Za-z_][\w$]*)\.([A-Za-z_][\w$]*)"
)
_WORD = re.compile(r"[a-z0-9]+|[一-鿿]{2,}", re.IGNORECASE)
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_COLUMN_LINE = re.compile(r'^\s{4,}["`\[]?([A-Za-z_][\w$]*)', re.MULTILINE)

_STOPWORDS = {
    "about", "after", "all", "also", "and", "answer", "any", "are", "ask",
    "based", "before", "between", "bird", "by", "call", "can", "case",
    "column", "columns", "compute", "connected", "contract", "data",
    "database", "declare", "detail", "did", "do", "does", "each", "end",
    "evidence", "exact", "exactly", "execute", "external", "final",
    "final_sql", "following", "for", "format", "from", "get", "give",
    "has", "have", "how", "in", "include", "into", "is", "it", "its",
    "join", "knowledge", "line", "list", "many", "more", "most", "much",
    "must", "never", "not", "of", "on", "one", "only", "or", "order",
    "other", "output", "per", "please", "query", "question", "requested",
    "result", "return", "same", "select", "show", "single", "sql", "table",
    "tables", "than", "that", "the", "their", "them", "these", "this",
    "through", "to", "top", "use", "using", "value", "values", "was",
    "what", "when", "where", "which", "who", "with", "without", "you",
}


@dataclass
class _SchemaBlock:
    name: str
    text: str
    index: int
    score: float = 0.0


def _terms(value: str) -> set[str]:
    text = _CAMEL_BOUNDARY.sub(r"\1 \2", str(value or ""))
    terms = set()
    for raw in _WORD.findall(text.casefold()):
        if raw in _STOPWORDS or len(raw) < 2 or raw.isdigit():
            continue
        term = raw
        if len(term) > 4 and term.endswith("ies"):
            term = term[:-3] + "y"
        elif len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
            term = term[:-1]
        if term not in _STOPWORDS:
            terms.add(term)
    return terms


def _phrase(value: str) -> str:
    return " ".join(_WORD.findall(str(value or "").casefold()))


def _base_table(name: str) -> str:
    cleaned = str(name or "").strip('"`[]')
    cleaned = re.sub(r"^src\d+__", "", cleaned, flags=re.IGNORECASE)
    return cleaned.rsplit(".", 1)[-1]


def _columns(text: str) -> list[str]:
    return _COLUMN_LINE.findall(text)


def _relationship_graph(
    blocks: list[_SchemaBlock],
) -> dict[str, set[str]]:
    names = {_base_table(block.name).casefold(): _base_table(block.name) for block in blocks}
    graph: dict[str, set[str]] = {name.casefold(): set() for name in names.values()}
    for block in blocks:
        for left_table, _left_col, right_table, _right_col in _RELATIONSHIP.findall(block.text):
            left = left_table.casefold()
            right = right_table.casefold()
            if left in graph and right in graph:
                graph[left].add(right)
                graph[right].add(left)
    return graph


def select_relevant_schema(
    schema: str,
    question: str,
    *,
    max_tables: int = 8,
    max_fk_extra: int = 2,
) -> str:
    """Keep relevant schema blocks, FK bridges, and names of omitted tables.

    This only changes the prompt returned by ``get_schema``. It never restricts
    query execution: ``get_table_detail`` remains the escape hatch for every
    omitted table. Short schemas are returned byte-for-byte unchanged.
    """

    text = str(schema or "")
    if not text.strip() or not str(question or "").strip():
        return text
    matches = list(_TABLE_HEADER.finditer(text))
    if len(matches) <= max_tables:
        return text

    prefix = text[: matches[0].start()].strip()
    blocks: list[_SchemaBlock] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        blocks.append(_SchemaBlock(match.group(1), text[match.start():end].strip(), index))

    question_text = str(question)
    question_terms = _terms(question_text)
    question_phrase = _phrase(question_text)
    block_terms = [_terms(block.text) for block in blocks]
    document_frequency = {
        term: sum(term in terms for terms in block_terms)
        for term in set().union(*block_terms)
    }

    for block, terms in zip(blocks, block_terms):
        base = _base_table(block.name)
        table_terms = _terms(base)
        column_terms = _terms(" ".join(_columns(block.text)))
        if _phrase(base) and _phrase(base) in question_phrase:
            block.score += 12.0
        for term in question_terms & terms:
            rarity = 1.0 + math.log((len(blocks) + 1) / (document_frequency[term] + 1))
            if term in table_terms:
                block.score += 3.0 * rarity
            elif term in column_terms:
                block.score += 1.25 * rarity
            else:
                block.score += 0.35 * rarity

    ranked = sorted(blocks, key=lambda block: (-block.score, block.index))
    selected = ranked[:max_tables]
    selected_keys = {_base_table(block.name).casefold() for block in selected}
    graph = _relationship_graph(blocks)

    bridge_candidates: list[tuple[float, int, _SchemaBlock]] = []
    for block in blocks:
        key = _base_table(block.name).casefold()
        if key in selected_keys:
            continue
        connections = len(graph.get(key, set()) & selected_keys)
        if connections:
            bridge_candidates.append((-(connections * 4.0 + block.score), block.index, block))
    for _score, _index, block in sorted(bridge_candidates)[:max_fk_extra]:
        selected.append(block)
        selected_keys.add(_base_table(block.name).casefold())

    selected.sort(key=lambda block: (-block.score, block.index))
    omitted = [
        block.name for block in blocks
        if _base_table(block.name).casefold() not in selected_keys
    ]
    note = (
        f"[Question-aware schema: showing {len(selected)} of {len(blocks)} tables. "
        "The selection is prompt-only and does not restrict query execution. "
        "Use get_table_detail(table_name) before querying an omitted table.]"
    )
    if omitted:
        note += "\nOmitted tables: " + ", ".join(omitted)
    parts = [note]
    if prefix:
        parts.append(prefix)
    parts.extend(block.text for block in selected)
    return "\n\n".join(parts)
