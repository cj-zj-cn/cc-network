"""Opt-in temporary UDP lease for the Windows CC matching service only."""

from __future__ import annotations

import asyncio
import secrets
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from typing import NamedTuple
from urllib.parse import urlsplit

from . import peer_addresses
from .peer_wire import is_shared_ipv4, scope

try:
    from async_upnp_client.aiohttp import AiohttpRequester
    from async_upnp_client.client import UpnpService
    from async_upnp_client.client_factory import UpnpFactory
    from async_upnp_client.exceptions import UpnpActionError, UpnpError
    from async_upnp_client.search import SsdpSearchListener
except ImportError:  # This module may also be imported in non-Windows source builds.
    SsdpSearchListener = None

_TARGET = "urn:schemas-upnp-org:device:InternetGatewayDevice:"
_SERVICES = {
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANIPConnection:2",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
}
_TARGETS = (_TARGET + "1", _TARGET + "2", *sorted(_SERVICES), "upnp:rootdevice")
_DISCOVERY_WAIT = 2.5
_WRITE_TIMEOUT = 4
_KEY = {"NewRemoteHost": "", "NewExternalPort": 47681, "NewProtocol": "UDP"}
_SECONDS = 600
_FIELDS = {
    "NewInternalClient",
    "NewInternalPort",
    "NewEnabled",
    "NewPortMappingDescription",
    "NewLeaseDuration",
}


class MappingError(ValueError):
    """A diagnostic safe to display without exposing device messages, addresses or URLs."""


class CleanupError(MappingError):
    """Do not fall back silently when the router may still forward the CC port."""


_FAULTS = {
    401: "路由器不支持此操作",
    402: "路由器不接受此操作的参数",
    501: "路由器执行操作失败",
    606: "路由器未授权本机使用 UPnP",
    714: "指定的映射不存在",
    718: "端口映射冲突，请检查路由器已有规则",
    725: "路由器只允许永久映射，CC 仅申请临时映射",
    728: "路由器没有剩余的可用映射",
    729: "端口与路由器其他转发规则冲突",
}


@contextmanager
def _step(name: str):
    """Keep remote exception text out of the UI. Never intercept cancellation."""
    try:
        yield
    except MappingError:
        raise
    except UpnpActionError as exc:
        code = exc.error_code
        if type(code) is int and 100 <= code <= 999:
            reason = _FAULTS.get(code, "路由器拒绝了此操作")
            raise MappingError(f"{name}失败（UPnP {code}），{reason}。") from None
        raise MappingError(f"{name}失败，路由器返回了无法识别的错误。") from None
    except TimeoutError:
        raise MappingError(f"{name}超时，请检查路由器连接后重试。") from None
    except (UpnpError, OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError):
        raise MappingError(f"{name}失败，请检查网络连接和路由器的 UPnP 设置。") from None


def _ipv4(value, kind: str) -> bool:
    try:
        return isinstance(value, str) and ":" not in value and scope(value) == kind
    except ValueError:
        return False


def _on_link(source: peer_addresses._WindowsSource, gateway: IPv4Address) -> bool:
    if not 0 < source.prefix_length <= 32 or source.ip == str(gateway):
        return False
    network = IPv4Network((source.ip, source.prefix_length), strict=False)
    first, last = network.network_address, network.broadcast_address
    # Require distinct hosts and a subnet entirely inside RFC 1918 or RFC 6598.
    # An overly broad mask must not make an unrelated router appear local.
    return (
        first < IPv4Address(source.ip) < last
        and first < gateway < last
        and all(_ipv4(ip, "lan") or is_shared_ipv4(ip) for ip in (str(first), str(last)))
    )


class _Router(NamedTuple):
    lan_ip: str
    gateway: str
    luid: int

    def check(self) -> None:
        with _step("核实 UPnP 网关"):
            if _route() != self:
                raise MappingError("UPnP 网关或网络接口已变更，请重新启动发现节点。")


