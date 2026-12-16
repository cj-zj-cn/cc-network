"""Opt-in temporary UDP lease for the Windows CC matching service only."""

from __future__ import annotations

import asyncio
import secrets
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from urllib.parse import urlsplit

from . import peer_addresses
from .peer_wire import scope

try:
    from async_upnp_client.aiohttp import AiohttpRequester
    from async_upnp_client.client import UpnpService
    from async_upnp_client.client_factory import UpnpFactory
    from async_upnp_client.exceptions import UpnpActionError, UpnpError
    from async_upnp_client.search import async_search
except ImportError:  # This module may also be imported in non-Windows source builds.
    async_search = None

_TARGET = "urn:schemas-upnp-org:device:InternetGatewayDevice:"
_SERVICES = {
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANIPConnection:2",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
}
_KEY = {"NewRemoteHost": "", "NewExternalPort": 47681, "NewProtocol": "UDP"}
_SECONDS = 600
_FIELDS = {
    "NewInternalClient",
    "NewInternalPort",
    "NewEnabled",
    "NewPortMappingDescription",
    "NewLeaseDuration",
}


def _ipv4(value, kind: str) -> bool:
    try:
        return isinstance(value, str) and ":" not in value and scope(value) == kind
    except ValueError:
        return False


def _route() -> tuple[str, str]:
    """Use only the preferred LAN and its own on-link default IPv4 router."""
    addresses = [ip for ip in peer_addresses.local_addresses() if _ipv4(ip, "lan")]
    with peer_addresses._rows("GetUnicastIpAddressTable", peer_addresses._Unicast) as rows:
        interfaces = {
            str(IPv4Address(bytes(row.address.ipv4))): (row.luid, row.prefix_length)
            for row in rows
            if row.address.family == socket.AF_INET
        }
    with peer_addresses._rows("GetIpForwardTable2", peer_addresses._Route) as rows:
        for ip in addresses:
            if ip not in interfaces:
                continue
            luid, bits = interfaces[ip]
            network = IPv4Network((ip, bits), strict=False)
            candidates = []
            for route in rows:
                if (
                    route.luid != luid
                    or route.prefix_length
                    or route.prefix.family != socket.AF_INET
                ):
                    continue
                gateway = IPv4Address(bytes(route.next_hop.ipv4))
                if gateway in network and str(gateway) != ip and _ipv4(str(gateway), "lan"):
                    candidates.append((route.metric, str(gateway)))
            if candidates:
                return ip, min(candidates)[1]
    raise RuntimeError("没有找到本机局域网的 IPv4 默认网关")


def _supported(service: UpnpService) -> bool:
    # The library only serializes the inputs listed in the router's own schema.
    # Fail before writing if the lease, its ownership, or deletion can't be checked.
    if service.service_type not in _SERVICES:
        return False
    for name, fields in (
        ("GetExternalIPAddress", set()),
        ("AddPortMapping", _KEY.keys() | _FIELDS),
        ("GetSpecificPortMappingEntry", _KEY.keys()),
        ("DeletePortMapping", _KEY.keys()),
    ):
        action = service.actions.get(name)
        if action is None or {arg.name for arg in action.in_arguments()} != fields:
            return False
    query = service.actions["GetSpecificPortMappingEntry"]
    return _FIELDS <= {arg.name for arg in query.out_arguments()}


async def _discover(lan_ip: str, gateway: str) -> UpnpService:
    locations = set()

    async def receive(headers):
        if headers["_remote_addr"][0] != gateway or headers.get("st") not in (
            _TARGET + "1",
            _TARGET + "2",
        ):
            return
        location = headers.get("location", "")
        try:
            url = urlsplit(location)
            if url.scheme == "http" and url.hostname == gateway and url.username is None:
                locations.add(location)
        except ValueError:
            return

    await async_search(receive, search_target=_TARGET + "1", source=(lan_ip, 0), timeout=2)
    if len(locations) != 1:
        raise RuntimeError("未找到唯一的 UPnP 网关，请确认路由器已启用 UPnP")
    # Strict mode also rejects off-host service URLs, and 0.49.2 disables redirects.
    device = await UpnpFactory(AiohttpRequester(timeout=4)).async_create_device(locations.pop())
    if device.device_type in (_TARGET + "1", _TARGET + "2"):
        for service in device.all_services:
            if _supported(service):
                return service
    raise RuntimeError("路由器不支持验证和删除临时 UPnP 映射")


