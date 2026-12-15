import hashlib
import json
import os
import struct

import pytest

from mycellm.cluster.engine import Engine, _decode, inspect_model, verify_layers
from mycellm.cluster.runtime import verify_runtime


def evidence():
    return [
        f"load_tensors: layer {i:3} assigned to device {'Vulkan0' if i < 18 else 'RPC0'}, is_swa = 0"
        for i in range(36)
    ]


def test_layer_evidence():
    layers = verify_layers(evidence(), ["Vulkan0", "RPC0"], [18, 18])
    assert sorted(layers) == list(range(36))
    assert len(set(layers.values())) >= 2
    assert layers[17] == 0 and layers[18] == 1


def test_missing_layer():
    with pytest.raises(ValueError):
        verify_layers(evidence()[1:], ["Vulkan0", "RPC0"], [18, 18])


@pytest.mark.parametrize("bad", [b"", b"GGUF", b"GGUF" + bytes([255]) * 36])
def test_bad_gguf(tmp_path, bad):
    path = tmp_path / "file.gguf"
    path.write_bytes(bad)
    with pytest.raises(ValueError):
        inspect_model(path)


def gguf(**metadata):
    def string(s):
        return struct.pack("<Q", len(s)) + s.encode()

    fields = {
        "general.name": "tiny",
        "general.architecture": "qwen2",
        "general.file_type": 15,
        "qwen2.context_length": 4096,
        "qwen2.block_count": 2,
        "qwen2.attention.head_count": 4,
        "qwen2.attention.head_count_kv": 2,
        "qwen2.embedding_length": 128,
        **metadata,
    }
    header = struct.pack("<4sIQQ", b"GGUF", 3, 3, len(fields))
    for k, v in fields.items():
        header += string(k)
        header += (
            struct.pack("<II", 4, v) if isinstance(v, int) else struct.pack("<I", 8) + string(v)
        )
    for i, name in enumerate(("token_embd.weight", "blk.0.attn_q.weight", "blk.1.attn_q.weight")):
        header += string(name) + struct.pack("<IQIQ", 1, 8, 0, i * 32)
    return header + bytes(-len(header) % 32) + bytes(96)


def test_model(tmp_path):
    path = tmp_path / "model"
    path.write_bytes(gguf())
    model = inspect_model(path)
    assert model.digest == hashlib.sha256(gguf()).hexdigest()
    assert model.name == "tiny" and model.layers == 2 and model.context == 2048
    assert model.quantization == "Q4_K_M"
    assert model.capacity(0) == 0 and model.capacity(1 << 30) == 2


@pytest.mark.parametrize("count", [0, 1])
def test_complete_single_file_gguf(tmp_path, count):
    path = tmp_path / "model.gguf"
    path.write_bytes(gguf(**{"split.no": 0, "split.count": count, "split.tensors.count": 3}))
    assert inspect_model(path).layers == 2


@pytest.mark.parametrize(
    "metadata",
    [
        {"split.count": 2},
        {"split.count": 1, "split.no": 1},
        {"split.count": 1, "split.tensors.count": 4},
        {"split.count": 0, "split.no": 1, "split.tensors.count": 3},
        {"split.count": 0, "split.no": 0, "split.tensors.count": 2},
        {"split.count": 0, "split.no": 0},
        {"split.count": 0, "split.tensors.count": 3},
        {"split.count": 0, "split.no": 0, "split.tensors.count": 3, "qwen2.block_count": 3},
    ],
)
def test_reject_incomplete_or_inconsistent_split(tmp_path, metadata):
    path = tmp_path / "invalid.gguf"
    path.write_bytes(gguf(**metadata))
    with pytest.raises(ValueError):
        inspect_model(path)


@pytest.mark.parametrize(
    "corrupt",
    [
        gguf()[:-1],
        gguf().replace(b"blk.1", b"blk.2"),
        gguf().replace(b"blk.1", b"blk.0"),
        gguf()[:24] + struct.pack("<Q", 2**63),
    ],
)
def test_bad_tensors(tmp_path, corrupt):
    path = tmp_path / "invalid"
    path.write_bytes(corrupt)
    with pytest.raises(ValueError):
        inspect_model(path)


@pytest.mark.parametrize(
    "logs",
    [
        evidence() + evidence()[:1],
        [line.replace("RPC0", "CPU") for line in evidence()],
        [line.replace("RPC0", "Vulkan0") for line in evidence()],
        evidence() + ["load_tensors: layer 99 assigned to device RPC0, is_swa = 0"],
    ],
)
def test_spoofed_layers(logs):
    with pytest.raises(ValueError):
        verify_layers(logs, ["Vulkan0", "RPC0"], [18, 18])


