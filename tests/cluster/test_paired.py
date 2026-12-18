"""Paired protocol on in-memory and loopback QUIC links, with stand-in GPU processes."""

import asyncio
import struct
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import (
    desktop_settings, hall_local, paired, peer, public_inference, runtime, split_runtime,
)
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
        vocab_size = 256
        count = 129

        def __init__(self, exe, model, cut, side, gpu):
            assert exe == staged and gpu is True
            self.layers = desktop_settings.read_model(model).layers
            self.loaded_layers = cut if side == "head" else self.layers - cut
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
    monkeypatch.setattr(public_inference, "Shard", Worker)
    return instances


def test_cancelled_hash_never_returns_partial_digest(model):
    import threading

    from mycellm.cluster import hall_local

    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(InterruptedError):
        hall_local.inspect(model.path, cancel=cancelled)


async def test_revoke_signals_background_reader_before_closing(
    links, hall_model, workers, monkeypatch
):
    import threading

    from mycellm.cluster import hall_local

    reading = threading.Event()
    stopped = threading.Event()

    def inspect(path, *, cancel):
        reading.set()
        if cancel.wait(4):
            stopped.set()
        raise InterruptedError

    monkeypatch.setattr(hall_local, "inspect", inspect)
    async with automatic(links, hall_model) as (a, b):
        for device in (a, b):
            await device.wait("offer")
            device.session.share(hall_model)
        assert await asyncio.to_thread(reading.wait, 1)
        await a.session.close()
        assert await asyncio.to_thread(stopped.wait, 1)
        assert not workers


class Device:
    def __init__(self, link, role, *, factory=paired.Paired, **kwargs):
        self.link = link
        self.events = asyncio.Queue()
        self.session = factory(link, role, lambda k, v: self.events.put_nowait((k, v)), **kwargs)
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


async def test_last_answer_survives_slow_requester_at_quota(model, workers, monkeypatch):
    monkeypatch.setattr(paired, "MAX_JOBS", 1)
    async with connect(model) as (a, b):
        finish = b.session._job

        async def slow_finish():
            answer = await finish()
            await a.wait("quota")
            # Let the other event loop finish its last turn before delivering
            # our local result, as on a busy Windows desktop.
            await asyncio.sleep(0.05)
            return answer

        monkeypatch.setattr(b.session, "_job", slow_finish)
        assert await b.session.ask("last question") == "42"
        await asyncio.gather(a.task, b.task)
        assert all(worker.closed.is_set() for worker in workers.values())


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


@pytest.fixture
def hall_model(tmp_path):
    """Eight layers at 32 MiB KV each, using tiny real on-disk GGUF tensors."""

    def string(value):
        return struct.pack("<Q", len(value)) + value.encode()

    fields = {
        "general.file_type": 15,
        "qwen2.context_length": 2048,
        "qwen2.block_count": 8,
        "qwen2.attention.head_count": 4,
        "qwen2.attention.head_count_kv": 2,
        "qwen2.embedding_length": 8192,
    }
    names = [
        "token_embd.weight",
        "output_norm.weight",
        *(f"blk.{i}.attn_q.weight" for i in range(8)),
    ]
    names.append("output.weight")
    header = struct.pack("<4sIQQ", b"GGUF", 3, len(names), len(fields) + 1)
    header += string("general.architecture") + struct.pack("<I", 8) + string("qwen2")
    for key, value in fields.items():
        header += string(key) + struct.pack("<II", 4, value)
    for i, name in enumerate(names):
        # Separate output is 64 bytes. All other tensors are 32 bytes.
        width = 16 if name == "output.weight" else 8
        header += string(name) + struct.pack("<IQIQ", 1, width, 0, i * 32)
    path = tmp_path / "private-a.gguf"
    path.write_bytes(header + bytes(-len(header) % 32) + bytes(12 * 32))
    return hall_local.inspect(path)


