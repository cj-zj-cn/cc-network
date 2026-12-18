"""Opt-in CC rendezvous. A room never accepts a destination from a client."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import struct
from dataclasses import dataclass
from time import monotonic
from typing import NamedTuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import directory_sync, model_dht, pool_exchange
from .public_directory import Directory
from .peer_wire import (
    ADDRESS,
    ASSIST,
    HANDSHAKE_TIMEOUT,
    UDP,
    Channel,
    Server,
    bind_address,
    is_shared_ipv4,
    pack_address,
    scope,
    unpack_address,
)

Seed = tuple[tuple[str, int], bytes]


class _SharedLocalSeed(NamedTuple):
    """In-process registration only. No invitation or discovery parser emits this type."""

    address: tuple[str, int]
    pin: bytes


def parse_helper(code):
    try:
        prefix, raw, pin = code.strip().split(".")
        if prefix != "CC-H1" or len(raw) != ADDRESS.size * 2 or len(pin) != 64:
            raise ValueError
        key, address = bytes.fromhex(pin), bytes.fromhex(raw)
        if len(key) != 32 or len(address) != ADDRESS.size:
            raise ValueError
        return unpack_address(address), key
    except (AttributeError, TypeError, ValueError):
        raise ValueError("无效的 CC 助连节点地址或公钥指纹") from None


def resolve_seed(seed: Seed | str, *, _match=False) -> Seed:
    if isinstance(seed, str):
        return parse_helper(seed)
    if isinstance(seed, tuple) and len(seed) == 2:
        address, pin = seed
        if (
            isinstance(address, tuple)
            and len(address) == 2
            and isinstance(address[0], str)
            and type(address[1]) is int
            and isinstance(pin, bytes)
            and len(pin) == 32
        ):
            if _match and isinstance(seed, _SharedLocalSeed):
                if address[1] != 47681 or not is_shared_ipv4(address[0]):
                    raise ValueError("无效的本机发现节点地址")
                return seed
            return unpack_address(pack_address(address)), pin
    raise ValueError("无效的公共节点地址或公钥指纹")


def mapped_address(local, public_ipv4, *, _operator=False):
    """Advertise an existing same-port mapping. UDP still binds the local interface."""
    if public_ipv4 == "":
        return None
    ip, port = local
    operator_bind = _operator and port == 47681 and (
        ip == "0.0.0.0" or is_shared_ipv4(ip)
    )
    if (
        not isinstance(public_ipv4, str)
        or ":" in public_ipv4
        or scope(public_ipv4) != "wan"
        or ":" in ip
        or (not operator_bind and scope(ip) != "lan")
        or not port
    ):
        raise ValueError("已有同端口映射需要本机内网 IPv4、固定 UDP 端口和公网 IPv4")
    return public_ipv4, port


@dataclass(frozen=True)
class MatchOffer:
    """A helper-specific model tag, layer budget, device pin and one-use X25519 key."""

    tag: bytes
    layers: int
    capacity: int
    pin: bytes
    key: bytes
    _wire = struct.Struct("!32sHH32s32s")

    def __post_init__(self):
        if (
            type(self.layers) is not int
            or type(self.capacity) is not int
            or not 2 <= self.layers <= 512
            or not 1 <= self.capacity <= self.layers
        ):
            raise ValueError("模型层数或可贡献的层数无效")

    def encode(self):
        return self._wire.pack(self.tag, self.layers, self.capacity, self.pin, self.key)

    def local_proof(self, challenge):
        return b"CC-local/1" + challenge + self.encode()

    @classmethod
    async def read(cls, channel):
        return cls(*cls._wire.unpack(await channel.read(cls._wire.size)))

    def compatible(self, other, network):
        return (
            self.tag == other.tag
            and self.layers == other.layers
            and self.capacity + other.capacity >= self.layers
            and self.key != other.key
            and (self.pin != other.pin or network == "loopback")
        )


@dataclass
class _Room:
    host: Channel
    relay: bool
    expiry: asyncio.TimerHandle
    deadline: float
    offer: MatchOffer | None = None
    guest: Channel | None = None
    used: int = 0
    second: int = 0
    count: int = 0


class Helper(Server):
    """Pair two existing outbound QUIC channels. No dialing, DNS or raw UDP relay."""

    def __init__(
        self,
        key,
        max_pairs,
        max_bytes,
        max_seconds,
        *,
        allow_match=False,
        allow_relay=True,
        advertised=None,
        operator=False,
    ):
        self._pool_edges = 128
        # Public enrollment has a service-wide connection budget, not a per-model cap.
        super().__init__(ASSIST, key, self._accept, 1024 if allow_match else 2 * max_pairs + 8)
        self._pin = hashlib.sha256(key.public_key().public_bytes_raw()).digest()
        self._max_pairs = max_pairs
        self._max_bytes = max_bytes
        self._max_seconds = max_seconds
        self._allow_match = allow_match
        self._allow_relay = allow_relay
        self._advertised = advertised
        self._operator_public = key.public_key() if operator else None
        self._operator_key = key if operator and allow_match else None
        self.exchange = None
        self._rooms = {}
        self._pool_waiting = {}
        self.directory = Directory(self) if allow_match else None
        self.federation = directory_sync.Federation(self, key) if allow_match else None
        self.dht = model_dht.Index(self, key) if allow_match else None
        self._tasks = set()
        self.bytes_forwarded = 0
        self._closed_helper = False

    def connection_made(self, transport):
        super().connection_made(transport)
        address = self._advertised or transport.address
        self.seed = resolve_seed((address, self._pin))
        self.local_seed = (transport.address, self._pin) if self._advertised else self.seed
        self._scope = scope(address[0])
        if self._operator_key and pool_exchange.valid_seed(self.seed):
            if self._advertised and is_shared_ipv4(transport.address[0]):
                self.local_seed = _SharedLocalSeed(transport.address, self._pin)
            self.exchange = pool_exchange.Exchange(self.seed, self._operator_key)
            self.exchange.connection_made(transport)
        if self.federation:
            self.federation.start()
            self.dht.start()

    def datagram_received(self, data, addr):
        if self.exchange is not None and data.startswith(pool_exchange.PREFIX):
            self.exchange.datagram_received(data, addr)
        else:
            super().datagram_received(data, addr)

    @property
    def address(self):
        """Legacy invitation clients request a string. The public pool uses seed directly."""
        address, pin = self.seed
        return f"CC-H1.{pack_address(address).hex()}.{pin.hex()}"

    @property
    def pair_count(self):
        return len(self._rooms)

    def _accept(self, channel):
        task = asyncio.create_task(self._register(channel))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _local(self, channel):
        return (
            self._operator_public is not None
            and self._allow_relay
            and self._advertised is not None
            and channel.address[0] == self._transport.address[0]
        )

    async def _verify_local(self, channel, offer):
        challenge = secrets.token_bytes(32)
        channel.write(b"L" + challenge)
        self._operator_public.verify(await channel.read(64), offer.local_proof(challenge))

    def _compatible(self, room, channel, offer, relay):
        if room.guest or room.host.address == channel.address:
            return False
        local, waiting_local = self._local(channel), self._local(room.host)
        if (local or waiting_local) and (local == waiting_local or not relay or not room.relay):
            return False
        return room.offer.compatible(offer, self._scope)

    async def _register(self, channel):
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT) as admission:
                role, relay = await channel.read(2)
                if relay not in (0, 1):
                    raise ValueError
                local = self._local(channel)
                if local:
                    if not relay or not 1024 <= channel.address[1] <= 65535:
                        raise ValueError
                else:
                    if scope(channel.address[0]) != self._scope:
                        raise ValueError
                    pack_address(channel.address)
                if self._allow_match:
                    if role == ord("K"):
                        return await self.dht.serve(channel)
                    if role == ord("C"):
                        admission.reschedule(None)
                        return await self.directory.join(channel, bool(relay), federated=True,
                                                         negotiated=True)
                    if role == ord("G"):
                        return await self.federation.serve(channel)
                    if role in (ord("P"), ord("N")):
                        admission.reschedule(None)
                        return await self.directory.join(channel, bool(relay), federated=role == ord("N"))
                    if role == ord("S"):
                        digest = await channel.read(32)
                        channel.write(self.directory.status(digest))
                        return
                    if role in (ord("D"), ord("V")):
                        count = (await channel.read(1))[0]
                        if not 0 < count <= 64:
                            raise ValueError("invalid model query")
                        channel.limit = 2080
                        channel.write(b"+")
                        keys = await channel.read(count * 32)
                        channel.write(b"".join(self.directory.status(keys[i:i + 32])
                                               for i in range(0, len(keys), 32)))
                        return
                    if role == ord("E"):
                        token = await channel.read(32)
                        index = (await channel.read(1))[0]
                        offer = await MatchOffer.read(channel)
                        if local:
                            await self._verify_local(channel, offer)
                        self._pool_edge(token, index, channel, offer.pin, bool(relay))
                        return
                    if role != ord("M"):
                        raise PermissionError
                    offer = await MatchOffer.read(channel)
                    if local:
                        await self._verify_local(channel, offer)
                    token = next(
                        (
                            token
                            for token, room in self._rooms.items()
                            if self._compatible(room, channel, offer, relay)
                        ),
                        None,
                    )
                elif role == ord("J"):
                    offer = None
                    token = await channel.read(32)
                elif role == ord("H"):
                    offer = token = None
                else:
                    raise PermissionError
                channel.check()
                channel.limit = 0
                if channel._pending:
                    raise ValueError
                # No suspension between choosing a waiting contributor and claiming the slot.
                if token is None:
                    self._wait(channel, bool(relay), offer)
                else:
                    self._pair(token, channel, bool(relay), offer)
        except (OSError, ValueError, RuntimeError, InvalidSignature):
            channel.close()

    def _pool_edge(self, token, index, channel, pin, relay):
        self.directory.edge(token, index, channel, pin, relay)
        if token in self._rooms or channel._pending:
            raise PermissionError("pool edge is already in use")
        peers = self._pool_waiting.setdefault(token, {})
        if index in peers:
            raise PermissionError("duplicate pool edge")
        channel.limit = 0
        peers[index] = channel, relay
        channel.on_close = lambda: self._drop_pool_edge(token)
        if len(peers) < 2:
            return
        del self._pool_waiting[token]
        (head, head_relay), (worker, worker_relay) = peers[0], peers[1]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._max_seconds
        expiry = loop.call_at(deadline, self._drop, token)
        self._rooms[token] = _Room(head, self._allow_relay and head_relay, expiry, deadline)
        try:
            self._pair(token, worker, worker_relay, None)
        except (OSError, ValueError):
            self._drop(token)
            worker.close()
            raise

    def _drop_pool_edge(self, token):
        for channel, _ in self._pool_waiting.pop(token, {}).values():
            channel.close()
        self._drop(token)

    def _wait(self, channel, relay, offer):
        if self.pair_count >= self._max_pairs:
            raise PermissionError
        token = secrets.token_bytes(32)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._max_seconds
        expiry = loop.call_at(min(deadline, loop.time() + 600), self._drop, token)
        self._rooms[token] = _Room(channel, self._allow_relay and relay, expiry, deadline, offer)
        channel.on_close = lambda: self._drop(token)
        if offer is None:
            channel.write(token)

    def _pair(self, token, channel, relay, offer):
        room = self._rooms.get(token)
        if room is None or room.guest or channel.address == room.host.address:
            raise PermissionError
        room.guest = channel
        room.relay &= relay
        channel.on_close = lambda: self._drop(token)
        if self._max_seconds > 600:
            room.expiry.cancel()
            room.expiry = asyncio.get_running_loop().call_at(room.deadline, self._drop, token)
        if room.relay:
            channel.on_packet = lambda data: self._forward(token, channel, data)
            room.host.on_packet = lambda data: self._forward(token, room.host, data)
        mode = bytes([room.relay])
        host_info = b"H" + offer.encode() if offer else b""
        guest_info = b"T" + room.offer.encode() if offer else b""
        if self._local(room.host) or self._local(channel):
            # No candidate at all: don't leak the LAN address or require NAT hairpinning.
            if not room.relay:
                raise PermissionError
            room.host.write(host_info + b"\x02")
            channel.write(guest_info + b"\x02")
            return
        room.host.write(host_info + mode + pack_address(channel.address))
        channel.write(guest_info + mode + pack_address(room.host.address))

    def _forward(self, token, source, data):
        room = self._rooms.get(token)
        if not room or not room.relay or not room.guest or source not in (room.host, room.guest):
            return
        if room.used + len(data) > self._max_bytes:
            self._drop(token)
            return
        second = int(monotonic())
        if room.second != second:
            room.count, room.second = 0, second
        room.count += 1
        if room.count > 8192:
            return
        room.used += len(data)
        self.bytes_forwarded += len(data)
        dest = room.guest if source is room.host else room.host
        dest.packet(data)

    def _drop(self, token):
        if room := self._rooms.pop(token, None):
            room.expiry.cancel()
            room.host.close()
            if room.guest:
                room.guest.close()

    async def close(self):
        if not self._closed_helper:
            self._closed_helper = True
            if self.exchange is not None:
                self.exchange.close()
            for token in list(self._rooms):
                self._drop(token)
            for token in list(self._pool_waiting):
                self._drop_pool_edge(token)
            if self.directory:
                self.directory.close()
                await self.dht.close()
                await self.federation.close()
            super().close()
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(self._transport.reader, *self._tasks, return_exceptions=True)


async def assist(
    bind: str,
    *,
    max_pairs=8,
    max_bytes=256 * 1024 * 1024,
    max_seconds=3600,
    preferred_port=0,
    allow_match=False,
    allow_relay=True,
    public_ipv4: str = "",
    _operator_key=None,
) -> Helper:
    """Open a budgeted helper for either invitations or opt-in model matching."""
    if (
        type(allow_match) is not bool
        or type(allow_relay) is not bool
        or _operator_key is not None
        and not allow_match
    ):
        raise ValueError("无效的助连模式")
    if not all(type(n) is int and n > 0 for n in (max_pairs, max_bytes, max_seconds)):
        raise ValueError("请输入正整数限额")
    if max_pairs > 128 or max_seconds > 86400:
        raise ValueError("超出助连节点连接数或时长限制")
    operator = _operator_key is not None
    mapped_operator = operator and bool(public_ipv4)
    address = bind_address(bind, wildcard=mapped_operator, _mapped_operator=mapped_operator)
    if operator and not address[1]:
        address = (address[0], 47681)
    helper = Helper(
        _operator_key if _operator_key is not None else Ed25519PrivateKey.generate(),
        max_pairs,
        max_bytes,
        max_seconds,
        allow_match=allow_match,
        allow_relay=allow_relay,
        advertised=mapped_address(address, public_ipv4, _operator=operator),
        operator=operator,
    )
    UDP(address, helper, preferred_port=preferred_port)
    return helper
