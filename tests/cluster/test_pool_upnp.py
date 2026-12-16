"""Operator-only mapping tests. No SSDP or router traffic."""

import asyncio
import socket
import sys
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.importorskip("async_upnp_client")
from async_upnp_client.exceptions import UpnpActionError, UpnpError

from mycellm.cluster import peer_addresses, pool_upnp
from mycellm.cluster.pool_upnp import mapping
from tests.cluster.test_peer_addresses import add_route, add_source, windows_tables  # noqa: F401

LAN, GW, WAN = "192.168.1.9", "192.168.1.1", "1.1.1.1"
WIFI, WIFI_GW = "100.90.5.19", "100.90.5.1"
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
    route = LAN, GW, 1
    address = WAN
    entry = None
    lease = 600
    error = 714  # NoSuchEntryInArray
    bound = False
    writes = 0
    deletes = 0
    interrupted = False
    ignore_delete = False

    def __init__(self):
        self.reply = {"st": TARGET, "_remote_addr": (GW, 1900), "location": f"http://{GW}/igd"}
        self.alerts = {}
        self.services = [self]
        self.searched = []
        self.calls = []
        self.stopped = False
        self.cancel_search = False
        self.describe_error = None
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
        assert (lan_ip, public_ip) == (self.route[0], WAN)
        self.bound = True

    async def async_call_action(self, action, **kwargs):
        self.calls.append(action)
        if action in self.alerts:
            raise self.alerts[action]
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
                "NewInternalClient": self.route[0],
                "NewPortMappingDescription": kwargs["NewPortMappingDescription"],
            }
            self.entry = {**kwargs, "NewLeaseDuration": self.lease}
            if self.interrupted:
                raise asyncio.CancelledError
            return {}
        assert action == "DeletePortMapping" and not kwargs
        self.deletes += 1
        if not self.ignore_delete:
            self.entry = None
        return {}


@pytest.fixture
def offline_router(monkeypatch):
    device = Gateway()

    class Search:
        def __init__(self, *, callback, source, timeout):
            assert source == (device.route[0], 0)
            self.callback = callback

        async def async_start(self):
            if device.cancel_search:
                raise asyncio.CancelledError

        def async_search(self):
            device.searched.append(self.search_target)
            if self.search_target == device.reply["st"]:
                self.callback(device.reply)

        def async_stop(self):
            device.stopped = True

    async def describe(self, url):
        assert url == f"http://{device.route[1]}/igd"
        if device.describe_error:
            raise device.describe_error
        return SimpleNamespace(device_type=TARGET, all_services=device.services)

    def offline(*args, **kwargs):
        pytest.fail("Router tests must not open sockets")

    monkeypatch.setattr("async_upnp_client.search.get_ssdp_socket", offline)
    monkeypatch.setattr(pool_upnp.AiohttpRequester, "async_http_request", offline)
    monkeypatch.setattr(pool_upnp, "SsdpSearchListener", Search)
    monkeypatch.setattr(pool_upnp, "_DISCOVERY_WAIT", 0)
    monkeypatch.setattr(pool_upnp.UpnpFactory, "async_create_device", describe)
    return device


@pytest.fixture
def router(offline_router, monkeypatch):
    monkeypatch.setattr(pool_upnp, "_route", lambda: pool_upnp._Router(*offline_router.route))
    return offline_router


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

    with pytest.raises(ValueError, match="本机.*47681"):
        async with mapping(prepare=occupied):
            pytest.fail("unbound")
    assert not router.writes and not router.deletes


@pytest.mark.parametrize("target", [TARGET[:-1] + "2", "upnp:rootdevice", Gateway.service_type])
async def test_gateway_that_only_answers_one_ssdp_target(router, target):
    router.reply["st"] = target
    async with mapping(prepare=router.prepare):
        assert router.stopped and target in router.searched
    assert router.writes == router.deletes == 1


async def test_discovery_cancel_closes_listener_without_binding(router):
    router.cancel_search = True
    with pytest.raises(asyncio.CancelledError):
        async with mapping(prepare=router.prepare):
            pytest.fail("unexpected mapping")
    assert router.stopped and not router.bound


