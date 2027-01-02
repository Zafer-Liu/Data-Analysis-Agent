"""Agent-facing helper for validated Hooks configuration."""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

from agent.hooks.loader import load_settings, serialize_settings
from data.hooks_store import load_raw_settings, save_raw_settings
from infrastructure.paths import is_cloud_managed_runtime


_SAFE_PYTHON_FLAGS = frozenset({
    "-u", "-b", "-bb", "-B", "-E", "-I", "-s", "-S", "-q", "-O", "-OO", "-v",
})
_PY_VERSION_FLAG_RE = re.compile(r"-\d(?:\.\d+)?(?:-(?:32|64))?")


def configure_hooks_from_agent(
    settings: Any,
    *,
    merge: bool = True,
    reason: str = "",
    confirm_command_hooks: bool = False,
    local_execution_allowed: bool | None = None,
) -> str:
    """Validate and save hook settings proposed by the model."""
    if is_cloud_managed_runtime():
        raise ValueError("Hooks configuration is disabled in managed cloud")
    if local_execution_allowed is None:
        allowed = False
        try:
            from flask import has_request_context

            if has_request_context():
                from api.local_access import is_local_execution_allowed

                allowed = is_local_execution_allowed()
        except Exception:
            allowed = False
    else:
        allowed = bool(local_execution_allowed)
    if not allowed:
        raise ValueError("远程会话禁止修改本机 Hooks 配置（请在本机界面操作，或由管理员显式开启 BAA_ALLOW_REMOTE_EXEC=1）。")
    if not isinstance(settings, dict):
        raise ValueError("settings must be a JSON object")
    current = load_raw_settings()
    existing_allow_command = bool(current.get("allow_command_hooks", False))
    has_command_action = _has_command_action(settings)
    requested_enable = bool(settings.get("allow_command_hooks", False)) or bool(confirm_command_hooks)
    if not existing_allow_command and (requested_enable or has_command_action):
        raise ValueError(
            "对话工具不能自动启用命令钩子（allow_command_hooks），需先在浏览器外设置 BAA_ALLOW_COMMAND_HOOKS=1，重启服务并在本机「设置 → Hooks」手动开启。"
        )
    if has_command_action:
        if not confirm_command_hooks:
            raise ValueError("command hooks require confirm_command_hooks=true")
        _validate_command_hooks(settings)
    sanitized = dict(settings)
    if not existing_allow_command:
        sanitized["allow_command_hooks"] = False
    proposed = serialize_settings(load_settings(sanitized))
    final = _merge_settings(current, proposed) if merge else proposed
    # Never allow the agent tool to transition allow_command_hooks from False to True.
    final["allow_command_hooks"] = existing_allow_command and bool(
        proposed.get("allow_command_hooks", existing_allow_command)
    )
    saved = save_raw_settings(final)
    hook_ids = [str(item.get("id") or "") for item in saved.get("hooks") or []]
    return json.dumps({
        "ok": True,
        "message": "Hooks configuration saved.",
        "merge": bool(merge),
        "reason": str(reason or "")[:500],
        "command_hooks_enabled": bool(saved.get("allow_command_hooks", False)),
        "hook_count": len(hook_ids),
        "hook_ids": hook_ids,
    }, ensure_ascii=False, indent=2)


def _merge_settings(current: dict[str, Any], proposed: dict[str, Any]) -> dict[str, Any]:
    existing_hooks = [
        item for item in (current.get("hooks") or [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    ]
    merged_by_id = {str(item.get("id")): item for item in existing_hooks}
    for item in proposed.get("hooks") or []:
        merged_by_id[str(item.get("id"))] = item
    return {
        "enabled": bool(proposed.get("enabled", current.get("enabled", True))),
        "allow_command_hooks": bool(current.get("allow_command_hooks", False)),
        "hooks": list(merged_by_id.values()),
    }


def _has_command_action(settings: dict[str, Any]) -> bool:
    for hook in settings.get("hooks") or []:
        if not isinstance(hook, dict):
            continue
        action = hook.get("action") if isinstance(hook.get("action"), dict) else {}
        if str(action.get("type") or "").strip() == "command":
            return True
    return False


def _contains_command_hooks(settings: dict[str, Any]) -> bool:
    return bool(settings.get("allow_command_hooks", False)) or _has_command_action(settings)


def _validate_command_hooks(settings: dict[str, Any]) -> None:
    for hook in settings.get("hooks") or []:
        if not isinstance(hook, dict):
            continue
        action = hook.get("action") if isinstance(hook.get("action"), dict) else {}
        if str(action.get("type") or "").strip() != "command":
            continue
        command = str(action.get("command") or "").strip()
        _validate_python_command(command)


def _validate_python_command(command: str) -> None:
    if not command:
        raise ValueError("command hook requires action.command")
    if any(ch in command for ch in ("\r", "\n", "\x00")):
        raise ValueError("command hook must not contain newline or NUL characters")
    if re.search(r"[&|;<>()`]", command) or "$(" in command:
        raise ValueError("command hook must be a simple Python script invocation without shell operators")
    try:
        parts = shlex.split(command, posix=os.name != "nt")
    except ValueError as exc:
        raise ValueError(f"invalid command hook syntax: {exc}") from exc
    parts = [_strip_quotes(part) for part in parts if _strip_quotes(part)]
    if len(parts) < 2:
        raise ValueError("command hook must call a Python script, e.g. python path/to/script.py")
    exe = Path(parts[0]).name.lower()
    if exe not in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}:
        raise ValueError("command hook auto-configuration only supports Python executables")
    script = _find_script_arg(parts[1:], is_py_launcher=exe in {"py", "py.exe"})
    if not script:
        raise ValueError("command hook must include a .py script path")
    if any(ch in script for ch in ("$", "\r", "\n", "\x00")):
        raise ValueError("the Python script path cannot contain variables or control characters")
    if not script.lower().endswith(".py"):
        raise ValueError("command hook script must end with .py")
    if not Path(script).expanduser().is_file():
        raise ValueError(f"command hook script file does not exist: {script}")


def _find_script_arg(args: list[str], *, is_py_launcher: bool = False) -> str:
    for arg in args:
        if arg in _SAFE_PYTHON_FLAGS:
            continue
        if is_py_launcher and _PY_VERSION_FLAG_RE.fullmatch(arg):
            continue
        if arg.startswith("-"):
            raise ValueError(
                "Python 命令钩子禁止使用 -c / -m 或不受支持的解释器选项，请直接指定真实存在的 .py 脚本文件"
            )
        return arg
    return ""


def _strip_quotes(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text
