"""The contributor list is private to live, authenticated model enrollments."""

import asyncio
import hashlib
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import directory_sync, peer, pool_roster
from mycellm.cluster import public_directory as protocol
from mycellm.cluster.peer_wire import pack_address

MODEL = b"m" * 32
OTHER = b"o" * 32
COMPAT = b"c" * 32
BUDGET = 8 * 1024**3


async def _helper(stack):
    helper = await peer.assist("127.0.0.1", allow_match=True)
    stack.push_async_callback(helper.close)
    await helper.federation.close()  # Drive refresh and expiry explicitly.
    return helper


async def _connect(stack, helper):
    endpoint, _, pin = peer.pool_endpoint(helper.seed, True, False)
    stack.push_async_callback(endpoint.shutdown)
    channel = endpoint.helper
    await channel.establish(endpoint.transport, pin)
    channel.limit = pool_roster.MAX_BYTES + 16384
    return channel, endpoint.address


async def _join(stack, helper, gpu=None, *, digest=MODEL, role=b"N", key=None, compat=COMPAT):
    channel, address = await _connect(stack, helper)
    key = key or Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    raw = protocol.JOIN.pack(digest, compat, 32, 3, public)
    channel.write(role + b"\x00" + raw)
    challenge = await channel.read(32)
    if role == b"N":
        assert challenge.startswith(pool_roster.PREFIX)
    directory = helper.seed[1] if role == b"N" else b""
    channel.write(key.sign(protocol.proof(challenge, raw, directory)))
    assert await channel.read(1) == b"+"
    if gpu is not None:
        channel.write(b"U" + pool_roster.encode_info(gpu, BUDGET))
    channel.write(b"S")
    assert await channel.read(1) == b"S"
    await channel.read(protocol.STATUS.size)
    pin = hashlib.sha256(public).digest()
    if gpu is None:
        return channel, pool_roster.Node(pin, "", 0, 3, 32, "", 0)
    return channel, pool_roster.Node(pin, *address, 3, 32, gpu, BUDGET)


async def _roster(channel):
    channel.write(b"L")
    assert await channel.read(1) == b"L"
    status = protocol.STATUS.unpack(await channel.read(protocol.STATUS.size))
    return status, await pool_roster.read_nodes(channel)


async def test_only_enrolled_contributors_get_same_model_details():
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        helper = await _helper(stack)
        viewer, own = await _join(stack, helper, "A100")
        _, other = await _join(stack, helper, "集成显卡")
        classic, hidden = await _join(stack, helper, role=b"P")
        old, anonymous = await _join(stack, helper)
        await _join(stack, helper, "different model", digest=OTHER)

        status, nodes = await _roster(viewer)
        assert status == (4, 0, 12, 32)
        assert set(nodes) == {own, other, hidden, anonymous}
        query, _ = await _connect(stack, helper)
        query.write(b"S\x00" + MODEL)
        assert await query.read(protocol.STATUS.size) == protocol.STATUS.pack(*status)
        outsider, _ = await _connect(stack, helper)
        for channel, command in (
            (outsider, b"L\x00" + MODEL),
            (classic, b"L"),
            (old, b"L"),
            (viewer, b"U" + pool_roster.encode_info("replacement", 1)),
        ):
            channel.write(command)
            with pytest.raises(ConnectionError):
                await channel.read(1)


async def test_same_tag_with_incompatible_parameters_cannot_read_details():
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        helper = await _helper(stack)
        viewer, own = await _join(stack, helper, "A100")
        other, theirs = await _join(stack, helper, "other", compat=OTHER)
        assert await _roster(viewer) == ((1, 0, 3, 32), (own,))
        assert await _roster(other) == ((1, 0, 3, 32), (theirs,))
        assert protocol.STATUS.unpack(helper.directory.status(MODEL))[0] == 2