def test_hall_reserves_output_norm_workspace_and_kv_but_not_cpu_input(hall_model):
    # 64-byte output, 32-byte norm and one 32-byte block with 32 MiB of KV.
    needed = (512 << 20) + 64 + 32 + 32 + (32 << 20)
    assert hall_model.overhead_bytes == (512 << 20) + 64 + 32 + 32
    assert hall_model.capacity(needed) == 0
    assert hall_local.capacity(hall_model, needed * 2, 50) == 1
    assert hall_local.capacity(hall_model, needed * 2 - 1, 50) == 0


def test_hall_keeps_tied_embeddings_and_other_architectures(model, hall_model):
    path = hall_model.path
    path.write_bytes(path.read_bytes().replace(b"qwen2", b"llama"))
    generic = desktop_settings.read_model(path)
    for full in (model, generic):
        needed = full.overhead_bytes + max(full.layer_bytes)
        assert hall_local.capacity(full, needed, 100) == 1
        assert hall_local.capacity(full, needed - 1, 100) == 0


async def test_auto_native_budget_at_threshold(links, hall_model, workers, monkeypatch):
    async def exact(_):
        needed = (512 << 20) + 64 + 32 + 4 * ((32 << 20) + 32)
        return runtime.GPU("Vulkan0", "test", needed, 1 << 30)

    monkeypatch.setattr(runtime, "probe", exact)
    async with automatic(links, hall_model, (100, 100)) as (a, b):
        for device in (a, b):
            assert (await device.wait("offer")).cut == 4
            device.session.share(hall_model)
        for device in (a, b):
            await device.wait("ready")


async def test_manual_keeps_original_shared_weight_budget(hall_model, workers, monkeypatch):
    async def just_short(_):
        needed = hall_model.overhead_bytes + 7 * max(hall_model.layer_bytes)
        return runtime.GPU("Vulkan0", "test", needed - 1, 1 << 30)

    monkeypatch.setattr(runtime, "probe", just_short)
    async with connect(hall_model, share=False) as (a, b):
        a.session.share(hall_model)
        b.session.share(hall_model)
        with pytest.raises(ValueError, match="显存"):
            await b.task
        assert not workers


async def test_auto_probes_after_slowest_worker_is_staged(links, hall_model, workers, monkeypatch):
    stage, probe = split_runtime.prepare_worker, runtime.probe
    slow, fast, release, premature = (asyncio.Event() for _ in range(4))

    async def uneven_stage(directory, resources):
        if not slow.is_set():
            slow.set()
            await release.wait()
        else:
            fast.set()
        return await stage(directory, resources)

    async def checked_probe(directory):
        if fast.is_set() and not release.is_set():
            premature.set()
        return await probe(directory)

    monkeypatch.setattr(split_runtime, "prepare_worker", uneven_stage)
    monkeypatch.setattr(runtime, "probe", checked_probe)
    async with automatic(links, hall_model) as (a, b):
        for device in (a, b):
            await device.wait("offer")
            device.session.share(hall_model)
        await fast.wait()
        assert not premature.is_set() and not workers
        release.set()
        for device in (a, b):
            await device.wait("ready")


@pytest.fixture
async def links(monkeypatch, tmp_path):
    async with AsyncExitStack() as stack:
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "A"))
        host = await peer.host("127.0.0.1")
        stack.push_async_callback(host.close)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "B"))
        tail = await peer.join(host.invite, allow_lan=True)
        stack.push_async_callback(tail.close)
        head = await host.accept()
        stack.push_async_callback(head.close)
        assert head.local_fingerprint != tail.local_fingerprint
        yield head, tail


