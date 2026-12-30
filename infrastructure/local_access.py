"""Loopback and local-access helpers shared by API guards and launchers.

Local and desktop modes are single-user modes that trust requests originating
from the local machine.  These helpers centralise loopback detection and the
optional ``BAA_LOCAL_TOKEN`` handling so every entry point applies one policy.
"""
from __future__ import annotations

import hmac
import ipaddress
import os
import socket
import threading
from urllib.parse import urlsplit

_LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})

# Markers stamped onto internal server-side outbound HTTP requests so that
# loopback self-calls can never satisfy is_local_request_trusted().
INTERNAL_OUTBOUND_HEADER = "X-BAA-Internal-Outbound"
INTERNAL_OUTBOUND_HEADER_VALUE = "1"
INTERNAL_USER_AGENT_PREFIXES = ("sageagent-",)

_LISTEN_ENDPOINTS_LOCK = threading.Lock()
_REGISTERED_LISTEN_ENDPOINTS: set[tuple[str, int]] = set()


def register_app_listen_endpoint(host: str, port: int) -> None:
    """Record a host/port that this application server is listening on."""
    try:
        port_int = int(port)
    except (TypeError, ValueError):
        return
    if port_int <= 0 or port_int > 65535:
        return
    clean_host = host_without_port(host).strip("[]").rstrip(".")
    with _LISTEN_ENDPOINTS_LOCK:
        _REGISTERED_LISTEN_ENDPOINTS.add((clean_host, port_int))


def clear_registered_listen_endpoints() -> None:
    """Clear registered listening endpoints (used by tests)."""
    with _LISTEN_ENDPOINTS_LOCK:
        _REGISTERED_LISTEN_ENDPOINTS.clear()


def _default_env_port() -> int:
    raw = (os.environ.get("PORT") or os.environ.get("AGENT_PORT") or "5001").strip()
    try:
        port = int(raw)
        if 0 < port <= 65535:
            return port
    except ValueError:
        pass
    return 5001


def _parse_host_port(host_header: str) -> tuple[str, int | None]:
    raw = str(host_header or "").strip()
    if not raw:
        return "", None
    try:
        parts = urlsplit(f"//{raw}")
        host = (parts.hostname or "").strip().lower().rstrip(".")
        port = parts.port
        return host, port
    except ValueError:
        return host_without_port(raw).strip("[]").rstrip("."), None


def _normalize_ip(value: str):
    raw = normalize_remote_address(value).strip("[]")
    if not raw:
        return None
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr


def _is_loopback_or_unspecified_ip(addr) -> bool:
    return bool(addr is not None and (addr.is_loopback or addr.is_unspecified))


def is_self_app_url(
    url: str,
    *,
    request_host: str = "",
    server_port: int | str | None = None,
) -> bool:
    """True when ``url`` targets this application's own listening host and port."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return False
    target_host = (parts.hostname or "").strip().lower().rstrip(".")
    if not target_host:
        return False
    try:
        target_port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return False

    if not request_host and server_port is None:
        try:
            from flask import has_request_context, request as flask_request

            if has_request_context():
                request_host = flask_request.host or ""
                server_port = flask_request.environ.get("SERVER_PORT")
        except Exception:
            pass

    with _LISTEN_ENDPOINTS_LOCK:
        registered = set(_REGISTERED_LISTEN_ENDPOINTS)

    candidate_ports: set[int] = {_default_env_port()}
    for _, reg_port in registered:
        candidate_ports.add(reg_port)

    req_host_name, req_host_port = _parse_host_port(request_host)
    if req_host_port is not None and 0 < req_host_port <= 65535:
        candidate_ports.add(req_host_port)
    if server_port is not None:
        try:
            sp = int(str(server_port).strip())
            if 0 < sp <= 65535:
                candidate_ports.add(sp)
        except ValueError:
            pass

    if target_port not in candidate_ports:
        return False

    if target_host == "localhost" or target_host.endswith(".localhost"):
        return True

    candidate_hosts: set[str] = set()
    candidate_ips = set()

    def _add_candidate_host(raw: str) -> None:
        h = host_without_port(raw).strip("[]").rstrip(".")
        if not h or h == "*":
            return
        candidate_hosts.add(h)
        ip = _normalize_ip(h)
        if ip is not None and not ip.is_unspecified:
            candidate_ips.add(ip)

    for reg_host, _ in registered:
        _add_candidate_host(reg_host)
    env_host = (os.environ.get("BAA_HOST") or "").strip()
    if env_host:
        _add_candidate_host(env_host)
    if req_host_name:
        _add_candidate_host(req_host_name)

    if target_host in candidate_hosts:
        return True

    target_ip = _normalize_ip(target_host)
    if target_ip is not None:
        return _is_loopback_or_unspecified_ip(target_ip) or target_ip in candidate_ips

    try:
        infos = socket.getaddrinfo(target_host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for item in infos:
        resolved = _normalize_ip(str(item[4][0] or ""))
        if resolved is None:
            continue
        if _is_loopback_or_unspecified_ip(resolved) or resolved in candidate_ips:
            return True
    return False


def host_without_port(value: str) -> str:
    """Return a lower-case hostname without its port (IPv6 aware)."""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw
    if raw.count(":") == 1:
        return raw.rsplit(":", 1)[0]
    return raw


def is_loopback_host(value: str) -> bool:
    """True for loopback bind addresses/names (127.0.0.0/8, ::1, localhost)."""
    host = host_without_port(value).strip("[]").rstrip(".")
    if not host:
        return False
    if host in _LOOPBACK_HOSTNAMES:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def normalize_remote_address(value: str | None) -> str:
    """Strip an optional IPv6 scope identifier from a client address."""
    return str(value or "").strip().split("%", 1)[0].strip()


def is_loopback_address(value: str | None) -> bool:
    """True when a client address belongs to the loopback range."""
    raw = normalize_remote_address(value).strip("[]")
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def local_access_token() -> str:
    return (os.environ.get("BAA_LOCAL_TOKEN") or "").strip()


def token_matches(candidate: str | None) -> bool:
    expected = local_access_token()
    supplied = str(candidate or "").strip()
    if not expected or not supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def allow_remote_execution() -> bool:
    """Explicit opt-in for token-authenticated remote access to local config."""
    return os.environ.get("BAA_ALLOW_REMOTE_EXEC") == "1"


def configured_allowed_hosts() -> frozenset[str]:
    """Loopback hostnames plus optional ``BAA_ALLOWED_HOSTS`` entries."""
    hosts = set(_LOOPBACK_HOSTNAMES)
    extra = os.environ.get("BAA_ALLOWED_HOSTS") or ""
    for item in extra.split(","):
        host = host_without_port(item.strip())
        if host:
            hosts.add(host)
    return frozenset(hosts)
