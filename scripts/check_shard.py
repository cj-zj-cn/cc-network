"""Offline comparison of a full forward pass with two local Qwen2 workers."""

import argparse
import asyncio
import time
from contextlib import AsyncExitStack
from pathlib import Path

from mycellm.cluster.shard import Shard, _Worker

PROMPT = (
    "<|im_start|>system\nYou are a helpful assistant.<|im_end|>\n"
    "<|im_start|>user\nReturn only the number 17 + 25.<|im_end|>\n"
    "<|im_start|>assistant\n"
)


async def check(args, split):
    started = time.monotonic()
    async with AsyncExitStack() as stack:

        async def load(side):
            cls = _Worker if side == "reference" else Shard
            shard = cls(args.exe, args.model, args.cut, side, not args.cpu)
            stack.push_async_callback(shard.close)
            await shard.start()
            print(
                f"{side}: {shard.loaded_layers}/{shard.layers} layers, "
                f"{shard.weight_bytes} bytes of tensors, width {shard.width}",
                flush=True,
            )
            return shard

        head = await load("head" if split else "reference")
        tail = await load("tail") if split else None
        if tail and (head.layers != tail.layers or head.width != tail.width):
            raise RuntimeError("inconsistent workers")

        ids = await head.tokenize(PROMPT)
        sequence = []
        output = bytearray()
        transferred = 0
        count = len(ids)
        for _ in range(5):
            if tail:
                data = await head.head(ids)
                if len(data) != 2 * head.width * len(ids):
                    raise RuntimeError("wrong activation size")
                transferred += len(data)
                token = await tail.tail(data)
            else:
                token = await head._reference(ids)
            sequence.append(token)
            if token == -1:
                break
            output += await head.piece(token)
            ids = [token]

        print(
            f"{count} prompt tokens, greedy {sequence}, {transferred} activation bytes, "
            f"{time.monotonic() - started:.2f}s including load",
            flush=True,
        )
        if output != b"42" or sequence[-1] != -1:
            raise RuntimeError("expected 42 followed by EOG")
        return sequence


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument(
        "--exe",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "llama.cpp/build-cc-split/cc-split.exe",
    )
    parser.add_argument("--cpu", action="store_true", help="offline CPU comparison only")
    parser.add_argument("--cut", type=int, default=18)
    args = parser.parse_args()
    print("CPU" if args.cpu else "Vulkan", f"cut={args.cut}", flush=True)
    reference = await check(args, False)
    if await check(args, True) != reference:
        raise RuntimeError("split token IDs differ from reference")
    print("PASS")


if __name__ == "__main__":
    asyncio.run(main())
