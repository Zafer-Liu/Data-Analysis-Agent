"""Loopback and local-access helpers shared by API guards and launchers.

Local and desktop modes are single-user modes that trust requests originating
from the local machine.  These helpers centralise loopback detection and the
optional ``BAA_LOCAL_TOKEN`` handling so every entry point applies one policy.
"""
from __future__ import annotations

import hmac
import ipaddress
import os

_LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})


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
