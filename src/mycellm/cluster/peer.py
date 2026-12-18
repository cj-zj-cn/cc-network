"""One end-to-end QUIC connection via a private invitation or public model match.

Keep Host alive while using its Link. A successful pairing conveys no inference
permission. A matched model digest authenticates the handshake, not model ownership.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
import struct
from dataclasses import dataclass
from time import monotonic, perf_counter, time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

from .peer_helper import (
    Helper,
    MatchOffer,
    Seed,
    _SharedLocalSeed,
    assist,
    mapped_address,
    parse_helper,
    resolve_seed,
)
from .peer_identity import device_key
from .peer_wire import (
    ADDRESS,
    ASSIST,
    HANDSHAKE_TIMEOUT,
    MAX_FRAME,
    PAIR,
    UDP,
    Server,
    bind_address,
    client,
    is_shared_ipv4,
    pack_address,
    scope,
    unpack_address,
)

__all__ = ["Helper", "Host", "Link", "assist", "host", "join", "match"]

INVITE_TTL = 600
CONNECT_TIMEOUT = 5
PUNCH_TIMEOUT = 2.5
_INVITE_HEADER = struct.Struct("!32s32sQ19s")
_ROUTES = ("direct", "punch", "relay")


@dataclass(frozen=True, repr=False)
class _Invite:
    pin: bytes
    secret: bytes
    expires: int
    address: tuple[str, int]
    helper_pin: bytes = b""
    token: bytes = b""

    def encode(self):
        head = _INVITE_HEADER.pack(self.pin, self.secret, self.expires, pack_address(self.address))
        return "CC-P1." + base64.urlsafe_b64encode(head + self.helper_pin + self.token).decode()

    @classmethod
    def parse(cls, raw):
        try:
            text = raw.strip()
            if len(text) > 256 or not text.startswith("CC-P1."):
                raise ValueError
            data = base64.b64decode(text[6:], altchars=b"-_", validate=True)
            pin, secret, expires, address = _INVITE_HEADER.unpack_from(data)
            extra = data[_INVITE_HEADER.size :]
            if len(extra) not in (0, 64):
                raise ValueError
            invite = cls(pin, secret, expires, unpack_address(address), extra[:32], extra[32:])
            if invite.encode() != text:
                raise ValueError
            return invite
        except (ValueError, AttributeError, TypeError, struct.error):
            raise ValueError("无效的 CC 邀请或协议版本不符") from None


class _Endpoint(asyncio.DatagramProtocol):
    """Demultiplex helper, direct probes and peer QUIC on exactly one UDP port."""

    def __init__(self):
        self.server = self.guest = self.helper = self.candidate = None
        self.inbound_scope = None
        self.closed = False
        self._stopping = False
        self.relay = False
        self.tasks = set()

    def connection_made(self, transport):
        self.transport = transport
        self.address = transport.address

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def datagram_received(self, data, addr):
        address = addr[:2]
        if self.closed or not data or len(data) > 1500:
            return
        if self.helper:
            if address == self.helper.address:
                self.helper.datagram_received(data, address)
                return
            if address != self.candidate:
                return
        elif self.inbound_scope:
            # A mapped listener is bound on the LAN but advertised only on
            # the WAN. Filter before the QUIC server can send even a Retry.
            try:
                if scope(address[0]) != self.inbound_scope:
                    return
            except ValueError:
                return
        if data.startswith(b"\x00CC1"):
            return
        self._receive_peer(data, address)

    def _receive_peer(self, data, address):
        if self.closed:
            return
        if self.server:
            self.server.datagram_received(data, address)
        elif self.guest:
            self.guest.datagram_received(data, address)

    def sendto(self, data, addr):
        if self.closed:
            return
        if self.helper and addr == self.helper.address:
            if self.relay:
                self.helper.packet(data)
        elif not self.helper or addr == self.candidate:
            self._send_direct(data, addr)

    def _send_direct(self, data, addr):
        self.transport.sendto(data, addr)

    async def register(self, address, pin, allow_relay, token=b"", *, offer=None):
        self.helper = client(address, ASSIST)
        async with asyncio.timeout(CONNECT_TIMEOUT):
            await self.helper.establish(self.transport, pin)
            if offer is not None:
                self.helper.write(b"M" + bytes([allow_relay]) + offer.encode())
                return
            self.helper.write((b"J" if token else b"H") + bytes([allow_relay]) + token)
            return token or await self.helper.read(32)

    async def meet(self, allow_relay, *, matched=False, mode=None):
        if mode is None:
            mode = (await self.helper.read(1))[0]
        addr = self.helper.address
        if mode in (0, 1) and not is_shared_ipv4(addr[0]):
            candidate = unpack_address(await self.helper.read(ADDRESS.size))
            if (
                candidate in (addr, self.address)
                or scope(candidate[0]) != scope(addr[0])
                or (":" in candidate[0]) != (":" in addr[0])
            ):
                raise PermissionError("助连节点提供了无效的对端地址")
            self.candidate = candidate
            self.spawn(self._probe())
        elif mode != 2 or not matched or not allow_relay:
            raise PermissionError("无效或未授权的中继模式")
        self.relay = bool(mode and allow_relay)
        if self.relay:
            self.helper.on_packet = lambda data: self._receive_peer(data, addr)

    async def _probe(self):
        # No IP/port supplied by a peer is used here. The sole candidate is
        # the other registered socket observed by our pinned helper.
        for _ in range(5):
            if self.closed:
                return
            self._send_direct(b"\x00CC1" + secrets.token_bytes(12), self.candidate)
            await asyncio.sleep(0.2)

    def route(self, channel):
        if not self.helper:
            return "direct"
        return "relay" if channel.address == self.helper.address else "punch"

    def stop(self):
        if not self._stopping:
            self._stopping = True
            if self.guest:
                self.guest.close()
            if self.server:
                self.server.close()
            if self.helper:
                self.helper.close()
            self.closed = True
            self.transport.close()
            for task in self.tasks:
                if task != asyncio.current_task():
                    task.cancel()

    def close(self):
        # QuicServer closes its transport after sending all CONNECTION_CLOSE
        # packets. The underlying socket is shared and owned by stop().
        pass

    async def shutdown(self):
        self.stop()
        await asyncio.gather(self.transport.reader, *self.tasks, return_exceptions=True)


def _open(bind, *, preferred_port=0):
    endpoint = _Endpoint()
    UDP(bind, endpoint, preferred_port=preferred_port)
    return endpoint


class Link:
    """Ordered binary frames. One receiving coroutine, no retry after a disconnect."""

    matched_digest: str | None = None

    def __init__(self, endpoint, channel, local, remote, challenge, elapsed):
        self._endpoint = endpoint
        self._channel = channel
        self.local_fingerprint = local.hex()
        self.peer_fingerprint = remote.hex()
        self.fingerprint = hashlib.sha256(challenge).hexdigest()
        self.rtt_ms = elapsed * 1000
        self.route = endpoint.route(channel)
        channel.limit = 2 * MAX_FRAME + 4096
        channel.on_close = endpoint.stop
        if self.route == "relay":
            endpoint.helper.check()
            endpoint.helper.on_close = channel.close
        elif self.route == "punch":
            endpoint.relay = False
            endpoint.helper.close()

    async def send(self, data: bytes):
        if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_FRAME:
            raise ValueError("无效的数据帧长度")
        self._channel.write(len(data).to_bytes(4) + data)
        await asyncio.sleep(0)

    async def recv(self) -> bytes:
        try:
            size = int.from_bytes(await self._channel.read(4))
            if not 1 <= size <= MAX_FRAME:
                raise ConnectionError("无效的数据帧长度")
            return await self._channel.read(size)
        except BaseException:
            self._endpoint.stop()
            raise

    async def wait_closed(self):
        await self._channel.ended.wait()

    async def close(self):
        await self._endpoint.shutdown()


class Host:
    def __init__(self, endpoint, key, *, secret=None, peer_pin=None):
        self._endpoint = endpoint
        self.local_address = endpoint.address
        self._pin = hashlib.sha256(key.public_key().public_bytes_raw()).digest()
        self._secret = secret if secret is not None else secrets.token_bytes(32)
        self._peer_pin = peer_pin
        self._ready = asyncio.Event()
        self._accepted = False
        self._link = None
        self._expired = False
        ttl = INVITE_TTL if peer_pin is None else self._pair_timeout()
        self._deadline = monotonic() + ttl
        self._expiry = asyncio.get_running_loop().call_later(ttl, self._expire)
        endpoint.server = Server(PAIR, key, lambda c: endpoint.spawn(self._pair(c)), 8)
        endpoint.server.connection_made(endpoint)

    def _expire(self):
        self._expired = True
        self._endpoint.stop()
        self._ready.set()

    @staticmethod
    def _pair_timeout():
        return PUNCH_TIMEOUT + 2 * CONNECT_TIMEOUT + HANDSHAKE_TIMEOUT

    async def _meet(self, allow_relay):
        try:
            await self._endpoint.meet(allow_relay)
            # A helper room accepts exactly one guest. Once matched, waiting
            # for a new guest cannot recover a failed assisted connection.
            async with asyncio.timeout(self._pair_timeout()):
                await self._ready.wait()
        except (OSError, ValueError):
            self._endpoint.stop()
            self._ready.set()

    async def _pair(self, channel):
        try:
            async with asyncio.timeout(HANDSHAKE_TIMEOUT):
                if self._link or await channel.read(1) != b"?":
                    raise PermissionError
                route = self._endpoint.route(channel)
                nonce = bytes([_ROUTES.index(route)]) + secrets.token_bytes(32)
                started = perf_counter()
                channel.write(nonce)
                response = await channel.read(128)
                elapsed = perf_counter() - started
                public, proof, signature = response[:32], response[32:64], response[64:]
                remote = hashlib.sha256(public).digest()
                if self._peer_pin is not None and remote != self._peer_pin:
                    raise PermissionError
                challenge = PAIR.encode() + self._pin + nonce + public
                if not hmac.compare_digest(hmac.digest(self._secret, challenge, "sha256"), proof):
                    channel.write(b"-")
                    raise PermissionError
                Ed25519PublicKey.from_public_bytes(public).verify(signature, challenge + proof)
                # On this event loop there is no suspension between the final
                # check and consumption. Concurrent joins cannot both succeed.
                if self._link or monotonic() >= self._deadline or self._endpoint.closed:
                    raise PermissionError
                self._link = Link(
                    self._endpoint,
                    channel,
                    self._pin,
                    remote,
                    challenge,
                    elapsed,
                )
                self._expiry.cancel()
                self._secret = b""
                try:
                    channel.write(b"+")
                except (OSError, ValueError, RuntimeError):
                    self._endpoint.stop()
                    raise
                finally:
                    # Once the invite is consumed its expiry cannot wake accept().
                    self._ready.set()
        except (OSError, ValueError, RuntimeError, InvalidSignature):
            channel.close()

    async def accept(self) -> Link:
        if self._accepted:
            raise RuntimeError("此邀请仅支持一位伙伴")
        self._accepted = True
        await self._ready.wait()
        if self._expired:
            raise TimeoutError("邀请已过期，请重新创建")
        if self._endpoint.closed or not self._link:
            raise ConnectionError("邀请已关闭或助连节点断开")
        return self._link

    async def close(self):
        self._expiry.cancel()
        self._ready.set()
        await self._endpoint.shutdown()


async def host(
    bind: str, helper: str = "", *, allow_relay=True, preferred_port=0, public_ipv4: str = ""
) -> Host:
    local = bind_address(bind, wildcard=bool(helper))
    advertised = mapped_address(local, public_ipv4)
    if helper:
        if advertised:
            raise ValueError("不能同时指定公网映射和助连节点")
        address, pin = parse_helper(helper)
        if (
            (":" in address[0]) != (":" in local[0])
            or scope(address[0]) != "wan"
            and scope(address[0]) != scope(local[0])
        ):
            raise PermissionError("助连节点与本机地址不匹配")
    key = device_key()
    endpoint = _open(local, preferred_port=preferred_port)
    owner = Host(endpoint, key)
    try:
        extra = ()
        if helper:
            token = await endpoint.register(address, pin, allow_relay)
            extra = (pin, token)
            endpoint.spawn(owner._meet(allow_relay))
        else:
            address = advertised or endpoint.address
            endpoint.inbound_scope = scope(address[0])
        owner.invite = _Invite(
            owner._pin, owner._secret, int(time() + INVITE_TTL), address, *extra
        ).encode()
        return owner
    except BaseException:
        await owner.close()
        raise


async def _dial(endpoint, pin, address, timeout):
    channel = endpoint.guest = client(address, PAIR)
    try:
        async with asyncio.timeout(timeout):
            await channel.establish(endpoint, pin)
            channel.write(b"?")
            nonce = await channel.read(33)
        if nonce[0] != _ROUTES.index(endpoint.route(channel)):
            raise PermissionError("对端连接路径不符")
        return channel, nonce
    except BaseException:
        channel.close()
        raise


def invitation_scope(invite: str) -> str:
    """Validate a pasted code without generating keys or opening a socket."""
    return scope(_valid_invite(invite).address[0])


def _valid_invite(invite: str) -> _Invite:
    code = _Invite.parse(invite)
    if time() >= code.expires:
        raise PermissionError("邀请已过期，请让伙伴重新创建邀请。")
    return code


def _outbound(address, allow_lan):
    network = scope(address[0])
    if network != "wan" and not allow_lan:
        raise PermissionError("访问本机或局域网需要明确启用本地连接")
    local = "::" if ":" in address[0] else "0.0.0.0"
    if network == "loopback":
        local = "::1" if ":" in address[0] else "127.0.0.1"
    return local, 0


async def _connect(endpoint, key, pin, secret, address):
    if endpoint.candidate:
        try:
            channel, nonce = await _dial(endpoint, pin, endpoint.candidate, PUNCH_TIMEOUT)
        except TimeoutError:
            if not endpoint.relay:
                raise TimeoutError("打洞未成功，未允许中继") from None
            endpoint.helper.check()
            channel, nonce = await _dial(endpoint, pin, address, CONNECT_TIMEOUT)
    else:
        channel, nonce = await _dial(endpoint, pin, address, CONNECT_TIMEOUT)
    public = key.public_key().public_bytes_raw()
    challenge = PAIR.encode() + pin + nonce + public
    proof = hmac.digest(secret, challenge, "sha256")
    channel.limit = 2 * MAX_FRAME + 4096
    started = perf_counter()
    channel.write(public + proof + key.sign(challenge + proof))
    async with asyncio.timeout(CONNECT_TIMEOUT):
        if await channel.read(1) != b"+":
            raise PermissionError("配对凭据无效或已被使用")
    return Link(
        endpoint,
        channel,
        hashlib.sha256(public).digest(),
        pin,
        challenge,
        perf_counter() - started,
    )


async def join(invite: str, *, allow_lan=False, allow_relay=True) -> Link:
    code = _valid_invite(invite)
    local = _outbound(code.address, allow_lan)
    key = device_key()
    endpoint = _open(local)
    try:
        if code.helper_pin:
            await endpoint.register(code.address, code.helper_pin, allow_relay, code.token)
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await endpoint.meet(allow_relay)
        return await _connect(endpoint, key, code.pin, code.secret, code.address)
    except BaseException:
        await endpoint.shutdown()
        raise


async def match(
    helper: Seed | str,
    digest: str,
    layers: int,
    capacity: int,
    *,
    allow_lan=False,
    allow_relay=True,
    preferred_port=0,
) -> tuple[Link, str]:
    """Find one contributor using a pinned discovery node and signed model offers."""
    seed = resolve_seed(helper, _match=True)
    address, pin = seed
    if type(allow_lan) is not bool or type(allow_relay) is not bool:
        raise ValueError("无效的网络选项")
    if type(preferred_port) is not int or preferred_port and not 1024 <= preferred_port <= 65535:
        raise ValueError("无效的首选 UDP 端口")
    shared_local = isinstance(seed, _SharedLocalSeed)
    if shared_local:
        if not allow_lan or not allow_relay:
            raise PermissionError("本机映射节点需要允许本地连接和中继")
        # A stale seed must fail to bind if this interface has gone away.
        local, network = (address[0], 0), "lan"
    else:
        local, network = _outbound(address, allow_lan), scope(address[0])
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("需要完整的模型 SHA-256 摘要")
    tag = hashlib.sha256(b"CC-M1" + pin + bytes.fromhex(digest)).digest()
    key = device_key()
    exchange = X25519PrivateKey.generate()
    offer = MatchOffer(
        tag,
        layers,
        capacity,
        hashlib.sha256(key.public_key().public_bytes_raw()).digest(),
        exchange.public_key().public_bytes_raw(),
    )
    endpoint = _open(local, preferred_port=preferred_port)
    owner = None
    try:
        await endpoint.register(address, pin, allow_relay, offer=offer)
        async with asyncio.timeout(INVITE_TTL):
            side = await endpoint.helper.read(1)
            if shared_local and side != b"L":
                raise PermissionError("本机映射节点未验证身份")
            if side == b"L" and allow_lan and allow_relay and network == "lan":
                from .pool_node import sign_local

                async with asyncio.timeout(CONNECT_TIMEOUT):
                    challenge = await endpoint.helper.read(32)
                    endpoint.helper.write(sign_local(pin, offer, challenge))
                side = await endpoint.helper.read(1)
        if side not in (b"H", b"T"):
            raise PermissionError("助连节点返回了无效的角色")
        async with asyncio.timeout(CONNECT_TIMEOUT):
            other = await MatchOffer.read(endpoint.helper)
            if not offer.compatible(other, network):
                raise PermissionError("助连节点返回了不兼容的匹配")
            # Bind both ordered offers to the existing signed proof. The helper
            # sees public keys but cannot derive either device's pairing secret.
            head, tail = (offer, other) if side == b"H" else (other, offer)
            shared = exchange.exchange(X25519PublicKey.from_public_bytes(other.key))
            secret = hmac.digest(shared, b"CC-M1" + head.encode() + tail.encode(), "sha256")
            await endpoint.meet(allow_relay, matched=True)
        if side == b"T":
            link = await _connect(endpoint, key, other.pin, secret, address)
        else:
            owner = Host(endpoint, key, secret=secret, peer_pin=other.pin)
            endpoint.helper.on_close = owner._ready.set
            link = await owner.accept()
        link.matched_digest = digest.lower()
        return link, "head" if side == b"H" else "tail"
    except BaseException:
        if owner:
            await owner.close()
        else:
            await endpoint.shutdown()
        raise


def pool_endpoint(seed, allow_lan, relay):
    address, pin = resolve_seed(seed, _match=True)
    if isinstance(seed, _SharedLocalSeed):
        if not allow_lan or not relay:
            raise PermissionError("本机映射节点需要允许本地连接和中继")
        local = address[0], 0
    else:
        local = _outbound(address, allow_lan)
    endpoint = _open(local)
    endpoint.helper = client(address, ASSIST)
    return endpoint, address, pin


async def pool_edge(seed, token, remote_pin, *, key, head, relay, allow_lan):
    """Connect a leased edge, pinning the actual contributor on end-to-end QUIC."""
    endpoint, address, pin = pool_endpoint(seed, allow_lan, relay)
    owner = None
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT * 2):
            await endpoint.helper.establish(endpoint.transport, pin)
            fingerprint = hashlib.sha256(key.public_key().public_bytes_raw()).digest()
            offer = MatchOffer(token, 2, 1, fingerprint, bytes(32))
            endpoint.helper.write(b"E" + bytes((relay,)) + token + bytes((not head,)) + offer.encode())
            mode = await endpoint.helper.read(1)
            if mode == b"L" and allow_lan and relay:
                from .pool_node import sign_local

                challenge = await endpoint.helper.read(32)
                endpoint.helper.write(sign_local(pin, offer, challenge))
                mode = await endpoint.helper.read(1)
            await endpoint.meet(relay, matched=True, mode=mode[0])
        secret = hashlib.sha256(b"CC-public-edge/1" + token).digest()
        if not head:
            return await _connect(endpoint, key, remote_pin, secret, address)
        owner = Host(endpoint, key, secret=secret, peer_pin=remote_pin)
        endpoint.helper.on_close = owner._ready.set
        return await owner.accept()
    except BaseException:
        if owner:
            await owner.close()
        else:
            await endpoint.shutdown()
        raise
