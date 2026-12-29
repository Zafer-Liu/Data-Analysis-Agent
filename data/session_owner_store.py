"""Durable session -> account ownership ledger for hosted (multi-tenant) mode.

In-memory ``session_manager`` only knows sessions that are currently loaded
and loses them on restart or idle eviction.  This ledger lets the ownership
guard answer for a session that is not in memory without defaulting to
"allow".  It lives on the durable account volume, like ``auth.db``.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path


_LOCK = threading.RLock()
_DB_PATH: Path | None = None
# Session ids already confirmed in the ledger this process, to avoid a
# SQLite round-trip on every ownership check.
_KNOWN: dict[str, str] = {}


def _db_path() -> Path:
    global _DB_PATH
    if _DB_PATH is None:
        from infrastructure.paths import account_data_path
        _DB_PATH = account_data_path("session_owners.db")
    return _DB_PATH


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5.0)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS session_owners ("
        "session_id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    return conn


def claim(session_id: str, owner_user_id: str) -> None:
    """Record that *owner_user_id* owns *session_id* (first writer wins)."""
    sid = str(session_id or "").strip()
    uid = str(owner_user_id or "").strip()
    if not sid or not uid:
        return
    with _LOCK:
        if _KNOWN.get(sid) == uid:
            return
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO session_owners (session_id, owner_user_id) VALUES (?, ?)",
                (sid, uid),
            )
            conn.commit()
            row = conn.execute(
                "SELECT owner_user_id FROM session_owners WHERE session_id = ?", (sid,)
            ).fetchone()
            if row:
                _KNOWN[sid] = str(row[0])
        finally:
            conn.close()


def owner_of(session_id: str) -> str:
    """Return the recorded owner id, or ``""`` when the session is unknown."""
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    with _LOCK:
        if sid in _KNOWN:
            return _KNOWN[sid]
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT owner_user_id FROM session_owners WHERE session_id = ?", (sid,)
            ).fetchone()
            uid = str(row[0]) if row else ""
            if uid:
                _KNOWN[sid] = uid
            return uid
        finally:
            conn.close()


def claim_session(sess, owner_user_id: str) -> None:
    """Set ``sess.owner_user_id`` and persist the claim in the ledger."""
    uid = str(owner_user_id or "").strip()
    if sess is None or not uid:
        return
    sess.owner_user_id = uid
    claim(getattr(sess, "session_id", ""), uid)