def _route() -> _Router:
    """Choose the preferred physical gateway and verify Windows routes to it directly."""
    sources = [
        s
        for s in peer_addresses._windows_sources()
        if s.family == socket.AF_INET
        and s.physical
        and s.kind in (6, 71)  # Ethernet or Wi-Fi
        and s.cost is not None
        and not s.blocked
    ]
    has_default = False
    candidates = []
    with peer_addresses._rows("GetIpForwardTable2", peer_addresses._Route) as rows:
        for route in rows:
            if (
                route.prefix.family != socket.AF_INET
                or route.prefix_length
                or any(route.prefix.ipv4)
            ):
                continue
            has_default = True
            if route.next_hop.family != socket.AF_INET:
                continue
            gateway = IPv4Address(bytes(route.next_hop.ipv4))
            for source in sources:
                if route.luid == source.luid and _on_link(source, gateway):
                    router = _Router(source.ip, str(gateway), source.luid)
                    candidates.append((source.rank(route.metric), router, route.index))
    if candidates:
        _, router, index = min(candidates)
        # SSDP binds to the LAN address, but the router's HTTP client is unbound.
        # A more specific VPN route to the same IP can override the default.
        if not index or peer_addresses._best_ipv4_interface(IPv4Address(router.gateway)) != index:
            raise MappingError("Windows 通过其他网络接口访问此网关，已停止 UPnP。")
        return router
    if not has_default:
        raise MappingError("Windows 未提供 IPv4 默认路由，无法使用 UPnP。")
    raise MappingError("Windows 有 IPv4 默认路由，但没有适合 UPnP 的直连网关。")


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


async def _discover(lan_ip: str, gateway: str) -> str:
    locations = {}

    def receive(headers):
        target = headers.get("st", "").strip().lower()
        if headers.get("_remote_addr", (None,))[0] != gateway or target not in targets:
            return
        location = headers.get("location", "").strip()
        try:
            url = urlsplit(location)
            if (
                url.scheme == "http"
                and url.hostname == gateway
                and url.username is None
                and url.port != 0
                and not url.fragment
            ):
                locations.setdefault(target, set()).add(location)
        except ValueError:
            return

    # A single Windows listener keeps all discovery on the selected LAN. Some
    # routers only answer their exact IGD version or the WAN service target.
    targets = tuple(name.lower() for name in _TARGETS)
    listener = SsdpSearchListener(callback=receive, source=(lan_ip, 0), timeout=2)
    try:
        await listener.async_start()
        for name in _TARGETS:
            listener.search_target = name
            listener.async_search()
        await asyncio.sleep(_DISCOVERY_WAIT)
    finally:
        listener.async_stop()
    for target in targets:
        if target in locations:
            urls = locations[target]
            if len(urls) != 1:
                raise MappingError("SSDP 返回了多个网关设备描述地址，无法安全选择路由器。")
            return urls.pop()
    raise MappingError("SSDP 未发现默认网关的 UPnP 服务，请检查路由器 UPnP 和局域网组播。")


async def _connection(location: str) -> tuple[UpnpService, str]:
    # Non-strict parsing tolerates broken optional service XML and SOAP namespaces.
    # The pinned library skips off-host service URLs and never follows redirects.
    with _step("读取 UPnP 设备描述"):
        async with asyncio.timeout(12):
            factory = UpnpFactory(AiohttpRequester(timeout=4), non_strict=True)
            device = await factory.async_create_device(location)
        if device.device_type.strip() not in _TARGETS[:2]:
            raise MappingError("UPnP 设备描述未标明此网关支持 IGD 端口映射。")
        services = [service for service in device.all_services if _supported(service)]
    if not services:
        raise MappingError("网关缺少查询、验证或删除临时映射所需的 UPnP 功能。")
    # PPP and IP services can coexist. A disconnected service often reports 0.0.0.0.
    first_error = None
    with _step("读取 WAN 地址"):
        async with asyncio.timeout(10):
            for service in services:
                try:
                    return service, await _public(service)
                except MappingError as exc:
                    first_error = first_error or exc
    raise first_error


async def _public(service: UpnpService) -> str:
    with _step("读取 WAN 地址"):
        result = await service.async_call_action("GetExternalIPAddress")
        ip = result.get("NewExternalIPAddress", "").strip()
    if not ip or ip == "0.0.0.0":
        raise MappingError("路由器 WAN 未返回有效 IPv4，请检查外网连接。")
    if _ipv4(ip, "lan"):
        raise MappingError("路由器 WAN 使用内网 IPv4，可能存在多层 NAT，请检查上级网关。")
    if is_shared_ipv4(ip):
        raise MappingError("路由器 WAN 使用运营商共享地址（CGNAT），请向运营商确认公网 IPv4。")
    if not _ipv4(ip, "wan"):
        raise MappingError("路由器 WAN 未提供可用的公网 IPv4，无法建立公网映射。")
    return ip


async def _finish(task: asyncio.Task, *, cleanup=False) -> None:
    """Defer Stop until the in-flight router operation and its own timeout settle."""
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cleanup and task.cancelled():
        raise CleanupError("清理任务已中断，请检查路由器上的 UDP 47681。")
    task.result()
    if cancelled is not None:
        raise cancelled


