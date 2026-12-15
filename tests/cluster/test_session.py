"""Local TLS integration. Independent simulated engines and child-process echo workers."""

import asyncio
import sys
from contextlib import nullcontext
from itertools import count
from secrets import token_hex

import pytest

from mycellm.cluster import _directory, runtime, session
from mycellm.cluster.engine import GPU, Model
from mycellm.inference.base import InferenceChunk


class EchoWorker:
    child = None

    def __init__(self, runtime):
        pass

    @property
    def alive(self):
        return self.child and self.child.returncode is None

    async def start(self):
        code = """
import socket
with socket.socket() as server:
    server.bind(("127.0.0.1", 0))
    server.listen()
    print(server.getsockname()[1], flush=True)
    while True:
        conn, _ = server.accept()
        with conn:
            conn.sendall(conn.recv(16))
"""
        self.child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE
        )
        return int(await self.child.stdout.readline())

    async def stop(self):
        if self.alive:
            self.child.kill()
        if self.child:
            await self.child.wait()


class Compute:
    alive = False

    def __init__(self, runtime):
        self.identity = runtime.name

    async def start(self, model, peers, counts):
        for port in peers:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"test")
            assert await reader.readexactly(4) == b"test"
            writer.close()
            await writer.wait_closed()
        await self.loaded.wait()
        self.alive = True
        return dict(enumerate(i for i, n in enumerate(counts) for _ in range(n)))

    async def stream(self, prompt, max_tokens):
        yield InferenceChunk(self.identity)
        await self.finish.wait()
        yield InferenceChunk("", finish_reason=prompt, prompt_tokens=7, completion_tokens=2)

    async def stop(self):
        self.alive = False


@pytest.fixture
def model(tmp_path, monkeypatch):
    model = Model(tmp_path / "test", "a" * 64, "demo", "Q4", 2048, 300, (100,) * 4, 100)
    monkeypatch.setattr(session, "inspect_model", lambda path: model)
    return model


@pytest.fixture
async def group(monkeypatch, tmp_path):
    async def probe(runtime):
        if runtime.name != "guest":
            return GPU("Vulkan0", "test", 300, 500)

    monkeypatch.setattr(session, "probe", probe)
    monkeypatch.setattr(session, "Worker", EchoWorker)
    monkeypatch.setattr(session, "Engine", Compute)
    Compute.loaded = asyncio.Event()
    Compute.finish = asyncio.Event()
    Compute.loaded.set()
    participants = []
    try:
        for name in ("one", "two", "alice", "bob", "guest"):
            s = session.Session(tmp_path / name, tmp_path / name)
            s._slot = nullcontext
            participants.append(s)
            if name == "one":
                await s.create("127.0.0.1")
            else:
                await s.join(participants[0].invite())
            await s.probe()
        yield participants
    finally:
        await asyncio.gather(*(s.stop() for s in participants))


async def wait_for(s, predicate):
    async with asyncio.timeout(10):
        while True:
            entries = await s.lobby()
            if entries and predicate(entries[0]):
                return entries[0]
            await asyncio.sleep(0.02)


async def test_two_routes(group, model):
    a, b, c, d, e = group
    key = await a.publish(model)
    assert await b.publish(model) == key
    await c.contribute(key)
    await d.contribute(key)
    active = (await wait_for(e, lambda m: len(m.ready) == 2)).ready
    assert len(active) == 2
    assert len({d for path in active for d in path.devices}) == 4
    requests = [asyncio.create_task(s.chat(key, "stop")) for s in (a, e)]
    await wait_for(e, lambda m: len(m.busy) == 2)
    Compute.finish.set()
    results = await asyncio.gather(*requests)
    assert {r.text for r in results} == {"one", "two"}
    assert all(r.complete and sum(r.shares.values()) == 100 for r in results)
    assert sum([(await s.lobby())[0].earned for s in group]) == 200


