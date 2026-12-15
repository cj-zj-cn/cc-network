"""Supervise one verified llama.cpp layer split across approved loopback tunnels."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Iterable, Sequence

import httpx

from mycellm.inference.base import InferenceChunk

from .gguf import Model, inspect_model
from .runtime import (
    HOST,
    RUNTIME_SHA256,
    RUNTIME_URL,
    GPU,
    Native,
    Worker,
    devices,
    probe,
    read_lock,
)

__all__ = [
    "RUNTIME_SHA256",
    "RUNTIME_URL",
    "GPU",
    "Engine",
    "Model",
    "Worker",
    "inspect_model",
    "probe",
    "verify_layers",
]


def verify_layers(
    lines: Iterable[str], names: Sequence[str], counts: Sequence[int]
) -> dict[int, int]:
    """Parse b13304 assignment logs and require the exact ordered transformer partition."""
    if (
        not 2 <= len(names) == len(counts) <= 16
        or len(set(names)) != len(names)
        or any(type(n) is not int or not 1 <= n <= 512 for n in counts)
        or names[0] != "Vulkan0"
        or any(not re.fullmatch(r"RPC\d+", n) for n in names[1:])
    ):
        raise ValueError("分层要求至少两个不同的设备，各自承担非零层")
    expected = [i for i, count in enumerate(counts) for _ in range(count)]
    layers = {}
    output = False
    for line in lines:
        if not line.startswith("load_tensors: layer"):
            continue
        match = re.fullmatch(
            r"load_tensors: layer +(\d+) assigned to device (\w+), is_swa = [01]", line
        )
        if not match:
            raise ValueError("无法核验分层日志")
        layer, device = int(match[1]), match[2]
        if layer == len(expected) and device == names[-1] and not output:
            output = True  # The extra output head is not a transformer block.
            continue
        if layer >= len(expected) or layer in layers or device != names[expected[layer]]:
            raise ValueError(f"第 {layer} 层与计划不符或重复分配")
        layers[layer] = names.index(device)
    if len(layers) != len(expected):
        raise ValueError("引擎缺少分层证据")
    return layers


async def _decode(lines: AsyncIterator[str]) -> AsyncIterator[InferenceChunk]:
    """Unlike a permissive relay, require explicit SSE completion and exact usage."""
    finish = None
    usage = {}
    async for line in lines:
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data: "):
            raise RuntimeError("无效的推理数据")
        data = line[6:]
        if data == "[DONE]":
            if finish not in ("stop", "length"):
                break
            counts = [usage.get(key) for key in ("prompt_tokens", "completion_tokens")]
            if not all(type(count) is int and count > 0 for count in counts):
                break
            yield InferenceChunk(
                "", finish_reason=finish, prompt_tokens=counts[0], completion_tokens=counts[1]
            )
            return
        packet = json.loads(data)
        if "error" in packet or "choices" not in packet or len(packet["choices"]) > 1:
            raise RuntimeError("推理失败")
        if packet.get("usage"):
            usage = packet["usage"]
        for choice in packet["choices"]:
            if finish is not None:
                raise RuntimeError("重复的推理结果")
            finish = choice.get("finish_reason")
            if text := choice.get("delta", {}).get("content"):
                yield InferenceChunk(text)
    raise RuntimeError("推理中断或缺少用量")


class Engine(Native):
    _verified = False
    _stream_process = None

    async def start(
        self, model: Model, peers: Sequence[int], counts: Sequence[int]
    ) -> dict[int, int]:
        """Start with one local share, then one share per loopback RPC port."""
        return await self._start(self._load, model, tuple(peers), tuple(counts))

    async def _load(self, model, peers, counts):
        self._verified = False
        if (
            not 1 <= len(peers) <= 15
            or any(type(port) is not int or not 1 <= port <= 65535 for port in peers)
            or len(set(peers)) != len(peers)
            or len(counts) != len(peers) + 1
            or any(type(n) is not int or n <= 0 for n in counts)
            or sum(counts) != model.layers
        ):
            raise ValueError("无效的回环端口或分层计划")
        with read_lock(model.path):
            identity = model.path.stat()
            if await asyncio.to_thread(inspect_model, model.path) != model:
                raise ValueError("GGUF 摘要或元数据已改变")
            endpoints = [f"{HOST}:{port}" for port in peers]
            gpus = await devices(self.root, *endpoints)
            if not os.path.samestat(identity, model.path.stat()):
                raise ValueError("GGUF 文件已改变")
            return await self._load_locked(model, endpoints, counts, gpus)

    async def _load_locked(self, model, endpoints, counts, gpus):
        remote = {gpu.name: gpu for gpu in gpus if gpu.device.startswith("RPC")}
        local = next((gpu for gpu in gpus if gpu.device == "Vulkan0"), None)
        if not local or len(gpus) != len(counts) or set(remote) != set(endpoints):
            raise RuntimeError("未检测到全部 Vulkan 和 RPC 设备")
        ordered = [local] + [remote[endpoint] for endpoint in endpoints]
        if any(model.capacity(gpu.free_bytes) < n for gpu, n in zip(ordered, counts)):
            raise RuntimeError("剩余显存不足以执行分层计划")
        names = [gpu.device for gpu in ordered]

        # llama.cpp includes an output head on the last device. Put boundaries
        # half a block before the next index to avoid float rounding ambiguity.
        split = [2 * n for n in counts]
        split[0] -= 1
        split[-1] += 3
        lines = await self._launch(
            "llama-server.exe",
            "-m",
            str(model.path),
            "--alias",
            "pool",
            "--rpc",
            ",".join(endpoints),
            "--device",
            ",".join(names),
            "--fit",
            "off",
            "--gpu-layers",
            "all",
            "--split-mode",
            "layer",
            "--tensor-split",
            ",".join(map(str, split)),
            "--parallel",
            "1",
            "-c",
            str(model.context),
            "-b",
            "256",
            "-ub",
            "128",
            "--no-ui",
            "--verbose",
            "--no-log-prefix",
            "--no-log-timestamps",
            "--log-colors",
            "off",
        )
        bindings = [line for line in lines if line.startswith("llama_prepare_model_devices:")]
        expected = [
            f"llama_prepare_model_devices: using device {name} ({endpoint}) "
            for name, endpoint in zip(names[1:], endpoints)
        ]
        if len(bindings) != len(expected) or not all(
            line.startswith(prefix) for line, prefix in zip(bindings, expected)
        ):
            raise ValueError("RPC 设备与已授权通道不匹配")
        layers = verify_layers(lines, names, counts)
        async for _ in self._request("OK", 1):
            pass
        if not self.alive:
            raise RuntimeError("试推理失败")
        self._verified = True
        return layers

    async def _request(self, prompt, max_tokens):
        body = {
            "model": "pool",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        url = f"http://{HOST}:{self.port}/v1/chat/completions"
        async with httpx.AsyncClient(trust_env=False, timeout=120) as client:
            async with client.stream("POST", url, json=body) as response:
                response.raise_for_status()
                async for chunk in _decode(response.aiter_lines()):
                    yield chunk

    async def stream(self, prompt: str, max_tokens: int = 256) -> AsyncIterator[InferenceChunk]:
        process = self._process
        if not self._verified or not self.alive or self._stream_process is process:
            raise RuntimeError("分层引擎尚未就绪或正忙")
        if not prompt.strip() or type(max_tokens) is not int or not 1 <= max_tokens <= 2048:
            raise ValueError("无效的提问或生成长度")
        self._stream_process = process
        try:
            async for chunk in self._request(prompt, max_tokens):
                if self._process is not process or not self.alive:
                    raise RuntimeError("推理中断")
                yield chunk
        except BaseException:
            if self._process is process:
                await self.stop()
            raise
        finally:
            if self._stream_process is process:
                self._stream_process = None
