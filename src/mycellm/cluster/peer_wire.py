"""Socket-independent QUIC channels for paired inference and CC rendezvous."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import ipaddress
import secrets
import socket
import ssl
import struct
from time import monotonic

from aioquic.asyncio import QuicConnectionProtocol
from aioquic.asyncio.server import QuicServer
from aioquic.buffer import Buffer
from aioquic.quic import events
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.packet import pull_quic_header
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .peer_identity import certificate

MAX_FRAME = 4 * 1024 * 1024
HANDSHAKE_TIMEOUT = 6
PAIR = "cc-pair/1"
ASSIST = "cc-assist/1"
ADDRESS = struct.Struct("!B16sH")
_PRIVATE = tuple(
    ipaddress.ip_network(s) for s in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_SHARED_IPV4 = ipaddress.IPv4Network("100.64.0.0/10")


def is_shared_ipv4(ip: str) -> bool:
    """Recognize RFC 6598 for local gateway mapping only, never as a peer scope."""
    try:
        return isinstance(ip, str) and ipaddress.IPv4Address(ip) in _SHARED_IPV4
    except ValueError:
        return False


def scope(ip: str) -> str:
    addr = ipaddress.ip_address(ip)
    if (
        "%" in ip
        or addr.is_multicast
        or addr.is_link_local
        or getattr(addr, "is_site_local", False)
        or addr.is_unspecified
        or addr.is_reserved
        and not addr.is_loopback
        or getattr(addr, "ipv4_mapped", None) is not None
    ):
        raise ValueError("不支持此网络地址")
    if addr.is_loopback:
        return "loopback"
    if any(addr in net for net in _PRIVATE):
        return "lan"
    if addr.is_global:
        return "wan"
    raise ValueError("请使用可路由的单播 IP 地址")


def bind_address(bind: str, *, wildcard=False, _mapped_operator=False) -> tuple[str, int]:
    try:
        raw = bind.strip()
        port = 0
        if raw.startswith("["):
            ip, tail = raw[1:].split("]")
            if tail:
                if not tail.startswith(":"):
                    raise ValueError
                port = int(tail[1:])
        elif raw.count(":") == 1:
            ip, number = raw.split(":")
            port = int(number)
        else:
            ip = raw
        addr = ipaddress.ip_address(ip)
        if _mapped_operator and port in (0, 47681) and is_shared_ipv4(ip):
            return ip, 47681
        if not wildcard or not addr.is_unspecified:
            scope(ip)
        if "%" in ip or port and not 1024 <= port <= 65535:
            raise ValueError
        return str(addr), port
    except (AttributeError, ValueError):
        raise ValueError("请输入本机 IPv4 或 IPv6 地址，可指定 1024–65535 的 UDP 端口") from None


def pack_address(address) -> bytes:
    ip, port = address[:2]
    addr = ipaddress.ip_address(ip)
    scope(ip)
    if not 1024 <= port <= 65535:
        raise ValueError("不支持此端口")
    return ADDRESS.pack(addr.version, addr.packed, port)


def unpack_address(data: bytes) -> tuple[str, int]:
    version, raw, port = ADDRESS.unpack(data)
    address = (str(ipaddress.ip_address(raw[:4] if version == 4 else raw)), port)
    if pack_address(address) != data:
        raise ValueError("无效的网络地址")
    return address


def _configuration(service, key=None):
    helper = service == ASSIST
    config = QuicConfiguration(
        alpn_protocols=[service],
        is_client=key is None,
        idle_timeout=12,
        max_data=16384 if helper else 65536,
        max_stream_data=16384 if helper else 65536,
        # The outer packets carry one complete 1200-byte end-to-end QUIC packet.
        max_datagram_size=1250 if helper else 1200,
        max_datagram_frame_size=1250 if helper else None,
    )
    if key is None:
        # No CA or DNS trust. Channel.establish pins the actual TLS public key
        # from the private invitation before any request or credential is sent.
        config.verify_mode = ssl.CERT_NONE
        config.migrate_to_preferred_address = False
    else:
        config.certificate = certificate(key)
        config.private_key = key
    return config


class UDP:
    """One nonblocking socket. Never queue retransmissions below QUIC.

    Windows' proactor datagram transport can stop reading after an ICMP error
    from an unanswered probe, and discard queued close packets on shutdown.
    """

    def __init__(self, bind, protocol, *, preferred_port=0):
        self._sock = socket.socket(
            socket.AF_INET6 if ":" in bind[0] else socket.AF_INET, socket.SOCK_DGRAM
        )
        try:
            if self._sock.family == socket.AF_INET6:
                self._sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
            self._sock.setblocking(False)
            if preferred_port and not bind[1]:
                # Retry only a local bind conflict, never a handshake or a fixed port.
                try:
                    self._sock.bind((bind[0], preferred_port))
                except OSError as exc:
                    if exc.errno not in (errno.EADDRINUSE, errno.EACCES, 10048, 10013):
                        raise
                    self._sock.bind(bind)
            else:
                self._sock.bind(bind)
            self.address = self._sock.getsockname()[:2]
            protocol.connection_made(self)
            self.reader = asyncio.create_task(self._read(protocol))
        except BaseException:
            self._sock.close()
            raise

    async def _read(self, protocol):
        loop = asyncio.get_running_loop()
        while self._sock.fileno() >= 0:
            try:
                data, addr = await loop.sock_recvfrom(self._sock, 65536)
            except OSError:
                await asyncio.sleep(0.01)
                continue
            protocol.datagram_received(data, addr)

    def sendto(self, data, addr):
        try:
            self._sock.sendto(data, addr)
        except OSError:
            pass  # QUIC retransmits or times out on persistent packet loss.

    def close(self):
        if self.reader is not asyncio.current_task():
            self.reader.cancel()
        self._sock.close()


class Channel(QuicConnectionProtocol):
    """One source, one bounded stream, optional QUIC DATAGRAMs for the helper."""

    def __init__(self, quic, address=None, accept=None):
        super().__init__(quic)
        self.address = address
        self._accept = accept
        self._ready = asyncio.Event()
        self.ended = asyncio.Event()
        self._reader = asyncio.StreamReader()
        self._pending = 0
        self.limit = 512
        self._timer_handle = self._loop.call_later(HANDSHAKE_TIMEOUT, self.close)
        self._ping_pending = False
        self.on_packet = None
        self.on_close = None
        self.pin = None

    async def establish(self, transport, pin):
        self.connection_made(transport)
        self.connect(self.address)
        await self._ready.wait()
        self.check()
        if not self.pin or not secrets.compare_digest(self.pin, pin):
            raise PermissionError("对端公钥指纹不符")

    def check(self):
        if self.ended.is_set() or getattr(self._quic, "is_closing", lambda: False)():
            raise ConnectionError("CC 连接已断开")

    def _heartbeat(self):
        if self._ping_pending:
            self.close()
        else:
            self._ping_pending = True
            self._quic.send_ping(1)
            self.transmit()
            self._timer_handle = self._loop.call_later(6, self._heartbeat)

    def datagram_received(self, data, addr):
        if self.address is None:
            self.address = addr[:2]
        # End the session on network changes. Never forward to a migrated path.
        if self.address == addr[:2] and not self.ended.is_set():
            super().datagram_received(data, self.address)

    def quic_event_received(self, event):
        if self.ended.is_set():
            return
        if isinstance(event, events.HandshakeCompleted):
            if event.alpn_protocol != self._quic.configuration.alpn_protocols[0]:
                self.close()
                return
            certs = getattr(event, "peer_certificates", None)
            cert = certs[0] if certs else getattr(self._quic.tls, "_peer_certificate", None)
            if cert and isinstance(public := cert.public_key(), Ed25519PublicKey):
                self.pin = hashlib.sha256(public.public_bytes_raw()).digest()
            self._ready.set()
            self._timer_handle.cancel()
            self._timer_handle = self._loop.call_later(3, self._heartbeat)
            if self._accept:
                self._accept(self)
        elif isinstance(event, events.PingAcknowledged):
            self._ping_pending = False
        elif isinstance(event, events.StreamDataReceived):
            self._pending += len(event.data)
            if event.stream_id or event.end_stream or self._pending > self.limit:
                self.close()
            else:
                self._reader.feed_data(event.data)
        elif isinstance(event, events.DatagramFrameReceived):
            if self.on_packet and 0 < len(event.data) <= 1200:
                self.on_packet(event.data)
        elif isinstance(event, (events.StopSendingReceived, events.StreamReset)):
            self.close()
        elif isinstance(event, events.ConnectionTerminated):
            self._finish()

    async def read(self, size):
        self.check()
        data = await self._reader.readexactly(size)
        self._pending -= size
        return data

    def write(self, data):
        self.check()
        # aioquic's asyncio writer has no backpressure. Bound queued output,
        # including data still awaiting ACK, even for a non-reading recipient.
        stream = self._quic._streams.get(0)
        if stream and len(stream.sender._buffer) + len(data) > 2 * MAX_FRAME + 4096:
            self.close()
            raise ConnectionError("CC 发送积压超过限额")
        self._quic.send_stream_data(0, data)
        self.transmit()

    def packet(self, data):
        # Drop excess datagrams. Recovery belongs to the inner QUIC connection.
        if not self.ended.is_set() and len(self._quic._datagrams_pending) < 256:
            try:
                self._quic.send_datagram_frame(data)
                self.transmit()
            except (ValueError, RuntimeError):
                self.close()

    def _finish(self):
        if not self.ended.is_set():
            self.ended.set()
            self._ready.set()
            self._timer_handle.cancel()
            self._reader.set_exception(ConnectionError("CC 连接已断开"))
            if self.on_close:
                self.on_close()

    def close(self):
        if not self.ended.is_set():
            super().close()
            self._finish()


def client(address, service):
    return Channel(QuicConnection(configuration=_configuration(service)), address)


class Server(QuicServer):
    """Validate UDP return reachability before allocating a bounded handshake."""

    def __init__(self, service, key, accept, capacity):
        def create(connection, **_):
            return Channel(connection, accept=accept)

        super().__init__(
            configuration=_configuration(service, key), create_protocol=create, retry=True
        )
        self.capacity = capacity
        self._second = 0
        self._attempts = 0

    def datagram_received(self, data, addr):
        if not data or len(data) > 1500:
            return
        if data[0] & 0x80:
            try:
                header = pull_quic_header(
                    Buffer(data=data), host_cid_length=self._configuration.connection_id_length
                )
            except ValueError:
                return
            # An already admitted handshake must finish even at capacity.
            if header.destination_cid in self._protocols:
                return super().datagram_received(data, addr[:2])
            second = int(monotonic())
            if self._second != second:
                self._second, self._attempts = second, 0
            self._attempts += 1
            if self._attempts > 64 or len(set(self._protocols.values())) >= self.capacity:
                return
        super().datagram_received(data, addr[:2])
