"""Local source selection never depends on external connectivity."""

import ctypes
import ipaddress
import socket
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from mycellm.cluster import peer_addresses
from mycellm.cluster.peer_addresses import pick_address


def test_pick_preserves_preference_within_scope_and_family():
    candidates = ["fd12::3", "10.1.2.3", "192.168.1.8", "2606:4700::1", "1.1.1.1"]
    assert pick_address(candidates, "lan", 4) == "10.1.2.3"
    assert pick_address(candidates, "lan", 6) == "fd12::3"
    assert pick_address(candidates, "wan") == "2606:4700::1"
    assert pick_address(candidates, "wan", 4) == "1.1.1.1"
    assert pick_address(candidates, "wan", 6) == "2606:4700::1"
    assert pick_address(candidates, "other") is None


def test_loopback_is_only_for_explicit_local_mode():
    assert pick_address([], "loopback") == "127.0.0.1"
    assert pick_address([], "loopback", 4) == "127.0.0.1"
    assert pick_address([], "loopback", 6) == "::1"
    assert pick_address(["127.0.0.1", "::1", "1.1.1.1"], "lan") is None
    assert pick_address(["::1", "192.168.1.3", "fd12::1"], "wan") is None
    assert pick_address(["1.1.1.1"], "wan", 6) is None
    assert pick_address(["fd12::3"], "lan", 4) is None


@pytest.mark.parametrize("mode", ["lan", "wan"])
def test_pick_rejects_non_peer_addresses(mode):
    invalid = [
        "not-an-ip",
        "0.0.0.0",
        "::",
        "100.64.1.1",
        "169.254.1.2",
        "fe80::2%3",
        "fec0::1",
        "192.0.2.3",
        "203.0.113.1",
        "2001:db8::4",
        "224.0.0.1",
        "ff02::1",
        "::ffff:10.1.2.3",
    ]
    assert pick_address(invalid, mode) is None


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_hostname_fallback_filters_and_deduplicates(monkeypatch, platform):
    def unavailable():
        raise OSError

    def resolve(host, port, *, type):
        assert host == "local-host"
        ips = ["::1", "fe80::1", "fd12::1", "10.2.0.4", "10.2.0.4", "fd12:0::1", "100.64.0.2"]
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 17, "", (ip, port))
            for ip in ips
        ]

    monkeypatch.setattr(peer_addresses, "platform", platform)
    monkeypatch.setattr(peer_addresses, "_windows_addresses", unavailable)
    monkeypatch.setattr(socket, "gethostname", lambda: "local-host")
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    assert peer_addresses.local_addresses() == ["10.2.0.4", "fd12::1"]
    monkeypatch.setattr(socket, "gethostname", unavailable)
    assert peer_addresses.local_addresses() == []


@pytest.fixture(name="tables")
def windows_tables(monkeypatch):
    data = {
        "GetIfTable2": [],
        "GetIpInterfaceTable": [],
        "GetIpForwardTable2": [],
        "GetUnicastIpAddressTable": [],
        "GetBestInterfaceEx": {},
    }

    def lookup(destination, result):
        address = ctypes.cast(destination, ctypes.POINTER(peer_addresses._SockAddr)).contents
        assert address.family == socket.AF_INET
        gateway = socket.inet_ntop(socket.AF_INET, bytes(address.ipv4))
        index = data["GetBestInterfaceEx"].get(gateway)
        if index is None:
            return 1231  # ERROR_NETWORK_UNREACHABLE
        ctypes.cast(result, ctypes.POINTER(ctypes.c_uint32)).contents.value = index
        return 0

    api = SimpleNamespace(iphlpapi={"GetBestInterfaceEx": lookup})
    monkeypatch.setattr(ctypes, "windll", api, raising=False)
    monkeypatch.setattr(peer_addresses, "platform", "win32")
    monkeypatch.setattr(peer_addresses, "_rows", lambda name, row: nullcontext(data[name]))
    monkeypatch.setattr(socket, "gethostname", lambda: pytest.fail("unexpected hostname fallback"))
    return data


