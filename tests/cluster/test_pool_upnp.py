"""Operator-only mapping tests. No SSDP or router traffic."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.importorskip("async_upnp_client")
from async_upnp_client.exceptions import UpnpActionError

from mycellm.cluster import pool_upnp
from mycellm.cluster.pool_upnp import mapping

LAN, GW, WAN = "192.168.1.9", "192.168.1.1", "1.1.1.1"
TARGET = "urn:schemas-upnp-org:device:InternetGatewayDevice:1"
KEY = {"NewRemoteHost": "", "NewExternalPort": 47681, "NewProtocol": "UDP"}
ENTRY = {
    "NewInternalClient": LAN,
    "NewInternalPort": 47681,
    "NewEnabled": True,
    "NewLeaseDuration": 600,
    "NewPortMappingDescription": "unrelated",
}


class Gateway:
    """Stand in for the library's WANIPConnection service."""

    service_type = "urn:schemas-upnp-org:service:WANIPConnection:1"
    route = LAN, GW
    address = WAN
    entry = None
    lease = 600
    error = 714  # NoSuchEntryInArray
    bound = False
    writes = 0
    deletes = 0
    interrupted = False

    def __init__(self):
        self.reply = {"st": TARGET, "_remote_addr": (GW, 1900), "location": f"http://{GW}/igd"}
        self.actions = {}
        for action, fields, outputs in [
            ("GetExternalIPAddress", {}, {"NewExternalIPAddress"}),
            ("GetSpecificPortMappingEntry", KEY, ENTRY),
            ("AddPortMapping", {**KEY, **ENTRY}, {}),
            ("DeletePortMapping", KEY, {}),
        ]:
            args = [SimpleNamespace(name=name) for name in fields]
            results = [SimpleNamespace(name=name) for name in outputs]
            self.actions[action] = SimpleNamespace(
                in_arguments=lambda args=args: args, out_arguments=lambda results=results: results
            )

    async def prepare(self, lan_ip, public_ip):
        assert (lan_ip, public_ip) == (LAN, WAN)
        self.bound = True

    async def async_call_action(self, action, **kwargs):
        if action == "GetExternalIPAddress":
            assert not kwargs
            return {"NewExternalIPAddress": self.address}
        for key, value in KEY.items():
            assert kwargs.pop(key) == value
        if action == "GetSpecificPortMappingEntry":
            assert not kwargs
            if self.entry is None:
                raise UpnpActionError(error_code=self.error)
            return dict(self.entry)
        assert self.bound
        if action == "AddPortMapping":
            self.writes += 1
            assert kwargs == {
                **ENTRY,
                "NewPortMappingDescription": kwargs["NewPortMappingDescription"],
            }
            self.entry = {**kwargs, "NewLeaseDuration": self.lease}
            if self.interrupted:
                raise asyncio.CancelledError
            return {}
        assert action == "DeletePortMapping" and not kwargs
        self.deletes += 1
        self.entry = None
        return {}


@pytest.fixture
def router(monkeypatch):
    device = Gateway()

    async def search(async_callback, *, search_target, source, timeout):
        assert source == (LAN, 0) and search_target == TARGET
        await async_callback(device.reply)

    async def describe(self, url):
        assert url == f"http://{GW}/igd"
        return SimpleNamespace(device_type=TARGET, all_services=[device])

    monkeypatch.setattr(pool_upnp, "_route", lambda: device.route)
    monkeypatch.setattr(pool_upnp, "async_search", search)
    monkeypatch.setattr(pool_upnp.UpnpFactory, "async_create_device", describe)
    return device


async def test_bound_service_gets_only_cc_udp_then_renews_and_releases(router):
    async with mapping(prepare=router.prepare) as lease:
        assert (lease.lan_ip, lease.public_ip) == (LAN, WAN)
        first = router.entry.copy()
        assert first["NewPortMappingDescription"] != "unrelated"
        router.entry["NewLeaseDuration"] = 289
        await lease.renew()
        assert router.writes == 2 and router.entry == first
    assert router.entry is None and router.deletes == 1
    async with mapping(prepare=router.prepare):
        assert router.entry != first


async def test_bind_failure_never_exposes_another_service(router):
    async def occupied(*args):
        raise OSError("address already in use")

    with pytest.raises(OSError):
        async with mapping(prepare=occupied):
            pytest.fail("unbound")
    assert not router.writes and not router.deletes


@pytest.mark.parametrize("ip", ["100.64.0.2", "10.0.0.1", "127.0.0.1", "224.0.0.1", "::1", ""])
async def test_refuse_non_public_ipv4(router, ip):
    router.address = ip
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare):
            pytest.fail("invalid WAN")
    assert not router.bound and not router.writes


