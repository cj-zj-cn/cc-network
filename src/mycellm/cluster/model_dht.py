"""Bounded XOR lookup of signed, expiring public directory hints for a model tag."""

from __future__ import annotations

import asyncio
import hashlib
import struct
from itertools import islice
from time import monotonic, time
from typing import NamedTuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import directory_sync, pool_exchange
from .peer_wire import (
    ADDRESS,
    ASSIST,
    UDP,
    client,
    is_shared_ipv4,
    pack_address,
    scope,
    unpack_address,
)

TTL = 45
K = 3
_REFRESH = 15
_MAX_RECORDS = 512
_MAX_PER_PIN = 32
_MAX_PER_TAG = 8
_MAX_ROUTES = 64
_ROUTE_TTL = 300
_FANOUT = 3
_PROBES = 15
_TIMEOUT = 1.6
_HEADER = struct.Struct("!2sBB")
_CONTACT = struct.Struct(f"!{ADDRESS.size}s32s")
_DOMAIN = b"CC-model-provider/1"
_BODY = struct.Struct(f"!32s{ADDRESS.size}s32sQ")
_RECORD_SIZE = _BODY.size + 64
_MAX_REPLY = _HEADER.size + K * _CONTACT.size + (K + 1) * _RECORD_SIZE
_ERRORS = (OSError, EOFError, RuntimeError, ValueError, InvalidSignature, struct.error)


def _allowed(seed, loopback):
    if not loopback:
        return pool_exchange.valid_seed(seed)
    if not isinstance(seed, tuple) or len(seed) != 2 or not isinstance(seed[0], tuple):
        return False
    try:
        (ip, port), pin = seed
        return (
            isinstance(ip, str)
            and scope(ip) == "loopback"
            and type(port) is int
            and 1024 <= port <= 65535
            and isinstance(pin, bytes)
            and len(pin) == 32
        )
    except (ValueError, TypeError):
        return False


def _sign(key, address, tag, expires):
    public = key.public_key().public_bytes_raw()
    body = _BODY.pack(tag, pack_address(address), public, expires)
    return body + key.sign(_DOMAIN + body)


def _verify(record, tag, now, loopback):
    if len(record) != _RECORD_SIZE:
        raise ValueError("invalid provider record size")
    digest, endpoint, public, expires = _BODY.unpack_from(record)
    seed = unpack_address(endpoint), hashlib.sha256(public).digest()
    if digest != tag or not _allowed(seed, loopback) or not now < expires <= now + TTL + 5:
        raise ValueError("invalid or expired provider")
    Ed25519PublicKey.from_public_bytes(public).verify(record[-64:], _DOMAIN + record[:-64])
    return seed, expires


def _nearest(seeds, tag):
    target = int.from_bytes(tag)
    return sorted(seeds, key=lambda seed: int.from_bytes(seed[1]) ^ target)


async def _request(seed, request, timeout, *, bind=None):
    address, pin = seed
    channel = client(address, ASSIST)
    if bind is None:
        bind = "::" if ":" in address[0] else "0.0.0.0"
    transport = None
    try:
        transport = UDP((bind, 0), directory_sync._Datagrams(channel))
        async with asyncio.timeout(timeout):
            await channel.establish(transport, pin)
            channel.limit = _MAX_REPLY
            channel.write(b"K\x01" + request)
            version, count, records = _HEADER.unpack(await channel.read(_HEADER.size))
            if version != b"K1" or count > K or records > K + 1:
                raise ValueError("invalid DHT response")
            contacts = await channel.read(count * _CONTACT.size)
            return contacts, [await channel.read(_RECORD_SIZE) for _ in range(records)]
    finally:
        channel.close()
        if transport:
            transport.close()
            await asyncio.gather(transport.reader, return_exceptions=True)


async def _find(seed, tag, loopback):
    raw, records = await _request(seed, b"F" + tag, _TIMEOUT)
    contacts, providers = [], []
    for address, pin in _CONTACT.iter_unpack(raw):
        hint = unpack_address(address), pin
        if _allowed(hint, loopback):
            contacts.append(hint)
    for record in records:
        try:
            hint, _ = _verify(record, tag, time(), loopback)
        except (ValueError, InvalidSignature):
            continue  # A single expired record cannot invalidate fresher ones.
        providers.append(hint)
    return contacts, providers


async def lookup(seeds, tag, *, own=None, timeout=4.0, bindings=None, bootstrap=None):
    """Return reachable K1 contacts and confirmed providers, both in XOR order.

    Bindings protect known endpoints even while offline. The caller alone may add
    a mapped operator's own private route. A loopback-only
    bootstrap (used by local test helpers) can never introduce WAN or LAN targets.
    """
    if not isinstance(tag, bytes) or len(tag) != 32:
        raise ValueError("invalid model tag")
    seeds = tuple(islice(seeds, 64))
    if own is not None:
        from .peer_helper import resolve_seed

        own = resolve_seed(own, _match=True)
        seeds = (own, *seeds)
    loopback = bool(seeds) and all(_allowed(seed, True) for seed in seeds)
    return await _walk(seeds, tag, loopback, timeout, own=own, bindings=bindings,
                       bootstrap=bootstrap)


