"""A single authenticated Qwen2 head + tail. No paths, weights or RPC on the wire."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import struct
import threading
from contextlib import ExitStack
from dataclasses import dataclass

from . import desktop_settings, hall_local, runtime, split_runtime
from .gguf import Model
from .peer import Link
from .shard import Shard

CONTEXT = 2048
BATCH = 64
MAX_OUTPUT = 256
MAX_PROMPT = 4096
MAX_ANSWER = 64 * 1024
MAX_JOBS = 32
SESSION_SECONDS = 1800
JOB_SECONDS = 300
_HEADER = struct.Struct("!4s32sIc")
_OFFER = struct.Struct("!32sQHH16sQ")
_BUDGET = struct.Struct("!32sH")  # model compatibility hash, available layers
_BATCH = struct.Struct("!HH")
_TOKEN = struct.Struct("!i")
_VERSION = b"CCQ1"  # Qwen2 b13304, Vulkan, FP16 LE, greedy, fixed limits above


def _require(valid):
    if not valid:
        raise ValueError("会话、序号或分层数据无效，已停止共享")


@dataclass(frozen=True)
class Offer:
    digest: str
    size_bytes: int
    layers: int
    cut: int
    quantization: str
    tail_bytes: int

    @classmethod
    def local(cls, model: Model, cut: int) -> Offer:
        if type(cut) is not int or not 0 < cut < model.layers or model.context != CONTEXT:
            raise ValueError("需要支持 2048 上下文的模型，双方各承担至少一层")
        estimate = model.overhead_bytes + sum(model.layer_bytes[cut:])
        return cls(model.digest, model.size_bytes, model.layers, cut, model.quantization, estimate)

    def encode(self):
        return _OFFER.pack(
            bytes.fromhex(self.digest),
            self.size_bytes,
            self.layers,
            self.cut,
            self.quantization.encode("ascii"),
            self.tail_bytes,
        )

    @classmethod
    def decode(cls, data):
        digest, size, layers, cut, quant, memory = _OFFER.unpack(data)
        _require(24 <= size <= 1 << 40 and 0 < cut < layers <= 512 and 0 < memory <= 1 << 42)
        quant = quant.rstrip(b"\0")
        _require(re.fullmatch(rb"[A-Z0-9_]{1,16}", quant))
        return cls(digest.hex(), size, layers, cut, quant.decode("ascii"), memory)

    def check(self, model):
        if self != Offer.local(model, self.cut):
            raise ValueError("GGUF 摘要、大小或分层参数不符，请与伙伴核对完整 SHA-256")

    def count(self, head):
        return self.cut if head else self.layers - self.cut


class _Wire:
    """Ordered frames on a pinned Link. Both sides hash the same grant transcript."""

    def __init__(self, link, head):
        self.link = link
        self.head = head
        devices = [link.local_fingerprint, link.peer_fingerprint]
        if not head:
            devices.reverse()
        self.binding = bytes.fromhex(link.fingerprint + "".join(devices))
        self.sent = self.received = 0
        self.pending = None

    def bind(self, data):
        self.binding = hashlib.sha256(self.binding + data).digest()

    def _direction(self, head):
        return hashlib.sha256(self.binding + (b"A" if head else b"B")).digest()

    async def send(self, tag, data=b""):
        self.sent += 1
        frame = _HEADER.pack(_VERSION, self._direction(self.head), self.sent, tag)
        await self.link.send(frame + data)

    async def receive(self, tags, size=None):
        if self.pending is None:
            frame = await self.link.recv()
        else:
            frame = await self.pending
            self.pending = None
        _require(len(frame) >= _HEADER.size)
        version, binding, seq, tag = _HEADER.unpack_from(frame)
        self.received += 1
        _require(
            version == _VERSION
            and binding == self._direction(not self.head)
            and seq == self.received
            and tag in tags
            and (size is None or len(frame) == _HEADER.size + size)
        )
        return tag, frame[_HEADER.size :]

    async def expect(self, tag, size=0):
        return (await self.receive(tag, size))[1]

    async def wait_for_work(self, local):
        # Cancelling a Link.recv tears down the link. Preserve the read when a
        # local question wins, then consume it in the normal request handshake.
        self.pending = asyncio.create_task(self.link.recv())
        requested = asyncio.create_task(local.wait())
        try:
            await asyncio.wait((requested, self.pending), return_when=asyncio.FIRST_COMPLETED)
        finally:
            requested.cancel()
            await asyncio.gather(requested, return_exceptions=True)


def _prompt(text):
    if not text.strip() or len(text.encode()) > MAX_PROMPT or "<|" in text or "\0" in text:
        raise ValueError("请输入 1–4096 字节的问题，请勿使用模型控制标记")
    return text


def _chat_prompt(model: Model, question: str) -> str:
    if model.architecture == "glm4":
        return (
            "[gMASK]<sop><|system|>\nYou are a helpful assistant."
            f"<|user|>\n{question}<|assistant|>"
        )
    return (
        "<|im_start|>system\nYou are a helpful assistant.<|im_end|>\n"
        f"<|im_start|>user\n{question}<|im_end|>\n<|im_start|>assistant\n"
    )


def _model_key(model: Model) -> bytes:
    """Bind the full GGUF and split parameters without exposing local paths or names."""
    shape = struct.pack(
        f"!32sQHH16sQQ{model.layers}Q",
        bytes.fromhex(model.digest),
        model.size_bytes,
        model.layers,
        model.context,
        model.quantization.encode("ascii"),
        model.overhead_bytes,
        model.cpu_embedding_bytes,
        *model.layer_bytes,
    )
    return hashlib.sha256(shape).digest()


class Paired:
    """One-use controller. All calls and event delivery run on the same asyncio loop."""

    @classmethod
    def auto(cls, link: Link, side: str, emit, model: Model, percent: int) -> Paired:
        """Pin this Hall selection. Connecting grants no permission to load it."""
        hall_local.budget(0, percent)
        # Reject malformed selections before fixed-width packing can pad or
        # truncate an identifier, or a zero layer size can reach capacity().
        if not (
            isinstance(model, Model)
            and model.context == CONTEXT
            and 2 <= model.layers <= 512
            and re.fullmatch("[a-f0-9]{64}", model.digest)
            and re.fullmatch("[A-Z0-9_]{1,16}", model.quantization)
            and type(model.size_bytes) is int
            and 24 <= model.size_bytes <= 1 << 40
            and all(type(n) is int and n > 0 for n in (*model.layer_bytes, model.overhead_bytes))
            and type(model.cpu_embedding_bytes) is int
            and 0 <= model.cpu_embedding_bytes < model.overhead_bytes
            and sum(model.layer_bytes) + model.overhead_bytes <= 1 << 42
        ):
            raise ValueError("需要支持 2048 上下文的完整 GGUF 模型")
        return cls(link, side, emit, model=model, _percent=percent)

    @classmethod
    def pool(cls, link: Link, side: str, emit, model: Model, percent: int) -> Paired:
        """Enroll an explicit Share request for the model authenticated by peer.match."""
        if (
            not isinstance(link, Link)
            or not isinstance(model, Model)
            or link.matched_digest != model.digest
        ):
            raise PermissionError("此连接未通过所选模型的算力池匹配验证")
        session = cls.auto(link, side, emit, model, percent)
        # Pool enrollment authorizes negotiation only. The normal share(model)
        # grant is still required on both sides after checking the exact split.
        session._hello = b"M"
        session._wire.bind(b"CC-POOL-1" + session._key)
        session._confirmed.set()
        return session

    def __init__(
        self, link: Link, side: str, emit, *, model: Model | None = None, cut=None, _percent=None
    ):
        self._head = side == "head"
        automatic = _percent is not None
        if side not in ("head", "tail") or (self._head or automatic) != (model is not None):
            raise ValueError("无效的分层角色")
        self._percent = _percent
        self._model = model if automatic else None
        self._key = _model_key(model) if automatic else None
        self._hello = b"C"
        self._offer = Offer.local(model, cut) if self._head and not automatic else None
        self._emit = emit
        self._link = link
        self._wire = _Wire(link, self._head)
        self._confirmed = asyncio.Event()
        self._shared = asyncio.Event()
        self._requested = asyncio.Event()
        self._closed = asyncio.Event()
        self._resources = ExitStack()
        self._worker = self._service = None
        self._watchers = []
        self._question = self._reply = None
        self._allowed = self._ready = self._busy = self._stopping = False
        self._quota_reached = False

    def confirm(self, suffix: str):
        value = suffix.strip().lower()
        if (
            self._confirmed.is_set()
            or self._stopping
            or not re.fullmatch("[0-9a-f]{20,64}", value)
            or not self._link.fingerprint.endswith(value)
        ):
            raise PermissionError("配对指纹不符，请私下核对末尾至少 20 位")
        self._confirmed.set()

    def share(self, model: Model):
        if not self._allowed or self._shared.is_set() or self._stopping:
            raise PermissionError("双方需要先确认分层方案，每次连接只能授权一次")
        if self._model is not None and self._model != model:
            raise ValueError("本机模型选择已改变，请重新连接")
        self._offer.check(model)
        self._model = model
        self._shared.set()

    async def ask(self, prompt: str):
        if self._stopping or self._quota_reached or not self._ready:
            raise PermissionError("尚未通过双端试算或共享已结束")
        if self._busy or self._requested.is_set():
            raise RuntimeError("伙伴正在提问，请稍后重试")
        self._question = _prompt(prompt)
        self._reply = asyncio.get_running_loop().create_future()
        self._requested.set()
        try:
            return await self._reply
        except asyncio.CancelledError:
            await self.close()
            raise

    def _watch(self, ended):
        async def interrupt():
            await ended()
            if not self._stopping and not self._quota_reached:
                self._service.cancel()

        self._watchers.append(asyncio.create_task(interrupt()))

    async def run(self):
        if self._service or self._stopping:
            raise PermissionError("此连接已使用或撤销")
        self._service = asyncio.create_task(self._serve())
        self._watch(self._link.wait_closed)
        try:
            async with asyncio.timeout(SESSION_SECONDS):
                try:
                    await asyncio.shield(self._service)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    if not self._stopping:
                        raise ConnectionError("伙伴或分层进程已断开") from None
        finally:
            self._stopping = True
            cleanup = asyncio.create_task(self._shutdown())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    async def close(self):
        if not self._stopping:
            self._stopping = True
            if self._service:
                self._service.cancel()
            else:
                await self._shutdown()
        await self._closed.wait()

    async def _shutdown(self):
        try:
            if self._reply and not self._reply.done():
                self._reply.set_exception(ConnectionError("任务已中止，未完成回答"))
            self._question = self._reply = None
            tasks = [*self._watchers, self._service, self._wire.pending]
            for task in filter(None, tasks):
                task.cancel()
            await asyncio.gather(self._link.close(), *filter(None, tasks), return_exceptions=True)
            if self._worker:
                await self._worker.close()
        finally:
            try:
                self._resources.close()
            finally:
                self._closed.set()

    async def _capacity(self, model):
        gpu = await runtime.probe(desktop_settings.runtime_dir())
        if not gpu or gpu.device != "Vulkan0":
            raise ValueError("未检测到本机 Vulkan 显卡")
        if self._percent is None:
            return model.capacity(gpu.free_bytes)
        return hall_local.capacity(model, gpu.free_bytes, self._percent)

    async def _negotiate(self):
        model, w = self._model, self._wire
        local = await self._capacity(model)
        frame = _BUDGET.pack(self._key, local)
        await w.send(b"B", frame)
        reply = await w.expect(b"B", _BUDGET.size)
        remote_key, remote = _BUDGET.unpack(reply)
        if remote_key != self._key:
            raise ValueError("双方 GGUF 摘要或分层参数不符，请核对完整 SHA-256")
        head, tail = (local, remote) if self._head else (remote, local)
        total = head + tail
        if not (1 <= head <= model.layers and 1 <= tail <= model.layers and total >= model.layers):
            raise ValueError("双方显存预算不足，请确保各自能加载至少一层且合计覆盖整个模型")
        w.bind(frame + reply if self._head else reply + frame)
        # Nearest whole layer, ties go to the head. Each peer derives and
        # verifies the same offer, so neither can dictate the other's cut.
        cut = (model.layers * head + total // 2) // total
        _require(0 < cut <= head and 0 < model.layers - cut <= tail)
        offer = Offer.local(model, cut)
        await w.send(b"O", offer.encode())
        _require(await w.expect(b"O", _OFFER.size) == offer.encode())
        return offer

    async def _serve(self):
        w = self._wire
        await self._confirmed.wait()
        await w.send(self._hello)
        await w.expect(self._hello)
        if self._percent is not None:
            self._offer = await self._negotiate()
        elif self._head:
            await w.send(b"O", self._offer.encode())
        else:
            self._offer = Offer.decode(await w.expect(b"O", _OFFER.size))
        w.bind(self._offer.encode())
        self._allowed = True
        self._emit("offer", self._offer)
        await self._shared.wait()
        if self._percent is not None:
            # Don't let one side's memory probe age while the other user decides.
            await w.send(b"A")
            await w.expect(b"A")
        self._emit("loading", None)
        await self._load()
        await self._forward(0, 1, [0])
        await self._worker.reset()
        await w.send(b"R")
        await w.expect(b"R")
        self._ready = True
        self._emit("ready", None)
        for _ in range(MAX_JOBS):
            await w.wait_for_work(self._requested)
            self._busy = True
            self._emit("busy", None)
            async with asyncio.timeout(JOB_SECONDS):
                answer = await self._job()
            if self._reply and not self._reply.done():
                if answer is None:
                    self._reply.set_exception(RuntimeError("伙伴正在提问，请稍后重试"))
                else:
                    self._reply.set_result(answer)
            self._question = self._reply = None
            self._requested.clear()
            self._busy = False
            self._emit("idle", None)
        # The caller can retain the last completed answer while we release the GPU.
        self._quota_reached = True
        self._emit("quota", answer)
        if answer is None:
            # Closing QUIC immediately can discard the last result/ready frame.
            # Give the requester time to finish reading it and close first.
            try:
                async with asyncio.timeout(5):
                    await self._link.wait_closed()
            except TimeoutError:
                pass

    async def _load(self):
        model, offer, w = self._model, self._offer, self._wire
        self._resources.enter_context(runtime.read_lock(model.path))
        if self._percent is None:
            verified = await asyncio.to_thread(desktop_settings.read_model, model.path)
        else:
            cancel = threading.Event()
            read = asyncio.create_task(
                asyncio.to_thread(hall_local.inspect, model.path, cancel=cancel)
            )
            try:
                verified = await asyncio.shield(read)
            except asyncio.CancelledError:
                cancel.set()
                await asyncio.gather(read, return_exceptions=True)
                raise
        offer.check(verified)
        if self._percent is not None and model != verified:
            raise ValueError("本机 GGUF 模型已改变，请重新选择")
        root = desktop_settings.runtime_dir()
        exe = await split_runtime.prepare_worker(root.parent / "split", self._resources)
        if self._percent is not None:
            # The other device may still be hashing a multi-GB file. Re-probe
            # only once both models and native workers have been verified.
            await w.send(b"V")
            await w.expect(b"V")
        count = offer.count(self._head)
        if await self._capacity(verified) < count:
            raise ValueError("本机 Vulkan 显存预算不足，请释放显存后重试")
        # Neither side may start a worker until both users grant the exact
        # assignment and both local preflight checks have succeeded.
        grant = secrets.token_bytes(32)
        await w.send(b"G", grant)
        remote = await w.expect(b"G", 32)
        w.bind(grant + remote if self._head else remote + grant)
        side = "head" if self._head else "tail"
        self._worker = worker = Shard(exe, verified.path, offer.cut, side, gpu=True)
        await worker.start()
        self._watch(worker.wait_closed)
        _require(worker.layers == offer.layers and worker.loaded_layers == count)
        self._emit("loaded", count)
        shape = struct.pack("!III", worker.layers, worker.width, worker.vocab_size)
        await w.send(b"W", shape)
        _require(await w.expect(b"W", len(shape)) == shape)
        w.bind(shape)
        await worker.reset()

    async def _authorize(self):
        """A arbitrates concurrent questions. A fresh B grant is needed for each job."""
        w = self._wire
        local = self._requested.is_set()
        if self._head:
            question = self._question
            if not local:
                raw = await w.expect(b"Q", None)
                _require(len(raw) <= MAX_PROMPT)
                question = _prompt(raw.decode())
            start = (b"A" if local else b"B") + secrets.token_bytes(32)
            await w.send(b"S", start)
            tag, grant = await w.receive(b"QY" if local else b"Y")
            if tag == b"Q":
                # Crossed questions. The tail learns it lost from the A marker.
                _require(len(grant) <= MAX_PROMPT)
                _prompt(grant.decode())
                grant = await w.expect(b"Y", 32)
            _require(len(grant) == 32)
        else:
            if local:
                await w.send(b"Q", self._question.encode())
            start = await w.expect(b"S", 33)
            _require(start[:1] == b"A" or (local and start[:1] == b"B"))
            grant = secrets.token_bytes(32)
            await w.send(b"Y", grant)
            question = None
        w.bind(start + grant)
        return question, start[:1] == b"B"

    async def _job(self):
        w, worker = self._wire, self._worker
        question, from_tail = await self._authorize()
        if self._head:
            tokens = await worker.tokenize(_chat_prompt(self._model, question))
            length = len(tokens)
            if not 0 < length < CONTEXT:
                raise ValueError("问题过长，已超出上下文")
            await w.send(b"P", length.to_bytes(2))
        else:
            tokens = []
            length = int.from_bytes(await w.expect(b"P", 2))
            _require(0 < length < CONTEXT)
        for pos in range(0, length, BATCH):
            n = min(BATCH, length - pos)
            token = await self._forward(pos, n, tokens[pos : pos + n])
        output = bytearray()
        limit = min(MAX_OUTPUT, CONTEXT - length)
        for i in range(limit):
            if token == -1:
                break
            if self._head:
                output.extend(await worker.piece(token))
                _require(len(output) <= MAX_ANSWER)
            if i + 1 < limit:
                token = await self._forward(length + i, 1, [token])
        await worker.reset()
        if self._head:
            await w.send(b"F", bytes(output) if from_tail else b"")
        else:
            output = await w.expect(b"F", None)
            _require(len(output) <= (MAX_ANSWER if from_tail else 0))
        await w.send(b"R")
        await w.expect(b"R")
        if self._head != from_tail:
            return output.decode("utf-8", "replace")

    async def _forward(self, pos, count, tokens):
        w, worker = self._wire, self._worker
        _require(0 < count <= BATCH and 0 <= pos <= CONTEXT - count)
        prefix = _BATCH.pack(pos, count)
        size = 2 * count * worker.width
        if self._head:
            data = await worker.head(tokens)
            _require(len(data) == size)
        else:
            raw = await w.expect(b"D", len(prefix) + size)
            _require(raw.startswith(prefix))
            data = raw[len(prefix) :]
        # All five exponent bits set marks either infinity or NaN in LE FP16.
        _require(not any(byte & 0x7C == 0x7C for byte in data[1::2]))
        if self._head:
            await w.send(b"D", prefix + data)
            (token,) = _TOKEN.unpack(await w.expect(b"T", _TOKEN.size))
        else:
            token = await worker.tail(data)
            await w.send(b"T", _TOKEN.pack(token))
        _require(-1 <= token < worker.vocab_size)
        return token
