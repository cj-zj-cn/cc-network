"""Public-model matching over real loopback UDP, without invitations."""

import asyncio
import hashlib
import os
import socket
from contextlib import AsyncExitStack
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import peer, peer_helper, peer_wire

MODEL = "ab" * 32


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(peer, "PUNCH_TIMEOUT", 0.4)
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 2)
    async with AsyncExitStack() as stack:
        yield stack


async def start(sessions, **limits):
    helper = await peer.assist("127.0.0.1", allow_match=True, **limits)
    sessions.push_async_callback(helper.close)
    return helper


def contribute(sessions, helper, digest=MODEL, layers=32, capacity=16, **options):
    async def run():
        link, side = await peer.match(
            helper.address, digest, layers, capacity, allow_lan=True, **options
        )
        sessions.push_async_callback(link.close)
        return link, side

    task = asyncio.create_task(run())

    async def cancel():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    sessions.push_async_callback(cancel)
    return task


async def wait_count(helper, count):
    async with asyncio.timeout(3):
        while helper.pair_count != count:
            await asyncio.sleep(0.01)


async def test_match_authenticates_both_devices_and_releases_helper(sessions, monkeypatch):
    keys = [Ed25519PrivateKey.generate() for _ in range(2)]
    pins = {hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest() for key in keys}
    monkeypatch.setattr(peer, "device_key", iter(keys).__next__)
    helper = await start(sessions, max_pairs=1)
    async with asyncio.timeout(5):
        (a, first), (b, second) = await asyncio.gather(
            contribute(sessions, helper, capacity=10),
            contribute(sessions, helper, capacity=22),
        )
        assert {first, second} == {"head", "tail"}
        assert a.route == b.route == "punch"
        assert a.fingerprint == b.fingerprint
        assert {a.local_fingerprint, a.peer_fingerprint} == pins
        assert a.local_fingerprint == b.peer_fingerprint
        assert b.local_fingerprint == a.peer_fingerprint
        await wait_count(helper, 0)
        assert helper.bytes_forwarded == 0
        await helper.close()
        await a.send(b"still connected")
        assert await b.recv() == b"still connected"


async def test_match_skips_incompatible_offers_and_keeps_pairs_isolated(sessions):
    helper = await start(sessions, max_pairs=4)
    waiting = [
        contribute(sessions, helper, digest="ac" * 32),
        contribute(sessions, helper, layers=31),
        contribute(sessions, helper, capacity=15),
        contribute(sessions, helper, capacity=16),
    ]
    await wait_count(helper, 4)
    assert not any(task.done() for task in waiting)
    exact = contribute(sessions, helper, capacity=16)
    await wait_count(helper, 3)
    joins = [
        contribute(sessions, helper, digest="ac" * 32),
        contribute(sessions, helper, layers=31),
        contribute(sessions, helper, capacity=17),
        exact,
    ]
    async with asyncio.timeout(5):
        results = await asyncio.gather(*waiting, *joins)
        assert len({link.fingerprint for link, _ in results}) == 4
        for a, b in zip(results[:4], results[4:]):
            assert a[0].fingerprint == b[0].fingerprint
            assert a[1] != b[1]


async def test_match_quota_cancel_and_expiry(sessions):
    helper = await start(sessions, max_pairs=1, max_seconds=1)
    waiting = contribute(sessions, helper)
    await wait_count(helper, 1)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(contribute(sessions, helper, digest="cc" * 32), 2)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await wait_count(helper, 0)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(contribute(sessions, helper), 3)
    assert helper.pair_count == 0


async def test_match_disabled_on_invite_helper_and_vice_versa(sessions):
    private = await peer.assist("127.0.0.1")
    sessions.push_async_callback(private.close)
    public = await start(sessions)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(contribute(sessions, private), 3)
    with pytest.raises(ConnectionError):
        await peer.host("127.0.0.1", public.address)
    assert private.pair_count == public.pair_count == 0


