"""Select local peer addresses. A global address does not prove inbound reachability."""

from __future__ import annotations

import ctypes
import ipaddress
import socket
from contextlib import contextmanager, suppress
from ctypes import Structure, c_uint8, c_uint16, c_uint32, c_uint64
from dataclasses import dataclass
from sys import platform

from .peer_wire import scope


def pick_address(addresses: list[str], mode: str, family: int | None = None) -> str | None:
    """Pick the first matching source from an ordered local snapshot."""
    if family not in (None, 4, 6):
        return None
    if mode == "loopback":
        return "::1" if family == 6 else "127.0.0.1"
    for ip in addresses:
        try:
            if scope(ip) == mode and (family is None or ipaddress.ip_address(ip).version == family):
                return ip
        except ValueError:
            continue
    return None


def local_addresses() -> list[str]:
    """Return usable unicast sources, most preferred first."""
    if platform == "win32":
        with suppress(OSError, AttributeError):
            return _usable(_windows_addresses())
    with suppress(OSError):
        entries = socket.getaddrinfo(socket.gethostname(), 0, type=socket.SOCK_DGRAM)
        return sorted(_usable(address[0] for *_, address in entries), key=lambda ip: ":" in ip)
    return []


def _usable(addresses):
    found = {}
    for ip in addresses:
        try:
            if scope(ip) != "loopback":
                found[str(ipaddress.ip_address(ip))] = None
        except ValueError:
            continue
    return list(found)


# Windows SDK netioapi.h. These are fixed-width rows, with unused fields grouped
# so ctypes preserves the alignment and stride of each variable-length table.
class _Interface(Structure):  # MIB_IF_ROW2
    _fields_ = [
        ("luid", c_uint64),
        ("index", c_uint32),
        ("guid", c_uint32 * 4),
        ("alias_and_description", c_uint16 * (257 * 2)),
        ("address_length", c_uint32),
        ("physical_addresses", c_uint8 * (32 * 2)),
        ("mtu", c_uint32),
        ("kind", c_uint32),
        ("media_and_direction", c_uint32 * 5),
        ("flags", c_uint8),
        ("status", c_uint32),
        ("admin_media_network_connection", c_uint32 * 7),
        ("statistics", c_uint64 * 20),
    ]


class _IPInterface(Structure):  # MIB_IPINTERFACE_ROW
    _fields_ = [
        ("family", c_uint16),
        ("luid", c_uint64),
        ("index", c_uint32),
        ("max_reassembly", c_uint32),
        ("identifier", c_uint64),
        ("router_intervals", c_uint32 * 2),
        ("flags", c_uint8 * 9),
        ("discovery_and_link", c_uint32 * 7),
        ("zones", c_uint32 * 16),
        ("site_prefix_length", c_uint32),
        ("metric", c_uint32),
        ("mtu_capabilities_reachable_time", c_uint32 * 3),
        ("offload", c_uint8 * 2),
        ("disable_default_routes", c_uint8),
    ]


class _SockAddr(Structure):  # SOCKADDR_INET
    _fields_ = [
        ("family", c_uint16),
        ("port", c_uint16),
        ("ipv4", c_uint8 * 4),  # IPv6 flow info shares this offset.
        ("ipv6", c_uint8 * 16),
        ("scope_id", c_uint32),
    ]


class _Route(Structure):  # MIB_IPFORWARD_ROW2
    _fields_ = [
        ("luid", c_uint64),
        ("index", c_uint32),
        ("prefix", _SockAddr),
        ("prefix_length", c_uint8),
        ("next_hop", _SockAddr),
        ("site_prefix_length", c_uint8),
        ("lifetimes", c_uint32 * 2),
        ("metric", c_uint32),
        ("protocol_flags_age_origin", c_uint32 * 4),
    ]


class _Unicast(Structure):  # MIB_UNICASTIPADDRESS_ROW
    _fields_ = [
        ("address", _SockAddr),
        ("luid", c_uint64),
        ("index", c_uint32),
        ("origins_and_lifetimes", c_uint32 * 4),
        ("prefix_length", c_uint8),
        ("skip_as_source", c_uint8),
        ("dad_state", c_uint32),
        ("scope_id", c_uint32),
        ("created", c_uint64),
    ]


