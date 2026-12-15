"""Real UDP peers, including a third-party helper. Never use external interfaces."""

import asyncio
import os
import socket
from contextlib import AsyncExitStack
from dataclasses import replace

import pytest

from mycellm.cluster import peer
from mycellm.cluster.peer import assist, host, join
from mycellm.cluster.peer_wire import MAX_FRAME, bind_address, pack_address, scope, unpack_address


@pytest.fixture(autouse=True)
async def cleanup(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(peer, "PUNCH_TIMEOUT", 0.35)
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 2)
    async with AsyncExitStack() as stack:

        async def keep(pending):
            obj = await pending
            stack.push_async_callback(obj.close)
            return obj

        yield keep


async def exchange(a, b):
    async with asyncio.timeout(30):
        for source, dest in [(a, b), (b, a)]:
            payload = os.urandom(1024 * 1024)
            await source.send(payload)
            assert await dest.recv() == payload
    assert a.rtt_ms > 0 and b.rtt_ms > 0
    assert len(a.fingerprint) == 64
    assert a.fingerprint == b.fingerprint
    assert a.peer_fingerprint == b.local_fingerprint
    assert b.peer_fingerprint == a.local_fingerprint


def test_peer_ipv6_addresses():
    assert bind_address("[::1]:46202") == ("::1", 46202)
    for ip, expected in [("::1", "loopback"), ("fd12::1", "lan"), ("2606:4700::1", "wan")]:
        assert scope(ip) == expected
        assert unpack_address(pack_address((ip, 46011))) == (ip, 46011)


def _check_udp6():
    try:
        with (
            socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as a,
            socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as b,
        ):
            a.bind(("::1", 0))
            b.bind(("::1", 0))
            a.settimeout(0.5)
            b.sendto(b"x", a.getsockname())
            assert a.recv(1) == b"x"
    except OSError:
        pytest.skip("OS cannot deliver even raw IPv6 UDP over ::1")


@pytest.mark.parametrize("bind", ["127.0.0.1", "::1"])
async def test_peer_direct(cleanup, bind, caplog):
    if bind == "::1":
        _check_udp6()
    owner = await cleanup(host(bind))
    other = await cleanup(join(owner.invite, allow_lan=True))
    local = await cleanup(owner.accept())
    assert local.route == other.route == "direct"
    await exchange(local, other)
    await other.send(b"do-not-log-plaintext")
    assert await local.recv() == b"do-not-log-plaintext"
    assert owner.invite not in caplog.text
    assert "do-not-log-plaintext" not in caplog.text
    await local.close()
    await asyncio.wait_for(other.wait_closed(), 3)
    with pytest.raises(ConnectionError):
        await other.recv()
    with pytest.raises(ConnectionError):
        await other.send(b"no resume")


async def test_peer_last_available_slot_authenticates_distinct_keys(cleanup, monkeypatch):
    import hashlib

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    keys = [Ed25519PrivateKey.generate() for _ in range(2)]
    pins = [hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest() for key in keys]
    monkeypatch.setattr(peer, "device_key", iter(keys).__next__)
    owner = await cleanup(host("127.0.0.1"))
    owner._endpoint.server.capacity = 1
    b = await cleanup(join(owner.invite, allow_lan=True))
    a = await cleanup(owner.accept())
    assert pins[0] == a.local_fingerprint == b.peer_fingerprint
    assert pins[1] == b.local_fingerprint == a.peer_fingerprint


async def test_peer_accept_fails_if_final_ack_cannot_be_sent(cleanup, monkeypatch):
    from mycellm.cluster.peer_wire import Channel

    send = Channel.write

    def fail_ack(self, data):
        if data == b"+":
            raise ConnectionError("lost final ACK")
        send(self, data)

    owner = await cleanup(host("127.0.0.1"))
    monkeypatch.setattr(Channel, "write", fail_ack)
    with pytest.raises(ConnectionError):
        await join(owner.invite, allow_lan=True)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(owner.accept(), 1)


async def test_peer_pin_ticket_expiry_and_single_use(cleanup, monkeypatch):
    owner = await cleanup(host("127.0.0.1"))
    code = peer._Invite.parse(owner.invite)
    for tampered in [
        replace(code, pin=os.urandom(32)),
        replace(code, secret=os.urandom(32)),
        replace(code, expires=1),
    ]:
        with pytest.raises(PermissionError):
            await join(tampered.encode(), allow_lan=True)
    link = await cleanup(join(owner.invite, allow_lan=True))
    await cleanup(owner.accept())
    with pytest.raises(ValueError):
        await link.send(b"x" * (MAX_FRAME + 1))
    with pytest.raises(RuntimeError):
        await owner.accept()
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 0.25)
    with pytest.raises(OSError):
        await join(owner.invite, allow_lan=True)


async def test_peer_timeout_and_close_release_waiters(cleanup, monkeypatch):
    monkeypatch.setattr(peer, "INVITE_TTL", 0.1)
    owner = await cleanup(host("127.0.0.1"))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(owner.accept(), 1)
    monkeypatch.setattr(peer, "INVITE_TTL", 600)
    owner = await cleanup(host("127.0.0.1"))
    pending = asyncio.create_task(owner.accept())
    await asyncio.sleep(0)
    await owner.close()
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(pending, 1)
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 0.2)
    with pytest.raises(TimeoutError):
        await join(owner.invite, allow_lan=True)


