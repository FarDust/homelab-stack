"""Which remote address is a real Git server, so that a branch fetched from it or pushed to it is a copy elsewhere.

Decision record: docs/adr/node_disk_retention_adr.md, section "Real Git servers". Only the address is judged: no server is
asked, because a clean-up run holds no login. Whatever cannot be read as a server on another host is not one.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Set as AbstractSet

import psutil

_URL = re.compile(r"(?i)(https|ssh)://(?:[^/@]*@)?(\[[^\]/]*\]|[^/:@\[\]]*)(?::\d*)?(?:/|$)")
# `user@host:path`. Git reads an address with a `/` before the first `:` as a path, and `<helper>::<address>` as a command.
_SCP = re.compile(r"(?:[^/@:\[\]]+@)?(\[[^\]/]*\]|[^/@:\[\]\\]+):(?!:)")
_LOCAL_NAMES = frozenset({"localhost", "localhost.localdomain", "host.docker.internal", "ip6-localhost", "ip6-loopback"})


def own_host_names() -> frozenset[str]:
    """The names and addresses of this node."""
    names = {socket.gethostname(), socket.getfqdn()}
    addresses = {a.address.partition("%")[0] for found in psutil.net_if_addrs().values() for a in found}
    return frozenset(n.lower().rstrip(".") for n in names | addresses if n)


def is_real_server(url: str, own_hosts: AbstractSet[str]) -> bool:
    match = _URL.match(url)
    if match is not None:
        host = match[2]
    elif "://" in url or (scp := _SCP.match(url)) is None:
        return False
    else:
        host = scp[1]
        if len(host) == 1:  # a Windows drive
            return False
    host = host.strip("[]").lower().rstrip(".")
    if not host or host.startswith("-"):
        return False
    address = _address(host)
    if address is not None:
        return not (address.is_loopback or address.is_unspecified or str(address) in own_hosts)
    # A node is reached by its short name and by that name in several domains.
    own_short = {name.partition(".")[0] for name in own_hosts if _address(name) is None}
    return not (host in _LOCAL_NAMES or host.endswith(".localhost") or host.partition(".")[0] in own_short)


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        found = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return getattr(found, "ipv4_mapped", None) or found
    if not re.fullmatch(r"[0-9a-fx.]+", host) or not host[0].isdigit():
        return None
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))  # the short forms that the resolver accepts, such as 127.1
    except OSError:
        return None