def add_source(
    tables,
    luid,
    ip,
    *,
    hardware=True,
    up=True,
    kind=6,
    cost=10,
    state=4,
    skip=False,
    prefix=24,
    blocked=False,
):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    index = luid + 10
    tables["GetIfTable2"].append(
        peer_addresses._Interface(
            luid=luid, index=index, flags=hardware, status=1 if up else 2, kind=kind
        )
    )
    tables["GetIpInterfaceTable"].append(
        peer_addresses._IPInterface(
            luid=luid, index=index, family=family, metric=cost, disable_default_routes=blocked
        )
    )
    source = peer_addresses._Unicast(
        luid=luid, index=index, dad_state=state, skip_as_source=skip, prefix_length=prefix
    )
    source.address.family = family
    if family == socket.AF_INET6:
        source.address.ipv6[:] = ipaddress.ip_address(ip).packed
    else:
        source.address.ipv4[:] = ipaddress.ip_address(ip).packed
    tables["GetUnicastIpAddressTable"].append(source)


def add_route(tables, luid, metric, family=socket.AF_INET, length=0, *, gateway="0.0.0.0"):
    route = peer_addresses._Route(luid=luid, index=luid + 10, metric=metric, prefix_length=length)
    route.prefix.family = family
    route.next_hop.family = socket.AF_INET
    route.next_hop.ipv4[:] = ipaddress.IPv4Address(gateway).packed
    tables["GetIpForwardTable2"].append(route)
    tables["GetBestInterfaceEx"][gateway] = route.index


def test_windows_prefers_physical_then_default_route_and_lowest_total_metric(tables):
    add_source(tables, 1, "10.0.0.1", hardware=False, cost=1)
    add_route(tables, 1, 1)
    add_source(tables, 2, "10.0.0.2", kind=131, cost=1)
    add_source(tables, 3, "10.0.0.3", cost=1)
    add_route(tables, 3, 1, length=24)
    add_route(tables, 3, 1, family=socket.AF_INET6)
    add_source(tables, 4, "10.0.0.4", cost=5)
    add_route(tables, 4, 30)
    add_source(tables, 5, "10.0.0.5", cost=15)
    add_route(tables, 5, 5)
    add_route(tables, 5, 100)
    add_source(tables, 6, "10.0.0.6", cost=40)
    add_route(tables, 6, 1)
    ranked = peer_addresses.local_addresses()
    assert ranked[:4] == ["10.0.0.5", "10.0.0.4", "10.0.0.6", "10.0.0.3"]
    assert pick_address(ranked, "lan") == "10.0.0.5"


def test_windows_ipv4_breaks_ties_but_retains_ipv6_and_virtual_only_options(tables):
    add_source(tables, 1, "fd12::1", hardware=False)
    add_source(tables, 2, "10.0.0.2", hardware=False)
    add_source(tables, 3, "2606:4700::1", hardware=False)
    ranked = peer_addresses.local_addresses()
    assert pick_address(ranked, "lan") == "10.0.0.2"
    assert pick_address(ranked, "lan", 6) == "fd12::1"
    assert pick_address(ranked, "wan", 6) == "2606:4700::1"


def test_windows_filters_unusable_sources_without_reintroducing_them_via_hostname(tables):
    add_source(tables, 1, "10.0.0.1", up=False)
    add_source(tables, 2, "10.0.0.2", kind=24)
    add_source(tables, 3, "10.0.0.3", skip=True)
    add_source(tables, 4, "10.0.0.4", state=1)
    add_source(tables, 5, "fd12::5", state=3)
    add_source(tables, 6, "fe80::6")
    add_source(tables, 7, "100.80.0.7")
    assert peer_addresses.local_addresses() == []


def test_missing_route_table_preserves_interface_ranking(tables, monkeypatch):
    def read(name, row):
        if name == "GetIpForwardTable2":
            raise AttributeError
        return nullcontext(tables[name])

    monkeypatch.setattr(peer_addresses, "_rows", read)
    add_source(tables, 1, "10.0.0.1", cost=40)
    add_source(tables, 2, "10.0.0.2", cost=10)
    assert peer_addresses.local_addresses() == ["10.0.0.2", "10.0.0.1"]


def test_missing_metric_does_not_outrank_known_sources(tables):
    add_source(tables, 1, "10.0.0.1")
    tables["GetIpInterfaceTable"].clear()
    add_source(tables, 2, "10.0.0.2", cost=30)
    assert peer_addresses.local_addresses() == ["10.0.0.2", "10.0.0.1"]
