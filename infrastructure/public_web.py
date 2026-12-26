"""Shared boundary for reading untrusted public pages and table attachments."""
from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import socket
from urllib.parse import urldefrag, urljoin, urlsplit


def public_link(base: str, href: str) -> str:
    """Resolve a candidate without making DNS requests for every link on a page."""
    href = str(href or "").strip()
    if not href or href.startswith("#") or "\\" in href or len(href) > 4096:
        return ""
    try:
        url = urldefrag(urljoin(base, href)).url
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or parts.port == 0
                or any(c.isspace() for c in parts.netloc) or "%" in parts.netloc):
            return ""
        return url
    except ValueError:
        return ""


def validate_public_url(url: str) -> str:
    clean = public_link("", url)
    if not clean:
        raise ValueError("An absolute public HTTP(S) URL without credentials is required")
    host = urlsplit(clean).hostname.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError("local/private network URLs are not allowed")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None)}
    except OSError as exc:
        raise ValueError("cannot resolve public URL host") from exc
    if not addresses:
        raise ValueError("cannot resolve public URL host")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("local/private network URLs are not allowed")
    return clean


@contextmanager
def open_public_url(url: str, *, headers: dict, timeout: int):
    """Validate before each hop, never forward cookies or implicitly use netrc."""
    import requests

    for _ in range(6):
        url = validate_public_url(url)
        with requests.get(url, headers=headers, timeout=timeout, stream=True,
                          allow_redirects=False, auth=lambda request: request) as response:
            if response.status_code not in {301, 302, 303, 307, 308}:
                yield response, url
                return
            url = public_link(url, response.headers.get("Location", ""))
            if not url:
                raise ValueError("Invalid public redirect target")
    raise ValueError("Too many redirects")


# Cloud metadata addresses outside link-local ranges (e.g. Alibaba Cloud's
# 100.100.100.200 and AWS IMDSv6) must never be outbound targets.
_ALWAYS_BLOCKED_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
_CREDENTIAL_HEADER_NAMES = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
    "api-key",
    "x-auth-token",
})


def _is_credential_header(name: str) -> bool:
    lowered = str(name or "").strip().lower()
    return (
        lowered in _CREDENTIAL_HEADER_NAMES
        or "token" in lowered
        or "secret" in lowered
        or "api-key" in lowered
    )


def _host_addresses(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ValueError("cannot resolve URL host") from exc
    addresses: list[str] = []
    for item in infos:
        raw = str(item[4][0] or "").split("%", 1)[0].strip()
        if raw and raw not in addresses:
            addresses.append(raw)
    if not addresses:
        raise ValueError("cannot resolve URL host")
    return addresses


def _validate_resolved_address(address: str, *, allow_private: bool) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as exc:
        raise ValueError("invalid resolved address") from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # Link-local (including 169.254.169.254), multicast, reserved and known
    # metadata ranges are never valid outbound targets, even for local callers.
    if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
        raise ValueError("local/private network URLs are not allowed")
    for network in _ALWAYS_BLOCKED_NETWORKS:
        if ip.version == network.version and ip in network:
            raise ValueError("local/private network URLs are not allowed")
    if not allow_private and (ip.is_loopback or ip.is_private or not ip.is_global):
        raise ValueError("local/private network URLs are not allowed")


def validate_outbound_url(url: str, *, allow_private: bool) -> str:
    """Validate a server-side HTTP(S) target.

    ``allow_private=True`` is used for local-mode integrations that may
    intentionally call loopback or LAN services; cloud callers must pass
    ``False`` so private, loopback and metadata addresses stay unreachable.
    """
    clean = public_link("", url)
    if not clean:
        raise ValueError("An absolute HTTP(S) URL without credentials is required")
    host = urlsplit(clean).hostname.lower().rstrip(".")
    if not host:
        raise ValueError("URL host is required")
    if host in {"metadata.google.internal", "metadata"}:
        raise ValueError("cloud metadata addresses are not allowed")
    if not allow_private and (host == "localhost" or host.endswith(".localhost")):
        raise ValueError("local/private network URLs are not allowed")
    for address in _host_addresses(host):
        _validate_resolved_address(address, allow_private=allow_private)
    return clean


def _origin_of(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower()


@contextmanager
def open_outbound_url(url: str, *, headers: dict, timeout: float, allow_private: bool):
    """Validate every redirect hop and drop credentials on cross-origin hops."""
    import requests

    current = url
    current_headers = dict(headers or {})
    origin = _origin_of(current)
    for _ in range(6):
        current = validate_outbound_url(current, allow_private=allow_private)
        with requests.get(current, headers=current_headers, timeout=timeout, stream=True,
                          allow_redirects=False, auth=lambda request: request) as response:
            if response.status_code not in {301, 302, 303, 307, 308}:
                yield response, current
                return
            next_url = public_link(current, response.headers.get("Location", ""))
            if not next_url:
                raise ValueError("Invalid redirect target")
            next_origin = _origin_of(next_url)
            if next_origin != origin:
                for key in list(current_headers):
                    if _is_credential_header(key):
                        current_headers.pop(key, None)
                origin = next_origin
            current = next_url
    raise ValueError("Too many redirects")


def open_outbound_urllib(request_obj, *, timeout: float, allow_private: bool):
    """Open a urllib Request while validating every redirect target."""
    import urllib.request

    validate_outbound_url(request_obj.full_url, allow_private=allow_private)

    class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            target = validate_outbound_url(newurl, allow_private=allow_private)
            redirected = super().redirect_request(req, fp, code, msg, headers, target)
            if redirected is not None and _origin_of(req.full_url) != _origin_of(target):
                for key in list(redirected.headers):
                    if _is_credential_header(key):
                        del redirected.headers[key]
            return redirected

    return urllib.request.build_opener(_GuardedRedirectHandler()).open(
        request_obj, timeout=timeout,
    )
