"""Opt-in single-host experiment. Shares one GPU and never exposes RPC externally."""

import argparse
import asyncio
from pathlib import Path
from time import perf_counter

from mycellm.cluster.engine import Engine, Worker, inspect_model, probe


async def experiment(runtime: Path, file: Path):
    gpu = await probe(runtime)
    model = inspect_model(file)
    print("Single-host test, one shared physical GPU", gpu)
    print(model.name, model.digest, model.quantization, model.context)
    worker, engine = Worker(runtime), Engine(runtime)
    try:
        port = await worker.start()
        n = model.layers // 2
        layers = await engine.start(model, [port], [n, model.layers - n])
        for device in (0, 1):
            assigned = sorted(i for i in layers if layers[i] == device)
            print(("Vulkan0", "RPC0")[device], assigned[0], "through", assigned[-1])
        print("After loading", await probe(runtime))

        start = perf_counter()
        first = None
        answer = ""
        async for chunk in engine.stream("Reply with only the result of 23 + 19.", 32):
            if chunk.text:
                first = first or perf_counter()
                answer += chunk.text
            if chunk.finish_reason:
                elapsed = perf_counter() - start
                if not first or "42" not in answer:
                    raise RuntimeError("Expected answer absent")
                print(
                    "Arithmetic check passed",
                    chunk.finish_reason,
                    "prompt tokens",
                    chunk.prompt_tokens,
                    "generated tokens",
                    chunk.completion_tokens,
                    "TTFT seconds",
                    round(first - start, 3),
                    "tokens/s including prompt",
                    round(chunk.completion_tokens / elapsed, 2),
                )

        received = False
        async with asyncio.timeout(30):
            try:
                async for chunk in engine.stream("Count from one to one hundred.", 256):
                    if chunk.text and not received:
                        received = True
                        await worker.stop()
            except Exception as error:
                if not received or worker.alive or engine.alive:
                    raise
                print("Interrupted generation rejected", type(error).__name__)
            else:
                raise RuntimeError("Loss of worker did not interrupt this generation")
    finally:
        await engine.stop()
        await worker.stop()
    print("After stopping both processes", await probe(runtime))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("gguf", type=Path)
    args = parser.parse_args()
    asyncio.run(experiment(args.runtime, args.gguf))
