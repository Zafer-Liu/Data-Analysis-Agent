"""Replay the published SQLite submissions. Standard library only; no model calls."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

HERE = Path(__file__).resolve().parent


def check_digest(path: Path, expected: str) -> None:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise ValueError(f'Unexpected SHA-256: {path.name}')


def load_by_id(path: Path) -> dict[int, dict]:
    rows = {}
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            qid = row['question_id']
            if type(qid) is not int or qid in rows:
                raise ValueError(f'Invalid or duplicate question_id in {path.name}')
            rows[qid] = row
    return rows


def authorize(action, arg1, arg2, database, trigger):
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or '').lower() in {
        'load_extension', 'readfile', 'writefile', 'fts3_tokenizer',
    }:
        return sqlite3.SQLITE_DENY
    if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def execute(path: Path, sql: str, timeout: int) -> set[tuple]:
    # Open a fresh, read-only connection per statement. No fallback to another database.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA query_only=ON')
        conn.set_authorizer(authorize)
        deadline = time.monotonic() + timeout
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100_000)
        return set(conn.execute(sql))


def verify(questions: Path, root: Path) -> bool:
    manifest = json.loads((HERE / 'scoring-manifest.json').read_text(encoding='utf-8'))
    predictions = HERE / 'sqlite-predictions.jsonl'
    check_digest(questions, manifest['dataset_sha256'])
    check_digest(predictions, manifest['predictions_sha256'])
    gold, pred = load_by_id(questions), load_by_id(predictions)
    if set(gold) != set(range(500)) or set(pred) != set(gold):
        raise ValueError('Expected the same 500 question IDs (0–499) in both inputs')

    dbs = {}
    for db, sha in manifest['databases_sha256'].items():
        path = (root / db / f'{db}.sqlite').resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError('Database path outside fixture directory')
        check_digest(path, sha)
        dbs[db] = path

    total = Counter(n=0, submitted=0, matches=0)
    by_db = defaultdict(Counter)
    by_level = defaultdict(Counter)
    errors = []
    timeout = manifest['inference']['statement_timeout_seconds']
    for qid in range(500):
        task, answer = gold[qid], pred[qid]
        db = task['db_id']
        if db not in dbs or answer['db_id'] != db:
            raise ValueError(f'Database mismatch for question {qid}')
        sql = answer['sql']
        hit = False
        if sql is not None:
            if not isinstance(sql, str) or not sql.strip():
                raise ValueError(f'Expected SQL or null for question {qid}')
            try:
                result = execute(dbs[db], sql, timeout)
            except sqlite3.Error:
                errors.append(qid)  # Failed predictions stay in the denominator.
            else:
                try:
                    reference = execute(dbs[db], task['SQL'], timeout)
                except sqlite3.Error as exc:
                    raise ValueError(f'Cannot verify the reference for question {qid}') from exc
                hit = result == reference
        for bucket in (total, by_db[db], by_level[task['difficulty']]):
            bucket.update(n=1, submitted=int(sql is not None), matches=int(hit))

    actual = {**total, 'ex_percent': 100 * total['matches'] / total['n'],
              'by_difficulty': dict(by_level), 'by_database': dict(by_db)}
    print(json.dumps({'sqlite_version': sqlite3.sqlite_version, 'prediction_errors': errors,
                      'observed': actual}, sort_keys=True, indent=2))
    return not errors and actual == manifest['expected']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--questions', required=True, type=Path, help='Pinned mini_dev_sqlite.jsonl')
    parser.add_argument('--db-root', required=True, type=Path, help='Root containing DB/DB.sqlite')
    args = parser.parse_args()
    if not verify(args.questions, args.db_root.resolve(strict=True)):
        raise SystemExit('Replay differs from the recorded results. Check the SQLite version and time limits.')
