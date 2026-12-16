"""Signed public node exchange. All UDP traffic is translated onto loopback."""

import asyncio
from contextlib import AsyncExitStack

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import peer_helper, peer_wire, pool_exchange


@pytest.fixture
async def network(monkeypatch):
    # The real UDP readers and the QUIC helper share one socket per node.
    routes, sources = {}, {}

    class Interface:
        def __init__(self, bind, protocol, *, preferred_port=0):
            self.protocol = protocol
            self.wire = peer_wire.UDP(("127.0.0.1", 0), self)
            self.reader = self.wire.reader
            self.address = bind if bind[1] else ("9.9.9.9", self.wire.address[1])
            routes[self.address] = self.wire.address
            sources[self.wire.address] = self.address
            protocol.connection_made(self)

        def connection_made(self, transport):
            pass

        def datagram_received(self, data, address):
            self.protocol.datagram_received(data, sources[address])

        def sendto(self, data, address):
            if address in routes:
                self.wire.sendto(data, routes[address])

        def close(self):
            self.wire.close()

    monkeypatch.setattr(peer_helper, "UDP", Interface)
    monkeypatch.setattr(pool_exchange, "UDP", Interface)
    async with AsyncExitStack() as stack:

        async def serve(ip, *, key=None, port=47681, operator=True):
            helper = await peer_helper.assist(
                f"{ip}:{port}",
                allow_match=True,
                _operator_key=(key or Ed25519PrivateKey.generate()) if operator else None,
            )
            stack.push_async_callback(helper.close)
            return helper

        yield serve


async def test_only_public_operator_helpers_can_introduce_one_another(network):
    serve = network
    assert (await serve("8.8.8.8")).exchange is not None
    assert (await serve("1.1.1.1", operator=False)).exchange is None
    assert (await serve("192.168.1.8")).exchange is None
    assert (await serve("8.8.4.4", port=47682)).exchange is None


def test_only_public_fixed_port_nodes_with_binary_pins_are_valid():
    pin = b"a" * 32
    assert pool_exchange.valid_seed((("1.1.1.1", 47681), pin))
    assert pool_exchange.valid_seed((("2606:4700::1", 47681), pin))
    for ip in (
        "localhost",
        "127.0.0.1",
        "::1",
        "192.168.1.8",
        "100.64.0.1",
        "169.254.1.1",
        "0.0.0.0",
        "203.0.113.9",
        "2001:db8::1",
        "fe80::1",
        "fd00::1",
        "::ffff:1.1.1.1",
        "239.0.0.1",
        "ff02::1",
        "2606:4700::1%4",
    ):
        assert not pool_exchange.valid_seed(((ip, 47681), pin)), ip
    for seed in (
        None,
        {},
        (None, pin),
        ("1.1.1.1", 47681, pin),
        ((123, 47681), pin),
        (("1.1.1.1", 47681), pin[:-1]),
        (("1.1.1.1", 47681), pin.hex()),
        (("1.1.1.1", 47681.0), pin),
        (("1.1.1.1", 47682), pin),
        (["1.1.1.1", 47681], pin),
        (("1.1.1.1", 47681), bytearray(pin)),
    ):
        assert not pool_exchange.valid_seed(seed), seed


async def wait_known(helper, seed):
    async with asyncio.timeout(1):
        while seed not in helper.exchange.recent():
            await asyncio.sleep(0.005)


async def test_mutual_discovery_and_introduction_never_promote_unverified_hints(network):
    a, b, c = [await network(ip) for ip in ("8.8.8.8", "8.8.4.4", "1.1.1.1")]
    assert await pool_exchange.probe(a.seed, helper=b) == []
    assert b.exchange.recent() == [a.seed]
    await wait_known(a, b.seed)

    assert await pool_exchange.probe(a.seed, helper=c) == [b.seed]
    await wait_known(a, c.seed)
    assert c.exchange.recent() == [a.seed]
    assert b.exchange.recent() == [a.seed]
    assert not any(node.pair_count or node.bytes_forwarded for node in (a, b, c))

    assert await pool_exchange.probe(b.seed, helper=c) == [a.seed]
    await wait_known(b, c.seed)
    assert set(c.exchange.recent()) == {a.seed, b.seed}


