"""Pinned native Windows runtime. Only the caller may provision it."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import socket
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

RUNTIME_URL = (
    "https://github.com/ggml-org/llama.cpp/releases/download/b13304/"
    "llama-b13304-bin-win-vulkan-x64.zip"
)
RUNTIME_SHA256 = "d1921e88a33f0d43b6a81cfd2703cecb46fa418c3a126834a6bcf7314f21f1ef"
# Sorted filename and raw SHA256 pairs for all executables and libraries in the archive.
_BINARIES = "18b12c1bd9174f1dfbc9c697002d434c7bd1b40f9550fcb122f2a3b229ef53c4"
HOST = "127.0.0.1"


@dataclass(frozen=True)
class GPU:
    device: str
    name: str
    free_bytes: int
    total_bytes: int


@contextmanager
def read_lock(path: Path):
    """On Windows, share only reads until the native loader has finished."""
    if os.name != "nt":
        yield  # portable metadata tests only, no native runtime
        return
    import _winapi

    share_read = 1  # FILE_SHARE_READ, excluding write and delete/rename
    handle = _winapi.CreateFile(
        str(path), _winapi.GENERIC_READ, share_read, 0, _winapi.OPEN_EXISTING, 0, 0
    )
    try:
        yield
    finally:
        _winapi.CloseHandle(handle)


def _binaries(root: Path) -> list[Path]:
    files = (p for p in root.iterdir() if p.suffix.lower() in {".dll", ".exe"})
    return sorted(files, key=lambda p: p.name)


def verify_runtime(root: Path) -> None:
    manifest = hashlib.sha256()
    for path in _binaries(root):
        manifest.update(path.name.encode())
        with path.open("rb") as file:
            manifest.update(hashlib.file_digest(file, "sha256").digest())
    if manifest.hexdigest() != _BINARIES:
        raise ValueError("运行库不匹配，请安装完整的 Windows Vulkan b13304")


def _snapshot(root: Path, resources: ExitStack) -> Path:
    """Run from a dedicated snapshot so later additions to root cannot become backends."""
    stage = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="cc-vulkan-")))
    paths = _binaries(root)
    for path in paths:
        if path.is_symlink():
            raise ValueError("运行库不允许符号链接")
        resources.enter_context(read_lock(path))
        copy = stage / path.name
        shutil.copyfile(path, copy)
        resources.enter_context(read_lock(copy))

    if os.name == "nt":
        # Only this new private directory. Disallow adding files/subdirectories
        # (WD/AD) without changing delete rights needed for final cleanup.
        acl = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        subprocess.run(
            [acl, stage, "/deny", "*S-1-1-0:(WD,AD)"],
            capture_output=True,
            check=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    return stage


def _stage_runtime(root: Path, resources: ExitStack) -> Path:
    stage = _snapshot(root, resources)
    verify_runtime(stage)
    return stage


async def _prepare(root: Path, resources: ExitStack, *, stage_fn=None) -> Path:
    # A cancelled to_thread keeps copying. Join it before closing any handles.
    task = asyncio.create_task(asyncio.to_thread(stage_fn or _stage_runtime, root, resources))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Concurrent stop() calls can cancel this wait again. Keep the same
        # join alive until the copying thread has registered its last cleanup.
        joined = asyncio.gather(task, return_exceptions=True)
        while not joined.done():
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                continue
        raise


async def spawn(root: Path, exe: str, *args: str) -> asyncio.subprocess.Process:
    # Avoid inherited CLI overrides (RPC, model downloads, logging, backend plugins).
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("LLAMA_", "GGML_", "HF_", "MTMD_"))
    }
    return await asyncio.create_subprocess_exec(
        root / exe,
        *args,
        env=env,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


async def terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


def _cap_free(gpu: GPU) -> GPU:
    # WDDM can report the per-process Vulkan budget even as other apps allocate.
    if os.name != "nt" or "NVIDIA" not in gpu.name:
        return gpu
    smi = Path(os.environ["SystemRoot"]) / "System32" / "nvidia-smi.exe"
    if not smi.is_file():
        return gpu
    try:
        result = subprocess.run(
            [smi, "--query-gpu=name,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            check=True,
            timeout=3,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        matches = [
            int(line.split(", ")[1]) << 20
            for line in result.stdout.decode().splitlines()
            if line.startswith(gpu.name + ", ")
        ]
        if len(matches) == 1 and matches[0] >= 0:
            return replace(gpu, free_bytes=min(gpu.free_bytes, matches[0]))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return gpu


async def devices(root: Path, *endpoints: str) -> list[GPU]:
    with ExitStack() as resources:
        stage = await _prepare(root, resources)
        args = ["--rpc", ",".join(endpoints)] if endpoints else []
        child = await spawn(stage, "llama-server.exe", *args, "--list-devices")
        try:
            async with asyncio.timeout(30):
                output, _ = await child.communicate()
        finally:
            await terminate(child)
    if child.returncode:
        raise RuntimeError("无法检测 Vulkan 或 RPC 设备")
    result = []
    for line in output.decode(errors="replace").splitlines():
        match = re.fullmatch(r"\s*(Vulkan0|RPC\d+): (.+) \((\d+) MiB, (\d+) MiB free\)", line)
        if match:
            device, name, total, free = match.groups()
            result.append(GPU(device, name, int(free) << 20, int(total) << 20))
    for i, gpu in enumerate(result):
        if gpu.device == "Vulkan0":
            result[i] = await asyncio.to_thread(_cap_free, gpu)
    return result


async def probe(runtime_dir: Path) -> GPU | None:
    """Return the first Vulkan device, or None if this host can only request jobs."""
    return next(
        (gpu for gpu in await devices(Path(runtime_dir).resolve()) if gpu.device == "Vulkan0"), None
    )


class Native:
    """One owned process with bounded, ephemeral startup diagnostics."""

    def __init__(self, runtime_dir: Path):
        self.root = Path(runtime_dir).resolve()
        self.port = 0
        self._process = None
        self._reader = None
        self._starting = None
        self._resources = ExitStack()

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def _launch(self, exe: str, *args: str) -> list[str]:
        # Lifetime belongs to stop(), including cancellation before readiness.
        stage = await _prepare(self.root, self._resources)
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            self.port = sock.getsockname()[1]
        child = await spawn(stage, exe, "--host", HOST, "--port", str(self.port), *args)
        self._process = child
        evidence = []
        ready = asyncio.Event()

        async def drain():
            pending = b""
            try:
                while chunk := await child.stdout.read(65536):
                    if ready.is_set():
                        continue  # Discard all subsequent traffic, including prompts.
                    *lines, pending = (pending + chunk).split(b"\n")
                    if len(pending) > 1 << 20:
                        raise RuntimeError("引擎启动日志过长")
                    for raw in lines:
                        line = raw.decode(errors="replace").rstrip()
                        if line.startswith(
                            ("load_tensors: layer", "llama_prepare_model_devices: using device RPC")
                        ):
                            if len(evidence) >= 600 or len(line) > 512:
                                raise RuntimeError("引擎分层日志异常")
                            evidence.append(line)
                        if line in (
                            f"srv  server_on_li: listening on http://{HOST}:{self.port}",
                            "  transport      : TCP",
                        ):
                            ready.set()
                            break
            finally:
                ready.set()

        self._reader = asyncio.create_task(drain())
        await ready.wait()
        if self._reader.done() or not self.alive:
            raise RuntimeError("引擎启动失败，请检查显存、GGUF 和设备连接")
        return evidence

    async def _start(self, action, *args):
        if self._starting or self._process:
            raise RuntimeError("引擎已启动")
        self._starting = asyncio.create_task(action(*args))
        try:
            async with asyncio.timeout(300):
                return await self._starting
        except BaseException:
            self._starting = None
            await self.stop()
            raise
        finally:
            self._starting = None

    async def stop(self) -> None:
        if self._starting and self._starting is not asyncio.current_task():
            self._starting.cancel()
            await asyncio.gather(self._starting, return_exceptions=True)
        process, reader = self._process, self._reader
        if process:
            await terminate(process)
        if reader:
            await asyncio.gather(reader, return_exceptions=True)
        if self._process is process:
            self._process = self._reader = None
            self._resources.close()


class Worker(Native):
    required_bytes = 1  # Standalone probes have no assigned split.

    async def start(self) -> int:
        return await self._start(self._listen)

    async def _listen(self) -> int:
        gpu = await probe(self.root)
        if not gpu:
            raise RuntimeError("未检测到 Vulkan 显卡")
        if gpu.free_bytes < self.required_bytes:
            raise RuntimeError("剩余显存不足以执行分层计划")
        async with asyncio.timeout(20):
            await self._launch("ggml-rpc-server.exe", "--device", "Vulkan0")
            _, writer = await asyncio.open_connection(HOST, self.port)
            writer.close()
            await writer.wait_closed()
        return self.port
