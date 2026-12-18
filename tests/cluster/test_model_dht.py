"""Provider records only name a helper. Every hint still needs a pinned live lookup."""

import asyncio
import hashlib
from contextlib import AsyncExitStack, asynccontextmanager
from time import monotonic, time
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import directory_sync, model_dht, peer_helper, pool_roster, public_directory
from mycellm.cluster.peer_wire import ASSIST, UDP, client, pack_address

TAG = directory_sync.model_tag("a" * 64)
OTHER = directory_sync.model_tag("b" * 64)


def test_record_binds_tag_endpoint_key_expiry_and_nothing_else():
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    seed = ("8.8.8.8", 47681), hashlib.sha256(public).digest()
    record = model_dht._sign(key, seed[0], TAG, 100)
    assert record[:-64] == TAG + pack_address(seed[0]) + public + (100).to_bytes(8)
    assert model_dht._verify(record, TAG, 90, False) == (seed, 100)
    for position in (32 + 1, 32 + 19, -65, -1):
        altered = bytearray(record)
        altered[position] ^= 1
        with pytest.raises(InvalidSignature):
            model_dht._verify(bytes(altered), TAG, 90, False)
    for tag, now in ((OTHER, 90), (TAG, 100), (TAG, 101), (TAG, 0)):
        with pytest.raises(ValueError):
            model_dht._verify(record, tag, now, False)


@pytest.mark.parametrize(
    "address",
    [
        ("10.2.3.4", 47681),
        ("fc00::1", 47681),
        ("127.0.0.1", 47681),
        ("::1", 51023),
        ("8.8.8.8", 4433),
    ],
)
def test_even_valid_signatures_do_not_admit_private_or_wrong_port_hints(address):
    raw = model_dht._sign(Ed25519PrivateKey.generate(), address, TAG, 100)
    with pytest.raises(ValueError):
        model_dht._verify(raw, TAG, 95, False)


@pytest.fixture
async def network():
    async with AsyncExitStack() as stack:

        async def spawn():
            helper = await peer_helper.assist("127.0.0.1", allow_match=True)
            stack.push_async_callback(helper.close)
            # Keep gossip out of DHT tests, including its own refreshes of our peers.
            await helper.federation.close()
            return helper

        yield spawn


def _member(helper):
    ended = asyncio.Event()
    model = TAG, bytes(32), 8
    helper.directory.models[model] = [
        SimpleNamespace(
            negotiated=True,
            channel=SimpleNamespace(ended=ended),
            node=object(),
            expires=monotonic() + 30,
        )
    ]
    return ended


@asynccontextmanager
async def _connect(helper):
    address, pin = helper.seed
    channel = client(address, ASSIST)
    transport = UDP(("127.0.0.1", 0), directory_sync._Datagrams(channel))
    try:
        await channel.establish(transport, pin)
        yield channel
    finally:
        channel.close()
        transport.close()
        await asyncio.gather(transport.reader, return_exceptions=True)


@pytest.mark.parametrize("role", [b"N", b"C"])
async def test_only_live_negotiated_members_enable_provider_discovery(network, role):
    helper = await network()
    seeds = (helper.seed,)
    key = Ed25519PrivateKey.generate()
    raw = public_directory.JOIN.pack(TAG, bytes(32), 8, 3, key.public_key().public_bytes_raw())
    async with asyncio.timeout(3), _connect(helper) as channel:
        channel.write(role + b"\x01" + raw)
        challenge = await channel.read(32)
        channel.write(key.sign(public_directory.proof(challenge, raw, helper.seed[1])))
        assert await channel.read(1) == b"+"
        assert await model_dht.lookup(seeds, TAG) == (seeds, ())
        channel.write(b"U" + pool_roster.encode_info("Test GPU", 1 << 30) + b"S")
        assert (await channel.read(1 + public_directory.STATUS.size))[:1] == b"S"
        assert await model_dht.lookup(seeds, TAG) == (seeds, seeds if role == b"C" else ())
        assert await model_dht.lookup(seeds, OTHER) == (seeds, ())
        member = helper.directory.models[TAG, bytes(32), 8][0]
        member.expires = 0
        assert await model_dht.lookup(seeds, TAG) == (seeds, ())
        member.expires = monotonic() + 30
    async with asyncio.timeout(2):
        while helper.directory.models:
            await asyncio.sleep(0.02)
    assert await model_dht.lookup(seeds, TAG) == (seeds, ())
    assert await model_dht.lookup([(helper.seed[0], bytes(32))], TAG) == ((), ())


