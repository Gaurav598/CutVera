"""Strict SSRF defense, URL validation, redirect revalidation & signed-token redaction."""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from typing import Callable, Sequence
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from app.logging_setup import REDACTED

ALLOWED_REMOTE_SCHEMES = frozenset({"http", "https"})
CLOUD_METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("100.100.100.200"),
})
DEFAULT_ALLOWED_PORTS = frozenset({80, 443, 8000, 8080, 8443})

_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "sig", "signature", "x-amz-signature", "x-amz-credential",
    "x-amz-security-token", "x-goog-signature", "x-goog-credential",
    "hdnts", "hdnea", "expires", "policy", "key-pair-id",
    "api_key", "apikey", "key", "auth", "secret", "password",
    "passwd", "pass", "session", "access_token", "refresh_token",
})

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class UnsafeRemoteURLError(ValueError):
    """Raised when a remote URL or OBS endpoint violates security policy."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ValidatedRemoteURL:
    url: str
    redacted_url: str
    scheme: str
    hostname: str
    port: int
    resolved_ips: tuple[str, ...]
    pinned_ip: str


def redact_url_tokens(raw_url: str) -> str:
    """Mask signed URL query tokens and credentials before logging or DB persistence."""
    try:
        parsed = urlparse(str(raw_url))
    except ValueError:
        return "[INVALID_URL]"
    if not parsed.scheme or not parsed.netloc:
        return str(raw_url)[:200]
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    if parsed.username or parsed.password:
        netloc = f"{REDACTED}@{netloc}"
    pairs = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        if k.lower() in _SENSITIVE_QUERY_KEYS:
            pairs.append((k, REDACTED))
        else:
            pairs.append((k, v))
    query = urlencode(pairs, doseq=True)
    return urlunparse((parsed.scheme, netloc, parsed.path, "", query, ""))


def sanitize_filename(raw_name: str, *, fallback: str = "media.bin", max_len: int = 80) -> str:
    """Strip directory components, drive letters, traversal tokens, and control chars."""
    base = str(raw_name or "").replace("\\", "/").split("/")[-1]
    base = base.replace("..", "_").strip(" .")
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("_.")
    if not cleaned:
        return fallback
    return cleaned[:max_len]


def _classify_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool, allow_private_lan: bool) -> str | None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _classify_disallowed_ip(ip_obj.ipv4_mapped, allow_loopback=allow_loopback, allow_private_lan=allow_private_lan)
    if ip_obj in CLOUD_METADATA_IPS:
        return "cloud_metadata_blocked"
    if ip_obj.is_unspecified:
        return "unspecified_ip_blocked"
    if ip_obj.is_multicast:
        return "multicast_ip_blocked"
    if ip_obj.is_link_local:
        return "link_local_ip_blocked"
    if ip_obj.is_reserved:
        return "reserved_ip_blocked"
    if ip_obj.is_loopback and not allow_loopback:
        return "loopback_ip_blocked"
    if ip_obj.is_private and not ip_obj.is_loopback and not allow_private_lan:
        return "private_ip_blocked"
    return None


def _default_resolve(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _fam, _type, _proto, _canon, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if ip_str not in ips:
            ips.append(ip_str)
    return ips


def validate_remote_url(
    raw_url: str,
    *,
    allowed_ports: Sequence[int] = tuple(sorted(DEFAULT_ALLOWED_PORTS)),
    resolver: Callable[[str, int], list[str]] | None = None,
    _allow_loopback_for_tests: bool = False,
) -> ValidatedRemoteURL:
    """Validate a public HTTP/HTTPS media URL against SSRF, metadata, private IPs, creds & ports.

    `_allow_loopback_for_tests` is strictly for isolated local HTTP unit-test fixtures and is never
    exposed through config.toml or any HTTP API.
    """
    cleaned = str(raw_url or "").strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise UnsafeRemoteURLError("malformed_url", "URL is empty or contains control characters.")
    if cleaned.startswith("-") or cleaned.startswith("/") or re.match(r"^[A-Za-z]:\\", cleaned):
        raise UnsafeRemoteURLError("local_path_forbidden", "Remote URL inputs cannot accept filesystem paths or CLI flags.")

    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_REMOTE_SCHEMES:
        raise UnsafeRemoteURLError("scheme_not_allowed", f"Only http and https URLs are permitted (got {scheme or 'none'}).")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeRemoteURLError("embedded_credentials_blocked", "URLs containing embedded credentials are forbidden.")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise UnsafeRemoteURLError("missing_host", "URL must include a valid hostname.")
    if hostname in {"localhost", "localhost.localdomain"} and not _allow_loopback_for_tests:
        raise UnsafeRemoteURLError("loopback_host_blocked", "Localhost destinations are blocked for remote URLs.")

    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    if not _allow_loopback_for_tests and port not in set(int(p) for p in allowed_ports):
        raise UnsafeRemoteURLError("port_not_allowed", f"Port {port} is not in allowed_remote_ports.")

    resolve_fn = resolver or _default_resolve
    try:
        ip_strs = resolve_fn(hostname, port)
    except OSError as exc:
        raise UnsafeRemoteURLError("dns_resolution_failed", f"Could not resolve hostname: {hostname}") from exc
    if not ip_strs:
        raise UnsafeRemoteURLError("dns_empty", f"Hostname resolved to zero addresses: {hostname}")

    for ip_str in ip_strs:
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise UnsafeRemoteURLError("invalid_resolved_ip", f"Invalid resolved IP address for {hostname}.") from exc
        reason = _classify_disallowed_ip(
            ip_obj,
            allow_loopback=_allow_loopback_for_tests,
            allow_private_lan=False,
        )
        if reason is not None:
            raise UnsafeRemoteURLError(reason, f"Destination IP is blocked by security policy ({reason}).")

    canonical = urlunparse((scheme, parsed.netloc, parsed.path or "/", parsed.params, parsed.query, ""))
    return ValidatedRemoteURL(
        url=canonical,
        redacted_url=redact_url_tokens(canonical),
        scheme=scheme,
        hostname=hostname,
        port=port,
        resolved_ips=tuple(ip_strs),
        pinned_ip=ip_strs[0],
    )


def build_pinned_request(validated: ValidatedRemoteURL) -> tuple[str, dict[str, str], dict[str, str]]:
    """Build (pinned_url, headers, extensions) eliminating DNS-rebinding TOCTOU at connect time."""
    parsed = urlparse(validated.url)
    host_ip = f"[{validated.pinned_ip}]" if ":" in validated.pinned_ip else validated.pinned_ip
    default_port = 443 if validated.scheme == "https" else 80
    netloc = host_ip if validated.port == default_port else f"{host_ip}:{validated.port}"
    pinned_url = urlunparse((validated.scheme, netloc, parsed.path or "/", parsed.params, parsed.query, ""))
    host_hdr = validated.hostname if validated.port == default_port else f"{validated.hostname}:{validated.port}"
    headers = {"Host": host_hdr}
    extensions = {"sni_hostname": validated.hostname} if validated.scheme == "https" else {}
    return pinned_url, headers, extensions


def revalidate_redirect_url(
    current_url: str,
    location_header: str,
    *,
    allowed_ports: Sequence[int] = tuple(sorted(DEFAULT_ALLOWED_PORTS)),
    resolver: Callable[[str, int], list[str]] | None = None,
    _allow_loopback_for_tests: bool = False,
) -> ValidatedRemoteURL:
    target = urljoin(current_url, str(location_header or "").strip())
    return validate_remote_url(
        target,
        allowed_ports=allowed_ports,
        resolver=resolver,
        _allow_loopback_for_tests=_allow_loopback_for_tests,
    )


def validate_obs_endpoint(
    host: str,
    port: int,
    *,
    allow_remote_lan: bool = False,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> tuple[str, int]:
    """Validate an OBS WebSocket endpoint: loopback by default, RFC1918 LAN only when explicit."""
    cleaned = str(host or "").strip().lower()
    if not cleaned or any(ch in cleaned for ch in ("/", "\\", "@", "?", "#", " ", "\r", "\n")):
        raise UnsafeRemoteURLError("invalid_obs_host", "OBS host must be a bare hostname or IP address.")
    if not (1024 <= int(port) <= 65535):
        raise UnsafeRemoteURLError("invalid_obs_port", "OBS WebSocket port must be between 1024 and 65535.")
    if cleaned in {"0.0.0.0", "::", "*"}:
        raise UnsafeRemoteURLError("wildcard_obs_host", "Wildcard OBS host addresses are forbidden.")

    if cleaned in {"127.0.0.1", "localhost", "::1"}:
        return ("127.0.0.1" if cleaned == "localhost" else cleaned), int(port)

    if not allow_remote_lan:
        raise UnsafeRemoteURLError(
            "remote_obs_not_enabled",
            "Remote OBS LAN hosts are blocked unless allow_remote_lan is explicitly enabled.",
        )

    resolve_fn = resolver or _default_resolve
    try:
        ip_strs = resolve_fn(cleaned, int(port))
    except OSError as exc:
        raise UnsafeRemoteURLError("obs_dns_failed", f"Could not resolve OBS host: {cleaned}") from exc
    if not ip_strs:
        raise UnsafeRemoteURLError("obs_dns_empty", f"OBS host resolved to zero addresses: {cleaned}")

    for ip_str in ip_strs:
        ip_obj = ipaddress.ip_address(ip_str)
        reason = _classify_disallowed_ip(ip_obj, allow_loopback=True, allow_private_lan=True)
        if reason is not None:
            raise UnsafeRemoteURLError(reason, f"OBS endpoint IP blocked ({reason}).")
        if not (ip_obj.is_private or ip_obj.is_loopback):
            raise UnsafeRemoteURLError(
                "public_obs_endpoint_blocked",
                "OBS control connections are restricted to loopback or private LAN addresses (never public internet).",
            )
    return cleaned, int(port)