async def _public(service: UpnpService) -> str:
    result = await service.async_call_action("GetExternalIPAddress")
    ip = result.get("NewExternalIPAddress")
    if not _ipv4(ip, "wan"):
        raise RuntimeError("路由器没有公网 IPv4，可能处于运营商共享地址或多层 NAT 后面")
    return ip


@dataclass(frozen=True)
class _Lease:
    lan_ip: str
    public_ip: str
    _gateway: str
    _service: UpnpService
    _description: str

    async def _read(self):
        try:
            return await self._service.async_call_action("GetSpecificPortMappingEntry", **_KEY)
        except UpnpActionError as exc:
            if exc.error_code == 714:  # NoSuchEntryInArray. Other faults are not proof of vacancy.
                return None
            raise

    def _owns(self, entry) -> bool:
        return (
            entry is not None
            and entry.get("NewInternalClient") == self.lan_ip
            and entry.get("NewInternalPort") == 47681
            and entry.get("NewPortMappingDescription") == self._description
        )

    async def _verify(self, *, fresh=False) -> None:
        entry = await self._read()
        if not self._owns(entry):
            raise RuntimeError("无法确认 CC 的 UPnP 映射，已停止续租")
        seconds = entry.get("NewLeaseDuration")
        # The operator renews every 240 seconds. A fresh lease must outlast that.
        minimum = _SECONDS // 2 if fresh else 1
        if (
            entry.get("NewEnabled") is not True
            or type(seconds) is not int
            or not minimum <= seconds <= _SECONDS
        ):
            raise RuntimeError("路由器未按要求启用临时映射，请检查 UDP 47681")

    async def _write(self) -> None:
        await self._service.async_call_action(
            "AddPortMapping",
            **_KEY,
            NewInternalClient=self.lan_ip,
            NewInternalPort=47681,
            NewEnabled=True,
            NewPortMappingDescription=self._description,
            NewLeaseDuration=_SECONDS,
        )
        await self._verify(fresh=True)

    async def renew(self) -> None:
        """Stop if the route, public endpoint or ownership changed."""
        try:
            if (
                _route() != (self.lan_ip, self._gateway)
                or await _public(self._service) != self.public_ip
            ):
                raise RuntimeError("网络地址已变更，请重新启动公共节点")
            await self._verify()
            await self._write()
        except (UpnpError, OSError, ValueError) as exc:
            raise RuntimeError("UPnP 续租失败，请检查路由器") from exc

    async def _release(self) -> None:
        if _route() == (self.lan_ip, self._gateway) and self._owns(await self._read()):
            await self._service.async_call_action("DeletePortMapping", **_KEY)


@asynccontextmanager
async def mapping(*, prepare: Callable[[str, str], Awaitable[object]]) -> AsyncIterator[_Lease]:
    """Bind CC before forwarding. The caller keeps the bound socket open through exit."""
    if async_search is None:
        raise RuntimeError("此版本未安装 Windows UPnP 组件")
    try:
        async with asyncio.timeout(12):
            lan, gateway = _route()
            service = await _discover(lan, gateway)
            public = await _public(service)
    except (UpnpError, OSError, ValueError, AttributeError) as exc:
        raise RuntimeError("无法连接局域网 UPnP 路由器") from exc

    await prepare(lan, public)
    lease = _Lease(lan, public, gateway, service, "CC-" + secrets.token_hex(8))
    try:
        if _route() != (lan, gateway):
            raise RuntimeError("网络地址已变更，请重新启动公共节点")
        if await lease._read() is not None:
            raise RuntimeError("路由器上的 UDP 47681 已有映射，请先检查现有规则")
    except (UpnpError, OSError, ValueError) as exc:
        raise RuntimeError("无法确认 UDP 47681 是否可用") from exc
    try:
        try:
            await lease._write()
        except (UpnpError, OSError, ValueError) as exc:
            raise RuntimeError("无法创建临时 UPnP 映射，请检查路由器") from exc
        yield lease
    finally:
        # Also recover when AddPortMapping succeeded but the device never answered.
        try:
            await lease._release()
        except (UpnpError, OSError, ValueError) as exc:
            raise RuntimeError("无法确认已删除映射，请检查路由器的 UDP 47681") from exc