async def test_match_checks_helper_scope_pin_and_input(sessions):
    helper = await start(sessions)
    with pytest.raises(PermissionError):
        await peer.match(helper.address, MODEL, 32, 16)
    with pytest.raises(PermissionError):
        await peer.match(helper.address[:-64] + "00" * 32, MODEL, 32, 16, allow_lan=True)
    for digest, layers, capacity in [
        ("zz" * 32, 32, 16),
        (MODEL[:62], 32, 16),
        (MODEL, 1, 1),
        (MODEL, 513, 16),
        (MODEL, 32, 0),
        (MODEL, 32, True),
        (MODEL, 32, 33),
    ]:
        with pytest.raises(ValueError):
            await asyncio.wait_for(contribute(sessions, helper, digest, layers, capacity), 1)
    assert helper.pair_count == 0


@pytest.fixture
def blocked(monkeypatch):
    monkeypatch.setattr(peer._Endpoint, "_send_direct", lambda *args: None)


@pytest.mark.parametrize("reply", ["role", "model", "scope", "partial"])
async def test_client_rejects_invalid_helper_response(sessions, monkeypatch, blocked, reply):
    helper = await start(sessions)
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 0.5)

    def invalid(channel, relay, offer):
        other = replace(offer, key=os.urandom(32))
        if reply == "role":
            channel.write(b"X")
        elif reply == "model":
            channel.write(b"T" + replace(other, tag=os.urandom(32)).encode())
        elif reply == "scope":
            candidate = peer_wire.pack_address(("10.1.2.3", 47681))
            channel.write(b"T" + other.encode() + b"\x00" + candidate)
        else:
            channel.write(b"H" + other.encode())  # withhold the candidate

    monkeypatch.setattr(helper, "_wait", invalid)
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError if reply == "partial" else PermissionError):
            await contribute(sessions, helper)
    assert helper.bytes_forwarded == 0


async def test_tampered_compatible_capacity_breaks_signed_pairing(sessions, monkeypatch):
    helper = await start(sessions)
    pair = helper._pair

    def tamper(token, channel, relay, offer):
        pair(token, channel, relay, replace(offer, capacity=17))

    monkeypatch.setattr(helper, "_pair", tamper)
    async with asyncio.timeout(5):
        results = await asyncio.gather(
            contribute(sessions, helper), contribute(sessions, helper), return_exceptions=True
        )
        assert all(isinstance(result, OSError) for result in results)
        await wait_count(helper, 0)


async def test_match_relay_encrypts_and_enforces_quota(sessions, blocked, monkeypatch):
    helper = await start(sessions, max_bytes=64 * 1024)
    packets = []
    forward = helper._forward

    def capture(token, source, packet):
        packets.append(packet)
        forward(token, source, packet)

    monkeypatch.setattr(helper, "_forward", capture)
    async with asyncio.timeout(6):
        (a, _), (b, _) = await asyncio.gather(*(contribute(sessions, helper) for _ in range(2)))
        assert a.route == b.route == "relay"
        message = b"private model output"
        await b.send(message)
        assert await a.recv() == message
        assert packets and all(message not in data for data in packets)
        await a.send(os.urandom(128 * 1024))
        with pytest.raises(ConnectionError):
            await b.recv()
        assert 0 < helper.bytes_forwarded <= 64 * 1024
        assert helper.pair_count == 0


@pytest.mark.parametrize("disabled", ["head", "tail", "helper"])
async def test_match_relay_requires_all_participants(sessions, blocked, disabled):
    helper = await start(sessions, allow_relay=disabled != "helper")
    a = contribute(sessions, helper, allow_relay=disabled != "head")
    await wait_count(helper, 1)
    b = contribute(sessions, helper, allow_relay=disabled != "tail")
    async with asyncio.timeout(3):
        with pytest.raises(TimeoutError):
            await b
        with pytest.raises(ConnectionError):
            await a
    assert helper.bytes_forwarded == 0
    await wait_count(helper, 0)


