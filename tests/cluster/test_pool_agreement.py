"""Peer-computed layer plans and their leases on authenticated loopback streams."""

import asyncio
import hashlib
import struct
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import peer, pool_roster
from mycellm.cluster import pool_agreement as agreement
from mycellm.cluster import public_directory as protocol

MODEL = b"m" * 32
COMPAT = b"c" * 32
A, B, C, D = (bytes([n]) * 32 for n in range(4))


def test_independent_plans_save_capacity_and_agree_despite_different_roster_order():
    members = {A: 8, B: 8, C: 2, D: 2}
    reverse = dict(reversed(members.items()))
    assert agreement.plan(members, 10, A) == ((A, 8), (C, 2))
    assert agreement.plan(reverse, 10, C) == ((A, 8), (C, 2))
    assert agreement.plan(reverse, 10, B) == ((B, 8), (D, 2))
    assert agreement.plan(members, 10, D) == ((B, 8), (D, 2))
    assert not agreement.plan({A: 10}, 10, A)
    assert not agreement.plan({A: 7, C: 2}, 10, C)
    assert agreement.plan({A: 10, B: 1}, 10, B) == ((A, 9), (B, 1))
    members = {i.to_bytes(32): 1 for i in range(129)}
    assert len(agreement.plan(members, 128, A)) == 128
    assert not agreement.plan(members, 129, A)


def test_mapped_peer_needs_a_remote_relay_head_and_does_not_block_direct_peers():
    members = {A: 9, B: 4, C: 6}
    assert agreement.plan(members, 10, A, local={A}, relay={A, B}) == ((B, 4), (A, 6))
    assert not agreement.plan(members, 10, A, local={A}, relay={A})
    assert agreement.plan(members, 10, B, local={A}, relay={A}) == ((C, 6), (B, 4))


@pytest.fixture
async def pool():
    async with AsyncExitStack() as stack:
        helper = await peer.assist("127.0.0.1", allow_match=True)
        stack.push_async_callback(helper.close)
        await helper.federation.close()
        yield helper, stack


async def _join(
    pool, *, role=b"C", compat=COMPAT, capacity=2, key=None, relay=False, announce=True
):
    helper, stack = pool
    endpoint, _, origin = peer.pool_endpoint(helper.seed, True, relay)
    stack.push_async_callback(endpoint.shutdown)
    channel = endpoint.helper
    await channel.establish(endpoint.transport, origin)
    channel.limit = 16384 + pool_roster.MAX_BYTES + agreement.MAX_BYTES
    key = key or Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    raw = protocol.JOIN.pack(MODEL, compat, 4, capacity, public)
    channel.write(role + bytes((relay,)) + raw)
    challenge = await channel.read(32)
    if role == b"C":
        assert challenge.startswith(agreement.CHALLENGE_PREFIX)
    channel.write(key.sign(protocol.proof(challenge, raw, origin)))
    assert await channel.read(1) == b"+"
    if announce:
        channel.write(b"U" + pool_roster.encode_info("CPU", 0))
    member = SimpleNamespace(
        channel=channel, pin=hashlib.sha256(public).digest(), address=endpoint.address
    )
    await _sync(member)
    return member


async def _sync(member):
    """An ordered stream barrier. An unexpected grant before S fails immediately."""
    member.channel.write(b"S")
    assert await member.channel.read(1) == b"S"
    return protocol.STATUS.unpack(await member.channel.read(protocol.STATUS.size))


async def _ballot(member):
    channel = member.channel
    channel.write(b"L")
    assert await channel.read(1) == b"L"
    await channel.read(protocol.STATUS.size)
    nodes = await pool_roster.read_nodes(channel)
    ballot = await agreement.read_ballot(channel)
    member.raw, member.vote = agreement.vote(ballot, 4, member.pin)
    return ballot, nodes


async def _grant(member):
    channel = member.channel
    assert await asyncio.wait_for(channel.read(1), 3) == b"A"
    path, index, size = protocol.ASSIGNMENT.unpack(await channel.read(protocol.ASSIGNMENT.size))
    counts = struct.unpack(f"!{size}H", await channel.read(size * 2))
    edges = []
    for _ in range(1 if index else size - 1):
        raw = await channel.read(protocol.EDGE_SIZE)
        edges.append((raw[:32], raw[32:]))
    member.vote.validate((path, index, counts, edges), member.pin)
    return path


async def test_only_free_local_enrollments_vote_and_every_peer_must_approve(pool):
    helper, _ = pool
    first = await _join(pool)
    legacy = await _join(pool, role=b"N")
    await _join(pool, compat=A)
    remote = {B: ((MODEL, COMPAT, 4), 2)}
    helper.federation.remote[A] = (float("inf"), (remote, {}, {}))
    ballot, nodes = await _ballot(first)
    assert {node.pin for node in nodes} == {first.pin, legacy.pin, B}
    assert ballot.members == {first.pin: 2}
    assert (first.raw, first.vote) == (b"", None)
    second = await _join(pool)
    await _ballot(first)
    await _ballot(second)
    assert first.raw == second.raw
    first.channel.write(first.raw * 2)
    await _sync(first)
    await asyncio.sleep(0.2)  # Also let the automatic legacy allocator run.
    assert not helper.directory.edges
    second.channel.write(second.raw)
    assert await _grant(first) == await _grant(second)
    assert len(helper.directory.edges) == 1
    ballot, _ = await _ballot(second)
    assert not ballot.members


