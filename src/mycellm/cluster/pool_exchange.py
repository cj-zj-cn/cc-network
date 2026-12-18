"""Signed, opt-in exchange of recently reachable CC matching nodes.

Q (client) or P (public service) -> R (signed reply) -> A (service proof only).
Each proof signs the hash of the *entire* preceding datagram, its own public
endpoint and key. A fresh nonce in R makes the return challenge unpredictable
even when a P packet is replayed. Only R carries hints. None trigger dialing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import secrets
import struct
from time import monotonic
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .peer_wire import ADDRESS, UDP, pack_address, scope, unpack_address

if TYPE_CHECKING:
    from .peer_helper import Seed

# First byte has neither QUIC header bit set. Requests are padded to the
# largest possible reply to bound both amplification and parsing work.
PREFIX = b"\x00CCPX\x01"
_QUERY, _PEER, _REPLY, _ACK = (PREFIX + kind for kind in (b"Q", b"P", b"R", b"A"))
_PROOF = struct.Struct(f"!{len(_ACK)}s32s{ADDRESS.size}s32s")
_HINT = struct.Struct(f"!{ADDRESS.size}s32s")
_LIMIT = 6
_MAX_SIZE = _PROOF.size + 64 + 32 + _LIMIT * _HINT.size
_TIMEOUT = 2.0
_RECENT_TTL = 300


def valid_seed(seed) -> bool:
    """Only literal public unicast endpoints with a fixed port and SHA-256 pin."""
    if not isinstance(seed, tuple) or len(seed) != 2:
        return False
    address, pin = seed
    if not isinstance(address, tuple) or len(address) != 2:
        return False
    ip, port = address
    try:
        return (
            isinstance(ip, str)
            and type(port) is int
            and port == 47681
            and isinstance(pin, bytes)
            and len(pin) == 32
            and scope(ip) == "wan"
        )
    except ValueError:
        return False


def _digest(data):
    return hashlib.sha256(data).digest()


def _hints(payload: bytes) -> list[Seed]:
    result = []
    for raw, pin in _HINT.iter_unpack(payload):
        try:
            seed = unpack_address(raw), pin
        except ValueError:
            continue
        if valid_seed(seed) and seed not in result:
            result.append(seed)
    return result


@dataclass
class _Contact:
    expires: float
    offset: int = 0
    live: bool = True


class Exchange:
    """One helper's socket, or a short-lived query-only socket without a key."""

    def __init__(self, seed: Seed | None = None, key=None):
        self._seed = seed
        self._key = key
        self._pending = {}
        self._clients = set()
        self._returns = {}
        self._verified: dict[Seed, _Contact] = {}
        self._offset = 0
        self._second = -1
        self._rates = {}
        self._closed = False

    def connection_made(self, transport):
        self._transport = transport

    def close(self):
        self._closed = True
        for client in self._clients:
            client.close()
        self._clients.clear()
        for _, _, future in self._pending.values():
            future.cancel()
        self._pending.clear()
        self._returns.clear()
        self._verified = {}

    def _expire(self):
        now = monotonic()
        self._verified = {s: item for s, item in self._verified.items() if item.expires > now}

    def recent(self) -> list[Seed]:
        self._expire()
        return [seed for seed, item in reversed(self._verified.items()) if item.live]

    def bindings(self) -> dict[tuple[str, int], bytes]:
        """Copy unexpired public pins, including contacts that failed a recheck."""
        now = monotonic()
        pins = {addr: key for (addr, key), item in self._verified.items() if item.expires > now}
        if not self._closed and self._seed and valid_seed(self._seed):
            pins[self._seed[0]] = self._seed[1]
        return pins

    def _conflicts(self, seed):
        self._expire()
        return any(addr == seed[0] and pin != seed[1] for addr, pin in self._verified)

    def _remember(self, seed):
        # Check for conflicts before removing an older endpoint for the same key.
        if self._conflicts(seed):
            return
        previous = self._verified.get(seed)
        updated = {s: item for s, item in self._verified.items() if s[1] != seed[1]}
        updated[seed] = _Contact(monotonic() + _RECENT_TTL, previous.offset if previous else 0)
        if len(updated) > 32:
            del updated[next(iter(updated))]
        self._verified = updated

    async def query(self, seed: Seed) -> list[Seed]:
        # Directory replication can call the shared exchange directly.
        if not valid_seed(seed):
            raise ValueError("无效的公共发现节点")
        seed = unpack_address(pack_address(seed[0])), seed[1]
        if self._conflicts(seed):
            raise ValueError("节点公钥指纹不符")
        if self._closed or len(self._pending) + len(self._clients) >= 32:
            raise OSError("节点查询已关闭或达到上限")
        if self._seed and (seed[0] == self._seed[0] or seed[1] == self._seed[1]):
            raise ValueError("不能查询本机节点")
        if self._seed and (":" in self._seed[0][0]) != (":" in seed[0][0]):
            # The shared socket is single-family. Keep the temporary query
            # under the helper's shutdown and concurrency limits too.
            client = Exchange()
            self._clients.add(client)
            try:
                return await client._temporary(seed)
            finally:
                self._clients.discard(client)
        request = (_PEER if self._seed else _QUERY) + secrets.token_bytes(32)
        if self._seed:
            request += self._seed[1]
        request = request.ljust(_MAX_SIZE, b"\x00")
        nonce = _digest(request)
        future = asyncio.get_running_loop().create_future()
        previous = self._verified.get(seed)
        self._pending[nonce] = (seed, monotonic() + _TIMEOUT, future)
        try:
            self._transport.sendto(request, seed[0])
            async with asyncio.timeout(_TIMEOUT):
                return await future
        except TimeoutError:
            # Stop sharing the endpoint, but keep its pin until expiry. A newer
            # successful challenge takes precedence over this older timeout.
            if previous is not None and self._verified.get(seed) is previous:
                previous.live = False
            raise
        finally:
            self._pending.pop(nonce, None)

    async def _temporary(self, seed):
        transport = UDP(("::" if ":" in seed[0][0] else "0.0.0.0", 0), self)
        try:
            return await self.query(seed)
        finally:
            self.close()
            transport.close()
            await asyncio.gather(transport.reader, return_exceptions=True)

    def _sign(self, kind, previous, extra=b""):
        public = self._key.public_key().public_bytes_raw()
        body = _PROOF.pack(kind, _digest(previous), pack_address(self._seed[0]), public) + extra
        return body + self._key.sign(body)

    def _answer(self, data, address, peer):
        if len(data) != _MAX_SIZE or scope(address[0]) != "wan" or not 1024 <= address[1] <= 65535:
            return
        offset = len(_PEER) + 32
        pin = data[offset : offset + 32] if peer else None
        if peer and (
            not valid_seed((address, pin)) or pin == self._seed[1] or address == self._seed[0]
        ):
            return
        if any(data[offset + (32 if peer else 0) :]):
            return
        hints = [s for s in self.recent() if s[0] != address and s[1] != pin]
        if len(hints) > _LIMIT:
            # A fresh proof reorders recent(). Use stable key order so repeated
            # refreshes don't crowd older live volunteers out of every reply.
            hints.sort(key=lambda item: item[1])
            # Only retain per-caller state for already authenticated volunteers.
            contact = self._verified.get((address, pin)) if peer else None
            start = (contact.offset if contact else self._offset) % len(hints)
            hints = hints[start:] + hints[:start]
            offset = (start + _LIMIT) % len(hints)
            if contact:
                contact.offset = offset
            else:
                self._offset = offset
        extra = secrets.token_bytes(32) + b"".join(
            _HINT.pack(pack_address(addr), key) for addr, key in hints[:_LIMIT]
        )
        reply = self._sign(_REPLY, data, extra)
        if peer:
            self._returns[_digest(reply)] = ((address, pin), monotonic() + _TIMEOUT, None)
            if len(self._returns) > 128:
                del self._returns[next(iter(self._returns))]
        self._transport.sendto(reply, address)

    def _verify(self, data, address):
        kind, nonce, raw, public = _PROOF.unpack_from(data)
        table = self._pending if kind == _REPLY else self._returns
        if nonce not in table:
            return
        seed, expiry, future = table[nonce]
        if (
            expiry <= monotonic()
            or address != seed[0]
            or raw != pack_address(address)
            or _digest(public) != seed[1]
            or future is not None
            and future.done()
        ):
            return
        Ed25519PublicKey.from_public_bytes(public).verify(data[-64:], data[:-64])
        if kind == _REPLY:
            hints = _hints(data[_PROOF.size + 32 : -64])
            if self._seed:
                self._transport.sendto(self._sign(_ACK, data), address)
            future.set_result(hints)
        del table[nonce]
        if self._seed:
            self._remember(seed)

    def datagram_received(self, data, addr):
        if self._closed or len(data) > _MAX_SIZE:
            return
        address = addr[:2]
        second = int(monotonic())
        if second != self._second:
            self._second, self._count = second, 0
            self._rates.clear()
        ip = address[0]
        if self._count >= 64 or self._rates.get(ip, 0) >= 8:
            return
        self._count += 1
        self._rates[ip] = self._rates.get(ip, 0) + 1
        kind = data[: len(_PEER)]
        try:
            if self._seed and kind in (_QUERY, _PEER):
                self._answer(data, address, kind == _PEER)
            elif kind == _REPLY and len(data) >= _PROOF.size + 32 + 64:
                self._verify(data, address)
            elif kind == _ACK and len(data) == _PROOF.size + 64:
                self._verify(data, address)
        except (ValueError, InvalidSignature, struct.error):
            pass  # Untrusted datagrams cannot interrupt the helper's QUIC reader.


async def probe(seed: Seed, *, helper=None) -> list[Seed]:
    """Verify this seed directly. Every returned neighbor still needs its own probe."""
    if not valid_seed(seed):
        raise ValueError("无效的公共发现节点")
    if helper is not None and helper.exchange is not None:
        return await helper.exchange.query(seed)
    return await Exchange()._temporary(seed)
