import asyncio
import os

import pytest

from mycellm.cluster import transport
from mycellm.cluster.transport import Member, Room

LOCAL = "127.0.0.1"


@pytest.fixture
async def room(tmp_path):
    room = Room(tmp_path / "host")
    await room.start(LOCAL)
    try:
        yield room
    finally:
        await room.stop()


async def until(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


async def test_wrong_pin(room, tmp_path):
    invite = room.invite()
    member = Member(tmp_path)
    with pytest.raises(PermissionError):
        await member.join(invite.replace(room.pin, "0" * 64))
    assert not room.roster
    await member.join(invite)
    await member.stop()


async def test_expired(room, tmp_path, monkeypatch):
    now = transport.monotonic()
    monkeypatch.setattr(transport, "monotonic", lambda: now)
    invite = room.invite()
    now += 600
    with pytest.raises(PermissionError):
        await Member(tmp_path).join(invite)


async def test_replay(room, tmp_path):
    invite = room.invite()
    a, b = Member(tmp_path / "a"), Member(tmp_path / "b")
    results = await asyncio.gather(a.join(invite), b.join(invite), return_exceptions=True)
    assert sum(isinstance(result, PermissionError) for result in results) == 1
    assert len(room.roster) == 1
    await a.stop()
    await b.stop()
    with pytest.raises(PermissionError):
        await Member(tmp_path).join(invite)


async def test_revoked(room, tmp_path):
    client = Member(tmp_path)
    await client.join(room.invite())
    identity = client.id
    await client.stop()
    await room.stop()
    restarted = Room(tmp_path / "host")
    await restarted.start(room.ip, room.port)
    try:
        lost = asyncio.Event()
        client = Member(tmp_path, on_disconnect=lost.set)
        await client.resume()
        assert client.id == identity
        await restarted.revoke(identity)
        await asyncio.wait_for(lost.wait(), 2)
        assert identity not in restarted.roster
        with pytest.raises(ConnectionError):
            await client.request("read", {})
        with pytest.raises(PermissionError):
            await client.resume()
        await client.forget()
        with pytest.raises(FileNotFoundError):
            await client.resume()
    finally:
        await restarted.stop()


@pytest.mark.parametrize("address", ["0.0.0.0", "8.8.8.8", "::1", "localhost", "169.254.1.1"])
async def test_restrict_addresses(tmp_path, address):
    with pytest.raises(ValueError):
        await Room(tmp_path).start(address)
    with pytest.raises(ValueError):
        await Member(tmp_path).join(f"{address}:1234:{'f' * 64}:{'a' * 32}")


async def test_control(tmp_path):
    seen, lost = [], []

    async def command(who, op, payload):
        assert who == member.id
        if op == "fail":
            raise RuntimeError("private text")
        return {"op": op, **payload}

    async def event(name, payload):
        seen.append(await member.request(name, payload))

    room = Room(tmp_path, on_command=command, on_disconnect=lost.append)
    member = Member(tmp_path, on_event=event)
    await room.start(LOCAL)
    try:
        await member.join(room.invite())
        await until(lambda: room.roster[member.id] is not None)
        assert room.roster[member.id] >= 0
        with pytest.raises(ValueError):
            await member.request("bad command", {})
        with pytest.raises(ValueError):
            await member.request("bad", {"data": "x" * 2**20})
        with pytest.raises(RuntimeError) as exc:
            await member.request("fail", {})
        assert "private text" not in str(exc.value)
        for index in range(3):
            await room.push(member.id, "echo", {"index": index})
        await until(lambda: len(seen) == 3)
        assert seen == [{"op": "echo", "index": i} for i in range(3)]
        identity = member.id
        await member.stop()
        await until(lambda: lost == [identity])
        with pytest.raises(ConnectionError):
            await room.push(identity, "echo", {})
    finally:
        await room.stop()


@pytest.fixture
async def pair(room, tmp_path):
    leader, owner = Member(tmp_path / "a"), Member(tmp_path / "b")
    await leader.join(room.invite())
    await owner.join(room.invite())
    return leader, owner


@pytest.fixture
async def worker():
    async def echo(reader, writer):
        try:
            writer.write(b"ready")
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(echo, LOCAL, 0) as server:
        yield server.sockets[0].getsockname()[1]


async def authorize(room, leader, owner, worker, ttl=3600):
    room.authorize("job", leader.id, owner.id, ttl)
    owner.allow("job", leader.id, worker, 3600)
    return await leader.listen("job", owner.id, 3600)


async def exchange(port, size=64):
    reader, writer = await asyncio.open_connection(LOCAL, port)
    try:
        data = os.urandom(size)
        writer.write(data)
        await writer.drain()
        received = await asyncio.wait_for(reader.readexactly(5 + size), 5)
        assert received == b"ready" + data
    finally:
        writer.close()
        await writer.wait_closed()


async def test_multiple_workers(room, pair, worker, tmp_path):
    leader, owner = pair
    other = Member(tmp_path)
    await other.join(room.invite())
    a = await authorize(room, leader, owner, worker)
    b = await authorize(room, leader, other, worker)
    await asyncio.gather(exchange(a, 2**20), exchange(b, 2**20), *(exchange(a) for _ in range(15)))
    for _ in range(5):
        await exchange(b)


async def test_requires_owner_consent_and_correct_leader(room, pair, worker, tmp_path):
    leader, owner = pair
    room.authorize("job", leader.id, owner.id, 60)
    port = await leader.listen("job", owner.id, 60)
    with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
        await exchange(port)
    owner.allow("job", leader.id, worker, 60)
    stranger = Member(tmp_path)
    await stranger.join(room.invite())
    wrong = await stranger.listen("job", owner.id, 60)
    with pytest.raises((asyncio.IncompleteReadError, ConnectionError)):
        await exchange(wrong)
    await exchange(port)


@pytest.mark.parametrize("action", ["cancel", "revoke", "disconnect", "expire", "stop"])
async def test_stop(room, pair, worker, action):
    leader, owner = pair
    port = await authorize(room, leader, owner, worker, 0.6 if action == "expire" else 60)
    reader, writer = await asyncio.open_connection(LOCAL, port)
    assert await asyncio.wait_for(reader.readexactly(5), 3) == b"ready"
    if action == "cancel":
        room.cancel("job")
    elif action == "revoke":
        await room.revoke(owner.id)
    elif action == "disconnect":
        await owner.stop()
    elif action == "stop":
        await room.stop()
    try:
        assert not await asyncio.wait_for(reader.read(1), 3)
    except ConnectionResetError:
        pass
    finally:
        writer.close()
    await until(lambda: not leader.listeners)
    assert not leader.listeners
    with pytest.raises(OSError):
        await asyncio.open_connection(LOCAL, port)


@pytest.mark.parametrize(
    "data",
    [
        (2**30).to_bytes(4),
        b"[]",
        b'{"kind":"resume","id":"someone","secret":[]}',
        b'{"kind":"request","op":"lobby","payload":{}}',
    ],
)
async def test_invalid_first_frame_fails_closed(room, data):
    from mycellm.cluster._wire import Endpoint

    reader, writer = await Endpoint(room.ip, room.port, room.pin).open()
    try:
        if len(data) != 4:
            data = len(data).to_bytes(4) + data
        writer.write(data)
        assert b"welcome" not in await asyncio.wait_for(reader.read(), 2)
        assert not room.roster
    finally:
        writer.close()
        await writer.wait_closed()


async def test_device_credentials_cannot_be_swapped(room, pair, tmp_path):
    import json

    leader, owner = pair
    await owner.stop()
    await leader.stop()
    await until(lambda: not room.roster)
    path = tmp_path / "a" / "membership.json"
    saved = json.loads(path.read_text(encoding="utf8"))
    saved["id"] = owner.id
    path.write_text(json.dumps(saved), encoding="utf8")
    with pytest.raises(PermissionError):
        await leader.resume()
    await room.revoke(owner.id)
    assert leader.id in room.members and owner.id not in room.members
    with pytest.raises(PermissionError):
        await owner.resume()


async def test_unanswered_heartbeat_drops_peer(room, monkeypatch):
    from mycellm.cluster._wire import Endpoint, receive, send

    monkeypatch.setattr(transport, "HEARTBEAT", 0.1)
    reader, writer = await Endpoint(room.ip, room.port, room.pin).open()
    try:
        send(writer, "join", ticket=room.invite().split(":")[-1])
        assert (await receive(reader))["kind"] == "welcome"
        assert (await receive(reader))["kind"] == "ping"
        assert not await asyncio.wait_for(reader.read(), 2)
        await until(lambda: not room.roster)
    finally:
        writer.close()
        await writer.wait_closed()


async def test_leader_cancel_stops_active_lease(room, pair, worker):
    leader, owner = pair
    port = await authorize(room, leader, owner, worker)
    await exchange(port)
    leader.cancel("job")
    assert not leader.listeners
    # Same control channel. The directory processes cancel before this request.
    with pytest.raises(RuntimeError):
        await leader.request("barrier", {})
    with pytest.raises(ConnectionError):
        await leader.listen("job", owner.id, 60)
    with pytest.raises(ConnectionError):
        room.authorize("job", leader.id, owner.id, 60)


@pytest.mark.parametrize("side", ["leader", "owner"])
async def test_cancel_before_assignment_finishes(room, pair, worker, side):
    leader, owner = pair
    client = leader if side == "leader" else owner
    started, resume, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    rejected = []

    async def assign(event, payload):
        started.set()
        await resume.wait()
        try:
            if client == leader:
                await leader.listen("delayed", owner.id, 60)
            else:
                owner.allow("delayed", leader.id, worker, 60)
        except ConnectionError:
            rejected.append(side)
        finished.set()

    client.on_event = assign
    room.authorize("delayed", leader.id, owner.id, 60)
    await room.push(client.id, "assign", {})
    await asyncio.wait_for(started.wait(), 2)
    room.cancel("delayed")
    # Wait for the control reader to process the cancellation before unblocking the handler.
    with pytest.raises(RuntimeError):
        await client.request("barrier", {})
    resume.set()
    await asyncio.wait_for(finished.wait(), 2)
    assert not client.listeners
    assert "delayed" not in client._jobs
    assert rejected == [side]


async def test_raising_disconnect_cannot_interrupt_revoke_or_stop(room, pair, tmp_path, caplog):
    lost = []

    def broken(identity):
        lost.append(identity)
        raise RuntimeError("unsafe callback details")

    a, b = pair
    c = Member(tmp_path / "c")
    await c.join(room.invite())
    room.on_disconnect = broken
    await room.revoke(a.id)
    assert a.id not in room.members
    await a.stop()
    with pytest.raises(PermissionError):
        await a.resume()
    await room.stop()
    assert not room.roster
    assert sorted(lost) == sorted([a.id, b.id, c.id])
    assert len([r for r in caplog.records if r.name == transport.__name__]) == 3
    assert "unsafe callback details" not in caplog.text
    await room.start(room.ip, room.port)
    with pytest.raises(PermissionError):
        await a.resume()


async def test_stop_during_login(room, tmp_path, monkeypatch):
    from mycellm.cluster._wire import Endpoint

    started = asyncio.Event()

    async def stalled(self):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Endpoint, "open", stalled)
    member = Member(tmp_path)
    login = asyncio.create_task(member.join(room.invite()))
    await started.wait()
    await member.stop()
    assert login.cancelled()