async def test_disjoint_groups_can_commit_the_same_round_even_if_their_votes_interleave(pool):
    helper, _ = pool
    members = [await _join(pool) for _ in range(4)]
    for member in members:
        await _ballot(member)
    for member in members:
        member.channel.write(member.raw)
    paths = [await _grant(member) for member in members]
    assert len(set(paths)) == len(helper.directory.edges) == 2
    assert all(paths.count(path) == 2 for path in paths)


async def test_directory_waits_for_identical_votes_and_does_not_choose_the_head(pool):
    helper, _ = pool
    a, b = await _join(pool), await _join(pool)
    ballot, _ = await _ballot(a)
    await _ballot(b)
    a.channel.write(a.raw)
    await _sync(a)
    reverse = agreement.Agreement(ballot.round_id, a.vote.plan[::-1])
    b.channel.write(reverse.encode())
    await _sync(b)
    assert not helper.directory.edges
    await _ballot(a)
    a.channel.write(reverse.encode())
    a.vote = b.vote = reverse
    assert await _grant(a) == await _grant(b) == reverse.path_id


async def test_ballots_hide_mapped_endpoints_and_reject_a_local_head(pool, monkeypatch):
    helper, _ = pool
    monkeypatch.setattr(helper, "_local", lambda channel: True)
    local = await _join(pool, relay=True)
    monkeypatch.setattr(helper, "_local", lambda channel: channel.address == local.address)
    remote = await _join(pool, relay=True)
    ballot, nodes = await _ballot(local)
    assert ballot.local == {local.pin}
    assert ballot.relay == {local.pin, remote.pin}
    assert local.vote.plan == ((remote.pin, 2), (local.pin, 2))
    assert [(n.ip, n.port) for n in nodes if n.pin == local.pin] == [("", 0)]
    local.channel.write(agreement.Agreement(ballot.round_id, local.vote.plan[::-1]).encode())
    with pytest.raises(ConnectionError):
        await _sync(local)
    assert not helper.directory.edges


async def test_edge_budget_counts_unconnected_grants(pool, monkeypatch):
    helper, _ = pool
    monkeypatch.setattr(helper, "_pool_edges", 1)
    members = [await _join(pool) for _ in range(4)]
    members.sort(key=lambda m: m.pin)
    for member in members:
        await _ballot(member)
    for member in members[:2]:
        member.channel.write(member.raw)
    assert await _grant(members[0]) == await _grant(members[1])
    for member in members[2:]:
        member.channel.write(member.raw)
        await _sync(member)
    assert len(helper.directory.edges) == 1


@pytest.mark.parametrize("forgery", ["other", "capacity", "duplicate", "cross_model", "layers"])
async def test_forged_plan_cannot_reserve_edges(pool, forgery):
    helper, _ = pool
    first, second = await _join(pool), await _join(pool)
    outsider = await _join(pool, compat=A)
    await _ballot(first)
    ballot, _ = await _ballot(second)
    first.channel.write(first.raw)
    await _sync(first)
    rows = {
        "other": ((first.pin, 2), (A, 2)),
        "capacity": ((first.pin, 1), (second.pin, 3)),
        "duplicate": ((second.pin, 2), (second.pin, 2)),
        "cross_model": ((second.pin, 2), (outsider.pin, 2)),
        "layers": ((first.pin, 1), (second.pin, 2)),
    }[forgery]
    second.channel.write(
        b"V" + ballot.round_id + b"\x02" + b"".join(struct.pack("!32sH", *row) for row in rows)
    )
    with pytest.raises(ConnectionError):
        await _sync(second)
    assert not helper.directory.edges


async def test_new_ballot_withdraws_old_consent_and_changed_membership_rejects_replay(pool):
    helper, _ = pool
    first, second = await _join(pool), await _join(pool)
    await _ballot(first)
    await _ballot(second)
    first.channel.write(first.raw)
    await _ballot(first)
    second.channel.write(second.raw)
    await _sync(second)
    assert not helper.directory.edges
    await _join(pool)
    first.channel.write(first.raw)
    await _sync(first)
    assert not helper.directory.edges