def test_unverified_runtime(tmp_path):
    (tmp_path / "llama-server.exe").write_bytes(b"invalid")
    with pytest.raises(ValueError):
        verify_runtime(tmp_path)


@pytest.mark.parametrize(
    ("peers", "counts"),
    [
        ([], [2]),
        (["10.0.0.2:123"], [1, 1]),
        ([0], [1, 1]),
        ([1], [1, 0]),
        ([1], [1, 2]),
        ([1], [True, 1]),
        ([1, 1], [1, 1, 1]),
    ],
)
async def test_reject_plan_before_launch(tmp_path, peers, counts):
    path = tmp_path / "gguf"
    path.write_bytes(gguf())
    engine = Engine(tmp_path)
    with pytest.raises(ValueError):
        await engine.start(inspect_model(path), peers, counts)
    assert not engine.alive


async def test_rehash_before_loading(tmp_path):
    path = tmp_path / "gguf"
    path.write_bytes(gguf())
    model = inspect_model(path)
    path.write_bytes(gguf()[:-1] + b"a")
    with pytest.raises(ValueError, match="摘要"):
        await Engine(tmp_path).start(model, [1234], [1, 1])


async def frames(skip):
    packets = [
        {"choices": [{"delta": {"content": "hi"}}]},
        {"choices": [{"finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 1}},
    ]
    for index, packet in enumerate(packets):
        if skip != index:
            yield "data: " + json.dumps(packet)
    if skip != 3:
        yield "data: [DONE]"


@pytest.mark.parametrize("skip", [1, 2, 3])
async def test_partial_answer_no_terminal_chunk(skip):
    chunks = []
    with pytest.raises(RuntimeError):
        async for chunk in _decode(frames(skip)):
            chunks.append(chunk)
    assert len(chunks) == 1 and chunks[0].text == "hi" and not chunks[0].finish_reason


async def test_terminal_usage():
    chunks = [c async for c in _decode(frames(None))]
    assert len(chunks) == 2 and chunks[0].text == "hi" and chunks[-1].finish_reason == "stop"
    assert chunks[-1].prompt_tokens == 4 and chunks[-1].completion_tokens == 1


async def test_model_replaced_during_probe(tmp_path, monkeypatch):
    from mycellm.cluster import engine

    path = tmp_path / "model"
    path.write_bytes(gguf())
    model = inspect_model(path)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(gguf()[:-1] + b"x")

    async def swap(*args):
        replacement.replace(path)
        return [
            engine.GPU("Vulkan0", "test", 1 << 30, 1 << 30),
            engine.GPU("RPC0", "127.0.0.1:1234", 1 << 30, 1 << 30),
        ]

    async def unexpected_launch(*args):
        pytest.fail("Loaded a model whose digest changed during the probe")

    monkeypatch.setattr(engine, "devices", swap)
    subject = Engine(tmp_path)
    monkeypatch.setattr(subject, "_launch", unexpected_launch)
    with pytest.raises((PermissionError, ValueError)):
        await subject.start(model, [1234], [1, 1])
    assert not subject.alive
    path.write_bytes(gguf())  # locks were released on failure


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
async def test_verified_runtime_locked_until_probe_exit(tmp_path, monkeypatch):
    from mycellm.cluster import runtime

    binary = tmp_path / "llama-server.exe"
    binary.write_bytes(b"binary")
    monkeypatch.setattr(
        runtime,
        "_BINARIES",
        hashlib.sha256(
            binary.name.encode() + hashlib.sha256(binary.read_bytes()).digest()
        ).hexdigest(),
    )

    class Child:
        returncode = 0

        async def communicate(self):
            with pytest.raises(PermissionError):
                binary.write_bytes(b"tampered")
            return b"", b""

        async def wait(self):
            with pytest.raises(PermissionError):
                binary.unlink()

    async def fake_spawn(*args):
        return Child()

    monkeypatch.setattr(runtime, "spawn", fake_spawn)
    assert await runtime.devices(tmp_path) == []
    binary.unlink()


@pytest.mark.parametrize("close", [False, True])
async def test_suspended_stream_cannot_touch_replacement(tmp_path, monkeypatch, close):
    from mycellm.inference.base import InferenceChunk

    subject = Engine(tmp_path)

    class Child:
        returncode = None

        def kill(self):
            self.returncode = 1

        async def wait(self):
            return self.returncode

    async def start(*args):
        subject._verified = True
        subject._process = Child()

    async def request(*args):
        yield InferenceChunk("first")
        yield InferenceChunk("buffered")

    monkeypatch.setattr(subject, "_load", start)
    monkeypatch.setattr(subject, "_request", request)
    await subject.start(None, [123], [1, 1])
    old = subject.stream("first")
    assert (await anext(old)).text == "first"
    await subject.stop()
    await subject.start(None, [123], [1, 1])
    replacement = subject.stream("second")
    assert (await anext(replacement)).text == "first"
    if close:
        await old.aclose()
    else:
        with pytest.raises(RuntimeError):
            await anext(old)
    assert subject.alive
    with pytest.raises(RuntimeError):
        await anext(subject.stream("concurrent"))
    await replacement.aclose()
    await subject.stop()


async def test_worker_rechecks_runtime_after_probe(tmp_path, monkeypatch):
    from mycellm.cluster import runtime

    binary = tmp_path / "ggml-rpc-server.exe"
    binary.write_bytes(b"binary")
    monkeypatch.setattr(
        runtime,
        "_BINARIES",
        hashlib.sha256(
            binary.name.encode() + hashlib.sha256(binary.read_bytes()).digest()
        ).hexdigest(),
    )

    async def tamper_after_probe(root):
        runtime.verify_runtime(root)
        binary.write_bytes(b"tampered")
        return runtime.GPU("Vulkan0", "test", 1 << 30, 1 << 30)

    async def unexpected_launch(*args):
        pytest.fail("Launched a replaced RPC executable")

    monkeypatch.setattr(runtime, "probe", tamper_after_probe)
    monkeypatch.setattr(runtime, "spawn", unexpected_launch)
    with pytest.raises(ValueError, match="运行库"):
        await runtime.Worker(tmp_path).start()


@pytest.mark.skipif(os.name != "nt", reason="Windows staging semantics")
async def test_private_runtime_ignores_late_dll_and_rejects_new_entries(tmp_path, monkeypatch):
    from mycellm.cluster import runtime

    binary = tmp_path / "llama-server.exe"
    binary.write_bytes(b"binary")
    monkeypatch.setattr(
        runtime,
        "_BINARIES",
        hashlib.sha256(
            binary.name.encode() + hashlib.sha256(binary.read_bytes()).digest()
        ).hexdigest(),
    )
    stage = None

    class Child:
        returncode = 0

        async def communicate(self):
            return b"", b""

        async def wait(self):
            pass

    async def fake_spawn(root, *args):
        nonlocal stage
        stage = root
        extra = "ggml-late.dll"
        (tmp_path / extra).write_bytes(b"late")
        assert not (root / extra).exists()
        with pytest.raises(PermissionError):
            (root / extra).write_bytes(b"late")
        with pytest.raises(PermissionError):
            (root / binary.name).unlink()
        return Child()

    monkeypatch.setattr(runtime, "spawn", fake_spawn)
    await runtime.devices(tmp_path)
    assert stage and not stage.exists()
    assert (tmp_path / "ggml-late.dll").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")
async def test_cancel_startup_waits_for_child_before_releasing_files(tmp_path, monkeypatch):
    import asyncio

    from mycellm.cluster import runtime

    binary = tmp_path / "ggml-rpc-server.exe"
    binary.write_bytes(b"binary")
    monkeypatch.setattr(
        runtime,
        "_BINARIES",
        hashlib.sha256(
            binary.name.encode() + hashlib.sha256(binary.read_bytes()).digest()
        ).hexdigest(),
    )
    started = asyncio.Event()
    stage = None

    class Child:
        returncode = None
        stdout = asyncio.StreamReader()

        def kill(self):
            self.returncode = 1
            self.stdout.feed_eof()

        async def wait(self):
            with pytest.raises(PermissionError):
                (stage / binary.name).write_bytes(b"changed")

    async def fake_spawn(root, *args):
        nonlocal stage
        stage = root
        started.set()
        return Child()

    monkeypatch.setattr(runtime, "spawn", fake_spawn)
    worker = runtime.Worker(tmp_path)
    task = asyncio.create_task(worker._start(worker._launch, binary.name))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stage and not stage.exists()
    assert not worker.alive


async def test_repeated_cancellation_joins_staging_before_closing_resources(tmp_path, monkeypatch):
    import asyncio
    import threading
    from contextlib import ExitStack

    from mycellm.cluster import runtime

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    registered = asyncio.Event()
    release = threading.Event()
    cleanup = []

    def paused_stage(root, resources):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        resources.callback(cleanup.append, "stage")
        loop.call_soon_threadsafe(registered.set)
        return root

    async def prepare():
        with ExitStack() as resources:
            resources.callback(cleanup.append, "owner")
            await runtime._prepare(tmp_path, resources)

    monkeypatch.setattr(runtime, "_stage_runtime", paused_stage)
    task = asyncio.create_task(prepare())
    await asyncio.wait_for(entered.wait(), 5)
    try:
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task}, timeout=0.05)
    finally:
        release.set()
    await asyncio.wait_for(registered.wait(), 5)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleanup == ["stage", "owner"]
