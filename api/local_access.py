"""Request-level local access policy and decorators.

Local and desktop modes trust the local browser/CLI.  Any request that reaches
the Flask app from outside loopback is rejected unless it carries the
deployment's ``BAA_LOCAL_TOKEN`` (header or the HttpOnly cookie established by
``/local-auth``).  Sensitive configuration changes (Hooks, stdio MCP servers,
workspace mounts) are additionally restricted to loopback requests so a
remote-token client cannot turn configuration into execution.
"""
from __future__ import annotations

from functools import wraps
from urllib.parse import urlsplit

from flask import jsonify, request

from infrastructure.local_access import (
    INTERNAL_OUTBOUND_HEADER,
    INTERNAL_USER_AGENT_PREFIXES,
    allow_remote_execution,
    configured_allowed_hosts,
    host_without_port,
    is_loopback_address,
    is_loopback_host,
    token_matches,
)

_PROXY_HEADERS = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
)


def _has_forwarding_headers() -> bool:
    headers = request.headers
    return any(name in headers for name in _PROXY_HEADERS)


def _authorization_token() -> str:
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-BAA-Token") or "").strip()


def request_has_valid_local_token() -> bool:
    return (
        token_matches(_authorization_token())
        or token_matches(request.cookies.get("baa_local_token"))
    )


def _origin_matches_host(origin: str) -> bool:
    if not origin:
        return True
    try:
        parsed = urlsplit(origin)
        request_parts = urlsplit(f"//{request.host}")
        if parsed.netloc.lower() == (request.host or "").strip().lower():
            return True
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        request_port = request_parts.port or (443 if request.scheme == "https" else 80)
    except ValueError:
        return False
    return (
        is_loopback_host(parsed.hostname or "")
        and is_loopback_host(request_parts.hostname or "")
        and origin_port == request_port
    )


def is_local_hostname() -> bool:
    hostname = host_without_port(request.host)
    return is_loopback_host(hostname) or hostname in configured_allowed_hosts()


def _is_internal_outbound_request() -> bool:
    """True when the request carries markers added by our own outbound HTTP clients."""
    if (request.headers.get(INTERNAL_OUTBOUND_HEADER) or "").strip():
        return True
    ua = (request.headers.get("User-Agent") or "").strip().lower()
    return ua.startswith(INTERNAL_USER_AGENT_PREFIXES)


def is_local_request_trusted() -> bool:
    """True only for direct loopback requests with a loopback Host header."""
    if _is_internal_outbound_request():
        return False
    if not is_loopback_address(request.remote_addr):
        return False
    if _has_forwarding_headers():
        return False
    if not is_local_hostname():
        return False
    if (request.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
        return False
    return _origin_matches_host((request.headers.get("Origin") or "").strip())


def is_local_execution_allowed() -> bool:
    """Loopback request, or token-authenticated remote request when opted in."""
    from infrastructure.paths import is_cloud_managed_runtime

    if is_cloud_managed_runtime():
        return False
    if is_local_request_trusted():
        return True
    return allow_remote_execution() and request_has_valid_local_token()


def is_restricted_remote_request() -> bool:
    """Local/desktop request without execution rights (not a hosted tenant)."""
    from flask import has_request_context
    from infrastructure.paths import is_cloud_managed_runtime

    return has_request_context() and not is_cloud_managed_runtime() and not is_local_execution_allowed()


def guard_local_state():
    """Blueprint guard for host state with a separate hosted ownership policy."""
    if is_restricted_remote_request():
        return _local_only_response()
    return None


def _local_only_response() -> tuple:
    return jsonify({
        "error": "该操作仅允许在本机发起",
        "code": "local_request_required",
    }), 403


def require_local_execution(view):
    """Restrict an operation to direct loopback requests.

    ``BAA_ALLOW_REMOTE_EXEC=1`` optionally lets token-authenticated remote
    clients reach these operations when a self-hosted deployment needs them.
    Managed cloud is always rejected.
    """
    @wraps(view)
    def wrapped(*args, **kwargs):
        from infrastructure.paths import is_cloud_managed_runtime

        if is_cloud_managed_runtime():
            return jsonify({
                "error": "托管云模式不支持此操作",
                "code": "cloud_config_read_only",
            }), 403
        if is_local_execution_allowed():
            return view(*args, **kwargs)
        return _local_only_response()
    return wrapped


def require_admin_or_local(view):
    """Allow deployment-level settings from local users or cloud admins."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        from infrastructure.paths import is_cloud_managed_runtime

        if is_cloud_managed_runtime():
            from .admin import is_admin_user
            from .auth import current_user

            user = current_user()
            if not user:
                return jsonify({"error": "请先登录", "needs_auth": True}), 401
            if not is_admin_user(user):
                return jsonify({"error": "not_found"}), 404
            return view(*args, **kwargs)
        if is_local_execution_allowed():
            return view(*args, **kwargs)
        return jsonify({
            "error": "该设置仅允许在本机修改",
            "code": "local_request_required",
        }), 403
    return wrapped
