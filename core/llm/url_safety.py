"""SSRF-safe URL validation and HTTP request helpers for custom LLM endpoints."""
from __future__ import annotations

import ipaddress
import socket
from typing import Any, Callable, FrozenSet, List, Optional, Tuple, Union
from urllib.parse import urlparse

import requests

# Built-in HTTPS provider hosts owned by the application catalog.
CATALOG_PROVIDER_HOSTS: FrozenSet[str] = frozenset({
    "api.openai.com",
    "api.deepseek.com",
    "api.groq.com",
    "api.anthropic.com",
    "openrouter.ai",
    "generativelanguage.googleapis.com",
})

_BLOCKED_HOSTNAMES: FrozenSet[str] = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "localhost",
    "localhost.localdomain",
})

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_EXACT_IPS: FrozenSet[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]] = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("fd00:ec2::254"),
})

_MAX_SAFE_TIMEOUT_S = 15.0

DNSResolver = Callable[..., List[Any]]


class UnsafeURLError(ValueError):
    """Raised when a custom provider URL fails SSRF safety checks."""


def _is_blocked_ip(ip: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
    """Return True if an IP address is non-public, reserved, CGNAT, or metadata."""
    if ip in _BLOCKED_EXACT_IPS:
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return True
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    return False


def _parse_ip_address(raw_ip: str) -> Union[ipaddress.IPv4Address, ipaddress.IPv6Address]:
    """Parse an IP literal, stripping any IPv6 zone identifier (e.g. %eth0)."""
    cleaned = str(raw_ip).split("%", 1)[0].strip()
    return ipaddress.ip_address(cleaned)


def _check_hostname_allowed(hostname: str) -> str:
    """Validate hostname syntax and reject known local/metadata hostnames."""
    if not hostname:
        raise UnsafeURLError("Custom provider URL must include a hostname.")
    normalized = hostname.lower().rstrip(".")
    if not normalized:
        raise UnsafeURLError("Custom provider URL must include a hostname.")
    if (
        normalized in _BLOCKED_HOSTNAMES
        or normalized.endswith(".localhost")
        or normalized.endswith(".localhost.localdomain")
    ):
        raise UnsafeURLError("Custom provider URL hostname is not allowed.")
    # Immediately reject unsafe IP literals before DNS lookup.
    try:
        ip = _parse_ip_address(normalized)
    except ValueError:
        return normalized
    if _is_blocked_ip(ip):
        raise UnsafeURLError("Custom provider URL must resolve to a public IP address.")
    return normalized


def is_builtin_catalog_url(url: Optional[str]) -> bool:
    """Return True if URL is an HTTPS endpoint on a built-in catalog provider host."""
    raw = (url or "").strip() if isinstance(url, str) else ""
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "\\" in parsed.netloc
    ):
        return False
    if port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in CATALOG_PROVIDER_HOSTS


def validate_custom_base_url(url: str, resolver: Optional[DNSResolver] = None) -> str:
    """Validate that a custom provider URL is a public, credential-free HTTPS URL.

    Raises UnsafeURLError (a ValueError subclass) with a secret-free message if
    any check fails.
    """
    if not isinstance(url, str):
        raise UnsafeURLError("Custom provider URL must be a non-empty HTTPS URL.")
    cleaned = url.strip()
    if not cleaned:
        raise UnsafeURLError("Custom provider URL must be a non-empty HTTPS URL.")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise UnsafeURLError("Custom provider URL contains invalid control or whitespace characters.")

    try:
        parsed = urlparse(cleaned)
    except Exception:
        raise UnsafeURLError("Custom provider URL could not be parsed.") from None

    if parsed.scheme.lower() != "https":
        raise UnsafeURLError("Custom provider URL must use the https:// scheme.")

    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        raise UnsafeURLError("Custom provider URL must not contain embedded credentials.")

    if "\\" in parsed.netloc:
        raise UnsafeURLError("Custom provider URL hostname is invalid.")

    try:
        port = parsed.port
    except ValueError:
        raise UnsafeURLError("Custom provider URL contains an invalid port.") from None

    if port is not None and not (1 <= port <= 65535):
        raise UnsafeURLError("Custom provider URL contains an invalid port.")

    hostname = _check_hostname_allowed(parsed.hostname or "")
    target_port = port if port is not None else 443

    dns_resolver = socket.getaddrinfo if resolver is None else resolver
    try:
        infos = dns_resolver(hostname, target_port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError):
        raise UnsafeURLError("Custom provider URL hostname could not be resolved.") from None

    if not infos:
        raise UnsafeURLError("Custom provider URL hostname did not resolve to any IP address.")

    for info in infos:
        try:
            sockaddr = info[4]
            raw_ip = sockaddr[0]
            ip = _parse_ip_address(raw_ip)
        except Exception:
            raise UnsafeURLError("Custom provider URL resolved to an invalid IP address.") from None
        if _is_blocked_ip(ip):
            raise UnsafeURLError("Custom provider URL must resolve to a public IP address.")

    return cleaned


def _cap_timeout(
    timeout: Optional[Union[int, float, Tuple[Union[int, float], Union[int, float]]]],
    max_timeout_s: float = _MAX_SAFE_TIMEOUT_S,
) -> Union[float, Tuple[float, float]]:
    """Cap scalar or (connect, read) timeouts to max_timeout_s."""
    if timeout is None:
        return max_timeout_s
    if isinstance(timeout, tuple) and len(timeout) == 2:
        c_t, r_t = timeout
        return (min(float(c_t), max_timeout_s), min(float(r_t), max_timeout_s))
    return min(float(timeout), max_timeout_s)


def safe_request(
    method: str,
    url: str,
    *,
    allow_unsafe: bool = False,
    resolver: Optional[DNSResolver] = None,
    timeout: Optional[Union[int, float, Tuple[Union[int, float], Union[int, float]]]] = 10,
    **kwargs: Any,
) -> requests.Response:
    """Execute an HTTP request with SSRF validation, no redirects, and capped timeout."""
    target_url = url if allow_unsafe else validate_custom_base_url(url, resolver=resolver)
    kwargs.pop("allow_redirects", None)
    effective_timeout = _cap_timeout(timeout)

    resp = requests.request(
        method,
        target_url,
        timeout=effective_timeout,
        allow_redirects=False,
        **kwargs,
    )
    if 300 <= getattr(resp, "status_code", 0) < 400:
        raise UnsafeURLError("Redirects are not allowed for custom provider URLs.")
    return resp
