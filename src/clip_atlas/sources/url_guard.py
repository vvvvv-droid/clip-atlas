from __future__ import annotations

import ipaddress
import logging
import re
import socket
from urllib.parse import urlsplit

from clip_atlas.errors import InputError

logger = logging.getLogger(__name__)

ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
MAX_CONTROL_CODEPOINT = 0x20
DEL_CODEPOINT = 0x7F
MAX_C1_CONTROL_CODEPOINT = 0x9F
NUMERIC_HOST_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)(\.(0x[0-9a-f]*|[0-9]+))*$")
BLOCKED_IPV6_NETS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("::/96"),
    ipaddress.IPv6Network("::ffff:0:0:0/96"),
    ipaddress.IPv6Network("100::/64"),
    ipaddress.IPv6Network("2001:db8::/32"),
    ipaddress.IPv6Network("fec0::/10"),
)


def _is_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for globally routable unicast IPv4/IPv6 addresses (Py 3.11/3.12 parity)."""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_public_ip(addr.ipv4_mapped)
        if any(addr in net for net in BLOCKED_IPV6_NETS):
            return False
    return (
        addr.is_global
        and not addr.is_private
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
        and not addr.is_loopback
        and not addr.is_link_local
    )


def _resolves_to_public_addresses(host: str) -> bool:
    """True only if DNS resolves ``host`` and every address is globally routable.

    Fail-closed: resolution errors, empty answers, and unparseable addresses
    return False, so a name resolving to loopback, RFC 1918, or link-local
    (e.g. 169.254.169.254 cloud metadata) is rejected despite looking public.
    """
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        try:
            addr = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return False
        if not _is_public_ip(addr):
            return False
    return bool(infos)


def _is_private_host(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    if not lowered or lowered == "localhost" or lowered.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(lowered)
    except ValueError:
        if ":" in lowered or "%" in lowered or NUMERIC_HOST_RE.fullmatch(lowered) is not None:
            return True
        return not _resolves_to_public_addresses(lowered)
    return not _is_public_ip(addr)


def _has_unsafe_url_char(candidate: str) -> bool:
    return "\\" in candidate or any(
        ord(ch) <= MAX_CONTROL_CODEPOINT or DEL_CODEPOINT <= ord(ch) <= MAX_C1_CONTROL_CODEPOINT
        for ch in candidate
    )


def validate_http_url(url: str) -> str:
    """Return the stripped URL if it is a public http(s) URL, else raise InputError.

    Non-IP hostnames are DNS-resolved and rejected unless every address is
    globally routable. Residual risk (TOCTOU / DNS rebinding): urllib/yt-dlp
    re-resolve at connect time, so attacker DNS with a tiny TTL could swap in
    a private address after this check; fully closing that needs connecting
    to a pinned pre-validated address (Host/SNI preserved), which no caller
    does today. This stops the straightforward feed/redirect SSRF.
    """
    candidate = url.strip()
    if _has_unsafe_url_char(candidate):
        raise InputError(
            f"URL contains whitespace, backslash, or control characters: {candidate!r}"
        )
    try:
        parts = urlsplit(candidate)
        host = parts.hostname or ""
    except ValueError as exc:
        raise InputError(f"Malformed URL: {candidate!r} ({exc})") from exc
    if parts.scheme.lower() not in ALLOWED_URL_SCHEMES:
        raise InputError(f"Only http:// and https:// URLs are allowed, got: {candidate!r}")
    if "@" in parts.netloc:
        raise InputError(f"URL userinfo is forbidden: {candidate!r}")
    if _is_private_host(host):
        raise InputError(f"URL host is empty, local, or private: {candidate!r}")
    return candidate


def optional_http_url(value: object) -> str | None:
    """Return a validated public http(s) URL, or None for non-strings / forbidden URLs.

    Validation resolves DNS for hostnames, so metadata URLs such as thumbnails
    cost one lookup; that is acceptable here and keeps private targets out of
    the rendered document.
    """
    if not isinstance(value, str):
        return None
    try:
        return validate_http_url(value)
    except InputError:
        logger.warning("Ignoring non-http(s) or private metadata URL: %r", value)
        return None
