"""Operator identity and public seed publication, without external traffic."""

import asyncio
import hashlib
import json
import socket
from contextlib import AsyncExitStack

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import peer, peer_helper, peer_wire


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    async with AsyncExitStack() as stack:
        yield stack


def unused_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def test_pinned_seed_matches_only_authenticated_links(sessions):
    helper = await peer.assist("127.0.0.1", allow_match=True)
    sessions.push_async_callback(helper.close)
    seed = peer_helper.parse_helper(helper.address)
    digest = "ab" * 32
    async with asyncio.timeout(5):
        with pytest.raises(PermissionError):
            await peer.match((seed[0], bytes(32)), digest, 32, 16, allow_lan=True)
        (a, first), (b, second) = await asyncio.gather(
            peer.match(seed, digest, 32, 16, allow_lan=True),
            peer.match(seed, digest.upper(), 32, 16, allow_lan=True),
        )
        for link in (a, b):
            sessions.push_async_callback(link.close)
        assert {first, second} == {"head", "tail"}
        assert a.matched_digest == b.matched_digest == digest
        assert a.fingerprint == b.fingerprint
        owner = await peer.host("127.0.0.1")
        sessions.push_async_callback(owner.close)
        links = await asyncio.gather(owner.accept(), peer.join(owner.invite, allow_lan=True))
        for link in links:
            sessions.push_async_callback(link.close)
            assert getattr(link, "matched_digest", None) is None


async def test_typed_seeds_require_valid_addresses_pins_and_explicit_local_access(sessions):
    pin = bytes(32)
    for seed in [
        (("127.0.0.1", 47681), pin[:31]),
        (("127.0.0.1", 47681), pin.hex()),
        (("127.0.0.1", 22), pin),
        (("127.0.0.1", 65536), pin),
        (("::ffff:127.0.0.1", 47681), pin),
        (("0.0.0.0", 47681), pin),
        (("localhost", 47681), pin),
        ((123, 47681), pin),
        (("127.0.0.1",), pin),
    ]:
        with pytest.raises(ValueError):
            await peer.match(seed, "cd" * 32, 12, 6, allow_lan=True)
    with pytest.raises(PermissionError):
        await peer.match((("127.0.0.1", 47681), pin), "cd" * 32, 12, 6)


async def test_operator_restarts_with_distinct_pinned_identity_and_accepts_only_match(
    sessions, tmp_path
):
    from mycellm.cluster import pool_node

    port = unused_port()
    bind = f"127.0.0.1:{port}"
    first = await pool_node.serve(bind)
    await first.close()
    second = await pool_node.serve(bind, allow_relay=False)
    sessions.push_async_callback(second.close)
    assert second.seed == first.seed
    assert second.local_seed == second.seed
    assert second.seed[0] == ("127.0.0.1", port)
    device = hashlib.sha256(peer.device_key().public_key().public_bytes_raw()).digest()
    assert device != second.seed[1]
    with pytest.raises(ConnectionError):
        await peer.host("127.0.0.1", second.address)
    with pytest.raises(ValueError):
        pool_node.export(second, tmp_path / "public.json")
    assert not (tmp_path / "public.json").exists()
    async with asyncio.timeout(5):
        results = await asyncio.gather(
            *(
                peer.match(first.seed, "ef" * 32, 4, 2, allow_lan=True, preferred_port=port)
                for _ in range(2)
            )
        )
        for link, _ in results:
            sessions.push_async_callback(link.close)
            assert link.route == "punch"
            assert link.matched_digest == "ef" * 32


async def test_export_public_metadata_only_and_refresh_mapped_address(
    sessions, tmp_path, monkeypatch
):
    from mycellm.cluster import pool_node

    def loopback(bind, protocol, **options):
        assert bind == ("192.168.1.8", 47681)
        return peer_wire.UDP(("127.0.0.1", 0), protocol, **options)

    monkeypatch.setattr(peer_helper, "UDP", loopback)
    path = tmp_path / "seeds.json"
    pins = set()
    for public_ip in ("1.1.1.1", "8.8.8.8"):
        node = await pool_node.serve("192.168.1.8", public_ip)
        sessions.push_async_callback(node.close)
        pins.add(node.seed[1])
        pool_node.export(node, path)
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "version": 1,
            "nodes": [{"ip": public_ip, "port": 47681, "sha256": node.seed[1].hex()}],
        }
        await node.close()
    assert len(pins) == 1
    path.write_text("unrelated", encoding="utf-8")
    node = await pool_node.serve("192.168.1.8", "8.8.8.8")
    sessions.push_async_callback(node.close)
    with pytest.raises(ValueError):
        pool_node.export(node, path)
    assert path.read_text(encoding="utf-8") == "unrelated"
    other = {"ip": "1.1.1.1", "port": 47681, "sha256": "00" * 32}
    for nodes in ([other], [other, other]):
        previous = json.dumps({"version": 1, "nodes": nodes})
        path.write_text(previous, encoding="utf-8")
        with pytest.raises(ValueError):
            pool_node.export(node, path)
        assert path.read_text(encoding="utf-8") == previous
    transient = await peer.assist("192.168.1.8:47681", public_ipv4="1.1.1.1", allow_match=True)
    sessions.push_async_callback(transient.close)
    with pytest.raises(ValueError):
        pool_node.export(transient, tmp_path / "transient.json")