async def test_peer_strict_input(cleanup):
    for bind in [
        "bad",
        "localhost",
        "127.0.0.1:22",
        "0.0.0.0",
        "ff02::1",
        "169.254.169.254",
        "255.255.255.255",
        "::ffff:127.0.0.1",
    ]:
        with pytest.raises(ValueError):
            await host(bind)
    for invalid in ["", "127.0.0.1:9001", "CC1." + "a" * 2048]:
        with pytest.raises(ValueError):
            await join(invalid)
    owner = await cleanup(host("127.0.0.1"))
    with pytest.raises(PermissionError):
        await join(owner.invite)


async def test_peer_helper_quota_and_pin(cleanup):
    helper = await cleanup(assist("127.0.0.1", max_pairs=1))
    with pytest.raises(PermissionError):
        await host("127.0.0.1", helper.address[:-64] + "0" * 64)
    owner = await cleanup(host("127.0.0.1", helper.address))
    with pytest.raises(ConnectionError):
        await host("127.0.0.1", helper.address)
    await owner.close()
    async with asyncio.timeout(2):
        while helper.pair_count:
            await asyncio.sleep(0.01)
    await cleanup(host("127.0.0.1", helper.address))


async def test_peer_helper_expiry_and_invalid_room(cleanup):
    helper = await cleanup(assist("127.0.0.1", max_seconds=1))
    owner = await cleanup(host("127.0.0.1", helper.address))
    wrong_room = replace(peer._Invite.parse(owner.invite), token=os.urandom(32))
    with pytest.raises(ConnectionError):
        await join(wrong_room.encode(), allow_lan=True)
    assert helper.pair_count == 1 and helper.bytes_forwarded == 0
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(owner.accept(), 3)
    assert helper.pair_count == 0


async def test_peer_simultaneous_join_and_malformed_frame(cleanup):
    owner = await cleanup(host("127.0.0.1"))
    results = await asyncio.gather(
        *(join(owner.invite, allow_lan=True) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(result, OSError) for result in results) == 1
    (other,) = [result for result in results if isinstance(result, peer.Link)]
    try:
        local = await cleanup(owner.accept())
        other._channel.write((MAX_FRAME + 1).to_bytes(4))
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(local.recv(), 3)
    finally:
        await other.close()


async def test_peer_punch_same_port_and_release_helper(cleanup):
    helper = await cleanup(assist("127.0.0.1"))
    owner = await cleanup(host("127.0.0.1", helper.address))
    other = await cleanup(join(owner.invite, allow_lan=True))
    local = await cleanup(owner.accept())
    assert other.route == local.route == "punch"
    assert other._channel.address == owner._endpoint.address
    assert local._channel.address == other._endpoint.address
    await helper.close()
    await exchange(local, other)


@pytest.fixture
def blocked(monkeypatch):
    # Simulate a NAT which drops every non-helper packet in both directions.
    monkeypatch.setattr(peer._Endpoint, "_send_direct", lambda *args: None)


async def test_peer_relay_encryption_and_tampering(cleanup, blocked, monkeypatch):
    helper = await cleanup(assist("127.0.0.1"))
    owner = await cleanup(host("127.0.0.1", helper.address))
    packets = []
    forward = helper._forward

    def capture(*args):
        data = args[-1]
        packets.append(data)
        if len(packets) in (40, 140):
            data = data[:-1] + bytes([data[-1] ^ 1])
        if len(packets) == 80:
            forward(*args[:-1], data)
        forward(*args[:-1], data)

    monkeypatch.setattr(helper, "_forward", capture)
    other = await cleanup(join(owner.invite, allow_lan=True))
    local = await cleanup(owner.accept())
    assert local.route == other.route == "relay"
    msg = b"secret prompt never shared with helper"
    await local.send(msg)
    assert await other.recv() == msg
    await exchange(local, other)
    assert len(packets) > 1000
    secret = peer._Invite.parse(owner.invite).secret
    assert all(msg not in packet and secret not in packet for packet in packets)
    await helper.close()
    await asyncio.wait_for(local.wait_closed(), 3)
    await asyncio.wait_for(other.wait_closed(), 3)


@pytest.mark.parametrize("disable_host", [True, False])
async def test_peer_either_side_can_disable_relay(cleanup, blocked, disable_host):
    helper = await cleanup(assist("127.0.0.1"))
    owner = await cleanup(host("127.0.0.1", helper.address, allow_relay=not disable_host))
    with pytest.raises(TimeoutError):
        await join(owner.invite, allow_relay=disable_host, allow_lan=True)
    assert helper.bytes_forwarded == 0


async def test_peer_relay_traffic_cap(cleanup, blocked):
    helper = await cleanup(assist("127.0.0.1", max_bytes=64 * 1024))
    owner = await cleanup(host("127.0.0.1", helper.address))
    other = await cleanup(join(owner.invite, allow_lan=True))
    local = await cleanup(owner.accept())
    await local.send(os.urandom(1024 * 1024))
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(other.recv(), 3)
    assert 0 < helper.bytes_forwarded <= 64 * 1024
    assert not helper.pair_count