async def test_local_registration_supersedes_stale_remote_capacity_and_route():
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        helper = await _helper(stack)
        viewer, own = await _join(stack, helper, "A100")
        model = MODEL, COMPAT, 32
        rows = {own.pin: (model, 1), OTHER: (model, 31)}
        paths = {b"x" * 16: (model, {own.pin, OTHER})}
        helper.federation.remote[OTHER] = (float("inf"), (rows, paths, {}))
        status, nodes = await _roster(viewer)
        assert status == (2, 0, 32, 32)
        assert own in nodes
        del rows[OTHER]
        paths.clear()
        assert await _roster(viewer) == ((1, 0, 3, 32), (own,))


async def test_rejected_registration_never_exposes_or_adds_rows():
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        helper = await _helper(stack)
        viewer, own = await _join(stack, helper, "GPU")
        outsider, _ = await _connect(stack, helper)
        public = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        outsider.write(b"N\x00" + protocol.JOIN.pack(MODEL, COMPAT, 32, 3, public))
        await outsider.read(32)
        outsider.write(bytes(64) + b"U" + pool_roster.encode_info("forged", 1) + b"L")
        with pytest.raises(ConnectionError):
            await outsider.read(1)
        assert await _roster(viewer) == ((1, 0, 3, 32), (own,))


async def test_mapped_operator_never_exposes_its_local_endpoint(monkeypatch):
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        helper = await _helper(stack)
        viewer, own = await _join(stack, helper, "GPU")
        operator, _ = await _join(stack, helper)
        # Exercise the mapped branch even though the test endpoint is otherwise displayable.
        monkeypatch.setattr(helper, "_local", lambda channel: True)
        operator.write(b"U" + pool_roster.encode_info("operator GPU", BUDGET))
        _, (local, _) = await _roster(operator)
        assert (local.ip, local.port, local.gpu, local.budget_bytes) == (
            "",
            0,
            "operator GPU",
            BUDGET,
        )
        assert await _roster(viewer) == ((2, 0, 6, 32), (own, local))


@pytest.mark.parametrize(
    "ip",
    ["192.168.7.1", "100.64.1.2", "fe80::2", "fd00::1", "::ffff:192.168.1.5", "127.0.0.1"],
)
def test_never_publish_private_endpoints(ip):
    assert pool_roster.observed_address((ip, 54321)) == ("", 0)


async def test_signed_replication_deduplicates_and_expires_with_status(monkeypatch):
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        source = await _helper(stack)
        target = await _helper(stack)
        source.federation.configured = (target.seed,)
        target.federation.configured = (source.seed,)
        key = Ed25519PrivateKey.generate()
        await _join(stack, source, "stale", key=key)
        _, remote = await _join(stack, source, "GPU 2")
        _, hidden = await _join(stack, source)
        await _join(stack, source, "secret", digest=OTHER)
        viewer, own = await _join(stack, target, "current", key=key)

        await target.federation.fetch(source.seed)
        status, nodes = await _roster(viewer)
        assert status == (3, 0, 9, 32)
        assert set(nodes) == {own, remote, hidden}
        until, snapshot = target.federation.remote[source.seed[1]]
        monkeypatch.setattr(source.federation, "key", SimpleNamespace(sign=lambda _: bytes(64)))
        with pytest.raises(InvalidSignature):
            await target.federation.fetch(source.seed)
        assert target.federation.remote[source.seed[1]] == (until, snapshot)
        target.federation.configured = ()
        _, nodes = await _roster(viewer)
        assert set(nodes) == {own, hidden, pool_roster.Node(remote.pin, "", 0, 3, 32, "", 0)}
        target.federation.configured = (source.seed,)
        target.federation.remote[source.seed[1]] = (0, snapshot)
        assert await _roster(viewer) == ((1, 0, 3, 32), (own,))