async def _walk(seeds, tag, loopback, timeout, *, own=None, exclude=None, bindings=None,
                bootstrap=None):
    # Bind a pin to one endpoint for the entire walk, including failed bootstrap
    # probes. Neither hints nor replicas can replace an explicitly supplied pin.
    protected = {
        unpack_address(pack_address(address)): pin
        for address, pin in (bindings or {}).items()
        if _allowed((address, pin), loopback)
    }
    addresses, pins, candidates = set(), set(), set()
    if exclude:
        addresses.add(exclude[0])
        pins.add(exclude[1])
    mapped = own and (is_shared_ipv4(own[0][0]) or scope(own[0][0]) == "lan")
    if mapped and own[0][1] == 47681:
        candidates.add(own)
        addresses.add(own[0])
        pins.add(own[1])

    def offer(seed):
        if not _allowed(seed, loopback):
            return
        address, pin = unpack_address(pack_address(seed[0])), seed[1]
        seed = address, pin
        if seed != own and protected.get(address, pin) != pin:
            return
        if address not in addresses and pin not in pins:
            addresses.add(address)
            pins.add(pin)
            candidates.add(seed)

    for seed in seeds:
        offer(seed)
    live, active, recommended = set(), set(), set()
    # Reserve a probe for one shared entry even outside the nearest K, only
    # after the same scope, address and pinned-key checks as other candidates.
    if bootstrap in candidates:
        recommended.add(bootstrap)
    pending = {}
    probes = 0
    try:
        async with asyncio.timeout(min(8, timeout)):
            while True:
                # Visit signed provider hints even outside the closest K. Never
                # wait for a slow peer before continuing down a faster branch.
                nearest = _nearest(live | candidates, tag)[:K]
                available = candidates.intersection(nearest) | (recommended & candidates)
                if own in candidates:
                    available.add(own)
                order = _nearest(available, tag)
                order.sort(key=lambda seed: (seed != own, seed not in recommended))
                for seed in order[: min(_FANOUT - len(pending), _PROBES - probes)]:
                    candidates.remove(seed)
                    pending[asyncio.create_task(_find(seed, tag, loopback))] = seed
                    probes += 1
                if not pending:
                    break
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    seed = pending.pop(task)
                    try:
                        contacts, providers = task.result()
                    except _ERRORS:
                        continue
                    live.add(seed)
                    for hint in providers:
                        if hint == seed or mapped and seed == own and hint[1] == seed[1]:
                            active.add(seed)
                        else:
                            offer(hint)
                            recommended.add(hint)
                    for hint in contacts:
                        offer(hint)
    except TimeoutError:
        pass
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    return tuple(_nearest(live, tag)), tuple(_nearest(active, tag))


class _Replica(NamedTuple):
    record: bytes
    expires: int
    deadline: float