async def test_expired_vote_cannot_reserve_even_if_other_peer_keeps_polling(pool, monkeypatch):
    helper, _ = pool
    clock = 100
    monkeypatch.setattr(protocol, "monotonic", lambda: clock)
    a, b = await _join(pool), await _join(pool)
    await _ballot(a)
    a.channel.write(a.raw)
    await _sync(a)
    clock += protocol.VOTE_SECONDS - 1
    await _ballot(b)
    clock += 2
    b.channel.write(b.raw)
    await _sync(b)
    assert not helper.directory.edges
    ballot, _ = await _ballot(b)
    assert ballot.members == {b.pin: 2}
    await _ballot(a)
    await _ballot(b)
    assert a.vote.round_id == b.vote.round_id != ballot.round_id


@pytest.mark.parametrize("announce,partial", [(False, b""), (True, b""), (True, b"V")])
async def test_stalled_enrollment_stops_counting_even_if_quic_is_open(
    pool, monkeypatch, announce, partial
):
    helper, _ = pool
    monkeypatch.setattr(protocol, "VOTE_SECONDS", 0.25)
    member = await _join(pool, announce=announce)
    if partial:
        await _ballot(member)
        member.channel.write(partial)
    await asyncio.wait_for(member.channel.ended.wait(), 1.5)
    assert member.pin not in helper.directory.devices
    assert protocol.STATUS.unpack(helper.directory.status(MODEL)) == (0, 0, 0, 0)


async def test_rejoining_same_key_does_not_resurrect_votes(pool):
    helper, _ = pool
    key = Ed25519PrivateKey.generate()
    a, leaving = await _join(pool), await _join(pool, key=key)
    await _ballot(a)
    await _ballot(leaving)
    a.channel.write(a.raw)
    await _sync(a)
    leaving.channel.close()
    async with asyncio.timeout(3):
        while leaving.pin in helper.directory.devices:
            await asyncio.sleep(0.01)
    replacement = await _join(pool, key=key)
    await _ballot(replacement)
    replacement.channel.write(leaving.raw + replacement.raw)
    await _sync(replacement)
    assert not helper.directory.edges
    await _ballot(a)
    a.channel.write(a.raw)
    assert await _grant(a) == await _grant(replacement)


async def test_release_requires_fresh_votes_and_late_decline_cannot_cancel_replacement(
    pool, monkeypatch
):
    helper, _ = pool
    clock = 100
    monkeypatch.setattr(protocol, "monotonic", lambda: clock)
    a, b = await _join(pool), await _join(pool)
    for member in (a, b):
        await _ballot(member)
        member.channel.write(member.raw)
    old_vote = a.raw
    path = await _grant(a)
    assert await _grant(b) == path
    a.channel.write(b"F" + path)
    assert await b.channel.read(17) == b"X" + path
    clock += 4
    ballot, _ = await _ballot(a)
    assert ballot.members == {a.pin: 2}  # B still owns the lease until its own F.
    b.channel.write(b"F" + path)
    await _sync(b)
    clock += 4
    await _ballot(a)
    await _ballot(b)
    assert a.raw != old_vote
    a.channel.write(old_vote)
    b.channel.write(old_vote)
    await _sync(a)
    await _sync(b)
    assert not helper.directory.edges
    for member in (a, b):
        member.channel.write(member.raw)
    new = await _grant(a)
    assert await _grant(b) == new != path
    a.channel.write(b"F" + path)
    await _sync(a)
    assert len(helper.directory.edges) == 1


def test_grant_must_match_approved_path_counts_index_and_ordered_edges():
    vote = agreement.Agreement(b"x" * 16, ((A, 2), (B, 1), (C, 1)))
    path = vote.path_id
    edges = [(A, B), (D, C)]
    vote.validate((path, 0, (2, 1, 1), edges), A)
    vote.validate((path, 2, (2, 1, 1), [(D, A)]), C)
    for invalid in (
        (b"y" * 16, 0, (2, 1, 1), edges),
        (path, 1, (2, 1, 1), edges),
        (path, 0, (1, 1, 2), edges),
        (path, 0, (2, 1, 1), edges[::-1]),
        (path, 0, (2, 1, 1), [(D, B), (D, C)]),
        (path, 0, (2, 1, 1), [(b"", B), (D, C)]),
    ):
        with pytest.raises(ValueError):
            vote.validate(invalid, A)
    with pytest.raises(ValueError):
        vote.validate((path, 2, (2, 1, 1), [(D, B)]), C)


async def test_wire_frames_reject_unbounded_or_ambiguous_rows_before_voting():
    row = struct.pack("!32sHB", A, 1, 0)
    for count, payload in (
        (pool_roster.MAX_NODES + 1, b""),
        (2, row * 2),
        (1, struct.pack("!32sHB", A, 0, 0)),
        (1, struct.pack("!32sHB", A, 1, 4)),
    ):
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("!16sH", A, count) + payload)
        with pytest.raises(ValueError):
            await asyncio.wait_for(agreement.read_ballot(reader), 1)
    for size in (1, 129):
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack("!16sB", A, size))
        with pytest.raises(ValueError):
            await asyncio.wait_for(agreement.read_vote(reader), 1)