async def test_unsigned_outbound_client_only_queries_and_closes_its_socket(network, monkeypatch):
    clients = []
    interface = pool_exchange.UDP

    def temporary(bind, protocol):
        assert bind == ("0.0.0.0", 0)
        clients.append(interface(bind, protocol))
        return clients[-1]

    monkeypatch.setattr(pool_exchange, "UDP", temporary)
    a, b = await network("1.1.1.1"), await network("8.8.8.8")
    await pool_exchange.probe(a.seed, helper=b)
    await wait_known(a, b.seed)
    assert not clients
    assert await pool_exchange.probe(a.seed) == [b.seed]
    assert a.exchange.recent() == [b.seed]
    assert clients[0].reader.done()
    task = asyncio.create_task(pool_exchange.probe((("8.8.4.4", 47681), b"x" * 32)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert clients[1].reader.done()


async def test_wrong_pin_cannot_authenticate_either_side(network, monkeypatch):
    monkeypatch.setattr(pool_exchange, "_TIMEOUT", 0.15)
    a, b = await network("1.1.1.1"), await network("8.8.8.8")
    with pytest.raises((ValueError, OSError)):
        await pool_exchange.probe((a.seed[0], bytes(32)), helper=b)
    assert not b.exchange.recent() and not a.exchange.recent()


async def test_invalid_or_own_seed_never_dialed(network):
    a = await network("1.1.1.1")
    for seed in (a.seed, (("127.0.0.1", 47681), bytes(32)), (("1.1.1.1", 47680), bytes(32))):
        with pytest.raises(ValueError):
            await pool_exchange.probe(seed, helper=a)


async def test_stopping_cancels_pending_probes_and_prevents_reuse(network):
    a = await network("1.1.1.1")
    offline = (("8.8.4.4", 47681), b"x" * 32)
    task = asyncio.create_task(pool_exchange.probe(offline, helper=a))
    await asyncio.sleep(0)
    assert not task.done()
    await a.close()
    await asyncio.wait({task}, timeout=0.25)
    assert task.cancelled()
    with pytest.raises(OSError):
        await pool_exchange.probe(offline, helper=a)


def capture(helper, monkeypatch):
    """Hold datagrams at the UDP boundary to replay, modify and reorder them."""
    sent = asyncio.Queue()
    monkeypatch.setattr(
        helper._transport, "sendto", lambda data, dest: sent.put_nowait((data, dest))
    )
    return sent


async def test_reply_must_match_source_signed_endpoint_signature_and_live_nonce(
    network, monkeypatch
):
    key = Ed25519PrivateKey.generate()
    a, b = await network("1.1.1.1", key=key), await network("8.8.8.8")
    replies = capture(a, monkeypatch)
    pending = asyncio.create_task(pool_exchange.probe(a.seed, helper=b))
    async with asyncio.timeout(1):
        reply, dest = await replies.get()
        assert dest == b.seed[0]
        b.datagram_received(reply, ("8.8.4.4", 47681))
        b.datagram_received(reply[:-1] + bytes([reply[-1] ^ 1]), a.seed[0])
        body = reply[:-64].replace(
            peer_wire.pack_address(a.seed[0]), peer_wire.pack_address(("8.8.4.4", 47681))
        )
        b.datagram_received(body + key.sign(body), a.seed[0])
        await asyncio.sleep(0)
        assert not pending.done() and not b.exchange.recent()
        b.datagram_received(reply, a.seed[0])
        assert await pending == []

        fresh = asyncio.create_task(pool_exchange.probe(a.seed, helper=b))
        next_reply, _ = await replies.get()
        b.datagram_received(reply, a.seed[0])
        await asyncio.sleep(0)
        assert not fresh.done()
        b.datagram_received(next_reply, a.seed[0])
        assert await fresh == []


async def test_only_fresh_verified_services_are_introduced(network, monkeypatch):
    now = 0
    monkeypatch.setattr(pool_exchange, "monotonic", lambda: now)
    a, b = await network("1.1.1.1"), await network("8.8.8.8")
    sent = capture(b, monkeypatch)
    async with asyncio.timeout(1):
        pending = asyncio.create_task(pool_exchange.probe(a.seed, helper=b))
        request, target = await sent.get()
        assert target == a.seed[0]
        a.datagram_received(request, b.seed[0])
        assert await pending == []
        proof, target = await sent.get()
        assert target == a.seed[0]
        a.datagram_received(proof, ("8.8.4.4", 47681))
        a.datagram_received(proof[:-1] + bytes([proof[-1] ^ 1]), b.seed[0])
        assert a.exchange.recent() == []
        now = 10
        a.datagram_received(proof, b.seed[0])
        assert a.exchange.recent() == []

        pending = asyncio.create_task(pool_exchange.probe(a.seed, helper=b))
        request, _ = await sent.get()
        a.datagram_received(request, b.seed[0])
        assert await pending == []
        proof, _ = await sent.get()
        a.datagram_received(proof, b.seed[0])
        assert await pool_exchange.probe(a.seed) == [b.seed]
        now = 3600
        a.datagram_received(proof, b.seed[0])
        assert a.exchange.recent() == []
        assert await pool_exchange.probe(a.seed) == []


async def test_signed_referrals_are_filtered_and_never_forwarded(network, monkeypatch):
    key = Ed25519PrivateKey.generate()
    a, b = await network("1.1.1.1", key=key), await network("8.8.8.8")
    replies = capture(a, monkeypatch)
    pending = asyncio.create_task(pool_exchange.probe(a.seed, helper=b))
    async with asyncio.timeout(1):
        reply, _ = await replies.get()
        hint = (("8.8.4.4", 47681), b"x" * 32)
        body = reply[:-64]
        for address, pin in [
            (("192.168.1.8", 47681), b"y" * 32),
            (("9.9.9.9", 5353), b"z" * 32),
            hint,
            hint,
        ]:
            body += peer_wire.pack_address(address) + pin
        b.datagram_received(body + reply[-64:], a.seed[0])
        await asyncio.sleep(0)
        assert not pending.done()
        sent = capture(b, monkeypatch)
        b.datagram_received(body + key.sign(body), a.seed[0])
        assert await pending == [hint]
        assert b.exchange.recent() == [a.seed]
        assert (await sent.get())[1] == a.seed[0] and sent.empty()


async def test_request_flood_is_limited_and_replies_only_target_observed_public_source(
    network, monkeypatch
):
    monkeypatch.setattr(pool_exchange, "monotonic", lambda: 1.0)
    a, b = await network("1.1.1.1"), await network("8.8.8.8")
    replies, outgoing = capture(a, monkeypatch), capture(b, monkeypatch)
    pending = asyncio.create_task(pool_exchange.probe(a.seed, helper=b))
    async with asyncio.timeout(1):
        request, _ = await outgoing.get()
        observed = ("8.8.4.4", 47681)
        a.datagram_received(request, ("192.168.1.1", 47681))
        a.datagram_received(request[:-1], observed)
        a.datagram_received(request + b"x", observed)
        assert replies.empty()
        for _ in range(100):
            a.datagram_received(request, observed)
        assert 0 < replies.qsize() < 100
        while not replies.empty():
            reply, target = replies.get_nowait()
            assert target == observed and len(reply) <= len(request) <= 1200
        assert a.exchange.recent() == []
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending


async def test_conflicting_pin_cannot_evict_either_live_identity(network, monkeypatch):
    key = Ed25519PrivateKey.generate()
    hub = await network("8.8.8.8")
    a, b = await network("1.1.1.1"), await network("8.8.4.4", key=key)
    for volunteer in (a, b):
        await pool_exchange.probe(hub.seed, helper=volunteer)
        await wait_known(hub, volunteer.seed)
    other = await network("1.1.1.1", key=key)
    outgoing = capture(other, monkeypatch)
    async with asyncio.timeout(1):
        pending = asyncio.create_task(pool_exchange.probe(hub.seed, helper=other))
        request, _ = await outgoing.get()
        hub.datagram_received(request, other.seed[0])
        await pending
        proof, _ = await outgoing.get()
        hub.datagram_received(proof, other.seed[0])
    assert set(hub.exchange.recent()) == {a.seed, b.seed}


async def test_stop_also_closes_query_only_socket_for_other_address_family(network):
    helper = await network("1.1.1.1")
    ipv6 = (("2606:4700::1", 47681), b"x" * 32)
    task = asyncio.create_task(pool_exchange.probe(ipv6, helper=helper))
    await asyncio.sleep(0)
    assert not task.done()
    await helper.close()
    await asyncio.wait({task}, timeout=0.25)
    assert task.cancelled()
    with pytest.raises(OSError):
        await pool_exchange.probe(ipv6, helper=helper)
