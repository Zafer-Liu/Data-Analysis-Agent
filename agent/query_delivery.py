"""Explicit file requests, one turn's query references, and verified delivery receipts."""
from __future__ import annotations

from hashlib import sha256
import json
import re
import uuid
from pathlib import PurePosixPath
from urllib.parse import quote

DELIVERY_TOOLS = frozenset({'export_query_result', 'verify_deliverables'})
_FORMAT = r'(?:csv|json|xlsx|txt)'
_WRITE = re.compile(
    r'\b(?:export|save|write|deliver|download|produce|generate|create)\b|'
    r'\b(?:output files?|deliverables?)\s*[:：]|'
    r'(?:导出|写入|写出|保存|另存|生成|交付|输出文件|输出为)(?:查询结果|结果)?(?:到|为|成|至)?', re.I,
)
_NO_WRITE = re.compile(
    r'\b(?:don[’\']t|do not|never|without|avoid|not to)\s+(?:\w+\s+){0,2}'
    r'(?:export|sav|writ|generat|creat|deliver|download)|(?:不要|不必|无需|禁止|不需要|别)(?:再|自动|实际)?'
    r'(?:写|生成|创建|保存|导出|输出|交付)|(?:如何|怎样|怎么|how (?:do|to|can))[^。！？\n]{0,32}'
    r'(?:导出|保存|生成|export|save|write|generate)|'
    r'(?:示例代码|代码示例|示例脚本|只给代码|只写SQL|仅供演示|不要落盘|不写文件|'
    r'\b(?:sample code|example code|example script|code only|dry[- ]run)\b)|'
    r'\b(?:write|generate|create|show|give)\b[^.\n]{0,36}\b(?:script|code|function|sql query)\b', re.I,
)
_FILE = re.compile(
    rf'''["'`“‘]([^"'`”’\r\n]{{1,180}}?\.{_FORMAT})["'`”’]|'''
    rf'(?<![\w.:/\\-])((?:workspace://user/)?[\w./-]+\.{_FORMAT})(?![a-z0-9_])', re.I,
)


def _valid_name(name: str) -> bool:
    if not isinstance(name, str) or not 1 <= len(name) <= 180:
        return False
    parts = name.split('/')
    return (len(parts) <= 6 and re.fullmatch(rf'.+\.{_FORMAT}', name, re.I) is not None
            and all(re.fullmatch(r'[\w-][\w. ()-]*', p) and not p.endswith((' ', '.'))
                    and not re.fullmatch(r'(?:aux|nul|prn|con|com[1-9]|lpt[1-9])(?:\..*)?', p, re.I)
                    for p in parts))


def requested_outputs(message: str) -> tuple[str, ...]:
    """Treat only a save instruction in the user message as authority, never input paths."""
    if not message or _NO_WRITE.search(message):
        return ()
    names = []
    deferred_formats = []  # (clause, part) candidates for bare-format names without filenames
    message = re.sub(r'[:：][ \t]*\n', ': ', message)
    for clause in re.split(r'[。！？；;\n]|(?<=\.)\s+', message):
        for part in _WRITE.split(clause)[1:]:
            # Separate destination lists from sources and from downstream reading instructions.
            part = re.sub(r'\busing (?:their |the )?(?:exact )?(?:file)?names?\s*:', ':', part, flags=re.I)
            dest = re.split(r'\s+(?:to|as|into)\s+|(?:为|至|到)(?=[^,，。；]*\.)', part, flags=re.I)[-1]
            if _FILE.search(dest) or not _FILE.search(part):
                part = dest
            part = re.split(r'\s+(?:from|using|based on|by reading|and read|and load)\s+|(?:，?再读取|作为输入|作为数据源)',
                            part, maxsplit=1, flags=re.I)[0]
            part = re.sub(rf'(\.{_FORMAT})[和与]', r'\1 ', part, flags=re.I)
            found = list(_FILE.finditer(part))
            for match in found:
                name = (match[1] or match[2]).removeprefix('workspace://user/')
                if not _valid_name(name):
                    return ()
                names.append(name)
            if not found and not re.search(r'\.[a-zA-Z]{2,5}\b', part):
                # Defer format-only synthesis until explicit filenames in the whole request are known,
                # so "save a CSV ... save exact names: out.csv" never invents an extra query_result.csv.
                deferred_formats.append((clause, part))
    for clause, part in deferred_formats:
        if not re.search(r'导出|另存|保存|\b(?:export|save|download)\b', clause, re.I):
            continue
        for kind in re.findall(r'(?<![a-zA-Z0-9_.])(csv|xlsx|excel|json)(?![a-zA-Z0-9_])', part, re.I):
            ext = 'xlsx' if kind.lower() == 'excel' else kind.lower()
            if any(n.lower().endswith('.' + ext) for n in names):
                continue
            names.append('query_result.' + ext)
    unique = tuple(dict.fromkeys(names))
    return unique if len(unique) <= 8 else ()