@pytest.fixture
def mapped_network(monkeypatch):
    # Translate addresses at the UDP boundary. All real packets stay on loopback.
    public = ("1.1.1.1", 47681)
    private = ("192.168.1.8", 47681)
    local = ("192.168.1.8", 49800)
    remote = ("8.8.8.8", 49801)
    outsider = ("192.168.1.9", 49802)
    routes, sources = {}, {}
    probes = []

    class Interface:
        def __init__(self, bind, protocol, *, preferred_port=0):
            self.protocol = protocol
            self.address = {0: private, 49800: local, 49801: remote, 49802: outsider}[
                preferred_port
            ]
            self.wire = peer_wire.UDP(("127.0.0.1", 0), self)
            self.reader = self.wire.reader
            routes[self.address] = self.wire.address
            sources[self.wire.address] = self.address
            if self.address == private:
                routes[public] = self.wire.address
            protocol.connection_made(self)

        def connection_made(self, transport):
            pass

        def datagram_received(self, data, address):
            source = sources[address]
            if source == private and self.address == remote:
                source = public
            self.protocol.datagram_received(data, source)

        def sendto(self, data, address):
            if self.address != private and address not in (private, public):
                probes.append(address)
                return
            self.wire.sendto(data, routes[address])

        def close(self):
            self.wire.close()

    monkeypatch.setattr(peer_helper, "UDP", Interface)
    monkeypatch.setattr(peer, "UDP", Interface)
    return probes


@pytest.mark.parametrize("local_first", [True, False])
async def test_operator_can_contribute_without_nat_loopback(
    sessions, mapped_network, monkeypatch, local_first
):
    from mycellm.cluster import pool_node

    node = await pool_node.serve("192.168.1.8", "1.1.1.1")
    sessions.push_async_callback(node.close)
    assert node.local_seed == (("192.168.1.8", 47681), node.seed[1])
    monkeypatch.setattr(peer, "device_key", Ed25519PrivateKey.generate)

    def participant(local):
        seed = node.local_seed if local else node.seed
        return peer.match(
            seed, "aa" * 32, 8, 4, allow_lan=local, preferred_port=49800 if local else 49801
        )

    async with asyncio.timeout(5):
        waiting = asyncio.create_task(participant(local_first))
        try:
            while not node.pair_count and not waiting.done():
                await asyncio.sleep(0.01)
            (a, first), (b, second) = await asyncio.gather(waiting, participant(not local_first))
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        sessions.push_async_callback(a.close)
        sessions.push_async_callback(b.close)
        assert {first, second} == {"head", "tail"}
        assert a.route == b.route == "relay"
        assert a.fingerprint == b.fingerprint
        assert a._endpoint.candidate is None and b._endpoint.candidate is None
        await a.send(b"verified")
        assert await b.recv() == b"verified"
        assert node.bytes_forwarded > 0
        assert not mapped_network


@pytest.mark.parametrize("blocked", ["node", "local", "outsider", "identity", "forged"])
async def test_mapped_node_rejects_unauthorized_local_registration(
    sessions, mapped_network, tmp_path, monkeypatch, blocked
):
    from mycellm.cluster import pool_node

    node = await pool_node.serve("192.168.1.8", "1.1.1.1", allow_relay=blocked != "node")
    sessions.push_async_callback(node.close)
    if blocked == "identity":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "other-user"))
    if blocked == "forged":
        monkeypatch.setattr(pool_node, "sign_local", lambda *_: bytes(64))
    async with asyncio.timeout(3):
        with pytest.raises((ConnectionError, PermissionError)):
            await peer.match(
                node.local_seed,
                "aa" * 32,
                8,
                4,
                allow_lan=True,
                allow_relay=blocked != "local",
                preferred_port=49802 if blocked == "outsider" else 49800,
            )
    assert not node.pair_count and not node.bytes_forwarded and not mapped_network