@pytest.mark.parametrize("first", ["0.0.0.0", "192.168.1.1", "fault"])
async def test_select_live_wan_service_instead_of_inactive_interface(router, first):
    offline = Gateway()
    offline.address = first
    if first == "fault":
        offline.alerts["GetExternalIPAddress"] = UpnpActionError(error_code=501)
    router.service_type = "urn:schemas-upnp-org:service:WANPPPConnection:1"
    router.services.insert(0, offline)
    router.address = "  1.1.1.1\r\n"
    async with mapping(prepare=router.prepare) as lease:
        assert lease.public_ip == WAN
        assert offline.calls == ["GetExternalIPAddress"]
    assert router.writes == router.deletes == 1


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("discovery", "SSDP"),
        ("description", "设备描述"),
        ("description_timeout", "设备描述.*超时"),
        ("unsupported", "临时映射"),
        ("GetExternalIPAddress", "WAN"),
        ("GetSpecificPortMappingEntry", "查询.*47681"),
        ("AddPortMapping", "申请.*47681"),
    ],
)
async def test_mapping_error_names_step_without_exposing_router_payload(router, failure, expected):
    private = "http://user:pw@192.168.1.1/path"
    if failure == "discovery":
        router.reply["_remote_addr"] = ("10.0.0.5", 123)
    elif failure == "description":
        router.describe_error = KeyError(private)
    elif failure == "description_timeout":
        router.describe_error = TimeoutError(private)
    elif failure == "unsupported":
        router.services.clear()
    else:
        router.alerts[failure] = UpnpError(private)
    with pytest.raises(ValueError, match=expected) as exc:
        async with mapping(prepare=router.prepare):
            pytest.fail("unexpected mapping")
    assert isinstance(exc.value, pool_upnp.MappingError)
    assert "192.168" not in str(exc.value) and "user" not in str(exc.value)
    assert not router.writes and not router.deletes


@pytest.mark.parametrize(
    "ip,expected",
    [
        ("100.64.0.1", "CGNAT"),
        ("100.127.255.254", "CGNAT"),
        ("192.168.10.2", "多层 NAT"),
        ("0.0.0.0", "WAN"),
        ("", "WAN"),
    ],
)
async def test_explain_wan_address_failures(router, ip, expected):
    router.address = ip
    with pytest.raises(ValueError, match=expected):
        async with mapping(prepare=router.prepare):
            pytest.fail("unroutable")
    assert not router.bound and not router.writes


@pytest.mark.parametrize(
    "code,hint",
    [(718, "冲突"), (725, "永久"), (606, "授权"), (714, "不存在"), (501, "失败")],
)
async def test_add_refused_explains_fault_and_never_retries_permanently(router, code, hint):
    router.alerts["AddPortMapping"] = UpnpActionError(error_code=code, error_desc="sensitive")
    with pytest.raises(ValueError, match=hint) as exc:
        async with mapping(prepare=router.prepare):
            pytest.fail("unexpected mapping")
    assert str(code) in str(exc.value) and "sensitive" not in str(exc.value)
    assert router.calls.count("AddPortMapping") == 1 and not router.deletes
    assert router.calls[-1] == "AddPortMapping"
    assert type(exc.value) is pool_upnp.MappingError


async def test_renewal_rejection_still_removes_owned_mapping(router):
    with pytest.raises(ValueError, match="续租.*725"):
        async with mapping(prepare=router.prepare) as lease:
            router.alerts["AddPortMapping"] = UpnpActionError(error_code=725)
            await lease.renew()
    assert router.deletes == 1


@pytest.mark.parametrize("fault", ["read", "delete", "route", "ignored", "unknown_owner"])
async def test_uncertain_cleanup_names_port_and_does_not_claim_success(router, fault):
    with pytest.raises(ValueError, match="清理.*UDP 47681") as exc:
        async with mapping(prepare=router.prepare):
            if fault == "read":
                router.alerts["GetSpecificPortMappingEntry"] = OSError("private")
            elif fault == "delete":
                router.alerts["DeletePortMapping"] = TimeoutError("private")
            elif fault == "route":
                router.route = ("10.0.0.2", "10.0.0.1", 2)
            elif fault == "unknown_owner":
                del router.entry["NewPortMappingDescription"]
            else:
                router.ignore_delete = True
    assert isinstance(exc.value, pool_upnp.CleanupError)
    assert isinstance(exc.value, pool_upnp.MappingError)
    assert "private" not in str(exc.value)
    assert router.entry


async def test_failed_renewal_does_not_hide_uncertain_cleanup(router):
    with pytest.raises(ValueError, match="清理.*UDP 47681") as exc:
        async with mapping(prepare=router.prepare) as lease:
            router.alerts["GetSpecificPortMappingEntry"] = TimeoutError()
            await lease.renew()
    assert isinstance(exc.value, pool_upnp.CleanupError)
    assert not router.deletes