async def test_lookup_follows_contacts_across_hops_and_rejects_key_substitution(network):
    first, middle, provider = [await network() for _ in range(3)]
    _member(provider)
    first.federation.configured = (middle.seed,)
    middle.federation.configured = (provider.seed, first.seed)
    contacts, providers = await model_dht.lookup([first.seed], TAG)
    assert set(contacts) == {first.seed, middle.seed, provider.seed}
    assert providers == (provider.seed,)
    assert await model_dht.lookup((), TAG, own=provider.local_seed) == (providers, providers)

    # A hint cannot replace the pin explicitly supplied for an existing address.
    wrong_key = provider.seed[0], bytes(32)
    contacts, providers = await model_dht.lookup([first.seed, wrong_key], TAG)
    assert set(contacts) == {first.seed, middle.seed}
    assert not providers


async def test_stalled_seed_cannot_hold_back_a_verified_result(network):
    stalled, provider = await network(), await network()
    _member(provider)

    async def stall(channel):
        await channel.ended.wait()

    stalled.dht.serve = stall
    async with asyncio.timeout(2):
        contacts, providers = await model_dht.lookup(
            [stalled.seed, provider.seed], TAG, timeout=0.5
        )
    assert contacts == providers == (provider.seed,)


async def test_publish_stores_only_at_closest_peers_and_survives_bootstrap_loss(network):
    provider = await network()
    nodes = [await network() for _ in range(4)]
    # Compare the 32-byte XORs as unsigned big-endian values, independent of implementation.
    nodes.sort(key=lambda node: bytes(a ^ b for a, b in zip(TAG, node.seed[1])))
    replicas, root = nodes[:3], nodes[-1]
    provider.federation.configured = (root.seed,)
    root.federation.configured = tuple(node.seed for node in replicas)
    ended = _member(provider)
    async with asyncio.timeout(5):
        while True:
            _, hints = await model_dht._find(replicas[0].seed, TAG, True)
            if hints:
                break
            await asyncio.sleep(0.25)
    assert (await model_dht._find(root.seed, TAG, True))[1] == []
    await root.close()
    for replica in replicas:
        assert (await model_dht._find(replica.seed, TAG, True))[1] == [provider.seed]
        _, providers = await model_dht.lookup([replica.seed], TAG)
        assert providers == (provider.seed,)
    assert (await model_dht._find(replicas[0].seed, OTHER, True))[1] == []
    ended.set()
    # The record has not expired, but its signer no longer confirms the model.
    assert (await model_dht.lookup([replicas[0].seed], TAG))[1] == ()


async def test_store_requires_live_origin_and_replay_cannot_extend_expiry(network, monkeypatch):
    provider, replica = await network(), await network()
    address, _ = provider.seed
    now = int(time())
    record = model_dht._sign(provider.federation.key, address, TAG, now + 30)
    forged = model_dht._sign(Ed25519PrivateKey.generate(), address, TAG, now + 30)
    with pytest.raises(PermissionError):
        await replica.dht._store(record, "127.0.0.2")
    with pytest.raises(PermissionError):
        await replica.dht._store(record, address[0])  # No live registration at the signer.
    _member(provider)
    with pytest.raises(OSError):
        await replica.dht._store(forged, address[0])  # Claimed pin fails at the public endpoint.
    await replica.dht._store(record, address[0])
    monkeypatch.setattr(model_dht, "time", lambda: now + 20)
    with pytest.raises(PermissionError):
        await replica.dht._store(record, address[0])
    assert (await model_dht._find(replica.seed, TAG, True))[1] == [provider.seed]
    monkeypatch.setattr(model_dht, "time", lambda: now + 30)
    assert (await model_dht._find(replica.seed, TAG, True))[1] == []


