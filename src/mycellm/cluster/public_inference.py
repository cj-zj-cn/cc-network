"""A leased Qwen2 route with one local worker per contributor."""

from __future__ import annotations

import asyncio
import struct
import threading
from contextlib import ExitStack
from dataclasses import dataclass

from . import desktop_settings, hall_local, runtime, split_runtime
from .paired import (
    BATCH, CONTEXT, JOB_SECONDS, MAX_ANSWER, MAX_JOBS, MAX_OUTPUT,
    SESSION_SECONDS, _model_key, _prompt, _require, _Wire,
)
from .shard import Shard

_SHAPE = struct.Struct("!III")
_TOKEN = struct.Struct("!i")
_BATCH = struct.Struct("!HH")


@dataclass(frozen=True)
class MeteredAnswer:
    text: str
    input_tokens: int
    output_tokens: int


class Route:
    def __init__(self, model, percent, path, index, counts, links, emit, state):
        self.model, self.percent = model, percent
        self.index, self.counts, self.links = index, counts, links
        self.path_id = path.hex()
        self.emit, self.state = emit, state
        self.wires = [_Wire(link, index == 0) for link in links]
        binding = b"CC-public-route/1" + path + _model_key(model)
        binding += struct.pack(f"!{len(counts)}H", *counts)
        for slot, wire in enumerate(self.wires, start=1):
            wire.bind(binding + bytes((index or slot,)))
        self.worker = None
        self.ready = False
        self.reply = None
        self.assignment_reply = None
        self.metered_request = False
        self.questions = asyncio.Queue(maxsize=len(counts))
        self.responses = [asyncio.Queue(maxsize=1) for _ in links]
        self.queued = set()

    async def ask(self, value):
        answer = await self._ask(value)
        return answer if self.index else answer.text

    def layer_assignments(self):
        if self.index or not self.ready:
            raise PermissionError("只有就绪路径的首段可读取完整分层")
        devices = (self.links[0].local_fingerprint, *(link.peer_fingerprint for link in self.links))
        _require(len(set(devices)) == len(self.counts))
        return dict(zip(devices, self.counts))

    async def ask_metered(self, value) -> MeteredAnswer:
        """Get usage from the same completed request as the answer."""
        return await self._ask(value, metered=True)

    async def metered_layers(self):
        if not self.index:
            return self.layer_assignments()
        if not self.ready or self.assignment_reply is not None:
            raise ConnectionError("当前路径暂时无法读取分层")
        reply = self.assignment_reply = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(10):
                await self.wires[0].send(b"L")
                return await reply
        finally:
            self.assignment_reply = None

    async def _ask(self, value, *, metered=False):
        if not self.ready:
            raise PermissionError("公共路径尚未试算通过")
        if self.reply is not None or self.questions.full():
            raise RuntimeError("还有未完成的问题")
        prompt = _prompt(value)
        reply = self.reply = asyncio.get_running_loop().create_future()
        self.metered_request = metered
        try:
            if self.index:
                await self.wires[0].send(b"M" if metered else b"Q", prompt.encode())
            else:
                self.questions.put_nowait((None, prompt, metered))
            return await reply
        except BaseException:
            # Keep the request slot until the route consumes its reply. A
            # late answer must never be delivered to a newer metered order.
            reply.cancel()
            raise

    def _finish_reply(self, *, result=None, error=None):
        reply, self.reply = self.reply, None
        if reply is not None and not reply.done():
            if error is None:
                reply.set_result(result)
            else:
                reply.set_exception(error)

    async def _open_worker(self, resources):
        model = self.model
        start = sum(self.counts[:self.index])
        count = self.counts[self.index]
        end = start + count
        resources.enter_context(runtime.read_lock(model.path))
        cancelled = threading.Event()
        inspect = asyncio.create_task(
            asyncio.to_thread(hall_local.inspect, model.path, cancel=cancelled)
        )
        try:
            verified = await asyncio.shield(inspect)
        except asyncio.CancelledError:
            cancelled.set()
            await asyncio.gather(inspect, return_exceptions=True)
            raise
        if model != verified:
            raise ValueError("本机 GGUF 模型已改变，请重新选择")
        root = desktop_settings.runtime_dir()
        exe = await split_runtime.prepare_worker(root.parent / "split", resources)
        gpu = await runtime.probe(root)
        if not gpu or gpu.device != "Vulkan0" or hall_local.capacity(model, gpu.free_bytes, self.percent) < count:
            raise ValueError("本机显存已不足以加载分配的模型层")
        if start == 0:
            return Shard(exe, model.path, end, "head", gpu=True)
        if end == model.layers:
            return Shard(exe, model.path, start, "tail", gpu=True)
        return Shard(exe, model.path, start, "middle", gpu=True, end=end)

    async def run(self):
        try:
            async with asyncio.timeout(SESSION_SECONDS):
                with ExitStack() as resources:
                    self.emit("loading")
                    self.worker = await self._open_worker(resources)
                    try:
                        await self.worker.start()
                        _require(self.worker.layers == self.model.layers)
                        _require(self.worker.loaded_layers == self.counts[self.index])
                        await self.worker.reset()
                        self.emit("loaded", self.worker.loaded_layers)
                        await self._run_workers()
                    finally:
                        self.ready = False
                        cleanup = asyncio.create_task(self.worker.close())
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            await cleanup
                            raise
        finally:
            self._finish_reply(error=ConnectionError("共同推理已中断"))
            if self.assignment_reply and not self.assignment_reply.done():
                self.assignment_reply.set_exception(ConnectionError("公共路径已中断"))

    async def _run_workers(self):
        work = self._serve_worker() if self.index else self._serve_head()
        tasks = [asyncio.create_task(work), asyncio.create_task(self.worker.wait_closed())]
        tasks.extend(asyncio.create_task(link.wait_closed()) for link in self.links)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if tasks[0] not in done:
                raise ConnectionError("公共路径的节点或分层进程已断开")
            return tasks[0].result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _ready(self):
        self.state(b"R")
        self.ready = True
        self.emit("ready")

    def _shape(self):
        return _SHAPE.pack(self.worker.layers, self.worker.width, self.worker.vocab_size)

    async def _serve_worker(self):
        worker, wire = self.worker, self.wires[0]
        await wire.send(b"W", self._shape())
        pos = 0
        while True:
            tag, data = await wire.receive(b"DRABIFJZLU")
            if tag == b"D":
                _require(len(data) >= _BATCH.size)
                start, count = _BATCH.unpack_from(data)
                hidden = data[_BATCH.size:]
                _require(start == pos and 0 < count <= min(BATCH, CONTEXT - pos))
                self._check_hidden(hidden, count)
                if self.index == len(self.counts) - 1:
                    await wire.send(b"T", _TOKEN.pack(await worker.tail(hidden)))
                else:
                    await wire.send(b"H", await worker.middle(hidden))
                pos += count
            elif tag == b"R":
                _require(not data)
                await worker.reset()
                pos = 0
                await wire.send(b"R")
            elif tag == b"A":
                _require(not data and not self.ready)
                self._ready()
            elif tag in (b"B", b"I"):
                _require(self.ready and not data)
                self.emit("busy" if tag == b"B" else "idle")
            elif tag == b"Z":
                _require(not data)
                self.ready = False
                self.emit("retiring")
                await wire.send(b"Z")
                await wire.link.wait_closed()
                return
            elif tag == b"L":
                _require(len(data) == 32 * len(self.counts))
                devices = [data[i:i + 32].hex() for i in range(0, len(data), 32)]
                _require(len(set(devices)) == len(devices) and devices[0] == wire.link.peer_fingerprint
                         and devices[self.index] == wire.link.local_fingerprint)
                if self.assignment_reply and not self.assignment_reply.done():
                    self.assignment_reply.set_result(dict(zip(devices, self.counts)))
            elif self.reply is not None:
                if tag == b"F":
                    _require(not self.metered_request and len(data) <= MAX_ANSWER)
                    self._finish_reply(result=data.decode("utf-8", "replace"))
                elif tag == b"U":
                    _require(self.metered_request and 4 <= len(data) <= MAX_ANSWER + 4)
                    inputs, outputs = _BATCH.unpack_from(data)
                    _require(0 < inputs < CONTEXT and outputs <= min(MAX_OUTPUT, CONTEXT - inputs))
                    self._finish_reply(result=MeteredAnswer(
                        data[4:].decode("utf-8", "replace"), inputs, outputs,
                    ))
                else:
                    self._finish_reply(error=ValueError("问题超出模型上下文"))

    async def _collect(self, index, wire):
        while True:
            tag, data = await wire.receive(b"HTRQZML")
            if tag == b"L":
                _require(not data and self.ready)
                await wire.send(b"L", b"".join(bytes.fromhex(pin) for pin in self.layer_assignments()))
            elif tag in (b"Q", b"M"):
                _require(self.ready and index not in self.queued)
                self.queued.add(index)
                self.questions.put_nowait((index, _prompt(data.decode()), tag == b"M"))
            else:
                if self.responses[index].full():
                    raise ValueError("推理节点发送了未请求的数据")
                self.responses[index].put_nowait((tag, data))

    async def _response(self, i, expected):
        tag, data = await self.responses[i].get()
        _require(tag == expected)
        return data

    async def _broadcast(self, tag):
        for wire in self.wires:
            await wire.send(tag)

    async def _serve_head(self):
        async with asyncio.timeout(180):
            for wire in self.wires:
                _require(await wire.expect(b"W", _SHAPE.size) == self._shape())
        async with asyncio.TaskGroup() as group:
            readers = [group.create_task(self._collect(i, w)) for i, w in enumerate(self.wires)]
            try:
                await self._forward(0, [0])
                await self._reset()
                self._ready()
                await self._broadcast(b"A")
                for _ in range(MAX_JOBS):
                    source, question, metered = await self.questions.get()
                    await self._answer(source, question, metered)
                self.ready = False
                self.emit("retiring")
                self.state(b"B")
                async with asyncio.timeout(5):
                    await self._broadcast(b"Z")
                    for i in range(len(self.wires)):
                        _require(not await self._response(i, b"Z"))
                self.emit("quota")
            finally:
                for reader in readers:
                    reader.cancel()

    async def _reset(self):
        await self.worker.reset()
        await self._broadcast(b"R")
        for i in range(len(self.wires)):
            _require(not await self._response(i, b"R"))

    def _check_hidden(self, hidden, count):
        _require(len(hidden) == 2 * count * self.worker.width)
        _require(not any(byte & 0x7C == 0x7C for byte in hidden[1::2]))

    async def _forward(self, pos, tokens):
        count = len(tokens)
        hidden = await self.worker.head(tokens)
        prefix = _BATCH.pack(pos, count)
        for i, wire in enumerate(self.wires):
            self._check_hidden(hidden, count)
            await wire.send(b"D", prefix + hidden)
            if i + 1 < len(self.wires):
                hidden = await self._response(i, b"H")
        raw = await self._response(len(self.wires) - 1, b"T")
        _require(len(raw) == _TOKEN.size)
        (token,) = _TOKEN.unpack(raw)
        _require(-1 <= token < self.worker.vocab_size)
        return token

    async def _answer(self, source, prompt, metered):
        async with asyncio.timeout(JOB_SECONDS):
            self.state(b"B")
            self.emit("busy")
            await self._broadcast(b"B")
            tokens = await self.worker.tokenize(
                "<|im_start|>system\nYou are a helpful assistant.<|im_end|>\n"
                f"<|im_start|>user\n{prompt}<|im_end|>\n<|im_start|>assistant\n"
            )
            answer = None
            completion_tokens = 0
            if 0 < len(tokens) < CONTEXT:
                for pos in range(0, len(tokens), BATCH):
                    token = await self._forward(pos, tokens[pos:pos + BATCH])
                output = bytearray()
                limit = min(MAX_OUTPUT, CONTEXT - len(tokens))
                for i in range(limit):
                    if token == -1:
                        break
                    completion_tokens += 1
                    output.extend(await self.worker.piece(token))
                    _require(len(output) <= MAX_ANSWER)
                    if i + 1 < limit:
                        token = await self._forward(len(tokens) + i, [token])
                answer = bytes(output)
            await self._reset()
            if source is not None:
                wire = self.wires[source]
                self.queued.remove(source)
                if answer is None:
                    await wire.send(b"J")
                elif metered:
                    await wire.send(b"U", _BATCH.pack(len(tokens), completion_tokens) + answer)
                else:
                    await wire.send(b"F", answer)
            else:
                if answer is None:
                    self._finish_reply(error=ValueError("问题超出模型上下文"))
                else:
                    self._finish_reply(result=MeteredAnswer(
                        answer.decode("utf-8", "replace"), len(tokens), completion_tokens,
                    ))
            await self._broadcast(b"I")
            self.emit("idle")
            self.state(b"I")