@pytest.mark.parametrize("renew", [False, True])
async def test_stop_during_pending_router_write_waits_for_commit_before_cleanup(router, renew):
    received = asyncio.Event()
    call = router.async_call_action
    commits = []

    async def delayed(action, **kwargs):
        if action != "AddPortMapping" or router.writes != int(renew):
            return await call(action, **kwargs)

        async def commit():
            await asyncio.sleep(0.03)
            return await call(action, **kwargs)

        # The router continues committing even when the client stops listening.
        commits.append(asyncio.create_task(commit()))
        received.set()
        return await asyncio.shield(commits[-1])

    router.async_call_action = delayed

    async def operator():
        async with mapping(prepare=router.prepare) as lease:
            assert renew
            await lease.renew()

    async with asyncio.timeout(2):
        task = asyncio.create_task(operator())
        await received.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*commits)
    assert router.entry is None
    assert router.writes == int(renew) + 1 and router.deletes == 1


async def test_router_write_has_a_deadline_even_when_stopped(router, monkeypatch):
    received = asyncio.Event()
    call = router.async_call_action

    async def stalled(action, **kwargs):
        if action == "AddPortMapping":
            received.set()
            await asyncio.Event().wait()
        return await call(action, **kwargs)

    async def operator():
        async with mapping(prepare=router.prepare):
            pytest.fail("unacknowledged add")

    router.async_call_action = stalled
    monkeypatch.setattr(pool_upnp, "_WRITE_TIMEOUT", 0.03)
    async with asyncio.timeout(2):
        task = asyncio.create_task(operator())
        await received.wait()
        task.cancel()
        with pytest.raises(pool_upnp.MappingError, match="超时"):
            await task
    assert router.entry is None


@pytest.mark.parametrize("failure", [False, True])
async def test_cancel_during_release_waits_for_cleanup_before_socket_close(router, failure):
    started, proceed = asyncio.Event(), asyncio.Event()
    finished = []
    call = router.async_call_action

    async def slow_delete(action, **kwargs):
        if action == "DeletePortMapping":
            started.set()
            await proceed.wait()
            if failure:
                raise TimeoutError()
        result = await call(action, **kwargs)
        if action == "DeletePortMapping":
            finished.append("deleted")
        return result

    router.async_call_action = slow_delete

    async def operator():
        try:
            async with mapping(prepare=router.prepare):
                pass
        finally:
            finished.append("closed")

    task = asyncio.create_task(operator())
    async with asyncio.timeout(3):
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        proceed.set()
        if failure:
            with pytest.raises(ValueError, match="清理.*UDP 47681"):
                await task
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished == ["deleted", "closed"]


@pytest.mark.parametrize("ip", ["100.64.0.2", "10.0.0.1", "127.0.0.1", "224.0.0.1", "::1", ""])
async def test_refuse_non_public_ipv4(router, ip):
    router.address = ip
    with pytest.raises(ValueError):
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
    with pytest.raises(ValueError):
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
    with pytest.raises(ValueError):
        async with mapping(prepare=router.prepare):
            pytest.fail("unsafe mapping")
    assert not router.writes and not router.deletes


@pytest.mark.parametrize("duration", [0, 200, 601, None])
async def test_ignored_temporary_lease_is_rolled_back(router, duration):
    router.lease = duration
    with pytest.raises(ValueError):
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
    with pytest.raises(ValueError):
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
        router.route = "10.0.0.2", "10.0.0.1", 2

    with pytest.raises(ValueError):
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
    with pytest.raises(ValueError):
        async with mapping(prepare=router.prepare) as lease:
            router.entry = None if replacement is None else {**router.entry, **replacement}
            await lease.renew()
    assert router.writes == 1 and not router.deletes


async def test_changed_public_endpoint_stops_renewal_and_cleans_up(router):
    with pytest.raises(ValueError):
        async with mapping(prepare=router.prepare) as lease:
            router.address = "8.8.8.8"
            await lease.renew()
    assert router.writes == router.deletes == 1 and router.entry is None


async def test_route_change_never_contacts_replacement_network(router):
    with pytest.raises(ValueError):
        async with mapping(prepare=router.prepare) as lease:
            router.route = "10.0.0.2", "10.0.0.1", 2
            await lease.renew()
    assert router.writes == 1 and not router.deletes


def test_route_selects_private_gateway_on_preferred_local_lan(tables):
    add_source(tables, 1, LAN, cost=5)
    add_source(tables, 2, "10.0.0.5", cost=15)
    add_route(tables, 1, 1, gateway="10.0.0.2")
    add_route(tables, 2, 1, gateway="10.0.0.1")
    add_route(tables, 1, 5, gateway=GW)
    assert pool_upnp._route() == (LAN, GW, 1)


