"""Independent layer selection on each contributor's authenticated C stream."""

from __future__ import annotations

import hashlib
import struct
from bisect import bisect_left
from dataclasses import dataclass

from .pool_roster import MAX_NODES

CHALLENGE_PREFIX = b"CC-vote1"
MAX_PARTS = 128
_BALLOT = struct.Struct("!16sH")
_MEMBER = struct.Struct("!32sHB")
_VOTE = struct.Struct("!16sB")
_PART = struct.Struct("!32sH")
MAX_BYTES = _BALLOT.size + MAX_NODES * _MEMBER.size
MAX_VOTE_BYTES = 1 + _VOTE.size + MAX_PARTS * _PART.size


def _best(rows, needed):
    """Smallest adequate capacity, otherwise the largest. Break ties by pin."""
    target = min(needed, rows[-1][0])
    return rows[bisect_left(rows, (target,))]


def _group(rows, layers, local, relay):
    remaining = rows.copy()
    mapped = [row for row in rows if row[1] in local]
    if mapped:
        heads = [row for row in rows if row[1] in relay and row[1] not in local]
        if not heads:
            return ()
    else:
        heads = rows
    head = _best(heads, layers)
    remaining.remove(head)
    count = min(head[0], layers - 1)
    parts = [(head[1], count)]
    needed = layers - count
    while needed and remaining and len(parts) < MAX_PARTS:
        # A mapped operator can only be a worker of a remote relay volunteer.
        row = _best(mapped if mapped and len(parts) == 1 else remaining, needed)
        remaining.remove(row)
        count = min(row[0], needed)
        parts.append((row[1], count))
        needed -= count
    return () if needed else tuple(parts)


def plan(members, layers, own_pin, *, local=(), relay=()) -> tuple[tuple[bytes, int], ...]:
    """Pack disjoint paths in a canonical order and return just our own path."""
    if (
        not 2 <= layers <= 512
        or len(members) > MAX_NODES
        or any(len(pin) != 32 or not 1 <= n <= layers for pin, n in members.items())
    ):
        raise ValueError("invalid layer offers")
    if own_pin not in members:
        return ()
    rows = sorted(
        (capacity, pin) for pin, capacity in members.items() if pin not in local or pin in relay
    )
    while len(rows) >= 2:
        group = _group(rows, layers, local, relay)
        if not group:
            if not local:
                return ()
            rows = [row for row in rows if row[1] not in local]
            local = ()
            continue
        selected = {pin for pin, _ in group}
        if own_pin in selected:
            return group
        rows = [row for row in rows if row[1] not in selected]
    return ()


@dataclass(frozen=True)
class Ballot:
    round_id: bytes
    members: dict[bytes, int]
    local: frozenset[bytes] = frozenset()
    relay: frozenset[bytes] = frozenset()

    def encode(self):
        if len(self.members) > MAX_NODES:
            raise ValueError("too many layer offers")
        return _BALLOT.pack(self.round_id, len(self.members)) + b"".join(
            _MEMBER.pack(pin, capacity, (pin in self.local) | (pin in self.relay) << 1)
            for pin, capacity in self.members.items()
        )


async def read_ballot(channel) -> Ballot:
    round_id, size = _BALLOT.unpack(await channel.read(_BALLOT.size))
    if size > MAX_NODES:
        raise ValueError("too many layer offers")
    members, local, relay = {}, set(), set()
    for pin, capacity, flags in _MEMBER.iter_unpack(await channel.read(size * _MEMBER.size)):
        if pin in members or not 1 <= capacity <= 512 or flags > 3:
            raise ValueError("invalid layer offer")
        members[pin] = capacity
        if flags & 1:
            local.add(pin)
        if flags & 2:
            relay.add(pin)
    return Ballot(round_id, members, frozenset(local), frozenset(relay))


@dataclass(frozen=True)
class Agreement:
    round_id: bytes
    plan: tuple[tuple[bytes, int], ...]

    def encode(self):
        return (
            b"V"
            + _VOTE.pack(self.round_id, len(self.plan))
            + b"".join(_PART.pack(*part) for part in self.plan)
        )

    @property
    def path_id(self):
        # A content identifier only. Authentication comes from the signed-in stream.
        return hashlib.sha256(self.encode()).digest()[:16]

    def validate(self, assignment, own_pin):
        path, index, counts, edges = assignment
        pins = tuple(pin for pin, _ in self.plan)
        if (
            path != self.path_id
            or not 0 <= index < len(pins)
            or pins[index] != own_pin
            or tuple(counts) != tuple(n for _, n in self.plan)
            or tuple(pin for _, pin in edges) != (pins[:1] if index else pins[1:])
            or any(len(token) != 32 for token, _ in edges)
            or len({token for token, _ in edges}) != len(edges)
        ):
            raise ValueError("assignment differs from approved layer plan")


def vote(ballot: Ballot, layers, own_pin) -> tuple[bytes, Agreement | None]:
    parts = plan(ballot.members, layers, own_pin, local=ballot.local, relay=ballot.relay)
    if not parts:
        return b"", None
    agreement = Agreement(ballot.round_id, parts)
    return agreement.encode(), agreement


async def read_vote(channel) -> Agreement:
    round_id, size = _VOTE.unpack(await channel.read(_VOTE.size))
    if not 2 <= size <= MAX_PARTS:
        raise ValueError("invalid path size")
    parts = tuple(_PART.iter_unpack(await channel.read(size * _PART.size)))
    if len({pin for pin, _ in parts}) != size or any(not n for _, n in parts):
        raise ValueError("invalid layer plan")
    return Agreement(round_id, parts)
