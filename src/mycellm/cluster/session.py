"""Application API for one trusted group and one asyncio loop per session."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from secrets import token_hex

from ._directory import CHAT_TIMEOUT, TTL, Directory, Listing, region
from .engine import GPU, Engine, Model, Worker, inspect_model, probe
from .pool import Key, Region
from .pool import Path as Route
from .transport import Member

__all__ = ["Session", "Entry", "Answer", "Route", "Key"]


@dataclass(frozen=True)
class Entry(Listing):
    capacity: int
    missing: tuple[int, ...]
    availability: tuple[int, ...]
    hosts: int
    candidates: int
    loading: tuple[Route, ...]
    ready: tuple[Route, ...]  # includes busy
    busy: tuple[Route, ...]
    earned: int  # room total for this member across models
    credit: int  # independent current availability window


@dataclass(frozen=True)
class Answer:
    order: str
    text: str
    complete: bool = False
    prompt_tokens: int = 0
    completion_tokens: int = 0
    ttft_s: float = 0
    rate: float = 0
    shares: dict[str, int] = field(default_factory=dict)


def _route(data) -> Route:
    return Route(Key(**data["key"]), tuple(data["devices"]), tuple(data["counts"]), data["lease"])


_SLOT_NAME = "MycellmClusterVulkan0"


@contextmanager
def _physical_slot():
    """The native backend supports only Vulkan0. Share one claim even across profiles."""
    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.restype = ctypes.c_void_p
        create.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        close = kernel.CloseHandle
        close.argtypes = [ctypes.c_void_p]
        claim = create(None, False, rf"Global\{_SLOT_NAME}")
        if not claim:
            raise RuntimeError("无法独占显卡")
        try:
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                raise RuntimeError("本机显卡已参与其他组队")
            yield
        finally:
            close(claim)
    else:
        # Portable test environments.
        import fcntl

        with (Path.home() / f".{_SLOT_NAME}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield


class Session:
    """Call public coroutines on one loop. emit(event, data) must return promptly."""

    _slot = staticmethod(_physical_slot)

    def __init__(
        self, profile: Path, runtime_dir: Path, emit: Callable[[str, dict], None] | None = None
    ):
        self.profile = Path(profile)
        self.runtime_dir = Path(runtime_dir)
        self.emit = emit
        self.member = Member(self.profile, self._event, self._disconnected)
        self._host = self.profile / "host.json"
        self._directory: Directory | None = None
        self.connected = False
        self.region: Region = None
        self.gpu: GPU | None = None
        self.key: Key | None = None
        self.route: Route | None = None
        self.model: Model | None = None
        self._worker_budget: tuple[int, int] | None = None
        self.capacity = 0
        self.earned = self.credit = 0
        self._claim = ExitStack()
        self._lock = asyncio.Lock()
        self._starting: asyncio.Task | None = None
        self._stopping = asyncio.Lock()
        self._generation = 0
        self._active: Engine | Worker | None = None
        self._operation = None
        self._watcher = None
        self._cleanup = None
        self._answer = None

    @property
    def id(self) -> str | None:
        return self.member.id if self.connected else None

    @property
    def saved(self) -> bool:
        return (self.profile / "membership.json").exists()

    @property
    def room(self):
        return self._directory.room if self._directory else None

    def _emit(self, event, **data):
        if self.emit:
            with suppress(Exception):
                self.emit(event, data)

    async def create(self, ip: str, port: int = 0) -> int:
        return await self._connect("create", ip=ip, port=port)

    def invite(self) -> str:
        if not self.room or not self.connected:
            raise RuntimeError("请先创建小组")
        return self.room.invite()

    async def revoke(self, identity: str):
        if not self.room or identity == self.id:
            raise ValueError("请选择其他成员")
        await self.room.revoke(identity)

    async def resume(self):
        await self._connect("resume")

    async def join(self, invite: str):
        await self._connect("join", invite=invite)

    async def _connect(self, action, **options):
        if self.connected or self._directory or self._starting or self._stopping.locked():
            raise RuntimeError("已连接或正在切换小组")
        if action != "resume" and self.saved:
            raise RuntimeError("请先退出已加入的小组")
        self._starting = asyncio.create_task(self._open(action, **options))
        try:
            return await self._starting
        except BaseException:
            if not self._stopping.locked():
                async with self._stopping:
                    await self._close()
            raise
        finally:
            self._starting = None

    async def _open(self, action, *, ip=None, port=None, invite=None):
        if self._cleanup:
            await asyncio.shield(self._cleanup)
        if action == "create":
            identity = token_hex(16)
            self._directory = Directory(self.profile / identity)
            port = await self.room.start(ip, port)
            await self.member.join(self.room.invite())
            self._host.write_text(json.dumps([ip, port, identity]), encoding="utf8")
        elif action == "resume":
            if self._host.exists():
                ip, port, identity = json.loads(self._host.read_text(encoding="utf8"))
                self._directory = Directory(self.profile / identity)
                await self.room.start(ip, port)
            await self.member.resume()
        else:
            await self.member.join(invite)
        if self._stopping.locked():
            raise ConnectionError("小组已停止")
        self.connected = True
        return port

    def _disconnected(self):
        self._generation += 1
        self.connected = False
        if self._answer and not self._answer.done():
            self._answer.set_result(dict(order=self._order))
        self._cleanup = asyncio.create_task(self._reset())
        self._emit("disconnected")

    async def _reset(self):
        async with self._lock:
            await self._clear(True)

    async def stop(self):
        """Stop local sharing and the hosted directory. Keep credentials for resume()."""
        await self._shutdown(forget=False)

    async def forget(self):
        """Leave the group, also revoking this member if connected."""
        await self._shutdown(forget=True)

    async def _shutdown(self, *, forget):
        async with self._stopping:
            self._generation += 1
            if self._starting:
                self._starting.cancel()
                await asyncio.gather(self._starting, return_exceptions=True)
            if forget and self.connected:
                with suppress(OSError, RuntimeError):
                    await self.member.request("leave", {}, timeout=5)
            await self._close()
            if forget:
                await self.member.forget()
                self._host.unlink(missing_ok=True)

    async def _close(self):
        await self.member.stop()
        if self._directory:
            await self._directory.stop()
            self._directory = None
        if self._cleanup:
            await self._cleanup
        await self._reset()
        self.connected = False

    def set_region(self, value: Region):
        """Use whole degrees only. Changes to a pledge apply on the next registration."""
        self.region = region(value)

    async def probe(self) -> GPU | None:
        try:
            self.gpu = await probe(self.runtime_dir)
        except (ValueError, OSError, RuntimeError):
            self.gpu = None
        return self.gpu

    async def estimate(self, model: Model) -> int:
        gpu = await self.probe()
        return min(model.layers - 1, model.capacity(gpu.free_bytes)) if gpu else 0

    async def lobby(self) -> list[Entry]:
        result = await self.member.request("lobby", {})
        self.earned, self.credit = result["earned"], result["credit"]
        entries = []
        for data in result["models"]:
            for k in ("ready", "busy", "loading"):
                data[k] = tuple(map(_route, data[k]))
            for k in ("missing", "availability"):
                data[k] = tuple(data[k])
            key = Key(**data.pop("key"))
            free = self.gpu.free_bytes if self.gpu else 0
            cap = min(key.layers - 1, max(0, free - data["overhead_bytes"]) // data["layer_bytes"])
            entries.append(Entry(key=key, capacity=cap, **data))
        return entries

    async def publish(self, model: Model, limit: int | None = None) -> Key:
        consent = self._consent()
        if await asyncio.to_thread(inspect_model, model.path) != model:
            raise ValueError("模型文件已改变")
        key = Key(model.digest, model.quantization, model.context, model.layers)
        metadata = dict(
            name=model.name,
            size_bytes=model.size_bytes,
            overhead_bytes=model.overhead_bytes,
            layer_bytes=max(model.layer_bytes),
        )
        await self._pledge(key, limit, model, metadata, consent)
        return key

    async def contribute(self, key: Key, limit: int | None = None):
        await self._pledge(key, limit, None, None, self._consent())

    def _consent(self):
        if self.key or not self.connected or self._stopping.locked():
            raise RuntimeError("请先连接小组并停止其他共享")
        return self.id, self._generation

    async def _pledge(self, key, limit, model, metadata, consent):
        async with self._lock:
            if self._consent() != consent:
                raise RuntimeError("共享请求已取消")
            if not await self.probe():
                raise RuntimeError("请检查 Vulkan 运行库和显卡")
            budget = None
            if model:
                capacity = model.capacity(self.gpu.free_bytes)
            else:
                entry = next((e for e in await self.lobby() if e.key == key), None)
                if not entry:
                    raise RuntimeError("模型不可用或显存不足")
                capacity = entry.capacity
                budget = (entry.overhead_bytes, entry.layer_bytes)
            capacity = min(capacity, key.layers - 1)
            if limit is not None:
                if type(limit) is not int or limit <= 0:
                    raise ValueError("无效的贡献层数")
                capacity = min(limit, capacity)
            if not capacity:
                raise RuntimeError("模型不可用或显存不足")
            data = dict(key=asdict(key), capacity=capacity, region=region(self.region))
            if metadata:
                data["model"] = metadata
            if self._consent() != consent:
                raise RuntimeError("共享请求已取消")
            self._claim.enter_context(self._slot())
            self.key, self.capacity, self.model = key, capacity, model
            self._worker_budget = budget
            try:
                await self.member.request("offer", data)
            except BaseException:
                with suppress(OSError, RuntimeError):
                    await self.member.request("withdraw", {}, timeout=5)
                await self._clear(True)
                raise
            self._emit("offered", capacity=capacity)

    async def withdraw(self):
        self._generation += 1
        async with self._lock:
            try:
                if self.connected:
                    await self.member.request("withdraw", {}, timeout=5)
            finally:
                await self._clear(True)

    async def lend(self):
        """Release my idle route and put its devices back in the pool for fair replanning."""
        await self.member.request("lend", {"job": self._job})

    async def check(self) -> bool:
        """Timed availability challenge for unassigned candidates. Requires a fresh GPU probe."""
        nonce = await self.member.request("challenge", {})
        gpu = await self.probe()
        result = await self.member.request(
            "proof", dict(**nonce, free=gpu.free_bytes if gpu else 0)
        )
        return result["passed"]

    async def chat(self, key: Key, prompt: str, max_tokens: int = 256) -> Answer:
        if self._answer is not None:
            raise RuntimeError("已有问题正在生成")
        self._answer = asyncio.get_running_loop().create_future()
        self._nonce = token_hex(16)
        self._order = ""
        self._text = []
        try:
            result = await self.member.request(
                "ask",
                dict(
                    key=asdict(key),
                    prompt=prompt,
                    tokens=max_tokens,
                    nonce=self._nonce,
                    region=region(self.region),
                ),
            )
            if "error" in result:
                raise RuntimeError(result["error"])
            self._order = result["order"]
            self._emit("selected", **result)
            async with asyncio.timeout(CHAT_TIMEOUT + 15):
                final = await self._answer
            return Answer(text="".join(self._text), **final)
        except BaseException:
            with suppress(OSError, RuntimeError):
                await self.member.request("abort", dict(nonce=self._nonce), timeout=5)
            raise
        finally:
            self._text.clear()
            self._answer = None

    @property
    def _job(self):
        return str(self.route.lease) if self.route else None

    async def _clear(self, withdraw):
        for task in (self._watcher, self._operation):
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.route:
            self.member.cancel(self._job)
            await self._active.stop()
            self._active = self.route = None
            self._emit("released")
        if withdraw:
            self.key = self.model = None
            self._worker_budget = None
            self.capacity = 0
            self._claim.close()

    async def _event(self, event, data):
        if event in ("text", "end"):
            if self._answer and not self._answer.done() and data.pop("nonce") == self._nonce:
                if event == "text":
                    self._text.append(data["text"])
                    self._emit(event, **data)
                else:
                    self._answer.set_result(data)
            return
        job = data["job"]
        if event == "release":
            async with self._lock:
                if self._job in (None, job):
                    await self._clear(data["failed"])
                    if data["failed"]:
                        self._emit("error", message="分层失败，请检查显存和连接后重新共享")
            await self._reply(data, {})
        elif event == "received":
            waiting = (
                self._answer
                and not self._answer.done()
                and self._nonce == data["nonce"]
                and len("".join(self._text).encode()) == data["size"]
            )
            await self._reply(data, {} if waiting else None)
        elif event == "alive":
            alive = self._job == job and self._active.alive and self.member.has_job(job)
            await self._reply(data, {} if alive else None)
        elif self._operation and not self._operation.done():
            await self._reply(data, None)
        else:
            self._operation = asyncio.create_task(self._run(event, data))

    async def _reply(self, data, result):
        with suppress(RuntimeError):  # The lease may have expired during this response.
            await self.member.request("reply", dict(call=data["call"], result=result))

    async def _run(self, event, data):
        try:
            if event == "generate":
                result = await self._generate(data)
            elif event in ("worker", "load"):
                result = await self._start(data, event == "load")
            else:
                raise ValueError
        except Exception:
            result = None
            self._emit("error", message="分层加载或推理中断，请检查模型、显存和连接")
        with suppress(OSError, RuntimeError):
            await self._reply(data, result)

    async def _start(self, data, leader):
        path = _route(data["path"])
        job = data["job"]
        count = path.counts[path.devices.index(self.id)]
        if (
            self.route
            or self.key != path.key
            or str(path.lease) != job
            or leader != (self.id == path.host)
            or leader != (self.model is not None)
            or type(count) is not int
            or not 1 <= count <= self.capacity
        ):
            raise ValueError
        self._active = Engine(self.runtime_dir) if leader else Worker(self.runtime_dir)
        self.route = path
        self._emit("loading", path=data["path"])
        if leader:
            ports = [await self.member.listen(job, d, TTL) for d in path.devices[1:]]
            layers = await self._active.start(self.model, ports, path.counts)
            if set(layers) != set(range(path.key.layers)) or any(
                type(i) is not int for i in layers
            ):
                raise ValueError
            result = dict(layers=[layers[i] for i in range(path.key.layers)])
        else:
            overhead, layer = self._worker_budget
            self._active.required_bytes = overhead + layer * count
            port = await self._active.start()
            self.member.allow(job, path.host, port, TTL)
            result = {}
        self._watcher = asyncio.create_task(self._monitor(job))
        return result

    async def _monitor(self, job):
        while self._active.alive and self.member.has_job(job):
            await asyncio.sleep(0.5)
        with suppress(OSError, RuntimeError):
            await self.member.request("failed", dict(job=job))

    async def _generate(self, data):
        if self._job != data["job"] or not self.model:
            raise ValueError
        final = None
        async for chunk in self._active.stream(data["prompt"], data["tokens"]):
            if final is not None:
                raise RuntimeError
            if chunk.text:
                await self.member.request(
                    "text", dict(job=self._job, order=data["order"], text=chunk.text)
                )
            if chunk.finish_reason:
                final = dict(
                    finish=chunk.finish_reason,
                    inputs=chunk.prompt_tokens,
                    outputs=chunk.completion_tokens,
                )
        return final