class Index:
    """An operator indexes local registrations, never federated snapshots."""

    def __init__(self, helper, key):
        self.helper, self.key = helper, key
        self._second = -1
        self._rates = {}
        self._routes = {}
        self._records: dict[tuple[bytes, bytes], _Replica] = {}
        self._checking = set()
        self.task = None
        self.enabled = False

    def start(self):
        self.loopback = self.helper._scope == "loopback"
        self.enabled = self.loopback or (
            self.helper.exchange is not None and pool_exchange.valid_seed(self.helper.seed)
        )
        if self.enabled and self.task is None:
            self.task = asyncio.create_task(self._run())

    async def close(self):
        self.enabled = False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self._records.clear()
        self._routes.clear()

    def _active(self):
        now = monotonic()
        return {
            model[0]
            for model, members in self.helper.directory.models.items()
            if any(
                getattr(m, "negotiated", False)
                and m.node is not None
                and m.expires > now
                and not m.channel.ended.is_set()
                for m in members
            )
        }

    def _peers(self):
        # DHT contacts never expand the set trusted by the directory federation.
        peers = self.helper.federation.peers()
        now = monotonic()
        recent = [seed for seed, until in self._routes.items() if until > now]
        result = {}
        for seed in (*peers, *recent):
            if _allowed(seed, self.loopback):
                result.setdefault(seed[1], seed)
        return result.values()

    def _bindings(self):
        exchange = self.helper.exchange
        bindings = exchange.bindings() if exchange else {}
        for address, pin in self.helper.federation.configured:
            if _allowed((address, pin), self.loopback):
                bindings[unpack_address(pack_address(address))] = pin
        return bindings

    def _expire(self):
        wall, now = time(), monotonic()
        self._records = {
            key: replica
            for key, replica in self._records.items()
            if replica.expires > wall and replica.deadline > now
        }

    def _check_space(self, tag, pin, expires):
        previous = self._records.get((tag, pin))
        if previous:
            if expires <= previous.expires:
                raise PermissionError("stale provider record")
        elif (
            len(self._records) >= _MAX_RECORDS
            or sum(key == pin for _, key in self._records) >= _MAX_PER_PIN
            or sum(model == tag for model, _ in self._records) >= _MAX_PER_TAG
        ):
            raise PermissionError("provider index full")

    async def _store(self, record, ip):
        # Check the observed QUIC source before any callback. A valid signature
        # alone would let a sender trigger arbitrary outbound probes.
        tag = record[:32]
        seed, expires = _verify(record, tag, time(), self.loopback)
        address, pin = seed
        if (
            address[0] != ip
            or pin == self.helper.seed[1]
            or address == self.helper.seed[0]
            or self._bindings().get(address, pin) != pin
            or ip in self._checking
            or len(self._checking) >= _FANOUT
        ):
            raise PermissionError("invalid or busy provider")
        self._expire()
        self._check_space(tag, pin, expires)
        self._checking.add(ip)
        try:
            _, providers = await _find(seed, tag, self.loopback)
        finally:
            self._checking.remove(ip)
        remaining = expires - time()
        if (
            not self.enabled
            or seed not in providers
            or remaining <= 0
            or self._bindings().get(address, pin) != pin
        ):
            raise PermissionError("inactive provider")
        self._check_space(tag, pin, expires)
        self._records[tag, pin] = _Replica(record, expires, monotonic() + min(TTL, remaining))

    def _reply(self, tag):
        nearest = _nearest(self._peers(), tag)[:K]
        hints = b"".join(_CONTACT.pack(pack_address(address), pin) for address, pin in nearest)
        records = []
        if tag in self._active():
            records.append(_sign(self.key, self.helper.seed[0], tag, int(time()) + TTL))
        self._expire()
        replicas = [
            (replica, pin) for (model, pin), replica in self._records.items() if model == tag
        ]
        records.extend(replica.record for replica, _ in _nearest(replicas, tag)[:K])
        return _HEADER.pack(b"K1", len(nearest), len(records)) + hints + b"".join(records)

    async def serve(self, channel):
        ip = channel.address[0]
        second = int(monotonic())
        if second != self._second:
            self._second, self._count = second, 0
            self._rates.clear()
        if not self.enabled or self._count >= 48 or self._rates.get(ip, 0) >= 12:
            raise PermissionError("DHT unavailable")
        self._count += 1
        self._rates[ip] = self._rates.get(ip, 0) + 1
        try:
            command = await channel.read(1)
            if command not in (b"F", b"S"):
                raise ValueError("unknown DHT command")
            payload = await channel.read(32 if command == b"F" else _RECORD_SIZE)
            channel.limit = 0
            if channel._pending:
                raise ValueError("unexpected DHT payload")
            if command == b"F":
                channel.write(self._reply(payload))
            else:
                await self._store(payload, ip)
                channel.write(_HEADER.pack(b"K1", 0, 0))
        except (EOFError, struct.error) as exc:
            raise ValueError("invalid DHT message") from exc
        # QUIC still needs time to acknowledge the reply. A client that never
        # closes its side cannot keep this single-request channel indefinitely.
        timer = asyncio.get_running_loop().call_later(2 * _TIMEOUT, channel.close)
        channel.on_close = timer.cancel

    async def _publish(self, tag, peers):
        live, _ = await _walk(
            peers, tag, self.loopback, 4, exclude=self.helper.seed, bindings=self._bindings()
        )
        now = monotonic()
        self._routes = {s: until for s, until in self._routes.items() if until > now}
        for seed in live:
            self._routes.pop(seed, None)
            self._routes[seed] = now + _ROUTE_TTL
        while len(self._routes) > _MAX_ROUTES:
            del self._routes[next(iter(self._routes))]
        if tag not in self._active():
            return
        record = _sign(self.key, self.helper.seed[0], tag, int(time()) + TTL)
        # The receiver compares the observed source IP against the signed
        # endpoint. Use the helper's interface, even on a multihomed system.
        bind = self.helper.local_seed[0][0]
        targets = [s for s in live if (":" in s[0][0]) == (":" in bind)]

        async def store(seed):
            try:
                await _request(seed, b"S" + record, 2 * _TIMEOUT, bind=bind)
            except _ERRORS:
                pass

        await asyncio.gather(*(store(seed) for seed in targets[:K]))

    async def _run(self):
        # One publication at a time. Expire replicas even while idle, and never
        # refresh or re-sign another operator's claim.
        due = {}
        while True:
            await asyncio.sleep(0.5)
            self._expire()
            due = {tag: due.get(tag, 0) for tag in self._active()}
            if not due:
                continue
            tag = min(due, key=due.get)
            if due[tag] <= monotonic() and (peers := self._peers()):
                await self._publish(tag, peers)
                due[tag] = monotonic() + _REFRESH