@pytest.mark.parametrize(
    "reply",
    [
        {"_remote_addr": ("192.168.1.2", 1900)},
        {"location": "http://1.1.1.1/igd"},
        {"location": "http://user@192.168.1.1/igd"},
        {"location": "file:///tmp/igd"},
    ],
)
async def test_only_discover_the_local_gateway(router, reply):
    router.reply.update(reply)
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare):
            pytest.fail("unexpected gateway")
    assert not router.bound and not router.writes


@pytest.mark.parametrize("conflict", ["occupied", "unreadable", "missing_lease_input"])
async def test_require_confirmed_free_port_and_temporary_lease_support(router, conflict):
    if conflict == "occupied":
        router.entry = dict(ENTRY)
    elif conflict == "unreadable":
        router.error = 501
    else:
        router.actions["AddPortMapping"].in_arguments().clear()
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare):
            pytest.fail("unsafe mapping")
    assert not router.writes and not router.deletes


@pytest.mark.parametrize("duration", [0, 200, 601, None])
async def test_ignored_temporary_lease_is_rolled_back(router, duration):
    router.lease = duration
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare):
            pytest.fail("invalid lease")
    assert router.writes == router.deletes == 1 and router.entry is None


@pytest.mark.parametrize(
    "action,missing",
    [
        ("DeletePortMapping", "NewProtocol"),
        ("GetSpecificPortMappingEntry", "NewExternalPort"),
        ("GetSpecificPortMappingEntry", "NewLeaseDuration"),
        ("GetSpecificPortMappingEntry", "NewPortMappingDescription"),
    ],
)
async def test_missing_ownership_or_delete_fields_fail_before_add(router, action, missing):
    schema = router.actions[action]
    for fields in (schema.in_arguments(), schema.out_arguments()):
        fields[:] = [arg for arg in fields if arg.name != missing]
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare):
            pytest.fail("cannot guarantee ownership checks")
    assert not router.writes


async def test_cancelled_add_checks_for_lease_even_when_response_lost(router):
    router.interrupted = True
    with pytest.raises(asyncio.CancelledError):
        async with mapping(prepare=router.prepare):
            pytest.fail("cancelled")
    assert router.writes == router.deletes == 1 and router.entry is None


async def test_route_change_while_binding_does_not_forward(router):
    async def changed(*args):
        await router.prepare(*args)
        router.route = "10.0.0.2", "10.0.0.1"

    with pytest.raises(RuntimeError):
        async with mapping(prepare=changed):
            pytest.fail("new network")
    assert not router.writes


@pytest.mark.parametrize(
    "replacement",
    [
        None,
        {"NewInternalClient": GW},
        {"NewInternalPort": 8080},
        {"NewPortMappingDescription": "other"},
    ],
)
async def test_lost_lease_is_neither_reclaimed_nor_removed(router, replacement):
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare) as lease:
            router.entry = None if replacement is None else {**router.entry, **replacement}
            await lease.renew()
    assert router.writes == 1 and not router.deletes


async def test_changed_public_endpoint_stops_renewal_and_cleans_up(router):
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare) as lease:
            router.address = "8.8.8.8"
            await lease.renew()
    assert router.writes == router.deletes == 1 and router.entry is None


async def test_route_change_never_contacts_replacement_network(router):
    with pytest.raises(RuntimeError):
        async with mapping(prepare=router.prepare) as lease:
            router.route = "10.0.0.2", "10.0.0.1"
            await lease.renew()
    assert router.writes == 1 and not router.deletes


def test_route_selects_private_gateway_on_preferred_local_lan(monkeypatch):
    from contextlib import nullcontext
    from socket import AF_INET, inet_aton

    from mycellm.cluster import peer_addresses

    def addr(ip):
        return SimpleNamespace(family=AF_INET, ipv4=inet_aton(ip))

    tables = {
        "GetUnicastIpAddressTable": [
            SimpleNamespace(luid=1, address=addr(LAN), prefix_length=24),
            SimpleNamespace(luid=2, address=addr("10.0.0.5"), prefix_length=24),
        ],
        "GetIpForwardTable2": [
            SimpleNamespace(
                luid=i, prefix=addr("0.0.0.0"), prefix_length=0, next_hop=addr(ip), metric=1
            )
            for i, ip in [(1, "10.0.0.2"), (2, "10.0.0.1"), (1, GW)]
        ],
    }
    monkeypatch.setattr(peer_addresses, "local_addresses", lambda: [WAN, LAN, "10.0.0.5"])
    monkeypatch.setattr(peer_addresses, "_rows", lambda name, row: nullcontext(tables[name]))
    assert pool_upnp._route() == (LAN, GW)
    tables["GetIpForwardTable2"].clear()
    with pytest.raises(RuntimeError):
        pool_upnp._route()