@pytest.mark.parametrize("serve_trust,fetch_trust", [(False, True), (True, False), (False, False)])
async def test_discovery_alone_never_shares_details(monkeypatch, serve_trust, fetch_trust):
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        source = await _helper(stack)
        target = await _helper(stack)
        source.exchange = SimpleNamespace(recent=lambda: (target.seed,), close=lambda: None)
        if serve_trust:
            source.federation.configured = (target.seed,)
        if fetch_trust:
            target.federation.configured = (source.seed,)
        _, remote = await _join(stack, source, "private GPU")
        viewer, own = await _join(stack, target, "local GPU")
        encode = directory_sync.encode
        sent = []

        def capture(*args, **kwargs):
            raw = encode(*args, **kwargs)
            sent.append(raw)
            return raw

        monkeypatch.setattr(directory_sync, "encode", capture)
        await target.federation.fetch(source.seed)
        assert sent == [encode(source.directory.models)]
        assert b"private GPU" not in sent[0]
        status, nodes = await _roster(viewer)
        assert status == (2, 0, 6, 32)
        assert set(nodes) == {own, pool_roster.Node(remote.pin, "", 0, 3, 32, "", 0)}


async def test_new_directory_accepts_classic_snapshots_without_details(monkeypatch):
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        source = await _helper(stack)
        target = await _helper(stack)
        source.federation.configured = (target.seed,)
        target.federation.configured = (source.seed,)
        _, remote = await _join(stack, source, "GPU classic")
        viewer, own = await _join(stack, target, "GPU")
        raw = directory_sync.encode(source.directory.models)
        assert b"GPU classic" not in raw
        assert directory_sync.decode(raw) == directory_sync.snapshot(source.directory.models)
        monkeypatch.setattr(directory_sync, "encode", lambda *args, **kwargs: raw)
        await target.federation.fetch(source.seed)
        status, nodes = await _roster(viewer)
        assert status == (2, 0, 6, 32)
        assert set(nodes) == {own, pool_roster.Node(remote.pin, "", 0, 3, 32, "", 0)}


async def test_list_is_bounded_and_always_includes_self():
    async with asyncio.timeout(8), AsyncExitStack() as stack:
        helper = await _helper(stack)
        viewer, own = await _join(stack, helper, "GPU")
        rows = {i.to_bytes(32): ((MODEL, COMPAT, 32), 1) for i in range(pool_roster.MAX_NODES + 1)}
        helper.federation.remote[OTHER] = (float("inf"), (rows, {}, {}))
        status, nodes = await _roster(viewer)
        assert status[0] == len(rows) + 1
        assert len(nodes) == pool_roster.MAX_NODES
        assert own in nodes


async def test_list_decoder_rejects_malformed_and_private_rows():
    address = ("8.8.8.8", 45000)
    node = pool_roster.Node(MODEL, *address, 2, 32, "GPU", BUDGET)
    raw = pool_roster.encode_nodes([node])
    body = raw[4:]
    for bad in (
        body[:-1],
        body + body,
        body.replace(b"GPU", b"G\nU"),
        body.replace(pack_address(address), pack_address(("10.0.0.1", address[1]))),
    ):
        reader = asyncio.StreamReader()
        reader.feed_data(len(bad).to_bytes(4) + bad)
        with pytest.raises(ValueError):
            await pool_roster.read_nodes(reader)
    reader = asyncio.StreamReader()
    reader.feed_data((pool_roster.MAX_BYTES + 1).to_bytes(4))
    async with asyncio.timeout(1):
        with pytest.raises(ValueError):
            await pool_roster.read_nodes(reader)


def test_gpu_metadata_is_bounded_and_printable():
    raw = pool_roster.encode_info("GPU\r\n\u202e" + "显" * 120, BUDGET)
    assert len(raw) <= 9 + 96
    assert raw[9:].decode().isprintable()
    for invalid in (-1, True, 1 << 64):
        with pytest.raises(ValueError):
            pool_roster.encode_info("GPU", invalid)


def test_federated_details_must_match_registered_pin_layers_and_capacity():
    member = protocol.Member(SimpleNamespace(ended=asyncio.Event()), MODEL, 3, False)
    raw = directory_sync.encode({(MODEL, COMPAT, 32): [member]})
    for pin, capacity, layers in [(OTHER, 3, 32), (MODEL, 4, 32), (MODEL, 3, 24)]:
        node = pool_roster.Node(pin, "8.8.8.8", 50000, capacity, layers, "GPU", BUDGET)
        with pytest.raises(ValueError):
            directory_sync.decode(pool_roster.PREFIX + raw + pool_roster.encode_nodes([node]))