@pytest.mark.parametrize("virtual", [False, True])
def test_upnp_uses_shared_wifi_without_exposing_it_as_a_peer_address(tables, virtual):
    if virtual:
        add_source(tables, 2, "10.0.0.2", kind=53, hardware=False, prefix=30, cost=1)
        add_route(tables, 2, 1, gateway="10.0.0.1")
    add_source(tables, 1, WIFI, kind=71, cost=40)
    add_route(tables, 1, 10, gateway=WIFI_GW)
    assert peer_addresses.local_addresses() == (["10.0.0.2"] if virtual else [])
    assert pool_upnp._route() == (WIFI, WIFI_GW, 1)


@pytest.fixture
def wifi_router(tables, offline_router):
    add_source(tables, 1, WIFI, kind=71)
    add_route(tables, 1, 10, gateway=WIFI_GW)
    offline_router.route = WIFI, WIFI_GW, 1
    offline_router.reply.update(_remote_addr=(WIFI_GW, 1900), location=f"http://{WIFI_GW}/igd")
    return offline_router


@pytest.mark.parametrize("ip,gateway", [(LAN, GW), (WIFI, WIFI_GW)])
async def test_gateway_routed_over_virtual_adapter_never_starts_ssdp(
    tables, offline_router, ip, gateway
):
    offline_router.route = ip, gateway, 1
    offline_router.reply.update(_remote_addr=(gateway, 1900), location=f"http://{gateway}/igd")
    add_source(tables, 1, ip, kind=71)
    add_route(tables, 1, 10, gateway=gateway)
    add_source(tables, 2, "10.0.0.2", kind=53, hardware=False)
    tables["GetBestInterfaceEx"][gateway] = tables["GetIfTable2"][-1].index
    with pytest.raises(pool_upnp.MappingError, match="UPnP") as error:
        async with mapping(prepare=offline_router.prepare):
            pytest.fail("gateway is reached through the virtual adapter")
    assert not offline_router.searched and not offline_router.calls
    assert ip not in str(error.value) and gateway not in str(error.value)


async def test_unavailable_gateway_route_lookup_fails_closed(tables, wifi_router):
    tables["GetBestInterfaceEx"].clear()
    with pytest.raises(pool_upnp.MappingError):
        async with mapping(prepare=wifi_router.prepare):
            pytest.fail("unknown outbound interface")
    assert not wifi_router.searched


async def test_shared_wifi_lease_can_be_verified_renewed_and_released(wifi_router):
    async with mapping(prepare=wifi_router.prepare) as lease:
        assert (lease.lan_ip, lease.public_ip) == (WIFI, WAN)
        assert wifi_router.entry["NewInternalClient"] == WIFI
        await lease.renew()
    assert wifi_router.writes == 2 and wifi_router.deletes == 1 and wifi_router.entry is None


def switch_interface(tables):
    # Same source, gateway and reused interface index, different Windows LUID.
    for name in (
        "GetIfTable2",
        "GetIpInterfaceTable",
        "GetUnicastIpAddressTable",
        "GetIpForwardTable2",
    ):
        tables[name][0].luid = 3


async def test_interface_change_during_ssdp_prevents_http(tables, wifi_router, monkeypatch):
    discover = pool_upnp._discover

    async def changed(*args):
        location = await discover(*args)
        switch_interface(tables)
        return location

    monkeypatch.setattr(pool_upnp, "_discover", changed)
    wifi_router.describe_error = AssertionError("contacted a replacement router")
    with pytest.raises(pool_upnp.MappingError, match="变更"):
        async with mapping(prepare=wifi_router.prepare):
            pytest.fail("interface changed")
    assert wifi_router.stopped and not wifi_router.calls


async def test_interface_change_after_port_query_stops_add(tables, wifi_router):
    call = wifi_router.async_call_action

    async def changed(action, **kwargs):
        if action == "GetSpecificPortMappingEntry":
            switch_interface(tables)
        return await call(action, **kwargs)

    wifi_router.async_call_action = changed
    with pytest.raises(pool_upnp.MappingError, match="变更"):
        async with mapping(prepare=wifi_router.prepare):
            pytest.fail("interface changed after query")
    assert not wifi_router.writes and not wifi_router.deletes


@pytest.mark.parametrize("renew", [False, True])
async def test_same_ips_on_new_interface_stop_renewal_and_cleanup(tables, wifi_router, renew):
    with pytest.raises(pool_upnp.CleanupError):
        async with mapping(prepare=wifi_router.prepare) as lease:
            prior = wifi_router.calls.copy()
            switch_interface(tables)
            if renew:
                with pytest.raises(pool_upnp.MappingError, match="变更"):
                    await lease.renew()
    assert wifi_router.calls == prior