async def test_disconnect(group, model):
    a, _, c, d, e = group
    key = await a.publish(model)
    await c.contribute(key)
    await wait_for(e, lambda m: m.ready)
    text = asyncio.Event()
    e.emit = lambda event, data: text.set() if event == "text" else None
    answer = asyncio.create_task(e.chat(key, "stop"))
    await asyncio.wait_for(text.wait(), 4)
    await c.stop()
    result = await asyncio.wait_for(answer, 4)
    complete, charged = result.complete, result.shares
    assert not complete and not charged
    assert result.text == "one"
    assert not (await e.lobby())[0].earned
    await d.contribute(key)
    await wait_for(e, lambda m: m.ready)
    Compute.finish.set()
    assert (await e.chat(key, "stop")).complete


async def test_missing_worker(group, model):
    a, _, c, _, e = group
    key = await a.publish(model)
    (entry,) = await e.lobby()
    ready = entry.ready
    assert not ready
    assert len(entry.missing) == 2 and entry.capacity == 0
    assert (await c.lobby())[0].capacity == 2
    Compute.loaded.clear()
    await c.contribute(key)
    m = await wait_for(e, lambda m: m.loading)
    assert not m.ready
    with pytest.raises(RuntimeError):
        await e.chat(key, "stop")
    Compute.loaded.set()
    await wait_for(e, lambda m: m.ready)
    Compute.finish.set()
    assert not (await e.chat(key, "length")).complete
    assert not (await a.lobby())[0].earned


async def test_lending_only_when_idle_and_challenge(group, model):
    a, b, c, d, e = group
    key = await a.publish(model)
    assert not (await a.lobby())[0].credit
    assert await a.check()
    assert await a.check()
    assert (await a.lobby())[0].credit == 100
    assert not a.earned
    await c.contribute(key)
    await wait_for(e, lambda m: m.ready)
    await b.publish(model)
    reply = asyncio.create_task(e.chat(key, "stop"))
    await wait_for(e, lambda m: m.busy)
    with pytest.raises(RuntimeError):
        await c.lend()
    with pytest.raises(RuntimeError):
        await c.contribute(key)
    Compute.finish.set()
    assert (await reply).complete
    await a.lend()
    await wait_for(e, lambda m: m.ready and m.ready[0].host == b.id)
    await d.contribute(key)
    await wait_for(e, lambda m: len(m.ready) == 2)


@pytest.mark.parametrize("last", ["leader", "worker", "timeout"])
async def test_lending_waits_for_the_whole_group(group, model, monkeypatch, last):
    a, b, x, y, guest = group

    async def probe(root):
        return GPU("Vulkan0", "test", 400, 500)

    monkeypatch.setattr(session, "probe", probe)
    key = await a.publish(model, limit=2)
    await b.publish(model, limit=3)
    await x.contribute(key, limit=1)
    await y.contribute(key, limit=1)
    old = (await wait_for(guest, lambda m: m.ready)).ready[0]
    assert old.devices == (b.id, x.id)
    call = a._directory._call
    first, delayed, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_ack(device, op, job, *args, **kwargs):
        result = await call(device, op, job, *args, **kwargs)
        if op == "release" and job == str(old.lease):
            if device == (b.id if last == "leader" else x.id):
                delayed.set()
                await resume.wait()
                if last == "timeout":
                    raise TimeoutError
            else:
                first.set()
        return result

    monkeypatch.setattr(a._directory, "_call", hold_ack)
    try:
        await b.lend()
        await asyncio.wait_for(asyncio.gather(first.wait(), delayed.wait()), 5)
        (entry,) = await guest.lobby()
        assert not entry.ready and not entry.loading
        assert entry.candidates == 2  # only a and y until both releases settle
    finally:
        resume.set()
    entry = await wait_for(guest, lambda m: m.ready)
    (route,) = entry.ready
    if last == "timeout":
        assert entry.candidates == 3 and route.devices == (b.id, y.id)
    else:
        assert route.host == a.id and set(route.devices[1:]) == {x.id, y.id}


async def test_new_worker_resets_the_hosts_previous_measurements(group, model, monkeypatch):
    a, _, x, y, guest = group
    key = await a.publish(model)
    await x.contribute(key)
    await wait_for(guest, lambda m: m.ready)
    monkeypatch.setattr(_directory, "monotonic", count().__next__)
    Compute.finish.set()
    answer = await guest.chat(key, "stop")
    assert answer.complete and answer.ttft_s > 0
    await x.withdraw()
    await y.contribute(key)
    await wait_for(guest, lambda m: m.ready)
    selected = []
    guest.emit = lambda event, data: selected.append(data) if event == "selected" else None
    assert (await guest.chat(key, "stop")).complete
    assert selected[0]["estimate"]["ttft_s"] == 0