@dataclass(frozen=True)
class _Lease:
    _router: _Router
    public_ip: str
    _service: UpnpService
    _description: str

    @property
    def lan_ip(self) -> str:
        return self._router.lan_ip

    async def _read(self):
        self._router.check()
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
            raise MappingError("验证 UDP 47681 失败，映射已失效或无法确认归属，CC 已停止续租。")
        seconds = entry.get("NewLeaseDuration")
        # The operator renews every 240 seconds. A fresh lease must outlast that.
        minimum = _SECONDS // 2 if fresh else 1
        if (
            entry.get("NewEnabled") is not True
            or type(seconds) is not int
            or not minimum <= seconds <= _SECONDS
        ):
            raise MappingError("验证 UDP 47681 失败，路由器未启用映射或未按要求设置临时租期。")

    async def _add(self) -> None:
        # A cancelled HTTP request does not cancel a router's pending write.
        # Keep the deadline inside the shield so cleanup cannot overtake the add.
        async def write():
            self._router.check()
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await self._service.async_call_action(
                    "AddPortMapping",
                    **_KEY,
                    NewInternalClient=self.lan_ip,
                    NewInternalPort=47681,
                    NewEnabled=True,
                    NewPortMappingDescription=self._description,
                    NewLeaseDuration=_SECONDS,
                )

        await _finish(asyncio.create_task(write()))

    async def renew(self) -> None:
        """Stop if the route, public endpoint or ownership changed."""
        with _step("续租 UDP 47681"):
            self._router.check()
            if await _public(self._service) != self.public_ip:
                raise MappingError("UPnP 续租已停止，公网 IPv4 已变更，请重启发现节点。")
            await self._verify()
            await self._add()
            await self._verify(fresh=True)

    async def _release(self) -> None:
        entry = await self._read()
        if entry is None:
            return
        if not self._owns(entry):
            raise CleanupError("无法确认映射归属，未执行清理，请检查路由器上的 UDP 47681。")
        self._router.check()
        try:
            await self._service.async_call_action("DeletePortMapping", **_KEY)
        except UpnpActionError as exc:
            if exc.error_code != 714:
                raise
        if await self._read() is not None:
            raise CleanupError("清理后仍存在 UDP 47681 映射，请检查路由器规则。")

    async def close(self) -> None:
        # Keep the caller's bound socket alive through deletion and read-back, even
        # on repeated Stop requests. Propagate cancellation only after success.
        try:
            with _step("清理 UDP 47681 映射"):
                await _finish(asyncio.create_task(self._release()), cleanup=True)
        except CleanupError:
            raise
        except MappingError:
            raise CleanupError("无法确认清理结果，请检查路由器上的 UDP 47681 映射。") from None


@asynccontextmanager
async def mapping(*, prepare: Callable[[str, str], Awaitable[object]]) -> AsyncIterator[_Lease]:
    """Bind CC before forwarding. The caller keeps the bound socket open through exit."""
    if SsdpSearchListener is None:
        raise MappingError("无法加载 Windows UPnP 组件，请使用完整的 CC Windows 版本。")
    with _step("读取 Windows IPv4 默认网关"):
        router = _route()
    with _step("在本机网卡上执行 SSDP 发现"):
        async with asyncio.timeout(6):
            location = await _discover(router.lan_ip, router.gateway)
        router.check()
    service, public = await _connection(location)
    try:
        await prepare(router.lan_ip, public)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10048 or exc.errno in (10048, 98):
            raise MappingError("本机 UDP 47681 已被占用，请检查是否已有发现节点运行。") from None
        raise MappingError("本机无法绑定 UDP 47681，请检查网卡和端口占用。") from None
    lease = _Lease(router, public, service, "CC-" + secrets.token_hex(8))
    with _step("查询路由器 UDP 47681 映射"):
        if await lease._read() is not None:
            raise MappingError("路由器上的 UDP 47681 已有映射，CC 未覆盖现有规则。")
    cleanup = True
    try:
        with _step("申请临时映射 UDP 47681"):
            try:
                await lease._add()
            except (MappingError, UpnpActionError):
                # The route check stopped the write, or SOAP explicitly refused it.
                # Neither granted a lease, so do not contact the router again.
                cleanup = False
                raise
        with _step("验证 UDP 47681 映射"):
            await lease._verify(fresh=True)
        yield lease
    finally:
        # Also recover when AddPortMapping succeeded but the device never answered.
        if cleanup:
            await lease.close()