@pytest.mark.parametrize("change", ["gateway", "interface"])
async def test_shared_wifi_route_change_during_bind_stops_before_mapping(
    tables, wifi_router, change
):
    async def changed(*args):
        await wifi_router.prepare(*args)
        if change == "interface":
            switch_interface(tables)
        else:
            add_route(tables, 1, 1, gateway="100.90.5.2")

    with pytest.raises(pool_upnp.MappingError, match="变更"):
        async with mapping(prepare=changed):
            pytest.fail("gateway changed")
    assert wifi_router.calls == ["GetExternalIPAddress"]


def test_upnp_ranks_only_eligible_routes_by_total_interface_and_route_metric(tables):
    add_source(tables, 1, LAN, cost=5)
    add_route(tables, 1, 1, gateway="10.0.0.1")  # Cheap but off-link.
    add_route(tables, 1, 50, gateway=GW)
    add_source(tables, 2, WIFI, kind=71, cost=15)
    add_route(tables, 2, 30, gateway="100.90.5.2")
    add_route(tables, 2, 20, gateway=WIFI_GW)
    assert pool_upnp._route() == (WIFI, WIFI_GW, 2)
    add_route(tables, 1, 25, gateway=GW)
    assert pool_upnp._route() == (LAN, GW, 1)


@pytest.mark.parametrize(
    "invalid",
    [
        {"skip": True},
        {"state": 3},
        {"up": False},
        {"blocked": True},
        {"hardware": False},
        {"kind": 23},
        {"kind": 53},
        {"kind": 131},
    ],
)
def test_ineligible_duplicate_cannot_mask_or_redirect_physical_source(tables, invalid):
    add_source(tables, 1, LAN)
    add_route(tables, 1, 100, gateway=GW)
    add_source(tables, 2, LAN, **invalid)
    add_route(tables, 2, 1, gateway="192.168.1.2")
    assert pool_upnp._route() == (LAN, GW, 1)


@pytest.mark.parametrize(
    "ip,gateway,prefix",
    [
        (LAN, "0.0.0.0", 24),
        (LAN, LAN, 24),
        (LAN, "192.168.1.0", 24),
        (LAN, "192.168.1.255", 24),
        (LAN, GW, 0),
        (LAN, GW, 33),
        (WIFI, WIFI_GW, 8),
        ("192.168.1.255", GW, 24),
        (WIFI, "100.90.6.1", 24),
        ("1.1.1.2", WAN, 24),
        ("169.254.1.2", "169.254.1.1", 24),
    ],
)
def test_default_without_eligible_on_link_router_is_not_reported_as_missing(
    tables, ip, gateway, prefix
):
    add_source(tables, 1, ip, prefix=prefix)
    add_route(tables, 1, 1, gateway=gateway)
    with pytest.raises(pool_upnp.MappingError, match="UPnP.*直连") as error:
        pool_upnp._route()
    assert ip not in str(error.value) and gateway not in str(error.value)


def test_ineligible_default_cannot_be_used_on_another_interface(tables):
    add_source(tables, 1, WIFI, kind=71)
    add_source(tables, 2, "100.90.5.2", hardware=False, kind=53)
    add_route(tables, 2, 1, gateway=WIFI_GW)
    with pytest.raises(pool_upnp.MappingError, match="UPnP.*直连"):
        pool_upnp._route()


def test_default_requires_ipv4_next_hop(tables):
    add_source(tables, 1, LAN)
    add_route(tables, 1, 1, gateway=GW)
    tables["GetIpForwardTable2"][0].next_hop.family = socket.AF_INET6
    with pytest.raises(pool_upnp.MappingError, match="UPnP.*直连"):
        pool_upnp._route()


def test_upnp_requires_a_matching_enabled_ip_interface(tables):
    add_source(tables, 1, LAN)
    add_route(tables, 1, 1, gateway=GW)
    tables["GetIpInterfaceTable"].clear()
    assert peer_addresses.local_addresses() == [LAN]
    with pytest.raises(pool_upnp.MappingError, match="UPnP.*直连"):
        pool_upnp._route()


def test_no_ipv4_default_is_distinct_from_an_ineligible_gateway(tables):
    add_source(tables, 1, WIFI, kind=71)
    add_route(tables, 1, 1, family=socket.AF_INET6)
    add_route(tables, 1, 1, length=24, gateway=WIFI_GW)
    with pytest.raises(pool_upnp.MappingError, match="Windows.*IPv4 默认路由.*UPnP") as error:
        pool_upnp._route()
    assert WIFI not in str(error.value) and WIFI_GW not in str(error.value)
