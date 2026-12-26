#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import json
import logging
import threading
from uuid import uuid4
from functools import wraps
from pathlib import Path
from typing import Dict, Optional, List, Literal
from dataclasses import dataclass, field, asdict
from infrastructure.paths import runtime_config_path

log = logging.getLogger(__name__)

MCP_CONFIG_FILE = runtime_config_path("mcp_config.json", "LLM/mcp_config.json")
CONFIG_DIR = MCP_CONFIG_FILE.parent


@dataclass
class MCPServerConfig:
    server_id: str
    label: str
    transport: Literal["stdio", "sse"]
    enabled: bool = True
    description: str = ""
    # stdio fields
    command: str = ""
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    # sse fields
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    # Per-tool approvals, bound to the server configuration and live tool definition.
    acquisition: Dict[str, dict] = field(default_factory=dict)


def _serialized(fn):
    @wraps(fn)
    def locked(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return locked


class MCPConfigManager:
    def __init__(self):
        self.servers: Dict[str, MCPServerConfig] = {}
        self._lock = threading.RLock()
        self._load()

    def _load(self):
        self.servers = {}
        if MCP_CONFIG_FILE.exists():
            try:
                with open(MCP_CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for sid, cfg in data.get("servers", {}).items():
                    self.servers[sid] = MCPServerConfig(**cfg)
            except Exception as e:
                log.error("[MCP] 加载配置失败: %s", e)

    def _save(self, replacement=None) -> bool:
        tmp = MCP_CONFIG_FILE.with_name(f'.{MCP_CONFIG_FILE.name}.{uuid4().hex}.tmp')
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            servers = {sid: asdict(cfg) for sid, cfg in self.servers.items()}
            if replacement is not None:
                servers[replacement.server_id] = asdict(replacement)
            with tmp.open('x', encoding='utf-8', newline='\n') as stream:
                json.dump({'servers': servers}, stream, indent=2, ensure_ascii=False)
                stream.write('\n')
            os.replace(tmp, MCP_CONFIG_FILE)
            return True
        except Exception as e:
            log.error("[MCP] 保存配置失败: %s", e)
            return False
        finally:
            tmp.unlink(missing_ok=True)

    def set_acquisition(self, cfg, tool_name, grant) -> tuple[bool, str]:
        """Persist before publishing to the configuration shared by a live connection."""
        from dataclasses import replace
        with self._lock:
            if self.servers.get(cfg.server_id) is not cfg:
                return False, '服务器配置已变更，请重新加载'
            entries = dict(cfg.acquisition)
            if grant is None:
                entries.pop(tool_name, None)
            else:
                entries[tool_name] = grant
            if not self._save(replace(cfg, acquisition=entries)):
                return False, '保存授权失败'
            cfg.acquisition = entries
            return True, '已更新只读授权'

    @_serialized
    def add_server(self, config: MCPServerConfig) -> tuple[bool, str]:
        if not config.server_id or not config.server_id.strip():
            return False, "server_id 不能为空"
        if config.server_id in self.servers:
            return False, f"服务器 '{config.server_id}' 已存在"
        if config.transport not in ("stdio", "sse"):
            return False, f"不支持的 transport: {config.transport}"
        self.servers[config.server_id] = config
        if self._save():
            return True, f"服务器 '{config.server_id}' 已添加"
        del self.servers[config.server_id]
        return False, "保存配置失败"

    @_serialized
    def update_server(self, server_id: str, **kwargs) -> tuple[bool, str]:
        if server_id not in self.servers:
            return False, f"服务器 '{server_id}' 不存在"
        old = self.servers[server_id]
        import dataclasses
        updates = {k: v for k, v in kwargs.items() if k in {
            'label', 'description', 'transport', 'command', 'args', 'env', 'url', 'headers',
        }}
        if any(k not in {'label', 'description'} and v != getattr(old, k) for k, v in updates.items()):
            updates['acquisition'] = {}
        updated = dataclasses.replace(old, **updates)
        self.servers[server_id] = updated
        if self._save():
            return True, "已更新"
        self.servers[server_id] = old
        return False, "保存配置失败"

    @_serialized
    def remove_server(self, server_id: str) -> tuple[bool, str]:
        if server_id not in self.servers:
            return False, f"服务器 '{server_id}' 不存在"
        cfg = self.servers.pop(server_id)
        if self._save():
            return True, f"服务器 '{server_id}' 已删除"
        self.servers[server_id] = cfg
        return False, "保存配置失败"

    def set_enabled(self, server_id: str, enabled: bool) -> tuple[bool, str]:
        if server_id not in self.servers:
            return False, f"服务器 '{server_id}' 不存在"
        from dataclasses import replace
        with self._lock:
            cfg = self.servers[server_id]
            grants = cfg.acquisition if enabled else {}
            if not self._save(replace(cfg, enabled=enabled, acquisition=grants)):
                return False, '保存配置失败'
            cfg.enabled = enabled
            cfg.acquisition = grants
            return True, '已更新'

    def get_server(self, server_id: str) -> Optional[MCPServerConfig]:
        return self.servers.get(server_id)

    def list_servers(self) -> Dict[str, dict]:
        return {sid: asdict(cfg) for sid, cfg in self.servers.items()}

    def get_enabled_servers(self) -> List[MCPServerConfig]:
        return [cfg for cfg in self.servers.values() if cfg.enabled]


_mcp_config_manager: Optional[MCPConfigManager] = None


def get_mcp_config_manager() -> MCPConfigManager:
    global _mcp_config_manager
    if _mcp_config_manager is None:
        _mcp_config_manager = MCPConfigManager()
    return _mcp_config_manager