@pytest.mark.parametrize("free", [0, 299, 300])
async def test_worker_checks_local_memory_before_opening_rpc(group, model, monkeypatch, free):
    a, _, x, y, guest = group
    key = await a.publish(model)

    # Pledge three layers. Only two are assigned, requiring 100 + 2 * 100 bytes.
    async def registration_probe(root):
        return GPU("Vulkan0", "test", 400, 500)

    async def probe(root):
        return GPU("Vulkan0", "test", free, 500)

    class LocalWorker(runtime.Worker):
        # Exercise the native startup checks with only the RPC executable replaced.
        async def _launch(self, *args):
            self.echo = EchoWorker(self.root)
            self.port = await self.echo.start()
            self._process = self.echo.child

    monkeypatch.setattr(session, "probe", registration_probe)
    monkeypatch.setattr(runtime, "probe", probe)
    monkeypatch.setattr(session, "Worker", LocalWorker)
    await x.contribute(key)
    entry = await wait_for(guest, lambda m: m.ready or (not m.loading and m.hosts == 1))
    if free == 300:
        assert entry.ready[0].devices == (a.id, x.id)
    else:
        assert not entry.ready and entry.candidates == 1
        monkeypatch.setattr(session, "Worker", EchoWorker)
        await y.contribute(key)
        replacement = await wait_for(guest, lambda m: m.ready)
        assert replacement.ready[0].devices == (a.id, y.id)


async def test_restart_revoke_and_forget(group, model):
    a, b, c, d, e = group
    address = a.room.ip, a.room.port
    oldid = b.id
    await b.publish(model)
    await a.stop()
    await b.stop()
    await a.resume()
    assert address == (a.room.ip, a.room.port)
    await b.resume()
    assert b.id == oldid and b.key is None and await b.lobby() == []
    await a.revoke(oldid)
    await b.stop()
    with pytest.raises(PermissionError):
        await b.resume()
    await b.forget()
    await b.join(a.invite())
    new = b.id
    await b.forget()
    assert new not in a.room.members and not b.saved
    await a.forget()
    await a.create(*address)
    assert len(a.room.members) == 1


async def test_invalid_assignment_and_forgery(group, model, monkeypatch):
    a, _, c, _, e = group
    key = await a.publish(model)

    async def bad_map(self, model, peers, counts):
        self.alive = True
        return {0: 0, 1: False, 2: 1, 3: 1}

    monkeypatch.setattr(Compute, "start", bad_map)
    with pytest.raises(RuntimeError):
        await e.member.request("reply", dict(call="madeup", result={"layers": [0, 0, 1, 1]}))
    with pytest.raises(RuntimeError):
        await e.member.request("offer", dict(key=vars(key), capacity=True, region=None))
    await c.contribute(key)
    async with asyncio.timeout(3):
        while a.key:
            await asyncio.sleep(0.01)
    assert not await e.lobby()


async def test_lost_grant_during_generation(group, model):
    a, _, c, _, e = group
    key = await a.publish(model)
    await c.contribute(key)
    await wait_for(e, lambda m: m.ready)
    reply = asyncio.create_task(e.chat(key, "stop"))
    await wait_for(e, lambda m: m.busy)
    a.room.cancel(str(c.route.lease))
    Compute.finish.set()
    answer = await asyncio.wait_for(reply, 3)
    assert not answer.complete and not answer.shares
    assert not a._directory.trial.orders


async def test_slot_and_no_gpu(group, model, monkeypatch, tmp_path):
    monkeypatch.setattr(session, "_SLOT_NAME", "MycellmTest" + token_hex(16))
    monkeypatch.setattr(session.Path, "home", lambda: tmp_path)
    a, _, c, _, e = group
    a._slot = c._slot = session._physical_slot
    key = await a.publish(model)
    with pytest.raises((OSError, RuntimeError)):
        await c.contribute(key)
    with pytest.raises(RuntimeError):
        await e.contribute(key)
    await a.withdraw()
    await c.publish(model)
    assert (await e.lobby())[0].hosts == 1
    e.set_region((22.31, 114.08))
    assert e.region == (22, 114)
    e.set_region(None)
    assert e.region is None


