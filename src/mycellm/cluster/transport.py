"""Private directory control plane and job-scoped, outbound TLS RPC pairs.

Run on one event loop. One local profile directory per room. The directory
terminates TLS and is trusted. It can relay bytes only to a worker that has
independently granted that job and leader access to one local port.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import secrets
import ssl
from contextlib import suppress
from pathlib import Path
from time import monotonic

from mycellm.transport.tls import generate_self_signed_cert

from ._wire import (
    HOST,
    NETWORK_ERRORS,
    TIMEOUT,
    Endpoint,
    Tasks,
    address,
    bridge,
    close,
    name,
    obj,
    receive,
    send,
)

__all__ = ["Member", "Room"]
HEARTBEAT = 5


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf8")
    temp.chmod(0o600)
    temp.replace(path)


def _digest(token):
    return hashlib.sha256(name(token).encode()).hexdigest()


def _notify_disconnect(callback, *args):
    if callback is not None:
        try:
            callback(*args)
        except (Exception, asyncio.CancelledError):
            # Exception text may contain private application data.
            logging.getLogger(__name__).error("小组断开连接回调失败")


class _Job:
    """One leader, one or more workers. Earliest grant expiry ends the job."""

    def __init__(self, leader):
        self.leader = leader
        self.owners = set()
        self.port = None
        self.servers = []
        self.tasks = Tasks()
        self.timer = None

    def add(self, owner, ttl, expire, job):
        if not math.isfinite(ttl) or ttl <= 0 or owner == self.leader or owner in self.owners:
            raise ValueError("无效或重复的计算授权")
        self.owners.add(owner)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ttl
        if self.timer is None or self.timer.when() > deadline:
            if self.timer:
                self.timer.cancel()
            self.timer = loop.call_at(deadline, expire, job)

    def cancel(self):
        self.timer.cancel()
        for server in self.servers:
            server.close()
        self.tasks.cancel()


class _Jobs:
    def __init__(self):
        self._jobs = {}
        self._cancelled = set()

    def has_job(self, job: str) -> bool:
        """Check the local grant before committing verified lease results."""
        return job in self._jobs

    def _release(self, job):
        # An assignment handler may still be awaiting worker startup.
        self._cancelled.add(name(job))
        if grant := self._jobs.pop(job, None):
            grant.cancel()
            return grant

    def _grant(self, job, leader, owner, ttl):
        if name(job) in self._cancelled:
            raise ConnectionError("计算授权已结束")
        grant = self._jobs.get(job) or _Job(name(leader))
        if grant.leader != leader:
            raise ValueError("发起人不符")
        grant.add(name(owner), ttl, self.cancel, job)
        self._jobs[job] = grant
        return grant


class _Peer:
    def __init__(self, identity, writer):
        self.id = identity
        self.writer = writer
        self.token = secrets.token_hex(32)
        self.tasks = Tasks()
        self.queue = asyncio.Queue(128)
        self.rtt = None
        self.ping = None

    async def heartbeat(self):
        while True:
            self.ping = secrets.token_hex(8)
            self.sent = monotonic()
            send(self.writer, "ping", nonce=self.ping)
            await asyncio.sleep(HEARTBEAT)
            if self.ping:
                self.writer.close()
                return


class Room(_Jobs):
    """Only the local directory owner can authorize a path, invite or revoke."""

    def __init__(self, profile: Path, on_command=None, on_disconnect=None):
        super().__init__()
        self.profile = Path(profile)
        self.on_command = on_command
        self.on_disconnect = on_disconnect
        self._peers = {}
        self._invites = {}
        self._pairs = {}
        self._members = self.profile / "members.json"
        self._credentials = {}
        self._server = None

    @property
    def members(self):
        """Member identities available to the local operator for revocation, including offline."""
        return tuple(self._credentials)

    @property
    def roster(self):
        """Online identities and measured directory RTT in ms, None until first pong."""
        return {key: p.rtt for key, p in self._peers.items()}

    async def start(self, ip: str, port: int = 0) -> int:
        address(ip, 1 if port == 0 else port)
        if self._server:
            raise RuntimeError("小组已启动")
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        cert, key = self.profile / "room.pem", self.profile / "room-key.pem"
        if not cert.exists():
            generate_self_signed_cert(cert, key)
            key.chmod(0o600)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        der = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))
        self.pin = hashlib.sha256(der).hexdigest()
        self._credentials = (
            json.loads(self._members.read_text(encoding="utf8")) if self._members.exists() else {}
        )
        tasks = self._tasks = Tasks()
        self._cancelled.clear()
        self._server = await asyncio.start_server(
            lambda r, w: tasks.spawn(self._accept(r, w), w),
            ip,
            port,
            ssl=context,
            ssl_handshake_timeout=TIMEOUT,
            ssl_shutdown_timeout=1,
        )
        self.ip, self.port = self._server.sockets[0].getsockname()
        return self.port

    def invite(self) -> str:
        if not self._server:
            raise ConnectionError("小组未启动")
        now = monotonic()
        self._invites = {k: t for k, t in self._invites.items() if t > now}
        token = secrets.token_urlsafe(18)
        self._invites[token] = now + 600
        return f"{self.ip}:{self.port}:{self.pin}:{token}"

    async def revoke(self, identity):
        peer = self._peers.get(identity)
        try:
            if identity in self._credentials:
                del self._credentials[identity]
                _save(self._members, self._credentials)
        finally:
            if peer:
                self._drop(peer)
                await close(peer.writer)

    def _drop(self, peer):
        if self._peers.get(peer.id) is not peer:
            return
        del self._peers[peer.id]
        peer.tasks.cancel()
        peer.writer.close()
        for job, grant in list(self._jobs.items()):
            if peer.id == grant.leader or peer.id in grant.owners:
                self.cancel(job)
        _notify_disconnect(self.on_disconnect, peer.id)

    async def stop(self):
        if not self._server:
            return
        server, self._server = self._server, None
        server.close()
        self._invites.clear()
        for peer in list(self._peers.values()):
            self._drop(peer)
        self._tasks.cancel()
        await self._tasks.wait()
        await server.wait_closed()

    def _peer(self, identity):
        if not (peer := self._peers.get(name(identity))):
            raise ConnectionError("成员已离线")
        return peer

    def authorize(self, job: str, leader: str, owner: str, ttl: float):
        self._peer(leader)
        self._peer(owner)
        self._grant(job, leader, owner, ttl)

    def cancel(self, job):
        if grant := self._release(job):
            for identity in grant.owners | {grant.leader}:
                if peer := self._peers.get(identity):
                    with suppress(ConnectionError):
                        send(peer.writer, "cancel", job=job)

    async def push(self, identity: str, event: str, payload: dict):
        peer = self._peer(identity)
        send(peer.writer, "event", event=name(event), payload=obj(payload))
        await peer.writer.drain()

    async def _accept(self, reader, writer):
        try:
            address(*writer.get_extra_info("peername"))
            async with asyncio.timeout(TIMEOUT):
                msg = await receive(reader)
            if msg["kind"] in ("join", "resume"):
                await self._session(reader, writer, msg)
            else:
                peer = self._peer(msg["id"])
                if secrets.compare_digest(peer.token, msg["token"]):
                    await self._data(peer, msg, (reader, writer))
        finally:
            await close(writer)

    def _authenticate(self, msg):
        if msg["kind"] == "join":
            if self._invites.pop(msg["ticket"], 0) <= monotonic():
                return None
            identity = secrets.token_hex(16)
            secret = secrets.token_hex(32)
            self._credentials[identity] = _digest(secret)
            _save(self._members, self._credentials)
            return identity, secret
        identity = name(msg["id"])
        if identity in self._peers or identity not in self._credentials:
            return None
        if secrets.compare_digest(self._credentials[identity], _digest(msg["secret"])):
            return identity, msg["secret"]

    async def _session(self, reader, writer, msg):
        result = self._authenticate(msg)
        if not result:
            send(writer, "denied")
            return
        identity, secret = result
        peer = self._peers[identity] = _Peer(identity, writer)
        try:
            send(writer, "welcome", id=identity, secret=secret, token=peer.token)
            peer.tasks.spawn(peer.heartbeat())
            peer.tasks.spawn(self._commands(peer))
            while self._peers.get(identity) is peer:
                msg = await receive(reader)
                kind = msg["kind"]
                if kind == "pong" and peer.ping and peer.ping == msg["nonce"]:
                    peer.rtt = (monotonic() - peer.sent) * 1000
                    peer.ping = None
                elif kind == "request" and not peer.queue.full():
                    peer.queue.put_nowait((name(msg["key"]), name(msg["op"]), obj(msg["payload"])))
                elif kind == "decline":
                    self._match(peer, msg["key"], None)
                elif kind == "cancel":
                    grant = self._jobs.get(msg["job"])
                    if grant and (identity == grant.leader or identity in grant.owners):
                        self.cancel(msg["job"])
                else:
                    return
        finally:
            self._drop(peer)
            await peer.tasks.wait()

    async def _commands(self, peer):
        while True:
            key, op, payload = await peer.queue.get()
            try:
                result = await self.on_command(peer.id, op, payload)
                send(peer.writer, "reply", key=key, result=obj(result))
            except Exception:
                send(peer.writer, "error", key=key)
            await peer.writer.drain()

    def _match(self, peer, key, pair):
        pending = self._pairs.get(key)
        if pending and pending[0] is peer and not pending[1].done():
            pending[1].set_result(pair)
            return True
        return False

    async def _data(self, peer, msg, pair):
        if msg["kind"] == "worker":
            done = asyncio.Event()
            if self._match(peer, msg["key"], (pair, done)):
                await done.wait()
            return
        if msg["kind"] != "leader":
            return
        job, owner = msg["job"], self._peer(msg["owner"])
        grant = self._jobs.get(job)
        if not grant or grant.leader != peer.id or owner.id not in grant.owners:
            return
        if len(grant.tasks.active) >= 256:
            return
        task = asyncio.current_task()
        grant.tasks.active.add(task)
        key = secrets.token_hex(16)
        pending = asyncio.get_running_loop().create_future()
        self._pairs[key] = owner, pending
        try:
            send(owner.writer, "connect", job=job, leader=peer.id, key=key)
            async with asyncio.timeout(TIMEOUT):
                result = await pending
            if result:
                await bridge(pair, result[0])
        finally:
            del self._pairs[key]
            grant.tasks.active.discard(task)
            if pending.done() and not pending.cancelled() and pending.result():
                pending.result()[1].set()


class Member(_Jobs):
    """Authenticated client. Worker ports are supplied only by local application code."""

    def __init__(self, profile: Path, on_event=None, on_disconnect=None):
        super().__init__()
        self._path = Path(profile) / "membership.json"
        self.on_event = on_event
        self.on_disconnect = on_disconnect
        self._writer = None
        self._pending = {}
        self._reader_task = None
        self._connecting = None
        self.id = None

    @property
    def listeners(self):
        return [
            s.getsockname()[1]
            for g in self._jobs.values()
            for server in g.servers
            for s in server.sockets
        ]

    async def join(self, invite: str):
        ip, port, pin, ticket = invite.strip().split(":")
        await self._login(ip, int(port), pin, "join", ticket=name(ticket))

    async def resume(self):
        saved = json.loads(self._path.read_text(encoding="utf8"))
        await self._login(
            saved["ip"],
            saved["port"],
            saved["pin"],
            "resume",
            id=saved["id"],
            secret=saved["secret"],
        )

    async def _login(self, ip, port, pin, kind, **credentials):
        if self._writer or self._connecting:
            raise RuntimeError("已加入小组")
        self._connecting = asyncio.create_task(
            self._connect_control(ip, port, pin, kind, credentials)
        )
        try:
            await self._connecting
        finally:
            self._connecting = None

    async def _connect_control(self, ip, port, pin, kind, credentials):
        endpoint = Endpoint(ip, port, pin)
        reader, writer = await endpoint.open()
        try:
            send(writer, kind, **credentials)
            async with asyncio.timeout(TIMEOUT):
                msg = await receive(reader)
            if msg["kind"] != "welcome":
                raise PermissionError("邀请或成员凭据无效、已过期或正在使用")
            self.id, self._token = name(msg["id"]), name(msg["token"])
            _save(
                self._path, dict(ip=ip, port=port, pin=pin, id=self.id, secret=name(msg["secret"]))
            )
        except BaseException:
            await close(writer)
            raise
        self._endpoint, self._writer = endpoint, writer
        self._cancelled.clear()
        self._events = asyncio.Queue(256)
        self._reader_task = asyncio.create_task(self._control(reader, writer))

    def _connected(self):
        if not self._writer or self._writer.is_closing():
            raise ConnectionError("小组连接已断开")
        return self._writer

    async def request(self, op: str, payload: dict, timeout: float = 30) -> dict:
        writer = self._connected()
        if len(self._pending) >= 128:
            raise RuntimeError("待处理指令过多")
        key = secrets.token_hex(12)
        pending = self._pending[key] = asyncio.get_running_loop().create_future()
        try:
            send(writer, "request", key=key, op=name(op), payload=obj(payload))
            async with asyncio.timeout(timeout):
                await writer.drain()
                return await pending
        finally:
            self._pending.pop(key, None)

    async def _control(self, reader, writer):
        events = asyncio.create_task(self._dispatch())
        try:
            while True:
                async with asyncio.timeout(TIMEOUT * 2):
                    msg = await receive(reader)
                kind = msg["kind"]
                if kind == "ping":
                    send(writer, "pong", nonce=name(msg["nonce"]))
                elif kind in ("reply", "error"):
                    pending = self._pending.get(msg["key"])
                    if pending and not pending.done():
                        if kind == "reply":
                            pending.set_result(obj(msg["result"]))
                        else:
                            pending.set_exception(RuntimeError("小组拒绝或无法完成指令"))
                elif kind == "event" and not self._events.full():
                    self._events.put_nowait((name(msg["event"]), obj(msg["payload"])))
                elif kind == "connect":
                    self._connect(name(msg["job"]), name(msg["leader"]), name(msg["key"]))
                elif kind == "cancel":
                    self._release(name(msg["job"]))
                else:
                    return
        except NETWORK_ERRORS:
            pass
        finally:
            writer.close()
            events.cancel()
            for pending in self._pending.values():
                if not pending.done():
                    pending.set_exception(ConnectionError("小组连接已断开"))
            self._pending.clear()
            tasks = [self._release(job).tasks for job in list(self._jobs)]
            await asyncio.gather(events, *(group.wait() for group in tasks), return_exceptions=True)
            await close(writer)
            self._writer = None
            _notify_disconnect(self.on_disconnect)

    async def _dispatch(self):
        while True:
            event, payload = await self._events.get()
            if self.on_event:
                try:
                    await self.on_event(event, payload)
                except Exception:
                    self._writer.close()
                    return

    async def stop(self):
        if self._connecting:
            self._connecting.cancel()
            await asyncio.gather(self._connecting, return_exceptions=True)
        if self._writer:
            self._writer.close()
            await asyncio.shield(self._reader_task)

    async def forget(self):
        await self.stop()
        self._path.unlink(missing_ok=True)
        self.id = None

    def cancel(self, job):
        if job not in self._cancelled:
            self._release(job)
            with suppress(ConnectionError):
                send(self._connected(), "cancel", job=job)

    def allow(self, job: str, leader: str, local_worker_port: int, ttl: float):
        self._connected()
        address(HOST, local_worker_port)
        self._grant(job, leader, self.id, ttl).port = local_worker_port

    def _connect(self, job, leader, key):
        grant = self._jobs.get(job)
        if grant and grant.leader == leader and grant.port and len(grant.tasks.active) < 256:
            grant.tasks.spawn(self._worker(grant.port, key))
        else:
            send(self._writer, "decline", key=key)

    async def _worker(self, port, key):
        try:
            async with asyncio.timeout(TIMEOUT):
                local = await asyncio.open_connection(HOST, port)
        except OSError:
            send(self._connected(), "decline", key=key)
            return
        try:
            await self._tunnel(local, "worker", key=key)
        finally:
            local[1].close()

    async def listen(self, job: str, owner: str, ttl: float) -> int:
        self._connected()
        grant = self._grant(job, self.id, owner, ttl)

        def accept(reader, writer):
            if len(grant.tasks.active) >= 256:
                writer.close()
                return
            grant.tasks.spawn(
                self._tunnel((reader, writer), "leader", job=job, owner=owner), writer
            )

        try:
            server = await asyncio.start_server(accept, HOST, 0)
        except BaseException:
            self.cancel(job)
            raise
        if grant.tasks.closed:
            server.close()
            raise ConnectionError("计算授权已结束")
        grant.servers.append(server)
        return server.sockets[0].getsockname()[1]

    async def _tunnel(self, local, kind, **body):
        remote = await self._endpoint.open()
        try:
            send(remote[1], kind, id=self.id, token=self._token, **body)
            await bridge(local, remote)
        finally:
            await close(remote[1])