async def test_invite_helper_can_forbid_relay(sessions, blocked):
    helper = await peer.assist("127.0.0.1", allow_relay=False)
    sessions.push_async_callback(helper.close)
    owner = await peer.host("127.0.0.1", helper.address)
    sessions.push_async_callback(owner.close)
    with pytest.raises(TimeoutError):
        await peer.join(owner.invite, allow_lan=True)
    assert helper.bytes_forwarded == 0
    await wait_count(helper, 0)


async def test_direct_listener_drops_out_of_scope_before_quic_retry(sessions, monkeypatch):
    owner = await peer.host("127.0.0.1")
    sessions.push_async_callback(owner.close)
    # Inject the real QUIC Initial with untrusted source addresses, keeping every
    # datagram in-process. A server sending even a stateless Retry leaks a response.
    sources = ["10.2.3.4", "1.1.1.1", "169.254.1.2", "0.0.0.0", "224.0.0.1", "::ffff:127.0.0.1"]
    responses = []

    def inject(endpoint, data, address):
        if endpoint is owner._endpoint:
            responses.append(address)
        else:
            for ip in sources:
                owner._endpoint.datagram_received(data, (ip, 45321))

    monkeypatch.setattr(peer._Endpoint, "_send_direct", inject)
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 0.25)
    with pytest.raises(TimeoutError):
        await peer.join(owner.invite, allow_lan=True)
    assert not responses


@pytest.mark.parametrize("factory", [peer.host, peer.assist])
async def test_mapped_ipv4_only_advertises_wan_with_fixed_udp_port(sessions, monkeypatch, factory):
    # Replace only the private interface with loopback. Never send to the advertised IP.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    def loopback(bind, protocol, **options):
        assert bind == ("192.168.1.50", port)
        return peer_wire.UDP(("127.0.0.1", port), protocol, **options)

    monkeypatch.setattr(peer if factory == peer.host else peer_helper, "UDP", loopback)
    server = await factory(f"192.168.1.50:{port}", public_ipv4="1.1.1.1")
    sessions.push_async_callback(server.close)
    if factory == peer.host:
        code = peer._Invite.parse(server.invite)
        assert code.address == ("1.1.1.1", port)
        assert peer.invitation_scope(server.invite) == "wan"
        local = replace(code, address=("127.0.0.1", port)).encode()
        monkeypatch.setattr(peer, "UDP", peer_wire.UDP)
        monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 0.35)
        with pytest.raises(TimeoutError):
            await peer.join(local, allow_lan=True)
    else:
        address, pin = peer_helper.parse_helper(server.address)
        assert address == ("1.1.1.1", port)
        # A mapped helper accepts WAN participants only, even if addressed locally.
        local = peer_wire.pack_address(("127.0.0.1", port)).hex()
        with pytest.raises(ConnectionError):
            await peer.host("127.0.0.1", f"CC-H1.{local}.{pin.hex()}")
        assert not server.pair_count


@pytest.mark.parametrize("factory", [peer.host, peer.assist])
async def test_mapped_ipv4_rejects_unroutable_and_ambiguous_config(sessions, factory):
    bind = "192.168.1.50:47681"
    for ip in ("127.0.0.1", "10.0.0.1", "100.64.2.3", "255.255.255.255", "2606:4700::1", "bad"):
        with pytest.raises(ValueError):
            await factory(bind, public_ipv4=ip)
    for invalid in ("127.0.0.1:47681", "[fd12::1]:47681", "192.168.1.50", "1.1.1.1:47681"):
        with pytest.raises(ValueError):
            await factory(invalid, public_ipv4="1.1.1.1")


async def test_mapped_invite_cannot_also_use_a_helper(sessions):
    helper = await start(sessions)
    with pytest.raises(ValueError):
        await peer.host("192.168.1.50:47681", helper.address, public_ipv4="1.1.1.1")
    assert not helper.pair_count
