"""Exercise two real Vulkan workers on a single PC via IPv4 loopback QUIC."""

import argparse
import asyncio
import os
from contextlib import AsyncExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mycellm.cluster import desktop_settings, paired, peer, runtime, split_runtime
from mycellm.cluster.peer_routes import choose_host

LOOPBACK = "127.0.0.1"


async def connect(stack, route):
    profiles = Path(stack.enter_context(TemporaryDirectory(prefix="cc-paired-")))
    helper = None
    if route != "direct":
        helper = await peer.assist(LOOPBACK)
        stack.push_async_callback(helper.close)
    if route == "relay":
        # Drop only the direct probes and packets in this test process. Both
        # QUIC layers and the local helper still send real UDP datagrams.
        stack.enter_context(patch.object(peer._Endpoint, "_send_direct", lambda *_: None))

    with patch.dict(os.environ, LOCALAPPDATA=str(profiles / "A")):
        owner = await choose_host(LOOPBACK, helper.address if helper else "")
    stack.push_async_callback(owner.close)
    with patch.dict(os.environ, LOCALAPPDATA=str(profiles / "B")):
        b = await peer.join(owner.invite, allow_lan=True)
    stack.push_async_callback(b.close)
    a = await owner.accept()
    stack.push_async_callback(a.close)
    if not (
        a.route == b.route == route
        and a.fingerprint == b.fingerprint
        and a.local_fingerprint != b.local_fingerprint
        and a.local_fingerprint == b.peer_fingerprint
        and b.local_fingerprint == a.peer_fingerprint
    ):
        raise RuntimeError("unexpected route or pairing identity")
    return a, b, helper


async def exercise(a, b, model, cut):
    events = asyncio.Queue()

    def sink(side):
        return lambda kind, _: events.put_nowait((side, kind))

    async def both(expected):
        pending = {"A", "B"}
        while pending:
            side, kind = await events.get()
            if kind == expected:
                pending.remove(side)

    disconnecting = False

    async def expect_disconnect(action, *args):
        try:
            await action(*args)
        except ConnectionError:
            if not disconnecting:
                raise
        else:
            raise RuntimeError("expected the disconnect to interrupt both sessions and the answer")

    head = paired.Paired(a, "head", sink("A"), model=model, cut=cut)
    tail = paired.Paired(b, "tail", sink("B"))
    async with asyncio.TaskGroup() as tasks:
        for app, other in ((head, b), (tail, a)):
            tasks.create_task(expect_disconnect(app.run))
            app.confirm(other.fingerprint[-20:])
        await both("offer")
        head.share(model)
        tail.share(model)
        await both("ready")
        print(f"Vulkan trial passed: {cut} + {model.layers - cut} layers", flush=True)

        for app, prompt, expected in (
            (head, "Return only the number 17 + 25.", "42"),
            (tail, "Return only the number 15 + 16.", "31"),
        ):
            answer = await app.ask(prompt)
            await both("idle")
            if answer.split()[-1:] != [expected]:
                raise RuntimeError("unexpected arithmetic result")
        print("Both directions passed", flush=True)

        tasks.create_task(expect_disconnect(head.ask, "List all numbers from 1 to 200."))
        await both("busy")
        disconnecting = True
        await b.close()


async def check(args):
    root = desktop_settings.runtime_dir()
    split = root.parent / "split"
    # Fail before reading a large model, opening sockets or starting any processes.
    try:
        expected = (split / split_runtime.MANIFEST).read_text(encoding="ascii").strip()
        if split_runtime.digest(split) != expected:
            raise ValueError("split digest mismatch")
        runtime.verify_runtime(root)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Missing or invalid split/runtime components: {error}") from error

    model = await asyncio.to_thread(desktop_settings.read_model, args.model.absolute())
    async with asyncio.timeout(240), AsyncExitStack() as stack:
        a, b, helper = await connect(stack, args.route)
        print(f"Loopback route: {a.route}", flush=True)
        await exercise(a, b, model, args.cut)
        if helper and bool(helper.bytes_forwarded) != (args.route == "relay"):
            raise RuntimeError("unexpected helper forwarding")
    print(f"PASS {args.route}: active request interrupted and both sessions stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="local Qwen2.5-3B-Instruct Q4_K_M GGUF")
    parser.add_argument("--cut", type=int, default=18, help="number of layers on A")
    parser.add_argument("--route", choices=("direct", "punch", "relay"), default="direct")
    asyncio.run(check(parser.parse_args()))
