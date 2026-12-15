"""Paired application protocol. In-memory links and stand-ins for native GPU processes."""

import asyncio
import struct
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from mycellm.cluster import desktop_settings, paired, runtime, split_runtime
from tests.cluster.test_engine import gguf


class Pipe:
    fingerprint = "a" * 64

    def __init__(self, local, remote, closed):
        self.local_fingerprint = local * 64
        self.peer_fingerprint = remote * 64
        self.incoming = asyncio.Queue()
        self.closed = closed
        self.frames = []
        self.change = None

    async def send(self, frame):
        self.frames.append(frame)
        if self.change:
            frame = self.change(frame)
        await self.other.incoming.put(frame)

    async def recv(self):
        return await self.incoming.get()

    async def wait_closed(self):
        await self.closed.wait()

    async def close(self):
        self.closed.set()


@pytest.fixture
def model(tmp_path):
    path = tmp_path / "private-local-name.gguf"
    path.write_bytes(gguf())
    return desktop_settings.read_model(path)


@pytest.fixture
def workers(monkeypatch, tmp_path):
    instances = {}
    staged = tmp_path / "stage" / "cc-split.exe"

    async def stage(directory, resources):
        return staged

    async def probe(directory):
        return runtime.GPU("Vulkan0", "test", 1 << 30, 1 << 30)

    class Worker:
        width = 128
        layers = 2
        loaded_layers = 1
        vocab_size = 256
        count = 129

        def __init__(self, exe, model, cut, side, gpu):
            assert exe == staged and cut == 1 and gpu is True
            self.closed = asyncio.Event()
            self.release = asyncio.Event()
            self.release.set()
            self.running = asyncio.Event()
            self.batches = []
            instances[side] = self

        async def start(self):
            pass

        async def reset(self):
            self.position = 0

        async def tokenize(self, prompt):
            return [4] * self.count

        async def head(self, ids):
            self.running.set()
            await self.release.wait()
            self.batches.append(len(ids))
            return b"\x00\x3c" * (self.width * len(ids))

        async def tail(self, data):
            self.batches.append(len(data) // (2 * self.width))
            self.position += self.batches[-1]
            return -1 if self.position > self.count else 42

        async def piece(self, token):
            return str(token).encode()

        async def close(self):
            self.closed.set()

        async def wait_closed(self):
            await self.closed.wait()

    monkeypatch.setattr(runtime, "probe", probe)
    monkeypatch.setattr(split_runtime, "prepare_worker", stage)
    monkeypatch.setattr(paired, "Shard", Worker)
    return instances


class Device:
    def __init__(self, link, role, **kwargs):
        self.link = link
        self.events = asyncio.Queue()
        self.session = paired.Paired(
            link, role, lambda k, v: self.events.put_nowait((k, v)), **kwargs
        )
        self.task = asyncio.create_task(self.session.run())

    async def wait(self, kind):
        while True:
            event, data = await self.events.get()
            if event == kind:
                return data


@asynccontextmanager
async def connect(model, *, confirm=True, share=True):
    closed = asyncio.Event()
    a, b = Pipe("1", "2", closed), Pipe("2", "1", closed)
    a.other, b.other = b, a
    head = Device(a, "head", model=model, cut=1)
    tail = Device(b, "tail")
    async with asyncio.timeout(4):
        try:
            if confirm:
                for device in (head, tail):
                    device.session.confirm("a" * 20)
                for device in (head, tail):
                    offer = await device.wait("offer")
                    assert offer.digest == model.digest and offer.cut == 1
            if share:
                for device in (head, tail):
                    device.session.share(model)
                for device in (head, tail):
                    await device.wait("ready")
            yield head, tail
        finally:
            await head.session.close()
            await tail.session.close()
            await asyncio.gather(head.task, tail.task, return_exceptions=True)


async def test_both_directions_and_multi_batch_prefill(model, workers):
    async with connect(model) as (a, b):
        assert await a.session.ask("你好") == "42"
        assert await b.session.ask("17 + 25") == "42"
        for worker in workers.values():
            assert worker.batches == [1, 64, 64, 1, 1, 64, 64, 1, 1]
        frames = b"".join(a.link.frames + b.link.frames)
        assert model.path.name.encode() not in frames
        assert b"GGUF" not in frames
        assert "你好".encode() not in frames
    assert all(w.closed.is_set() for w in workers.values())


async def test_both_must_confirm_then_share(model, workers):
    async with connect(model, confirm=False, share=False) as (a, b):
        with pytest.raises(PermissionError):
            a.session.share(model)
        with pytest.raises(PermissionError):
            a.session.confirm("a" * 19)
        with pytest.raises(PermissionError):
            b.session.confirm("b" * 20)
        a.session.confirm("a" * 20)
        await asyncio.sleep(0.03)
        assert not b.link.frames
        assert all(bytes.fromhex(model.digest) not in f for f in a.link.frames)
        b.session.confirm("a" * 20)
        await a.wait("offer")
        await b.wait("offer")
        a.session.share(model)
        with pytest.raises(PermissionError):
            await b.session.ask("too early")
        await asyncio.sleep(0.03)
        assert workers == {}


@pytest.mark.parametrize("cut", [0, 2, True])
async def test_no_empty_side(model, workers, cut):
    with pytest.raises(ValueError):
        paired.Paired(
            Pipe("1", "2", asyncio.Event()), "head", lambda *_: None, model=model, cut=cut
        )


async def test_different_file_same_name_and_replaced_file(model, workers):
    async with connect(model, share=False) as (a, b):
        for bad in [
            replace(model, digest="b" * 64),
            replace(model, size_bytes=model.size_bytes + 1),
            replace(model, quantization="F16"),
        ]:
            with pytest.raises(ValueError):
                b.session.share(bad)
        model.path.write_bytes(gguf()[:-1] + b"X")
        a.session.share(model)
        b.session.share(model)
        results = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) for e in results)
        assert not workers


