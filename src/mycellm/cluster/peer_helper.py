"""Opt-in CC rendezvous. A room never accepts a destination from a client."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from time import monotonic

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .peer_wire import (
    ADDRESS,
    ASSIST,
    HANDSHAKE_TIMEOUT,
    UDP,
    Channel,
    Server,
    bind_address,
    pack_address,
    scope,
    unpack_address,
)


def parse_helper(code):
    try:
        prefix, raw, pin = code.strip().split(".")
        if prefix != "CC-H1" or len(raw) != ADDRESS.size * 2 or len(pin) != 64:
            raise ValueError
        key, address = bytes.fromhex(pin), bytes.fromhex(raw)
        if len(key) != 32 or len(address) != ADDRESS.size:
            raise ValueError
        return unpack_address(address), key
    except (AttributeError, ValueError):
        raise ValueError("无效的 CC 助连节点地址或公钥指纹") from None


@dataclass
class _Room:
    host: Channel
    relay: bool
    expiry: asyncio.TimerHandle
    deadline: float
    guest: Channel | None = None
    used: int = 0
    second: int = 0
    count: int = 0


class Helper(Server):
    """Pair two existing outbound QUIC channels. No dialing, DNS or raw UDP relay."""

    def __init__(self, key, max_pairs, max_bytes, max_seconds):
        super().__init__(ASSIST, key, self._accept, 2 * max_pairs + 8)
        self._pin = hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()
        self._max_pairs = max_pairs
        self._max_bytes = max_bytes
        self._max_seconds = max_seconds
        self._rooms = {}
        self._tasks = set()
        self.bytes_forwarded = 0
        self._closed_helper = False

    def connection_made(self, transport):
        super().connection_made(transport)
        address = transport.address
        self.address = f"CC-H1.{pack_address(address).hex()}.{self._pin}"
        self._scope = scope(address[0])

    @property
    def pair_count(self):
        return len(self._rooms)

    def _accept(self, channel):
        task = asyncio.create_task(self._register(channel))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _register(self, channel):
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                role, relay = await channel.read(2)
                if relay not in (0, 1) or scope(channel.address[0]) != self._scope:
                    raise ValueError
                observed = pack_address(channel.address)
                if role == ord("H") and self.pair_count < self._max_pairs:
                    token = secrets.token_bytes(32)
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + self._max_seconds
                    expiry = loop.call_at(min(deadline, loop.time() + 600), self._drop, token)
                    self._rooms[token] = _Room(channel, bool(relay), expiry, deadline)
                    channel.on_close = lambda: self._drop(token)
                    channel.write(token)
                elif role == ord("J"):
                    token = await channel.read(32)
                    room = self._rooms.get(token)
                    if room is None or room.guest or channel.address == room.host.address:
                        raise PermissionError
                    room.guest = channel
                    room.relay &= bool(relay)
                    channel.on_close = lambda: self._drop(token)
                    if self._max_seconds > 600:
                        room.expiry.cancel()
                        room.expiry = asyncio.get_running_loop().call_at(
                            room.deadline, self._drop, token
                        )
                    if room.relay:
                        channel.on_packet = lambda data: self._forward(token, channel, data)
                        room.host.on_packet = lambda data: self._forward(token, room.host, data)
                    mode = bytes([room.relay])
                    room.host.write(mode + observed)
                    channel.write(mode + pack_address(room.host.address))
                else:
                    raise PermissionError
                channel.limit = 0
                if channel._pending:
                    raise ValueError
        except (OSError, ValueError, RuntimeError):
            channel.close()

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
            for token in list(self._rooms):
                self._drop(token)
            super().close()
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(self._transport.reader, *self._tasks, return_exceptions=True)


async def assist(
    bind: str, *, max_pairs=8, max_bytes=256 * 1024 * 1024, max_seconds=3600, preferred_port=0
) -> Helper:
    """Open a pinned, voluntary helper with per-room traffic and lifetime budgets."""
    if not all(type(n) is int and n > 0 for n in (max_pairs, max_bytes, max_seconds)):
        raise ValueError("请输入正整数限额")
    if max_pairs > 128 or max_seconds > 86400:
        raise ValueError("超出助连节点连接数或时长限制")
    address = bind_address(bind)
    helper = Helper(Ed25519PrivateKey.generate(), max_pairs, max_bytes, max_seconds)
    UDP(address, helper, preferred_port=preferred_port)
    return helper
