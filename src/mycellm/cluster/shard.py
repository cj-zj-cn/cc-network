"""Private local Qwen2 worker. Only activations and token IDs leave the caller."""

from __future__ import annotations

import asyncio
import os
import struct
import subprocess
from contextlib import suppress
from pathlib import Path

_CONTEXT = 2048
_HEADER = struct.Struct("<cI")
_READY = struct.Struct("<6IQ")


def _environment(exe: Path) -> dict[str, str]:
    # Never inherit plugin paths (GGML_BACKEND_PATH, Vulkan overrides, etc.).
    keys = ("SystemRoot", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA", "USERPROFILE", "ProgramData")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if os.name == "nt":
        env["PATH"] = os.pathsep.join((str(exe.parent), str(Path(env["SystemRoot"]) / "System32")))
    return env


class _Worker:
    """One local, single-use, single-sequence child with strictly ordered requests."""

    def __init__(self, exe: Path, model: Path, cut: int, side: str, gpu: bool, *, end=None):
        if type(cut) is not int or not 0 < cut < 512:
            raise ValueError("invalid layer cut")
        if side not in ("head", "middle", "tail", "reference") or type(gpu) is not bool:
            raise ValueError("invalid worker configuration")
        if (side == "middle" and (type(end) is not int or not cut < end < 512)) or (
            side != "middle" and end is not None
        ):
            raise ValueError("invalid middle layer range")
        self.exe, self.model = Path(exe).resolve(), Path(model).resolve()
        self.side, self.cut, self.gpu = side, cut, gpu
        self.end = end
        self.layers = self.width = self.loaded_layers = self.vocab_size = self.weight_bytes = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._launch: asyncio.Task | None = None
        self._cleanup: asyncio.Task | None = None
        self._busy = False
        self._used = 0

    async def start(self) -> None:
        if self._launch or self._cleanup:
            raise RuntimeError("worker already used")
        self._launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                str(self.exe),
                str(self.model),
                str(self.cut),
                self.side,
                "gpu" if self.gpu else "cpu",
                *([str(self.end)] if self.end is not None else []),
                cwd=self.exe.parent,
                env=_environment(self.exe),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        )
        try:
            async with asyncio.timeout(180):
                self._proc = await asyncio.shield(self._launch)
                frame = await self._receive(b"1", _READY.size)
                layers, width, vocab, first, count, gpu, weights = _READY.unpack(frame)
                start = self.cut if self.side in ("tail", "middle") else 0
                end = self.end or (self.cut if self.side == "head" else layers)
                if not (
                    self.cut < layers <= 512
                    and end <= layers
                    and 0 < width <= 16384
                    and 0 < vocab <= 1 << 24
                    and first == start
                    and count == end - start
                    and gpu == int(self.gpu)
                    and weights
                ):
                    raise RuntimeError("incorrect Qwen2 layer assignment or device")
                self.layers, self.width, self.vocab_size = layers, width, vocab
                self.loaded_layers, self.weight_bytes = count, weights
        except BaseException:
            await self.close()
            raise

    async def _receive(self, tag: bytes, maximum: int, variable: bool = False) -> bytes:
        assert self._proc and self._proc.stdout
        read = self._proc.stdout.readexactly
        try:
            opcode, length = _HEADER.unpack(await read(_HEADER.size))
            if opcode == b"!" and length <= 256:
                raise RuntimeError((await read(length)).decode("utf-8", "replace"))
            if opcode != tag or length > maximum or (not variable and length != maximum):
                raise RuntimeError("invalid local worker frame")
            return await read(length)
        except (asyncio.IncompleteReadError, OSError) as exc:
            raise RuntimeError("local worker stopped") from exc

    async def _request(self, tag: bytes, data: bytes, size: int) -> bytes:
        if self._cleanup or not self.width or not self._proc or not self._proc.stdin:
            raise RuntimeError("worker is not running")
        if self._busy:
            raise RuntimeError("overlapping worker commands")
        self._busy = True
        try:
            async with asyncio.timeout(120):
                stream = self._proc.stdin
                stream.write(_HEADER.pack(tag, len(data)))
                stream.write(data)
                await stream.drain()
                return await self._receive(tag, size, variable=tag in (b"P", b"E"))
        except BaseException:
            await self.close()
            raise
        finally:
            self._busy = False

    async def reset(self) -> None:
        await self._request(b"R", b"", 0)
        self._used = 0

    async def tokenize(self, text: str) -> list[int]:
        data = text.encode("utf-8")
        if self.side in ("tail", "middle") or not 0 < len(data) <= 128 * 1024:
            raise ValueError("invalid tokenizer request")
        reply = await self._request(b"E", data, 4 * _CONTEXT)
        if reply and len(reply) % 4 == 0:
            tokens = list(struct.unpack(f"<{len(reply) // 4}i", reply))
            if all(0 <= i < self.vocab_size for i in tokens):
                return tokens
        await self.close()
        raise RuntimeError("invalid tokenizer response")

    async def piece(self, token: int) -> bytes:
        if self.side in ("tail", "middle") or type(token) is not int or not 0 <= token < self.vocab_size:
            raise ValueError("invalid token")
        return await self._request(b"P", struct.pack("<i", token), 4096)

    def _tokens(self, tokens: list[int]) -> bytes:
        if not 0 < len(tokens) <= _CONTEXT - self._used or not all(
            type(i) is int and 0 <= i < self.vocab_size for i in tokens
        ):
            raise ValueError("invalid batch or context exceeded")
        return struct.pack(f"<{len(tokens)}i", *tokens)

    async def _sample(self, tag: bytes, data: bytes, count: int) -> int:
        (token,) = struct.unpack("<i", await self._request(tag, data, 4))
        if not -1 <= token < self.vocab_size:
            await self.close()
            raise RuntimeError("invalid sampled token")
        self._used += count
        return token

    async def _reference(self, tokens: list[int]) -> int:
        if self.side != "reference":
            raise ValueError("offline worker required")
        return await self._sample(b"F", self._tokens(tokens), len(tokens))

    async def close(self) -> None:
        if not self._cleanup:
            self._cleanup = asyncio.create_task(self._stop())
        await asyncio.shield(self._cleanup)

    async def _stop(self) -> None:
        if not self._launch:
            return
        try:
            process = await self._launch
        except OSError:
            return
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            # Drain paused pipes after cancellation of a large activation read.
            # A concurrent reader already waiting for EOF drains its own pipe.
            with suppress(RuntimeError, OSError):
                await process.stdout.read()
        await process.wait()


