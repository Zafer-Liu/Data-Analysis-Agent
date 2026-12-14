# -*- coding: utf-8 -*-
"""Seed product knowledge under fresh, run-owned synthetic users."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

SYNTHETIC_USER_PREFIX = "eval-livesqlbench-"
SEEDED_MODES = ("kb-gated", "kb-open", "kb-tool")


def parse_children(value) -> tuple[int, ...]:
    """HKB uses -1 for leaves and lists (sometimes JSON-encoded) for children."""

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return ()
    if not isinstance(value, list):
        return ()
    return tuple(
        int(item) for item in value
        if type(item) is int and item >= 0 or isinstance(item, str) and item.isdecimal()
    )


def active_embed_mode() -> str:
    from Function.Knowledge import neural_embedder

    # get_embed_info would initialize the local model in some modes.
    return neural_embedder._embed_mode


def build_seed_records(rows: list[dict]) -> list[dict]:
    """Map HKB to metric definitions and context notes, with named dependencies."""

    names = {str(row["id"]): row["knowledge"] for row in rows}
    records = []
    for row in rows:
        description = str(row.get("description") or "").strip()
        definition = str(row.get("definition") or "").strip()
        children = [names[str(child)] for child in parse_children(row.get("children_knowledge")) if str(child) in names]
        dependency = f"Depends on: {'; '.join(children)}." if children else ""
        if row.get("type") == "calculation_knowledge":
            records.append({
                "table": "metrics", "name": row["knowledge"], "definition": definition,
                "notes": "\n".join(filter(None, (description, dependency))),
            })
        else:
            records.append({
                "table": "context_notes", "topic": row["knowledge"],
                "content": "\n".join(filter(None, (description, definition, dependency))),
            })
    return records


@dataclass(frozen=True)
class SeededKnowledge:
    user_id: str
    directory: Path
    counts: dict[str, int]

    def close(self) -> None:
        from Function.Knowledge.knowledge_base import knowledge_scope_dir

        scope = knowledge_scope_dir(user_id=self.user_id)
        if (not self.user_id.startswith(SYNTHETIC_USER_PREFIX)
                or scope.resolve() != self.directory or scope.is_symlink()):
            raise ValueError("refusing to remove a scope not owned by this run")
        shutil.rmtree(self.directory)


def seed_database(database: str, rows: list[dict], *, embed_mode: str = "hash") -> SeededKnowledge:
    """Seed one database without opening or overwriting any existing user's store."""

    from Function.Knowledge.knowledge_base import KnowledgeBase, knowledge_scope_dir

    if active_embed_mode() != embed_mode:
        raise ValueError(f"set BAA_EMBED_MODE={embed_mode} before importing product modules")
    user_id = f"{SYNTHETIC_USER_PREFIX}{uuid4().hex}"
    scope = knowledge_scope_dir(user_id=user_id)
    records = build_seed_records(rows)
    scope.mkdir(parents=True, exist_ok=False)
    try:
        with KnowledgeBase(user_id=user_id) as kb:
            category = kb.add_category(f"LiveSQLBench {database}")
            counts = kb.bulk_insert(records, category_id=category["id"])
    except BaseException:
        shutil.rmtree(scope)
        raise
    return SeededKnowledge(user_id, scope.resolve(), counts)


def search_as_product(seeded: SeededKnowledge, question: str) -> dict[str, list[str]]:
    """Run the product's Top-5 retrieval against this run's synthetic store."""

    from Function.Knowledge.knowledge_base import KnowledgeBase

    with KnowledgeBase(db_path=seeded.directory / "knowledge.db") as kb:
        found = kb.search(question, limit=5)
    return {
        "metrics": [row["name"] for row in found["metrics"]],
        "notes": [row["topic"] for row in found["notes"]],
    }
