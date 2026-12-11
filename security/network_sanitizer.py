"""Mask public IP addresses in network exports while preserving local endpoints."""

from __future__ import annotations

import ipaddress
import re


_SAFE_IPV4_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "0.0.0.0/32",
    )
)
_SAFE_IPV6_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in ("::/128", "::1/128", "fe80::/10", "fc00::/7")
)

# Match bracketed IPv6, bare/mapped IPv6, and IPv4 with an optional port.
_IPV4 = r"(?:\d{1,3}\.){3}\d{1,3}"
_IPV6_MAPPED = rf"(?:[0-9a-fA-F]{{0,4}}:){{2,7}}{_IPV4}"
_IPV6 = r"(?:[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}"
_IP_TOKEN = re.compile(
    rf"(?<![\w.])(?:"
    rf"\[(?P<bracketed>[0-9a-fA-F:.%]+)\](?P<bracketed_port>:\d{{1,5}})?|"
    rf"(?P<mapped>{_IPV6_MAPPED})(?:%[\w.-]+)?|"
    rf"(?P<ipv6>{_IPV6})(?:%[\w.-]+)?|"
    rf"(?P<ipv4>{_IPV4})(?P<ipv4_port>:\d{{1,5}})?"
    rf")(?![\w.])"
)


def _is_safe_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv4Address):
        return any(address in network for network in _SAFE_IPV4_NETWORKS)
    if address.ipv4_mapped is not None:
        return _is_safe_ip(address.ipv4_mapped)
    return any(address in network for network in _SAFE_IPV6_NETWORKS)


def sanitize_network_report(report_text: str) -> str:
    """Mask public IPv4/IPv6 endpoints, including addresses displayed with ports."""

    def replace(match: re.Match[str]) -> str:
        address_token = (
            match.group("bracketed")
            or match.group("mapped")
            or match.group("ipv6")
            or match.group("ipv4")
        )
        if not address_token:
            return match.group(0)
        clean = address_token.split("%", 1)[0]
        try:
            address = ipaddress.ip_address(clean)
        except ValueError:
            return match.group(0)
        if _is_safe_ip(address):
            return match.group(0)
        if isinstance(address, ipaddress.IPv4Address):
            return f"[PUBLIC_IPV4_MASKED]{match.group('ipv4_port') or ''}"
        return f"[PUBLIC_IPV6_MASKED]{match.group('bracketed_port') or ''}"

    return _IP_TOKEN.sub(replace, str(report_text))
