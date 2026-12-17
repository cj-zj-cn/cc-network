"""Operator identity and public seed publication, without external traffic."""

import asyncio
import hashlib
import json
import socket
from contextlib import AsyncExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import peer, peer_helper, peer_wire, pool_discovery, pool_exchange, pool_node


def test_shared_ipv4_is_distinct_from_lan_and_public_addresses():
    for ip in ("100.64.0.0", "100.90.1.8", "100.127.255.255"):
        assert peer_wire.is_shared_ipv4(ip)
        with pytest.raises(ValueError):
            peer_wire.scope(ip)
    for ip in ("100.63.255.255", "100.128.0.0", "192.168.1.8", "::ffff:100.64.0.1", "bad"):
        assert not peer_wire.is_shared_ipv4(ip)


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


@pytest.mark.parametrize("bind_ip", ["192.168.1.8", "0.0.0.0"])
async def test_cli_writes_windows_manifest_and_releases_listener_on_shutdown(
    sessions, tmp_path, monkeypatch, bind_ip
):
    port = unused_port()

    def loopback(bind, protocol, **options):
        assert bind == (bind_ip, 47681)
        return peer_wire.UDP(("127.0.0.1", port), protocol, **options)

    monkeypatch.setattr(peer_helper, "UDP", loopback)
    output = tmp_path / "cc-nodes.json"
    task = asyncio.create_task(
        pool_node._run_cli(bind_ip, "1.1.1.1", output, allow_relay=True)
    )
    try:
        async with asyncio.timeout(5):
            while not output.exists() and not task.done():
                await asyncio.sleep(0)
        if task.done():
            await task
        (address, pin), = pool_discovery.seeds(output)
        assert address == ("1.1.1.1", 47681)
        assert len(pin) == 32
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", port))


def test_cli_defaults_to_ipv4_wildcard_and_uses_explicit_public_override(monkeypatch, tmp_path):
    detected = []

    def detect():
        detected.append(True)
        return "1.1.1.1"

    calls = []

    async def run(bind, public_ipv4, output, *, allow_relay):
        calls.append((bind, public_ipv4, output, allow_relay))

    monkeypatch.setattr(pool_node, "_detect_public_ipv4", detect)
    monkeypatch.setattr(pool_node, "_run_cli", run)
    output = tmp_path / "cc-nodes.json"
    assert pool_node.main(["--output", str(output)]) == 0
    assert pool_node.main(["--output", str(output), "--public-ipv4", "8.8.8.8"]) == 0
    assert detected == [True]
    assert calls == [("0.0.0.0", ip, output, True) for ip in ("1.1.1.1", "8.8.8.8")]


@pytest.fixture(params=["192.168.1.8", "100.90.1.8"])
def lan_ip(request):
    return request.param


@pytest.fixture
def mapped_network(monkeypatch, lan_ip):
    # Translate addresses at the UDP boundary. All real packets stay on loopback.
    public = ("1.1.1.1", 47681)
    private = (lan_ip, 47681)
    local = (lan_ip, 49800)
    remote = ("8.8.8.8", 49801)
    outsider = (lan_ip[:-1] + "9", 49802)
    routes, sources = {}, {}
    probes = []

    class Interface:
        def __init__(self, bind, protocol, *, preferred_port=0):
            self.protocol = protocol
            self.address = {0: private, 47681: local, 49800: local, 49801: remote, 49802: outsider}[
                preferred_port
            ]
            if self.address == private:
                assert bind == private
            elif self.address == local and lan_ip == "100.90.1.8":
                assert bind == (lan_ip, 0)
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


async def test_mapped_operator_advertises_only_its_public_address(sessions, mapped_network, lan_ip):
    node = await pool_node.serve(f"{lan_ip}:47681", "1.1.1.1")
    sessions.push_async_callback(node.close)
    assert node.local_seed == ((lan_ip, 47681), node.seed[1])
    assert node.seed == (("1.1.1.1", 47681), node.seed[1])
    assert peer_helper.parse_helper(node.address) == node.seed
    assert node.exchange is not None
    assert not pool_exchange.valid_seed(node.local_seed)