class Shard(_Worker):
    """Start with an already verified local model held locked by the caller."""

    def __init__(self, exe: Path, model: Path, cut: int, side: str, gpu: bool, *, end=None):
        if side not in ("head", "middle", "tail"):
            raise ValueError("expected head, middle or tail")
        super().__init__(exe, model, cut, side, gpu, end=end)

    async def wait_closed(self) -> None:
        """Wake the session when an otherwise idle worker exits."""
        if self._proc is None:
            raise RuntimeError("worker has not started")
        await self._proc.wait()

    async def head(self, tokens: list[int]) -> bytes:
        if self.side != "head":
            raise ValueError("head worker required")
        data = await self._request(b"H", self._tokens(tokens), len(tokens) * 2 * self.width)
        self._used += len(tokens)
        return data

    async def tail(self, data: bytes) -> int:
        if self.side != "tail":
            raise ValueError("tail worker required")
        return await self._sample(b"T", data, self._activation_count(data))

    async def middle(self, data: bytes) -> bytes:
        if self.side != "middle":
            raise ValueError("middle worker required")
        count = self._activation_count(data)
        result = await self._request(b"M", data, len(data))
        self._used += count
        return result

    def _activation_count(self, data: bytes) -> int:
        if not self.width or not isinstance(data, bytes):
            raise ValueError("FP16 bytes required")
        count, remainder = divmod(len(data), 2 * self.width)
        if remainder or not 0 < count <= _CONTEXT - self._used:
            raise ValueError("invalid activation size or context exceeded")
        return count
