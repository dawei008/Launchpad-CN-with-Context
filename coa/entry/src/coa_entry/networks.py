"""Which addresses count as inside the deployment's own network."""

from __future__ import annotations

import ipaddress

# RFC 1918, loopback, link-local and unique-local ranges (not Python's broader "is_private", which also covers
# documentation and other reserved ranges).
INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


# A shared address is one the deployment names as carrying many users at once: the Launchpad console's
# host, which forwards every console user's requests to the entry from its one address. Each bound the entry
# keeps per source address (open connections, request-body bytes set aside, writes going on without their
# client) exists so that one address cannot take what is there for everybody; for a shared address "one
# address" is everybody who uses the console, so it may hold up to this fraction of each total instead of
# the ordinary per-address share. A half: the console's users can never be squeezed by a share sized for
# one office, and the other half always stays for whoever calls the entry directly (external MCP clients,
# operators, the load balancer's checks).
SHARED_ADDRESS_FRACTION = 2


def shared_address_share(total: int, ordinary: int) -> int:
    """What a shared address may hold of ``total``: half of it, and never less than an ordinary address."""
    return max(ordinary, total // SHARED_ADDRESS_FRACTION)


def is_internal_address(text: str) -> bool:
    """Whether ``text`` is an IP address literal inside one of ``INTERNAL_NETWORKS``."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return any(address in network for network in INTERNAL_NETWORKS)