async def test_cancel_customer_before_usage(group, model):
    a, _, c, _, e = group
    key = await a.publish(model)
    await c.contribute(key)
    await wait_for(e, lambda m: m.ready)
    reply = asyncio.create_task(e.chat(key, "stop"))
    await wait_for(e, lambda m: m.busy)
    reply.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reply
    Compute.finish.set()
    await wait_for(e, lambda m: m.ready and not m.busy)
    assert not a._directory.trial.orders
    assert (await e.chat(key, "stop")).complete


async def test_cancelled_grant_cannot_take_order(group, model):
    a, _, c, _, e = group
    key = await a.publish(model)
    await c.contribute(key)
    await wait_for(e, lambda m: m.ready)
    a.room.cancel(str(c.route.lease))
    Compute.finish.set()
    with pytest.raises(RuntimeError):
        await e.chat(key, "stop")
    assert not a._directory.trial.orders


async def test_unknown_usage_and_failed_challenge(group, model, monkeypatch):
    a, _, c, _, e = group
    key = await a.publish(model)
    nonce = await a.member.request("challenge", {})
    assert not (await a.member.request("proof", dict(**nonce, free=0)))["passed"]
    assert not (await a.lobby())[0].credit

    async def missing_usage(self, prompt, max_tokens):
        yield InferenceChunk("output")
        yield InferenceChunk("", finish_reason="stop", prompt_tokens=3)

    monkeypatch.setattr(Compute, "stream", missing_usage)
    await c.contribute(key)
    await wait_for(e, lambda m: m.ready)
    answer = await e.chat(key, "hello")
    assert not answer.complete and not answer.shares
    assert not a._directory.trial.orders


async def test_stop_during_start(tmp_path, monkeypatch):
    from mycellm.cluster.transport import Room

    started = asyncio.Event()
    release = asyncio.Event()
    rooms = []
    start = Room.start

    async def hold_open(room, ip, port):
        result = await start(room, ip, port)
        rooms.append(room)
        started.set()
        await release.wait()
        return result

    monkeypatch.setattr(Room, "start", hold_open)
    s = session.Session(tmp_path, tmp_path)
    task = asyncio.create_task(s.create("127.0.0.1"))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(s.stop(), 3)
        assert task.done()
        assert s.room is None and not s.connected
        with pytest.raises(ConnectionError):
            rooms[0].invite()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await s.stop()
        for room in rooms:
            await room.stop()


@pytest.mark.parametrize("switch", [False, True])
async def test_publish_during_inspection(group, model, monkeypatch, switch):
    from threading import Event

    _, b, _, _, _ = group
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def inspect(path):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return model

    monkeypatch.setattr(session, "inspect_model", inspect)
    pending = asyncio.create_task(b.publish(model))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if switch:
            await b.forget()
            await b.create("127.0.0.1")
        else:
            await b.withdraw()
    finally:
        release.set()
    with pytest.raises(RuntimeError):
        await pending
    assert b.key is None and not await b.lobby()


@pytest.mark.parametrize("action", ["join", "resume"])
async def test_stop_during_login(group, monkeypatch, action):
    a, b, *_ = group
    if action == "join":
        await b.forget()
    else:
        await b.stop()
    started = asyncio.Event()
    release = asyncio.Event()

    async def pending(*args):
        started.set()
        await release.wait()

    monkeypatch.setattr(b.member, action, pending)
    task = asyncio.create_task(b.join(a.invite()) if action == "join" else b.resume())
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(b.stop(), 2)
        assert task.cancelled()
        assert not b.connected
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_selected_event_includes_request_estimate_and_reason(group, model):
    a, _, c, _, guest = group
    key = await a.publish(model)
    await c.contribute(key)
    await wait_for(guest, lambda m: m.ready)
    selected = []
    guest.emit = lambda event, data: selected.append(data) if event == "selected" else None
    Compute.finish.set()
    answer = await guest.chat(key, "stop", max_tokens=32)
    assert answer.complete
    (event,) = selected
    assert event["reason"] == "only"
    assert event["seconds"] == pytest.approx(3.2 + event["estimate"]["rtt_ms"] / 1000)
