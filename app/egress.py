"""Outbound URL policy for http_request nodes (SSRF protection).

Workflow definitions and trigger payloads can put arbitrary URLs into an
http_request node (`url` is templatable). Without a policy, a webhook body could
make the worker call cloud metadata endpoints (169.254.169.254), the database,
or other internal services.

Policy (checked on the fully resolved URL, right before the request):
  * scheme must be http or https; no userinfo (user:pass@host) in the URL;
  * hosts in RELAY_EGRESS_ALLOWLIST are always allowed (default: the mock world,
    derived from MOCK_WORLD_URL; entries are "host" or "host:port");
  * RELAY_EGRESS_MODE=allowlist (default): anything else is blocked;
  * RELAY_EGRESS_MODE=public: other hosts are allowed only if EVERY address they
    resolve to is a public (globally routable) IP - loopback, private (RFC1918),
    link-local (incl. cloud metadata), CGNAT, multicast, reserved and unspecified
    ranges are blocked, including IPv4-mapped IPv6 forms.
  * redirects are never followed by the engine (a 3xx is returned as the output),
    so an allowed host cannot bounce the request to a blocked one.

Known limitation: in `public` mode the DNS answer is checked before connecting,
so a DNS-rebinding attacker could in theory return a different address at
connect time. `allowlist` mode (the default) is not affected.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

from app import config
from app.ai import PermanentError, TransientError


class EgressBlocked(PermanentError):
    code = "egress_blocked"


def _allowlist() -> set[str]:
    raw = config.EGRESS_ALLOWLIST
    if raw is None:  # default: only the mock world
        parts = urlsplit(config.MOCK_WORLD_URL)
        raw = f"{parts.hostname}:{parts.port or (443 if parts.scheme == 'https' else 80)}"
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _ip_blocked(ip: ipaddress._BaseAddress) -> str | None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    for attr in ("is_loopback", "is_private", "is_link_local", "is_multicast", "is_reserved", "is_unspecified"):
        if getattr(ip, attr):
            return attr.removeprefix("is_").replace("_", "-")
    if not ip.is_global:  # e.g. 100.64.0.0/10 shared address space
        return "non-global"
    return None


def check_egress(url: str, resolver=socket.getaddrinfo) -> None:
    """Raise EgressBlocked if the policy forbids calling `url`."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise EgressBlocked(f"Egress blocked: malformed URL ({e})")
    if parts.scheme not in ("http", "https"):
        raise EgressBlocked(f"Egress blocked: scheme '{parts.scheme or '(none)'}' is not allowed (http/https only)")
    host = (parts.hostname or "").lower()
    if not host:
        raise EgressBlocked("Egress blocked: URL has no host")
    if "@" in parts.netloc:
        raise EgressBlocked("Egress blocked: credentials in URLs are not allowed")
    port = port or (443 if parts.scheme == "https" else 80)

    allow = _allowlist()
    if host in allow or f"{host}:{port}" in allow:
        return
    if config.EGRESS_MODE != "public":
        raise EgressBlocked(f"Egress blocked: host '{host}:{port}' is not in RELAY_EGRESS_ALLOWLIST "
                            f"(mode={config.EGRESS_MODE})")

    try:
        literal = ipaddress.ip_address(host.strip("[]"))
        addresses = [literal]
    except ValueError:
        try:
            infos = resolver(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror as e:
            raise TransientError(f"could not resolve host '{host}': {e}") from e
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
        if not addresses:
            raise EgressBlocked(f"Egress blocked: host '{host}' resolved to no addresses")
    for ip in addresses:
        reason = _ip_blocked(ip)
        if reason:
            raise EgressBlocked(f"Egress blocked: '{host}' resolves to {reason} address {ip}")