def _best_ipv4_interface(gateway: ipaddress.IPv4Address) -> int:
    """Ask Windows which interface an unbound connection to the gateway would use."""
    lookup = ctypes.windll.iphlpapi["GetBestInterfaceEx"]
    lookup.argtypes = [ctypes.POINTER(_SockAddr), ctypes.POINTER(c_uint32)]
    lookup.restype = c_uint32
    destination = _SockAddr(family=socket.AF_INET)
    destination.ipv4[:] = gateway.packed
    index = c_uint32()
    error = lookup(ctypes.byref(destination), ctypes.byref(index))
    if error:
        raise OSError(error, "GetBestInterfaceEx failed")
    return index.value


@contextmanager
def _rows(name, row):
    """Borrow a local IP Helper table for the duration of the with block."""
    api = ctypes.windll.iphlpapi
    read = api[name]
    free = api["FreeMibTable"]
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    table = ctypes.c_void_p()
    args = () if name == "GetIfTable2" else (socket.AF_UNSPEC,)
    read.argtypes = [c_uint16] * len(args) + [ctypes.POINTER(ctypes.c_void_p)]
    read.restype = c_uint32
    error = read(*args, ctypes.byref(table))
    if error:
        raise ctypes.WinError(error)
    if not table:
        raise OSError("IP Helper did not return a table")
    try:
        count = c_uint32.from_address(table.value).value
        # NumEntries is followed by padding to the first row's native alignment.
        yield (row * count).from_address(table.value + ctypes.alignment(row))
    finally:
        free(table)


@dataclass(frozen=True)
class _WindowsSource:
    """Copy the fields needed to rank an address without losing its interface."""

    ip: str
    luid: int
    family: int
    prefix_length: int
    kind: int
    physical: bool
    cost: int | None
    blocked: bool

    def rank(self, route_metric: int | None) -> tuple:
        return (
            not self.physical,
            route_metric is None,
            self.cost is None,
            (self.cost or 0) + (route_metric or 0),
            self.family == socket.AF_INET6,
        )


def _windows_sources() -> list[_WindowsSource]:
    with _rows("GetIfTable2", _Interface) as rows:
        # IF_TYPE_PPP and IF_TYPE_TUNNEL are fallback choices even when a driver
        # sets HardwareInterface. Ignore inactive and software loopback interfaces.
        interfaces = {
            r.luid: (r.kind, bool(r.flags & 1) and r.kind not in (23, 131))
            for r in rows
            if r.status == 1 and r.kind != 24
        }
    costs = {}
    blocked = set()
    with suppress(OSError, AttributeError), _rows("GetIpInterfaceTable", _IPInterface) as rows:
        for r in rows:
            key = (r.luid, r.family)
            costs[key] = r.metric
            if r.disable_default_routes:
                blocked.add(key)

    sources = []
    with _rows("GetUnicastIpAddressTable", _Unicast) as rows:
        for r in rows:
            if r.luid not in interfaces or r.skip_as_source or r.dad_state != 4:  # Preferred
                continue
            family = r.address.family
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            ipv6 = family == socket.AF_INET6
            ip = socket.inet_ntop(family, bytes(r.address.ipv6 if ipv6 else r.address.ipv4))
            key = (r.luid, family)
            kind, physical = interfaces[r.luid]
            sources.append(
                _WindowsSource(
                    ip=ip,
                    luid=r.luid,
                    family=family,
                    prefix_length=r.prefix_length,
                    kind=kind,
                    physical=physical,
                    cost=costs.get(key),
                    blocked=key in blocked,
                )
            )
    return sources


def _windows_addresses() -> list[str]:
    sources = _windows_sources()
    defaults = {}
    with suppress(OSError, AttributeError), _rows("GetIpForwardTable2", _Route) as rows:
        for r in rows:
            key = (r.luid, r.prefix.family)
            if not r.prefix_length:
                defaults[key] = min(r.metric, defaults.get(key, r.metric))

    def rank(source):
        metric = None if source.blocked else defaults.get((source.luid, source.family))
        return source.rank(metric)

    return [source.ip for source in sorted(sources, key=rank)]