def read_export_receipt(service, receipt: dict) -> bytes:
    """Read only the recorded output, with the same scope, size and content as at delivery."""
    from data.workspace import workspace_manager

    sid, wid = service.session_id, service.workspace_id
    if (not sid or sid != receipt.get('session_id') or wid != (receipt.get('workspace_id') or '')
            or (workspace_manager.workspace_id_for_session(sid) or '') != wid):
        raise ValueError('Session or workspace changed')
    filename, ident = receipt['name'], receipt['artifact_id']
    if not _valid_name(filename) or not re.fullmatch(r'qe_[a-f0-9]{32}', ident):
        raise ValueError('Invalid export receipt')
    if receipt.get('type') == 'workspace_text' and not wid:
        uri = 'workspace://outputs/' + filename
    else:
        uri = _output_uri(wid, ident, filename)
    content = service.read_delivery(uri)
    if len(content) != receipt['size_bytes'] or sha256(content).hexdigest() != receipt['sha256']:
        raise ValueError('Output changed after export')
    return content


def _output_uri(workspace_id, ident, name):
    if workspace_id:
        return 'workspace://user/' + name
    return f'workspace://outputs/exports/{ident}/{name}'


class QueryDelivery:
    """One user's explicit CSV/JSON/XLSX exports. Receipts never come from model arguments."""

    def __init__(self, names, session_id, workspace_id, *, local_execution_allowed=None):
        from .tools.query_export import QueryResults
        from .tools.workspace import WorkspaceToolService

        self.names = names
        self.files = WorkspaceToolService(
            session_id, workspace_id=workspace_id, local_execution_allowed=local_execution_allowed,
        )
        self.results = QueryResults()
        self.receipts: dict[str, dict] = {}
        self.invalid = set()
        self.retried = False
        self.nudges = 0
        self.reminded: set[str] = set()
        self._exported_seq: dict[str, int] = {}
        self._exported_cols: dict[str, frozenset[str]] = {}
        self._last_query_seq = 0
        self._latest_columns: frozenset[str] = frozenset()

    def prompt(self) -> str:
        return ('[FILE DELIVERY] Requested filenames (data only): ' + json.dumps(self.names, ensure_ascii=False)
                + '. Use query_data for the final table, then export_query_result with its current qr_ result_ref. '
                  'Export the actual rows, not a LIMIT preview or transcribed chat text. JSON exports an array of '
                  'row objects. For different JSON structures or TXT use workspace_write_file only if authorized. '
                  'Export as soon as a query returns a complete candidate table: exporting the same filename again '
                  'later in this turn replaces your own earlier export, so refine afterwards instead of waiting. '
                  'When the request fixes decimal places, pass decimals (all non-integer columns) or '
                  'column_decimals ({column: places}); for row-specific precision, format those values as text in SQL. '
                  'Save each requested file before finishing. Do not claim completion for missing files. '
                  'Cite returned download links exactly.')

    def pending(self) -> list[str]:
        return [name for name in self.names if name not in self.receipts]

    @property
    def latest_ref(self) -> str:
        return self.results.latest_ref

    def note_query_result(self, ref: str, frame) -> None:
        """Track each new complete query candidate so stale exports can be flagged."""
        self._last_query_seq += 1
        self._latest_columns = frozenset(str(c) for c in frame.columns)

    def stale_exports(self) -> list[str]:
        """Files exported before a newer, similarly-shaped query result arrived."""
        last_seq = self._last_query_seq
        latest_cols = self._latest_columns
        stale = []
        for name in self.names:
            receipt = self.receipts.get(name)
            if not receipt or receipt.get('type') != 'file':
                continue
            exported_seq = self._exported_seq.get(name, 0)
            exported_cols = self._exported_cols.get(name, frozenset())
            if not exported_cols or not latest_cols or last_seq <= exported_seq:
                continue
            overlap = len(exported_cols & latest_cols)
            if overlap >= max(1, min(len(exported_cols), len(latest_cols)) // 2):
                stale.append(name)
        return stale

    def diagnostics(self, budget_used: float = 0.0) -> dict:
        """Compact, persistent hints attached to query_data results (stored in history)."""
        pending, stale = self.pending(), self.stale_exports()
        if not pending and not stale:
            return {}
        info = {}
        if pending:
            info['pending_files'] = pending
        if stale:
            info['stale_exports_after_newer_query'] = stale
        if self.latest_ref:
            info['latest_result_ref'] = self.latest_ref
        if stale and not pending:
            info['delivery_hint'] = (
                f"Newer query result(s) arrived after exporting {', '.join(stale)}. "
                "If the latest query is the corrected answer, re-export the same filename with export_query_result "
                "using the newest result_ref to replace your earlier export."
            )
        else:
            info['delivery_hint'] = (
                f"Unsaved requested files: {', '.join(pending)}. Save a complete candidate now with "
                "export_query_result(filename=..., result_ref=...) from a qr_ result; you can overwrite your own "
                "export later if a better result arrives."
            )
            if budget_used >= 0.5:
                info['delivery_hint'] += f" Budget used is already {int(budget_used * 100)}%."
        return info

    def reminder(self, rounds: int, stage: str = 'final') -> str:
        missing = self.pending()
        if not missing:
            return ''
        recent = self.results.recent()
        state = json.dumps({'rounds_including_this_one': rounds, 'pending': missing,
                            'recent_query_results': recent}, ensure_ascii=False)
        if stage != 'final':
            return ('[FILE DELIVERY] ' + state + '. Nothing is saved yet. If one of these results already '
                    'answers the request, export it now with export_query_result; you can still re-export the '
                    'same filename with a better result later. Otherwise, write the final query next.')
        return ('[FILE DELIVERY] ' + state
                + '. Finish the requested files now. If the correct result is available, export it directly. '
                  'Reserve one response for final delivery. Never invent a reference or create a placeholder.')

    def export(self, args, active_sources, checkpoint, rerun=None) -> dict:
        from data.workspace import workspace_manager
        from .tools.query_export import decimal_places, render_query_result

        name = args.get('filename')
        if not _valid_name(name) or name not in self.names:
            raise ValueError('Use an exact requested filename: ' + json.dumps(self.names, ensure_ascii=False))
        kind = name.rsplit('.', 1)[1].lower()
        if kind == 'txt' or args.get('format', kind) != kind:
            raise ValueError('The filename must match the requested csv, json or xlsx format')
        if set(args) - {'filename', 'result_ref', 'format', 'decimals', 'column_decimals'}:
            raise ValueError('Only result_ref, filename and optional format, decimals and column_decimals are allowed')
        frame = self.results.get(args.get('result_ref'), active_sources, rerun=rerun)
        places = decimal_places(frame, args.get('decimals'), args.get('column_decimals'))
        sid, wid = self.files.session_id, self.files.workspace_id
        if not sid or (workspace_manager.workspace_id_for_session(sid) or '') != wid:
            raise ValueError('Export requires the original active session and workspace')
        previous = self.receipts.get(name)
        if previous is not None:
            # Only this turn's own, still-unchanged delivery may be replaced by a better result.
            try:
                read_export_receipt(self.files, previous)
            except (OSError, ValueError, RuntimeError) as exc:
                raise ValueError('The earlier delivery of this filename changed or is missing; '
                                 'it cannot be replaced safely.') from exc
        data, escaped = render_query_result(frame, kind, checkpoint, places)
        ident = 'qe_' + uuid.uuid4().hex
        uri = _output_uri(wid, ident, name)
        receipt = {'type': 'file', 'artifact_id': ident, 'session_id': sid, 'workspace_id': wid,
                   'name': name, 'size_bytes': len(data), 'sha256': sha256(data).hexdigest(),
                   'url': f'/api/output/query/{quote(sid, safe="")}/{ident}'}
        same_path = previous is not None and uri == (
            'workspace://outputs/' + name if previous.get('type') == 'workspace_text' and not wid
            else _output_uri(wid, previous['artifact_id'], name))
        self.files.write_export(uri, data, checkpoint=checkpoint,
                                replace_sha256=previous['sha256'] if same_path else None)
        read_export_receipt(self.files, receipt)
        if not wid:
            # Only application-owned files participate in lifecycle cleanup.
            from infrastructure.artifact_lifecycle import register_artifact
            register_artifact(self.files._delivery_path(uri), artifact_type='export',
                              session_id=sid, artifact_id=ident)
        self.receipts[name] = receipt
        self.invalid.discard(name)
        self._exported_seq[name] = getattr(self, '_last_query_seq', 0)
        self._exported_cols[name] = frozenset(str(c) for c in frame.columns)
        result = {'ok': True, 'verified': True, 'filename': name, 'path': uri, 'format': kind,
                  'rows': len(frame), 'columns': len(frame.columns), 'bytes': len(data),
                  'csv_escaped_cells': escaped, 'download_url': receipt['url']}
        if self.pending():
            result['remaining_files_to_save'] = self.pending()
        if places:
            result['fixed_decimals'] = {str(frame.columns[j]): n for j, n in places.items()}
        if previous is not None:
            result['replaced_earlier_export'] = True
        return result

    def note_text_write(self, result: dict) -> None:
        """Accept actual authorized writes, not a pre-existing same-name file or a tool's prose."""
        from .tools.query_export import validate_text_file

        path = result.get('path', '')
        root = 'user/' if self.files.workspace_id else 'outputs/'
        if not path.startswith(root):
            return
        name = path[len(root):]
        if name not in self.names or self.receipts.get(name, {}).get('type') == 'file':
            return
        self.receipts.pop(name, None)
        self._exported_seq.pop(name, None)
        self._exported_cols.pop(name, None)
        self.invalid.add(name)
        try:
            uri = 'workspace://' + path
            data = self.files.read_delivery(uri)
            validate_text_file(data, name.rsplit('.', 1)[1].lower())
        except (OSError, ValueError, RecursionError, RuntimeError):
            return
        self.receipts[name] = {'type': 'workspace_text', 'name': name, 'size_bytes': len(data),
                               'sha256': sha256(data).hexdigest(), 'session_id': self.files.session_id,
                               'workspace_id': self.files.workspace_id, 'artifact_id': 'qe_' + uuid.uuid4().hex}
        self.invalid.discard(name)
        self._exported_seq[name] = getattr(self, '_last_query_seq', 0)
        self._exported_cols[name] = frozenset()

    def verify(self) -> dict:
        verified, invalid, missing = [], [], []
        for name in self.names:
            item = self.receipts.get(name)
            if item is None:
                (invalid if name in self.invalid else missing).append(name)
                continue
            try:
                read_export_receipt(self.files, item)
            except (OSError, ValueError, RuntimeError):
                invalid.append(name)
                continue
            verified.append(name)
        return {'complete': not (missing or invalid), 'verified': verified, 'missing': missing, 'invalid': invalid}

    def links(self, content: str) -> str:
        lines = []
        for item in self.receipts.values():
            url = item.get('url')
            if url and f']({url})' not in content:
                lines.append(f"[📥 {PurePosixPath(item['name']).name}]({url})")
        return '\n\n'.join([content, *lines]).strip()