async def test_untrusted_contact_cannot_cross_scope_or_trigger_dns(network, monkeypatch):
    root = await network()
    original = model_dht.client

    def guarded(address, service):
        assert address == root.seed[0]
        return original(address, service)

    async def serve(channel):
        await channel.read(33)
        channel.write(
            b"K1\x02\x00"
            + pack_address(("10.0.0.3", 47681))
            + bytes(32)
            + pack_address(("8.8.8.8", 47681))
            + bytes([1]) * 32
        )

    monkeypatch.setattr(model_dht, "client", guarded)
    root.dht.serve = serve
    assert await model_dht.lookup([root.seed], TAG) == ((root.seed,), ())
    assert await model_dht.lookup([(("example.com", 47681), bytes(32))], TAG) == ((), ())
    assert await model_dht.lookup([(("10.0.0.3", 47681), bytes(32))], TAG) == ((), ())


@pytest.mark.parametrize("second_command", [False, True])
async def test_peer_cannot_hold_a_lookup_channel_open_forever(network, monkeypatch, second_command):
    helper = await network()
    if not second_command:
        monkeypatch.setattr(model_dht, "_TIMEOUT", 0.1)
    async with asyncio.timeout(1), _connect(helper) as channel:
        channel.write(b"K\x01F" + TAG)
        assert await channel.read(4) == b"K1\x00\x00"
        if second_command:
            channel.write(b"F" + OTHER)
        await channel.ended.wait()


async def test_probe_budget_limits_both_parallelism_and_total_failures(monkeypatch):
    active = peak = probes = 0

    async def unreachable(*_):
        nonlocal active, peak, probes
        active += 1
        probes += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        raise ConnectionError

    monkeypatch.setattr(model_dht, "_find", unreachable)
    seeds = [(("127.0.0.1", 48000 + i), bytes([i]) * 32) for i in range(64)]
    assert await model_dht.lookup(seeds, TAG) == ((), ())
    assert (peak, probes) == (3, 15)


@pytest.mark.parametrize("ip", ["192.168.1.9", "100.120.120.1"])
async def test_only_explicit_own_seed_gets_a_private_alias(monkeypatch, ip):
    key = Ed25519PrivateKey.generate()
    pin = hashlib.sha256(key.public_key().public_bytes_raw()).digest()
    advertised = ("8.8.8.8", 47681), pin
    record = model_dht._sign(key, advertised[0], TAG, int(time()) + 30)
    private = (ip, 47681), pin
    own = peer_helper._SharedLocalSeed(*private) if ip.startswith("100.") else private

    async def mapped(seed, request, timeout):
        assert seed == own and request == b"F" + TAG
        return b"", [record]

    monkeypatch.setattr(model_dht, "_request", mapped)
    assert await model_dht.lookup([private], TAG) == ((), ())
    assert await model_dht.lookup([advertised], TAG, own=own) == ((own,), (own,))


async def test_ipv6_spelling_cannot_bypass_bootstrap_pin(monkeypatch):
    pin = b"p" * 32
    canonical = ("::1", 47681), pin

    async def reply(seed, tag, loopback):
        return [(canonical[0], b"x" * 32)], []

    monkeypatch.setattr(model_dht, "_find", reply)
    seeds = [(("0:0:0:0:0:0:0:1", 47681), pin)]
    assert await model_dht.lookup(seeds, TAG) == ((canonical,), ())


async def test_offline_pin_bindings_cover_seed_inputs_and_transitive_hints(network):
    first, provider = await network(), await network()
    _member(provider)
    first.federation.configured = (provider.seed,)
    protected = {provider.seed[0]: b"x" * 32}
    assert await model_dht.lookup([provider.seed], TAG, bindings=protected) == ((), ())
    assert await model_dht.lookup([first.seed], TAG, bindings=protected) == ((first.seed,), ())
    found = await model_dht.lookup([], TAG, own=provider.seed, bindings=protected)
    assert found == ((provider.seed,), (provider.seed,))
    trusted = dict([provider.seed])
    found = await model_dht.lookup([first.seed], TAG, bindings=trusted)
    assert found[1] == (provider.seed,)


@pytest.mark.parametrize("configured", [False, True])
async def test_replica_respects_an_existing_pin_before_callback(network, configured):
    replica, provider = await network(), await network()
    _member(provider)
    address = provider.seed[0]
    record = model_dht._sign(provider.federation.key, address, TAG, int(time()) + 30)
    if configured:
        replica.federation.configured = ((address, b"x" * 32),)
    else:
        replica.exchange = SimpleNamespace(
            bindings=lambda: {address: b"x" * 32}, close=lambda: None
        )
    with pytest.raises(PermissionError):
        await replica.dht._store(record, address[0])