async def test_low_memory_refused_before_start(model, workers, monkeypatch):
    async def low(directory):
        return runtime.GPU("Vulkan0", "test", 128 << 20, 1 << 30)

    monkeypatch.setattr(runtime, "probe", low)
    async with connect(model, share=False) as (a, b):
        a.session.share(model)
        b.session.share(model)
        results = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) for e in results)
        assert not workers


@pytest.mark.parametrize("failure", ["replay", "binding", "position", "nan", "short", "long"])
async def test_reject_bad_activation_before_tail(model, workers, failure):
    async with connect(model) as (a, b):

        def damage(frame):
            # First 64-token activation, 128 FP16 values per token.
            if len(frame) < 16384:
                return frame
            if failure == "replay":
                return a.link.frames[-2]
            if failure == "binding":
                return frame[:4] + bytes([frame[4] ^ 1]) + frame[5:]
            if failure == "position":
                return frame[:-16388] + struct.pack("!HH", 1, 64) + frame[-16384:]
            if failure == "nan":
                return frame[:-2] + b"\x00\x7e"
            if failure == "short":
                return frame[:-2]
            return frame + bytes(2)

        a.link.change = damage
        with pytest.raises(ConnectionError):
            await a.session.ask("will fail")
        with pytest.raises(ValueError):
            await b.task
        assert workers["tail"].batches == [1]


async def test_excessive_prompt_and_context(model, workers):
    async with connect(model) as (a, b):
        with pytest.raises(ValueError):
            await b.session.ask("x" * 4097)
        workers["head"].count = 2048
        with pytest.raises(ConnectionError):
            await a.session.ask("excessive tokens")
        assert workers["tail"].batches == [1]


@pytest.mark.parametrize("action", ["revoke", "cancel", "disconnect", "worker"])
async def test_stop_while_busy_releases_both_workers(model, workers, action):
    async with connect(model) as (a, b):
        head = workers["head"]
        head.running.clear()
        head.release.clear()
        request = asyncio.create_task(b.session.ask("wait"))
        await head.running.wait()
        with pytest.raises(RuntimeError):
            await a.session.ask("overlap")
        if action == "revoke":
            await b.session.close()
        elif action == "cancel":
            request.cancel()
        elif action == "disconnect":
            await a.link.close()
        else:
            await workers["tail"].close()
        results = await asyncio.gather(request, a.task, b.task, return_exceptions=True)
        assert isinstance(results[0], (ConnectionError, asyncio.CancelledError))
        assert all(w.closed.is_set() for w in workers.values())
        with pytest.raises(PermissionError):
            await b.session.ask("after shutdown")


async def test_grant_expires_while_idle(model, workers, monkeypatch):
    monkeypatch.setattr(paired, "SESSION_SECONDS", 0.5)
    async with connect(model) as (a, b):
        results = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(result, TimeoutError) for result in results)
        assert all(worker.closed.is_set() for worker in workers.values())
        with pytest.raises(PermissionError):
            await a.session.ask("expired")


async def test_joint_question_budget(model, workers, monkeypatch):
    monkeypatch.setattr(paired, "MAX_JOBS", 2)
    async with connect(model) as (a, b):
        assert await b.session.ask("one") == "42"
        assert await a.session.ask("two") == "42"
        await asyncio.gather(a.task, b.task, return_exceptions=True)
        with pytest.raises(PermissionError):
            await a.session.ask("three")
        assert workers["tail"].batches == [1, 64, 64, 1, 1, 64, 64, 1, 1]


async def test_revoke_during_worker_startup(model, workers, monkeypatch):
    starting = asyncio.Event()

    async def wait(self):
        starting.set()
        await asyncio.Future()

    monkeypatch.setattr(paired.Shard, "start", wait)
    async with connect(model, share=False) as (a, b):
        a.session.share(model)
        b.session.share(model)
        await starting.wait()
        await b.session.close()
        await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert all(worker.closed.is_set() for worker in workers.values())
        model.path.write_bytes(gguf())


async def test_crossed_requests_resolve_without_overlap(model, workers):
    async with connect(model) as (a, b):
        answers = await asyncio.gather(
            a.session.ask("A"), b.session.ask("B"), return_exceptions=True
        )
        assert answers[0] == "42" and isinstance(answers[1], RuntimeError)
        assert workers["tail"].batches == [1, 64, 64, 1, 1]
        assert await b.session.ask("B retry") == "42"