async def test_shared_interface_requires_operator_fixed_port_and_public_mapping(
    sessions, monkeypatch
):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid mapping reached the network")

    monkeypatch.setattr(peer, "UDP", unexpected)
    monkeypatch.setattr(peer_helper, "UDP", unexpected)
    ip = "100.90.1.8"
    bind = f"{ip}:47681"
    for public in ("", "100.90.1.9", "10.0.0.1", "2606:4700::1", "bad"):
        with pytest.raises(ValueError):
            await pool_node.serve(bind, public)
    with pytest.raises(ValueError):
        await pool_node.serve(f"{ip}:47682", "1.1.1.1")
    with pytest.raises(ValueError):
        await peer.host(bind, public_ipv4="1.1.1.1")
    with pytest.raises(ValueError):
        await peer.assist(bind, public_ipv4="1.1.1.1", allow_match=True)
    with pytest.raises(ValueError):
        peer_wire.bind_address(bind, wildcard=True)


@pytest.mark.parametrize("lan_ip", ["100.90.1.8"])
async def test_shared_operator_seed_is_local_only(sessions, mapped_network, lan_ip, monkeypatch):
    node = await pool_node.serve(lan_ip, "1.1.1.1")
    sessions.push_async_callback(node.close)
    address, pin = node.local_seed

    def unexpected(*args, **kwargs):
        pytest.fail("untrusted or unauthorized address reached the network")

    monkeypatch.setattr(peer, "UDP", unexpected)
    with pytest.raises(ValueError):
        peer_wire.pack_address(address)
    raw = peer_wire.ADDRESS.pack(4, socket.inet_aton(lan_ip), 47681)
    with pytest.raises(ValueError):
        peer_wire.unpack_address(raw)
    with pytest.raises(ValueError):
        peer_helper.resolve_seed(node.local_seed)
    with pytest.raises(ValueError):
        peer_helper.parse_helper(f"CC-H1.{raw.hex()}.{pin.hex()}")
    with pytest.raises(ValueError):
        await peer.match((address, pin), "aa" * 32, 8, 4, allow_lan=True)
    for bad in (
        node.local_seed._replace(pin=pin[:-1]),
        node.local_seed._replace(address=(lan_ip, 47682)),
        node.local_seed._replace(address=("1.1.1.1", 47681)),
    ):
        with pytest.raises(ValueError):
            await peer.match(bad, "aa" * 32, 8, 4, allow_lan=True)
    with pytest.raises(PermissionError):
        await peer.match(node.local_seed, "aa" * 32, 8, 4)
    with pytest.raises(PermissionError):
        await peer.match(node.local_seed, "aa" * 32, 8, 4, allow_lan=True, allow_relay=False)


@pytest.mark.parametrize("lan_ip", ["100.90.1.8"])
@pytest.mark.parametrize("fault", ["no_challenge", "direct"])
async def test_shared_registration_requires_challenge_and_relay_only(
    sessions, mapped_network, lan_ip, monkeypatch, fault
):
    node = await pool_node.serve(lan_ip, "1.1.1.1")
    sessions.push_async_callback(node.close)

    async def skip_challenge(channel, offer):
        channel.write(b"H")

    def send_direct(channel, relay, offer):
        other = replace(offer, pin=b"x" * 32, key=b"z" * 32)
        # The mode alone must be refused before the client even reads a candidate.
        channel.write(b"T" + other.encode() + b"\x01")

    if fault == "no_challenge":
        monkeypatch.setattr(node, "_verify_local", skip_challenge)
    else:
        monkeypatch.setattr(node, "_wait", send_direct)
    async with asyncio.timeout(2):
        with pytest.raises(PermissionError):
            await peer.match(node.local_seed, "aa" * 32, 8, 4, allow_lan=True, preferred_port=49800)
    assert not mapped_network


@pytest.mark.parametrize("local_first", [True, False])
async def test_operator_can_contribute_without_nat_loopback(
    sessions, mapped_network, monkeypatch, local_first, lan_ip
):
    node = await pool_node.serve(lan_ip, "1.1.1.1")
    sessions.push_async_callback(node.close)
    assert pool_discovery.local_seed(node.local_seed)
    monkeypatch.setattr(peer, "device_key", Ed25519PrivateKey.generate)

    def participant(local):
        if local:
            return pool_discovery.find_live(
                SimpleNamespace(snapshot=list), node.local_seed, "aa" * 32, 8, 4, True
            )
        return peer.match(node.seed, "aa" * 32, 8, 4, preferred_port=49801)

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
    sessions, mapped_network, tmp_path, monkeypatch, blocked, lan_ip
):
    node = await pool_node.serve(lan_ip, "1.1.1.1", allow_relay=blocked != "node")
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
