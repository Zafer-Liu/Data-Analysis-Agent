"""Local opt-in policy for automatic public MCP reads, never inferred from a prompt."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import re

from agent.mcp_batch import GeoFilter, MAX_CODES, data360_stage, geo_filter
from infrastructure.public_web import public_link, validate_public_url


ROLES = frozenset({"data", "search", "reader"})
_NAME = re.compile(r"[a-zA-Z0-9_-]+")
_WRITE = re.compile(
    r"(?:^|_)(?:write|insert|add|append|create|modify|edit|update|upsert|set|remove|delete|drop|"
    r"destroy|send|submit|post|publish|upload|push|pay|purchase|trade|execute|exec|run|shell|"
    r"eval|install|deploy|grant|revoke|login|logout|token|password|secret|command|mutation)(?:_|$)"
)
_READ = re.compile(r"(?:^|_)(?:get|list|fetch|lookup|search|find|query|read|retrieve|describe|history|quote|prices|rates)(?:_|$)")
_PRIVATE_ARG = re.compile(
    r"(?:^|_)(?:file|files|filename|path|directory|env|headers?|cookie|auth|authorization|api_key|apikey|"
    r"password|secret|credentials?|payload|body|content|data|script|code_execution|sql|shell|command|"
    r"action|method|operation|callback|webhook|redirect|proxy|access_token|private_key|email)(?:_|$)"
)
_SECRET = re.compile(
    r'(?i)(?:bearer\s+|\bsk-[\w-]{12,}|(?:^|\s)[a-z]:[\\/]|(?:file|data|javascript)://|'
    r'\S+@\S+\.\S+|(?:^|[?&\s])(?:api[_-]?key|token|password|signature|secret)=|[\r\n\t])'
)


def _unsafe_field(key):
    name = _words(key)
    return name not in {'page_token', 'next_page_token'} and (
        _PRIVATE_ARG.search(name) or _WRITE.search(name)
    )


def _words(value):
    return re.sub(r"[.\-]+", "_", re.sub(r"([a-z])([A-Z])", r"\1_\2", value)).lower()


def signature(cfg, tool: dict) -> str:
    # Changing either the service identity or its actual contract invalidates a grant.
    identity = [cfg.server_id, cfg.transport, cfg.command, cfg.args, cfg.env, cfg.url, cfg.headers, tool]
    encoded = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def restriction(cfg, tool: dict) -> str:
    name = tool.get("name")
    if (not isinstance(name, str) or not _NAME.fullmatch(name) or not _NAME.fullmatch(cfg.server_id)
            or '__' in cfg.server_id or len(f'mcp__{cfg.server_id}__{name}') > 64):
        return "工具或服务器标识不适合自动调用"
    hints = tool.get("annotations") or {}
    if not isinstance(hints, dict) or hints.get("destructiveHint") or hints.get("readOnlyHint") is False:
        return "工具声明包含写入或破坏性操作"
    words = _words(name)
    if _WRITE.search(words) or (hints.get("readOnlyHint") is not True and not _READ.search(words)):
        return "未能识别为只读查询工具"
    schema = tool.get("inputSchema") or {}
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        return "不支持此参数结构"
    props = schema.get("properties", {})
    if not isinstance(props, dict) or not all(isinstance(value, dict) for value in props.values()):
        return "工具参数定义不完整"
    if any(_unsafe_field(key) for key in props):
        return "含文件、凭据、执行或写入参数，仅允许专用只读接口"
    return ""


@dataclass(frozen=True)
class ReadGrant:
    name: str
    role: str
    fingerprint: str
    keywords: tuple[str, ...] = ()
    parameters: tuple[str, ...] = ()
    geo: GeoFilter | None = None
    data360_stage: str = ''


def approved(cfg, tool) -> ReadGrant | None:
    if not cfg.enabled or restriction(cfg, tool):
        return None
    grants = getattr(cfg, 'acquisition', {})
    entry = grants.get(tool['name']) if isinstance(grants, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get('role'), str) or entry['role'] not in ROLES:
        return None
    if entry.get('fingerprint') != signature(cfg, tool):
        return None
    keywords = entry.get('keywords', [])
    return ReadGrant(f"mcp__{cfg.server_id}__{tool['name']}", entry['role'], entry['fingerprint'],
                     tuple(k for k in keywords if isinstance(k, str)) if isinstance(keywords, list) else (),
                     tuple((tool.get('inputSchema') or {}).get('properties', {})),
                     geo_filter(cfg, tool) if entry['role'] == 'data' else None,
                     data360_stage(cfg, tool))


class PublicArgumentError(ValueError):
    """Rejected before transmission. Never echo an argument into the model response."""


def _allows_blank(prop, value):
    if value is not None and value != {}:
        return False
    expected = 'null' if value is None else 'object'
    for option in (prop, *prop.get('anyOf', []), *prop.get('oneOf', [])):
        if not isinstance(option, dict):
            continue
        kind = option.get('type')
        if kind == expected or isinstance(kind, list) and expected in kind:
            if value is None or not (option.get('required') or option.get('minProperties')):
                return True
    return False


def validate_public_arguments(grant: ReadGrant, args: dict, schema: dict, observed_urls) -> None:
    """Allow bounded scalar filters, never an arbitrary request body or local file."""
    if not isinstance(args, dict) or len(args) > 24 or len(json.dumps(args, ensure_ascii=False)) > 3000:
        raise ValueError('只支持小范围的公开查询参数')
    props = schema.get('properties', {})
    saw_url = False
    for key, value in args.items():
        if key not in props or _unsafe_field(key):
            raise ValueError('包含未授权参数')
        if key not in schema.get('required', ()) and _allows_blank(props[key], value):
            continue
        values = value if isinstance(value, list) else [value]
        if len(values) > MAX_CODES:
            raise ValueError('不允许批量发送数据')
        if grant.geo and grant.geo.field == key:
            count = len(value.split(';')) if isinstance(value, str) else len(values)
            if count > grant.geo.limit:
                raise ValueError('本次地区数量超过上限')
        for item in values:
            if isinstance(item, (int, float)):
                if not math.isfinite(item):
                    raise ValueError('查询参数无效')
                continue
            if (not isinstance(item, str) or _SECRET.search(item) or
                    item.strip().startswith(('/', '\\', '~/', '../', '{', '['))):
                raise ValueError('禁止发送记录、文件路径或敏感参数')
            if _words(key) in {'url', 'urls', 'uri', 'link', 'page_url', 'target_url'} or '://' in item:
                url = public_link('', item)
                if grant.role != 'reader' or not url or url not in observed_urls or saw_url:
                    raise ValueError('网页 MCP 只能读取本轮发现的一个公开链接')
                validate_public_url(url)
                saw_url = True
            elif len(item) > 400:
                raise ValueError('请缩短查询关键词')
    if grant.role == 'reader' and not saw_url:
        raise ValueError('网页读取必须指定本轮已发现的公开链接')
