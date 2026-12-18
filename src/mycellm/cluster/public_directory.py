"""Live public model registrations and exclusive, contiguous layer assignments."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import struct
from dataclasses import dataclass, field
from time import monotonic

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import directory_sync, pool_agreement, pool_roster
from .peer_wire import HANDSHAKE_TIMEOUT

JOIN = struct.Struct("!32s32sHH32s")
STATUS = struct.Struct("!HHHH")
ASSIGNMENT = struct.Struct("!16sBB")
EDGE_SIZE = 64  # rendezvous token and authenticated peer pin
MAX_PARTS = pool_agreement.MAX_PARTS
LOAD_SECONDS = 240
VOTE_SECONDS = 12
_PROOF = b"CC-public-pool/1"


def proof(challenge, join, directory=b""):
    return _PROOF + directory + challenge + join


def _choose(members, layers):
    """Find a full path while leaving the most capacity for the next one."""
    plans = {0: ()}
    for member in members:
        capacity = min(member.capacity, layers - 1)
        for covered in sorted(plans, reverse=True):
            if covered >= layers:
                continue
            path = plans[covered]
            total = covered + capacity
            previous = plans.get(total)
            if len(path) < MAX_PARTS and (previous is None or len(path) + 1 < len(previous)):
                plans[total] = (*path, member)
    best = min((total for total in plans if total >= layers), default=None)
    return plans[best] if best is not None else ()


@dataclass(eq=False)
class Member:
    channel: object
    pin: bytes
    capacity: int
    relay: bool
    available: float = 0
    path: Path | None = None
    node: pool_roster.Node | None = None
    negotiated: bool = False
    offered: bytes | None = None
    vote: pool_agreement.Agreement | None = None
    expires: float = 0
    watchdog: asyncio.TimerHandle | None = None

    def refresh(self):
        # QUIC pings cannot renew an enrollment or keep a partial vote alive.
        if self.watchdog:
            self.watchdog.cancel()
        self.expires = monotonic() + VOTE_SECONDS
        self.watchdog = asyncio.get_running_loop().call_later(VOTE_SECONDS, self.channel.close)

    def eligible(self, now):
        return (
            self.negotiated
            and self.node is not None
            and self.path is None
            and self.available <= now < self.expires
            and not self.channel.ended.is_set()
        )


@dataclass(eq=False)
class Path:
    model: tuple
    members: tuple[Member, ...]
    counts: tuple[int, ...]
    id: bytes = field(default_factory=lambda: secrets.token_bytes(16))
    edges: tuple[bytes, ...] = ()
    ready: set = field(default_factory=set)
    busy: bool = False
    cancelled: bool = False
    timer: asyncio.TimerHandle | None = None


class Directory:
    """Each event runs on the helper loop, so a GPU can only have one current lease."""

    def __init__(self, helper):
        self.helper = helper
        self.models = {}
        self.devices = set()
        self.edges = {}
        self.pending = {}
        self.rounds = {}
        self.closed = False

    async def join(self, channel, relay, *, federated=False, negotiated=False):
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            raw = await channel.read(JOIN.size)
            digest, compatibility, layers, capacity, public = JOIN.unpack(raw)
            if not 2 <= layers <= 512 or not 0 < capacity <= layers:
                raise ValueError("invalid pool capacity")
            if self.helper._local(channel) and not (relay and self.helper._allow_relay):
                raise PermissionError("mapped local enrollment requires relay")
            # Keep the signed 32-byte challenge compatible with old N and P clients.
            prefix = pool_roster.PREFIX if federated else b""
            if negotiated:
                prefix = pool_agreement.CHALLENGE_PREFIX
            challenge = prefix + secrets.token_bytes(32 - len(prefix))
            channel.write(challenge)
            directory = self.helper.federation.pin if federated else b""
            Ed25519PublicKey.from_public_bytes(public).verify(
                await channel.read(64), proof(challenge, raw, directory)
            )
        pin = hashlib.sha256(public).digest()
        if pin in self.devices:
            raise PermissionError("device is already contributing")
        model = digest, compatibility, layers
        member = Member(channel, pin, capacity, relay, negotiated=negotiated)
        members = self.models.setdefault(model, [])
        self.devices.add(pin)
        members.append(member)
        try:
            if negotiated:
                channel.limit = pool_agreement.MAX_VOTE_BYTES + 512
                member.refresh()
            else:
                self._schedule(model)
            channel.write(b"+")
            last_second = polls = votes = 0
            while True:
                command = await channel.read(1)
                if command == b"S":
                    channel.write(b"S" + self.status(digest))
                    continue
                if command == b"U":
                    if not federated or member.node is not None:
                        raise PermissionError("invalid contributor announcement")
                    async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                        gpu, budget = await pool_roster.read_info(channel)
                    address = (
                        ("", 0)
                        if self.helper._local(channel)
                        else pool_roster.observed_address(
                            channel.address, allow_loopback=self.helper._scope == "loopback"
                        )
                    )
                    member.node = pool_roster.Node(pin, *address, capacity, layers, gpu, budget)
                    if negotiated:
                        member.refresh()
                        self.rounds[model] = secrets.token_bytes(16)
                    continue
                if command in (b"L", b"V"):
                    if member.node is None:
                        raise PermissionError("contributor list requires an announcement")
                    # A single-byte poll can request a large list. Bound bursts per session.
                    second = int(monotonic())
                    if second != last_second:
                        last_second, polls, votes = second, 0, 0
                    if command == b"V":
                        votes += 1
                        if not negotiated or votes > 4:
                            raise PermissionError("invalid contributor vote")
                        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                            vote = await pool_agreement.read_vote(channel)
                        self._vote(model, member, vote)
                        continue
                    polls += 1
                    if polls > 4:
                        raise ValueError("contributor polling too frequent")
                    raw = b"L" + self.status(digest, enrollment=(member, model))
                    if negotiated:
                        raw += self._ballot(model, member)
                    channel.write(raw)
                    continue
                path_id = await channel.read(16)
                path = member.path
                if path is None or path_id != path.id:
                    continue  # a late status from a route already withdrawn
                if command == b"F":
                    self._release(path, member)
                elif path.cancelled:
                    continue
                elif command == b"R":
                    path.ready.add(member)
                    if len(path.ready) == len(path.members):
                        path.timer.cancel()
                elif command in (b"B", b"I") and path.members[0] is member:
                    path.busy = command == b"B"
                else:
                    raise ValueError("invalid pool command")
        finally:
            if member.watchdog:
                member.watchdog.cancel()
            members.remove(member)
            self.devices.remove(pin)
            if not members:
                del self.models[model]
                self.rounds.pop(model, None)
                if handle := self.pending.pop(model, None):
                    handle.cancel()
            elif negotiated and member.node is not None:
                self.rounds[model] = secrets.token_bytes(16)
            if member.path:
                self._release(member.path, member)

    def _ballot(self, model, member):
        now = monotonic()
        if now >= member.expires:
            self.rounds[model] = secrets.token_bytes(16)
        member.refresh()
        # Once a new L is queued, a grant based on the previous L could arrive
        # after the client has replaced its plan. Withdraw the old consent first.
        member.vote = None
        member.offered = self.rounds[model] if member.eligible(now) else None
        free = [m for m in self.models[model] if m.eligible(now)]
        return pool_agreement.Ballot(
            self.rounds[model],
            {m.pin: m.capacity for m in free},
            frozenset(m.pin for m in free if self.helper._local(m.channel)),
            frozenset(m.pin for m in free if m.relay),
        ).encode()

    def _vote(self, model, member, vote):
        """Validate consent on this stream and grant a unanimous proposal atomically."""
        now = monotonic()
        if (
            self.closed
            or not member.eligible(now)
            or member.offered != vote.round_id
            or vote.round_id != self.rounds.get(model)
        ):
            return  # Stale or duplicate vote. A fresh L allows another proposal.
        member.offered = None
        participants = {m.pin: m for m in self.models[model] if m.negotiated and m.node}
        if any(pin not in participants for pin, _ in vote.plan):
            raise PermissionError("unknown contributor in layer plan")
        group = tuple(participants[pin] for pin, _ in vote.plan)
        counts = tuple(n for _, n in vote.plan)
        if (
            member not in group
            or sum(counts) != model[2]
            or any(n > m.capacity for m, n in zip(group, counts))
        ):
            raise ValueError("invalid contributor layer plan")
        if any(not m.eligible(now) for m in group):
            return
        if self.helper._local(group[0].channel) or any(
            self.helper._local(m.channel) and not (group[0].relay and m.relay) for m in group[1:]
        ):
            raise PermissionError("mapped contributor requires a remote relay head")
        member.vote = vote
        if all(m.vote == vote for m in group) and len(group) - 1 <= self._available_edges():
            # Keep the same round for disjoint proposals. Each selected GPU is
            # excluded immediately, before another stream can submit a vote.
            self._reserve(model, group, counts, path_id=vote.path_id)

    def _available_edges(self):
        pending = sum(token not in self.helper._rooms for token in self.edges)
        return self.helper._pool_edges - self.helper.pair_count - pending

    def status(self, digest, *, enrollment=None):
        viewer, enrolled_model = enrollment or (None, None)

        def matches(model):
            return model == enrolled_model if viewer else model[0] == digest

        members = {}
        candidates = []
        local = {model: rows for model, rows in self.models.items() if matches(model)}
        origin = self.helper.federation.pin
        # Live local registrations take precedence over stale replicas after failover.
        details = directory_sync.details(local) if viewer else {}
        snapshots = {origin: (*directory_sync.snapshot(local), details)}
        snapshots.update(self.helper.federation.snapshots(with_nodes=True))
        nodes = {viewer.pin: viewer.node} if viewer else {}
        for pin, (registered, paths, advertised) in snapshots.items():
            for device, (model, capacity) in registered.items():
                if matches(model) and (pin == origin or device not in self.devices):
                    budgets = members.setdefault(model, {})
                    budgets[device] = min(capacity, budgets.get(device, capacity))
                    if viewer and len(nodes) < pool_roster.MAX_NODES and device not in nodes:
                        nodes[device] = advertised.get(device) or pool_roster.Node(
                            device, "", 0, capacity, model[2], "", 0
                        )
            candidates.extend(
                (pin, path, devices)
                for path, (model, devices) in paths.items()
                if matches(model) and (pin == origin or self.devices.isdisjoint(devices))
            )
        claimed = set()
        free_paths = covered = layers = 0
        for _, _, devices in sorted(candidates):
            if not claimed.intersection(devices):
                claimed.update(devices)
                free_paths += 1
        for model, budgets in members.items():
            total = model[2]
            capacity = sorted(budgets.values(), reverse=True)
            limit = total - 1 if len(capacity) == 1 else total
            estimate = min(limit, sum(capacity[:MAX_PARTS]))
            if (estimate, total) > (covered, layers):
                covered, layers = estimate, total
        online = len(set().union(*(row.keys() for row in members.values())))
        raw = STATUS.pack(min(online, 65535), free_paths, covered, layers)
        return raw + pool_roster.encode_nodes(nodes.values()) if viewer else raw

    def _schedule(self, model, delay=0.15):
        if not self.closed and model in self.models and model not in self.pending:
            self.pending[model] = asyncio.get_running_loop().call_later(
                delay, self._allocate, model
            )

    def _allocate(self, model):
        self.pending.pop(model, None)
        now = monotonic()
        members = self.models.get(model, ())
        free = [
            m
            for m in members
            if not m.negotiated and m.path is None and not m.channel.ended.is_set()
        ]
        available = [m for m in free if m.available <= now]
        available.sort(key=lambda m: m.available)
        total = model[2]
        while len(available) >= 2:
            available_edges = self._available_edges()
            if available_edges <= 0:
                self._schedule(model, delay=1)
                return
            group = list(_choose(available, total))
            if not group:
                break
            if any(self.helper._local(m.channel) for m in group):
                head = next(
                    (m for m in group if m.relay and not self.helper._local(m.channel)), None
                )
                if head is None:
                    group = list(
                        _choose([m for m in available if not self.helper._local(m.channel)], total)
                    )
                    if not group:
                        break
                else:
                    group.remove(head)
                    group.insert(0, head)
            if len(group) - 1 > available_edges:
                self._schedule(model, delay=1)
                return
            counts = []
            remaining = total
            for index, member in enumerate(group):
                count = min(member.capacity, remaining - (len(group) - index - 1))
                counts.append(count)
                remaining -= count
            self._reserve(model, tuple(group), tuple(counts))
            assigned = set(group)
            available = [m for m in available if m not in assigned]
        if any(m.path is None and m.available > now for m in free):
            self._schedule(model, delay=1)

    def _reserve(self, model, group, counts, *, path_id=None):
        path = Path(model, group, counts, edges=tuple(secrets.token_bytes(32) for _ in group[1:]))
        if path_id is not None:
            path.id = path_id
        path.timer = asyncio.get_running_loop().call_later(LOAD_SECONDS, self._release, path)
        for index, token in enumerate(path.edges, 1):
            self.edges[token] = (path, index)
        for member in group:
            member.vote = member.offered = None
            member.path = path
        try:
            for index, member in enumerate(group):
                raw = ASSIGNMENT.pack(path.id, index, len(group))
                raw += struct.pack(f"!{len(group)}H", *counts)
                if index == 0:
                    raw += b"".join(t + m.pin for t, m in zip(path.edges, group[1:]))
                else:
                    raw += path.edges[index - 1] + group[0].pin
                member.channel.write(b"A" + raw)
        except ConnectionError:
            self._release(path)

    def _release(self, path, initiator=None):
        if initiator is not None:
            initiator.path = None
            initiator.available = monotonic() + 3
            if initiator.negotiated and path.model in self.models:
                self.rounds[path.model] = secrets.token_bytes(16)
        if not path.cancelled:
            path.cancelled = True
            path.timer.cancel()
            for token in path.edges:
                self.edges.pop(token, None)
                self.helper._drop_pool_edge(token)
            for member in path.members:
                if member.path is not path:
                    continue
                if initiator is None:
                    member.channel.close()
                    continue
                # Keep the GPU leased until the process exits and acknowledges.
                try:
                    member.channel.write(b"X" + path.id)
                except ConnectionError:
                    member.channel.close()
        if not path.members[0].negotiated:
            self._schedule(path.model, delay=3)

    def edge(self, token, index, channel, pin, relay):
        entry = self.edges.get(token)
        if entry is None or index not in (0, 1):
            raise PermissionError("unknown pool edge")
        path, remote = entry
        owner = path.members[remote if index else 0]
        if owner.pin != pin or owner.path is not path or owner.relay != relay:
            raise PermissionError("invalid pool edge")
        return path

    def close(self):
        self.closed = True
        for timer in self.pending.values():
            timer.cancel()
        self.pending.clear()