@pytest.fixture
async def matched_links(monkeypatch, tmp_path, hall_model):
    """Two authenticated contributors, without invitations or a designated host."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(peer, "device_key", Ed25519PrivateKey.generate)
    async with AsyncExitStack() as stack:
        helper = await peer.assist("127.0.0.1", allow_match=True)
        stack.push_async_callback(helper.close)

        async def enroll():
            link, side = await peer.match(
                helper.address, hall_model.digest, hall_model.layers, 8, allow_lan=True
            )
            stack.push_async_callback(link.close)
            return side, link

        async with asyncio.timeout(6):
            matched = dict(await asyncio.gather(enroll(), enroll()))
        yield matched["head"], matched["tail"]


@asynccontextmanager
async def automatic(links, model, percentages=(63, 69), other=None, *, confirm=True, pool=False):
    factory = paired.Paired.pool if pool else paired.Paired.auto
    a = Device(links[0], "head", factory=factory, model=model, percent=percentages[0])
    b = Device(links[1], "tail", factory=factory, model=other or model, percent=percentages[1])
    async with asyncio.timeout(6):
        try:
            if confirm and not pool:
                a.session.confirm(b.link.fingerprint[-20:])
                b.session.confirm(a.link.fingerprint[-20:])
            yield a, b
        finally:
            await asyncio.gather(a.session.close(), b.session.close())
            await asyncio.gather(a.task, b.task, return_exceptions=True)


async def test_pool_rejects_invitation_links(links, hall_model):
    for link, role in zip(links, ("head", "tail")):
        with pytest.raises(PermissionError):
            paired.Paired.pool(link, role, lambda *_: None, hall_model, 85)


async def test_pool_rejects_another_model_with_same_suffix(matched_links, hall_model):
    first = "1" if hall_model.digest[0] == "0" else "0"
    other = replace(hall_model, digest=first + hall_model.digest[1:])
    for link, role in zip(matched_links, ("head", "tail")):
        with pytest.raises(PermissionError):
            paired.Paired.pool(link, role, lambda *_: None, other, 85)


@pytest.mark.parametrize("percentages, cut", [((54, 72), 1), ((100, 54), 7)])
async def test_pool_no_manual_confirmation_both_share(
    matched_links, hall_model, workers, percentages, cut
):
    async with automatic(matched_links, hall_model, percentages, pool=True) as (a, b):
        with pytest.raises(PermissionError):
            b.session.share(hall_model)
        offer = await a.wait("offer")
        assert offer == await b.wait("offer")
        assert offer.cut == cut
        a.session.share(hall_model)
        await asyncio.sleep(0.05)
        assert not workers
        b.session.share(hall_model)
        for device, count in ((a, cut), (b, 8 - cut)):
            assert await device.wait("loaded") == count
            await device.wait("ready")
        assert await b.session.ask("pooled question") == "42"
    assert all(worker.closed.is_set() for worker in workers.values())


async def test_pool_rejects_mixed_handshake(matched_links, hall_model, workers):
    head, tail = matched_links
    a = Device(head, "head", factory=paired.Paired.pool, model=hall_model, percent=85)
    b = Device(tail, "tail", factory=paired.Paired.auto, model=hall_model, percent=85)
    try:
        async with asyncio.timeout(5):
            b.session.confirm(head.fingerprint[-20:])
            errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
            assert any(isinstance(error, ValueError) for error in errors)
            assert a.events.empty() and b.events.empty() and not workers
    finally:
        await asyncio.gather(a.session.close(), b.session.close())
        await asyncio.gather(a.task, b.task, return_exceptions=True)


async def test_pool_rejects_inconsistent_shape_before_probing(
    matched_links, hall_model, workers, monkeypatch
):
    async def unexpected_probe(_):
        pytest.fail("model shape mismatch must stop the pool handshake")

    monkeypatch.setattr(runtime, "probe", unexpected_probe)
    other = replace(hall_model, quantization="F16")
    async with automatic(matched_links, hall_model, other=other, pool=True) as (a, b):
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(error, ValueError) for error in errors)
        assert a.events.empty() and b.events.empty() and not workers


async def test_pool_requires_each_device_to_fit_one_layer(matched_links, hall_model, workers):
    async with automatic(matched_links, hall_model, (50, 100), pool=True) as (a, b):
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) and "显存" in str(e) for e in errors)
        assert a.events.empty() and b.events.empty() and not workers


async def test_pool_never_loads_if_vulkan_lost(matched_links, hall_model, workers, monkeypatch):
    async def cpu(_):
        return runtime.GPU("CPU", "test", 1 << 30, 1 << 30)

    async with automatic(matched_links, hall_model, pool=True) as (a, b):
        for device in (a, b):
            await device.wait("offer")
        monkeypatch.setattr(runtime, "probe", cpu)
        a.session.share(hall_model)
        b.session.share(hall_model)
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) and "Vulkan" in str(e) for e in errors)
        assert not workers


@pytest.mark.parametrize(
    "percentages,cut",
    [((63, 69), 3), ((69, 63), 5), ((100, 100), 4), ((54, 72), 1), ((100, 54), 7)],
)
async def test_auto_quic_split_after_consent(links, hall_model, workers, percentages, cut):
    # 63% and 69% of 1 GiB leave room for 4 and 6 layers. The nearest
    # proportional split of eight is 3 + 5, even though both could take more.
    copy = hall_model.path.with_name("private-b.gguf")
    copy.write_bytes(hall_model.path.read_bytes())
    other = hall_local.inspect(copy)
    async with automatic(links, hall_model, percentages, other, confirm=False) as (a, b):
        with pytest.raises(PermissionError):
            b.session.share(other)
        a.session.confirm(b.link.fingerprint[-20:])
        await asyncio.sleep(0.05)
        assert a.events.empty() and b.events.empty()
        b.session.confirm(a.link.fingerprint[-20:])
        offer = await a.wait("offer")
        assert offer == await b.wait("offer")
        assert offer.cut == cut and offer.layers == 8 and offer.digest == hall_model.digest
        a.session.share(hall_model)
        with pytest.raises(PermissionError):
            await a.session.ask("too early")
        await asyncio.sleep(0.05)
        assert not workers
        b.session.share(other)
        for device, expected in [(a, cut), (b, 8 - cut)]:
            assert await device.wait("loaded") == expected
            await device.wait("ready")
        assert await a.session.ask("head") == "42"
        assert await b.session.ask("tail") == "42"
        await b.session.close()
        with pytest.raises(ConnectionError):
            await a.task
        with pytest.raises(PermissionError):
            await a.session.ask("revoked")
        assert all(worker.closed.is_set() for worker in workers.values())


async def test_auto_no_metadata_before_confirmation_and_no_load_after_revoke(hall_model, workers):
    closed = asyncio.Event()
    head, tail = Pipe("1", "2", closed), Pipe("2", "1", closed)
    head.other, tail.other = tail, head
    async with automatic((head, tail), hall_model, confirm=False) as (a, b):
        a.session.confirm(tail.fingerprint[-20:])
        confirmation = await tail.incoming.get()
        assert len(confirmation) == paired._HEADER.size and tail.incoming.empty()
        assert not tail.frames
        tail.incoming.put_nowait(confirmation)
        b.session.confirm(head.fingerprint[-20:])
        await a.wait("offer")
        await b.wait("offer")
        assert hall_model.path.name.encode() not in b"".join(head.frames + tail.frames)
        a.session.share(hall_model)
        await b.session.close()
        with pytest.raises(ConnectionError):
            await a.task
        assert not workers


@pytest.mark.parametrize("percent", [None, True, 0, 101, 85.0, "85"])
def test_auto_invalid_budget_is_never_manual(hall_model, percent):
    with pytest.raises(ValueError):
        paired.Paired.auto(
            Pipe("1", "2", asyncio.Event()), "tail", lambda *_: None, hall_model, percent
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"digest": "c" * 64},
        {"quantization": "F16"},
        {"size_bytes": 1000},
        {"layer_bytes": (123,) * 8},
        {"cpu_embedding_bytes": 0},
    ],
)
async def test_auto_incompatible_models_no_offer(links, hall_model, workers, changes):
    async with automatic(links, hall_model, other=replace(hall_model, **changes)) as (a, b):
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) and "GGUF" in str(e) for e in errors)
        assert a.events.empty() and b.events.empty() and not workers


@pytest.mark.parametrize("percentages", [(50, 100), (63, 60)])
async def test_auto_empty_side_or_missing_layers_no_offer(links, hall_model, workers, percentages):
    async with automatic(links, hall_model, percentages) as (a, b):
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) and "显存" in str(e) for e in errors)
        assert a.events.empty() and b.events.empty() and not workers


@pytest.mark.parametrize("percentages", [(69, 63), (63, 69)])
async def test_auto_recheck_percent_after_both_share(
    links, hall_model, workers, monkeypatch, percentages
):
    async with automatic(links, hall_model, percentages) as (a, b):
        first, second = (a, b) if percentages[0] == 69 else (b, a)
        await first.wait("offer")
        await second.wait("offer")
        first.session.share(hall_model)
        await asyncio.sleep(0.05)

        async def reduced(_):
            # 970 MiB still fits all eight without the budget. At 69% it fits
            # only four of the five assigned, while 63% still fits three.
            return runtime.GPU("Vulkan0", "test", 970 << 20, 1 << 30)

        monkeypatch.setattr(runtime, "probe", reduced)
        second.session.share(hall_model)
        with pytest.raises(ValueError, match="显存"):
            await first.task
        with pytest.raises(ConnectionError):
            await second.task
        assert not workers


async def test_auto_selection_and_disk_rechecked(links, hall_model, workers):
    async with automatic(links, hall_model) as (a, b):
        await a.wait("offer")
        await b.wait("offer")
        with pytest.raises(ValueError):
            b.session.share(replace(hall_model, path=hall_model.path.with_name("different")))
        hall_model.path.write_bytes(hall_model.path.read_bytes()[:-1] + b"x")
        a.session.share(hall_model)
        b.session.share(hall_model)
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) for e in errors)
        assert not workers


@pytest.mark.parametrize("change", ["manual", "oversize", "changed cut"])
async def test_auto_reject_modified_proposal(links, hall_model, workers, monkeypatch, change):
    send = links[0].send

    async def tamper(frame):
        tag = paired._HEADER.unpack_from(frame)[-1]
        # 4 + 4 also fits both GPUs, but differs from the agreed 3 + 5.
        alternate = paired.Offer.local(hall_model, 4).encode()
        if change == "manual" and tag == b"B":
            frame = frame[: paired._HEADER.size - 1] + b"O" + alternate
        elif change == "oversize" and tag == b"B":
            frame = frame[:-2] + (9).to_bytes(2)
        elif change == "changed cut" and tag == b"O":
            frame = frame[: paired._HEADER.size] + alternate
        await send(frame)

    monkeypatch.setattr(links[0], "send", tamper)
    async with automatic(links, hall_model) as (a, b):
        with pytest.raises(ValueError):
            await b.task
        assert b.events.empty() and not workers


@pytest.mark.parametrize("gpu", [None, runtime.GPU("CPU", "test", 1 << 30, 1 << 30)])
async def test_auto_cannot_fall_back_at_load(links, hall_model, workers, monkeypatch, gpu):
    async def changed(_):
        return gpu

    async with automatic(links, hall_model) as (a, b):
        for device in (a, b):
            await device.wait("offer")
        monkeypatch.setattr(runtime, "probe", changed)
        a.session.share(hall_model)
        b.session.share(hall_model)
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) and "Vulkan" in str(e) for e in errors)
        assert not workers


async def test_auto_reject_incorrect_worker_count(links, hall_model, workers, monkeypatch):
    async def incomplete(worker):
        worker.loaded_layers -= 1

    monkeypatch.setattr(paired.Shard, "start", incomplete)
    async with automatic(links, hall_model) as (a, b):
        for device in (a, b):
            await device.wait("offer")
            device.session.share(hall_model)
        errors = await asyncio.gather(a.task, b.task, return_exceptions=True)
        assert any(isinstance(e, ValueError) for e in errors)
        for device in (a, b):
            assert device.events.get_nowait() == ("loading", None)
            assert device.events.empty()
        assert workers and all(worker.closed.is_set() for worker in workers.values())


@pytest.mark.parametrize(
    "changes",
    [
        {"digest": "aa"},
        {"quantization": "Q4_K_M".ljust(17, "0")},
        {"layer_bytes": (0,) * 8},
        {"size_bytes": -1},
    ],
)
def test_auto_reject_unencodable_model_before_connecting(hall_model, changes):
    with pytest.raises(ValueError):
        paired.Paired.auto(
            Pipe("1", "2", asyncio.Event()),
            "head",
            lambda *_: None,
            replace(hall_model, **changes),
            85,
        )
