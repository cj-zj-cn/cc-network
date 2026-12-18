"""Authenticated, expiring snapshots between verified volunteer directories."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import struct
from time import monotonic

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import pool_exchange, pool_roster
from .peer_wire import ASSIST, UDP, client

INTERVAL = 3
TTL = 12
_TIMEOUT = 4
_LIMIT = pool_roster.MAX_NODES
_PEERS = 32
_DOMAIN = b"CC-directory/1"
_HEADER = struct.Struct("!HH")
_MEMBER = struct.Struct("!32s32sHH32s")
_PATH = struct.Struct("!16sH")
_MAX = _HEADER.size + _LIMIT * (_MEMBER.size + _PATH.size + 32)
_MAX_EXTENDED = len(pool_roster.PREFIX) + _MAX + pool_roster.MAX_BYTES


def model_tag(digest):
    return hashlib.sha256(b"CC-public-model/2" + bytes.fromhex(digest)).digest()


def read_peers(path):
    with path.open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError("directory peer manifest is too large")
    document = json.loads(raw)
    if not isinstance(document, dict) or type(document.get("version")) is not int or document["version"] != 1:
        raise ValueError("invalid directory peer manifest")
    rows = document.get("nodes")
    if not isinstance(rows, list) or len(rows) > _PEERS:
        raise ValueError("invalid directory peer list")
    peers = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"ip", "port", "sha256"}
                or not isinstance(row["sha256"], str) or len(row["sha256"]) != 64):
            raise ValueError("invalid directory peer")
        seed = (row["ip"], row["port"]), bytes.fromhex(row["sha256"])
        if not pool_exchange.valid_seed(seed):
            raise ValueError("invalid directory peer endpoint")
        peers.append(seed)
    return tuple(peers)


def snapshot(models):
    rows, routes = {}, {}
    for model, members in models.items():
        active = [m for m in members if not m.channel.ended.is_set()]
        rows.update({m.pin: (model, m.capacity) for m in active})
        paths = {m.path for m in active if m.path and not m.path.cancelled}
        for route in paths:
            if not route.busy and len(route.ready) == len(route.members) and all(
                not member.channel.ended.is_set() for member in route.members
            ):
                routes[route.id] = model, {member.pin for member in route.members}
    return rows, routes


def details(models):
    return {
        m.pin: m.node for members in models.values() for m in members
        if m.node is not None and not m.channel.ended.is_set()
    }


def encode(models, *, with_nodes=False):
    rows, paths = snapshot(models)
    members = b"".join(_MEMBER.pack(*model, capacity, pin) for pin, (model, capacity) in rows.items())
    routes = b"".join(_PATH.pack(path, len(pins)) + b"".join(sorted(pins))
                      for path, (_, pins) in paths.items())
    raw = _HEADER.pack(len(rows), len(paths)) + members + routes
    if with_nodes:
        return pool_roster.PREFIX + raw + pool_roster.encode_nodes(details(models).values())
    return raw


def decode(raw, *, with_nodes=False, allow_loopback=False):
    extended = raw.startswith(pool_roster.PREFIX)
    if not _HEADER.size <= len(raw) <= (_MAX_EXTENDED if extended else _MAX):
        raise ValueError("invalid directory snapshot size")
    if extended:
        raw = raw[len(pool_roster.PREFIX):]
        if len(raw) < _HEADER.size:
            raise ValueError("truncated directory snapshot")
    count, routes = _HEADER.unpack_from(raw)
    pos = _HEADER.size + count * _MEMBER.size
    if count > _LIMIT or routes > count // 2 or pos > len(raw):
        raise ValueError("invalid directory snapshot counts")
    members, paths, leased = {}, {}, set()
    for digest, key, layers, capacity, pin in _MEMBER.iter_unpack(raw[_HEADER.size:pos]):
        if not 2 <= layers <= 512 or not 1 <= capacity <= layers or pin in members:
            raise ValueError("invalid replicated member")
        members[pin] = ((digest, key, layers), capacity)
    for _ in range(routes):
        if pos + _PATH.size > len(raw):
            raise ValueError("truncated replicated path")
        path, size = _PATH.unpack_from(raw, pos)
        pos += _PATH.size
        end = pos + size * 32
        if not 2 <= size <= 128 or end > len(raw):
            raise ValueError("invalid replicated path size")
        pins = {raw[i:i + 32] for i in range(pos, end, 32)}
        if (len(pins) != size or path in paths or not pins <= members.keys()
                or leased.intersection(pins)):
            raise ValueError("invalid replicated path")
        models = {members[pin][0] for pin in pins}
        if len(models) != 1:
            raise ValueError("replicated path mixes models")
        model = models.pop()
        if sum(members[pin][1] for pin in pins) < model[2]:
            raise ValueError("replicated path lacks layer capacity")
        paths[path] = model, pins
        leased.update(pins)
        pos = end
    nodes = {}
    if extended:
        for node in pool_roster.decode_nodes(raw[pos:], allow_loopback=allow_loopback):
            if node.pin not in members:
                raise ValueError("unregistered contributor in directory snapshot")
            model, capacity = members[node.pin]
            if (node.layers, node.capacity) != (model[2], capacity):
                raise ValueError("replicated contributor capacity mismatch")
            nodes[node.pin] = node
    elif pos != len(raw):
        raise ValueError("invalid directory snapshot framing")
    return (members, paths, nodes) if with_nodes else (members, paths)


class _Datagrams:
    def __init__(self, channel):
        self.channel = channel

    def connection_made(self, _transport):
        pass

    def datagram_received(self, data, addr):
        self.channel.datagram_received(data, addr)


class Federation:
    """The origin owns its snapshot. A relay never renews another origin's TTL."""

    def __init__(self, helper, key):
        self.helper, self.key = helper, key
        self.configured = ()
        self.remote = {}
        self.hints = set()
        self.task = None
        self.public = key.public_key().public_bytes_raw()
        self.pin = hashlib.sha256(self.public).digest()

    def peers(self):
        recent = self.helper.exchange.recent() if self.helper.exchange else ()
        by_pin = {pin: (address, pin) for address, pin in recent}
        by_pin.update({pin: (address, pin) for address, pin in self.configured})
        by_pin.pop(self.pin, None)
        return tuple(by_pin.values())[:_PEERS]

    def snapshots(self, *, with_nodes=False):
        now = monotonic()
        trusted = {pin for _, pin in self.configured} if with_nodes else set()
        result = {}
        for pin, (until, data) in self.remote.items():
            if until > now:
                if with_nodes:
                    result[pin] = data if pin in trusted else (*data[:2], {})
                else:
                    result[pin] = data[:2]
        return result

    async def serve(self, channel):
        challenge = secrets.token_bytes(32)
        public, nonce = struct.Struct("!32s32s").unpack(await channel.read(64))
        pin = hashlib.sha256(public).digest()
        if pin not in {seed[1] for seed in self.peers()}:
            raise PermissionError("unauthorized directory peer")
        channel.write(challenge)
        Ed25519PublicKey.from_public_bytes(public).verify(
            await channel.read(64), _DOMAIN + b"Q" + self.pin + nonce + challenge
        )
        # Discovery proves reachability only. Sharing endpoints requires explicit trust.
        trusted = pin in {key for _, key in self.configured}
        include = trusted and nonce.startswith(pool_roster.PREFIX)
        raw = encode(self.helper.directory.models, with_nodes=include)
        channel.write(len(raw).to_bytes(4) + self.public + raw
                      + self.key.sign(_DOMAIN + b"R" + nonce + raw))

    async def fetch(self, seed):
        address, pin = seed
        channel = client(address, ASSIST)
        ip = address[0]
        transport = UDP(("::" if ":" in ip else "0.0.0.0", 0), _Datagrams(channel))
        try:
            async with asyncio.timeout(_TIMEOUT):
                await channel.establish(transport, pin)
                channel.limit = _MAX_EXTENDED + 100
                trusted = seed in self.configured
                nonce = pool_roster.PREFIX + secrets.token_bytes(24) if trusted else secrets.token_bytes(32)
                channel.write(b"G\x00" + self.public + nonce)
                challenge = await channel.read(32)
                channel.write(self.key.sign(_DOMAIN + b"Q" + pin + nonce + challenge))
                size = int.from_bytes(await channel.read(4))
                if not _HEADER.size <= size <= _MAX_EXTENDED:
                    raise ValueError("invalid directory snapshot size")
                public = await channel.read(32)
                if hashlib.sha256(public).digest() != pin:
                    raise PermissionError("directory snapshot signer mismatch")
                raw = await channel.read(size)
                Ed25519PublicKey.from_public_bytes(public).verify(
                    await channel.read(64), _DOMAIN + b"R" + nonce + raw
                )
                if not trusted and raw.startswith(pool_roster.PREFIX):
                    raise PermissionError("unsolicited contributor details")
                data = decode(raw, with_nodes=True, allow_loopback=self.helper._scope == "loopback")
                self.remote[pin] = monotonic() + TTL, data
        finally:
            channel.close()
            transport.close()
            await asyncio.gather(transport.reader, return_exceptions=True)

    async def run(self):
        async def refresh(seed):
            exchange = self.helper.exchange
            if exchange and seed not in exchange.recent():
                try:
                    hints = await exchange.query(seed)
                    self.hints.update(hint for hint in hints if hint[1] != self.pin)
                    if len(self.hints) > _PEERS:
                        self.hints = set(sorted(self.hints)[:_PEERS])
                except (OSError, ValueError):
                    pass
            try:
                await self.fetch(seed)
            except (OSError, ValueError, RuntimeError, InvalidSignature, struct.error):
                pass

        while True:
            peers = self.peers()
            introductions = tuple(self.hints.difference(peers))[:4]
            self.hints.difference_update(introductions)
            current = self.snapshots()
            self.remote = {pin: item for pin, item in self.remote.items() if pin in current}
            await asyncio.gather(*(refresh(seed) for seed in (*peers, *introductions)))
            await asyncio.sleep(INTERVAL)

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.remote.clear()
