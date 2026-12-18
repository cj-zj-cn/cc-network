"""Windows hall acceptance test with three real Vulkan shards and loopback QUIC."""

import asyncio
from contextlib import AsyncExitStack
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tkinter as tk
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import (
    desktop_settings,
    directory_sync,
    gpu_lease,
    hall_local,
    hall_share,
    hall_ui,
    peer,
    peer_wire,
    pool_bootstrap,
    pool_discovery,
    pool_exchange,
    pool_upnp,
    runtime,
)
from mycellm.cluster.hall_catalog import _QWEN_3B

LOCAL = "127.0.0.1"


async def directories(stack, model):
    # Use ephemeral ports even for volunteer services. No wildcard binds or
    # non-loopback destinations, including outbound discovery/federation sockets.
    bind, send = peer_wire.UDP.__init__, peer_wire.UDP.sendto

    def local_bind(udp, address, protocol, **kwargs):
        bind(udp, (LOCAL, 0), protocol)

    def local_send(udp, data, address):
        if address[0] != LOCAL:
            raise AssertionError("Non-loopback UDP destination")
        send(udp, data, address)

    stack.enter_context(patch.object(peer_wire.UDP, "__init__", local_bind))
    stack.enter_context(patch.object(peer_wire.UDP, "sendto", local_send))
    stack.enter_context(patch.object(pool_upnp, "mapping", side_effect=AssertionError("UPnP")))
    stack.enter_context(patch.object(pool_bootstrap, "_download", return_value=[]))
    stack.enter_context(patch.object(pool_discovery, "local_seed", lambda s: s[0][0] == LOCAL))
    stack.enter_context(
        patch.object(pool_exchange, "scope", lambda ip: "wan" if ip == LOCAL else "")
    )
    stack.enter_context(patch.object(pool_exchange, "valid_seed", lambda s: s[0][0] == LOCAL))
    helpers = []
    for _ in range(2):
        helper = await peer.assist(
            LOCAL, allow_match=True, allow_relay=False, _operator_key=Ed25519PrivateKey.generate()
        )
        stack.push_async_callback(helper.close)
        helpers.append(helper)

    # Give every client only A. Verify A's signed probe but discard ordinary
    # exchange hints, so the closer B can only be learned via the model DHT.
    tag = int.from_bytes(directory_sync.model_tag(model.digest))
    match, seed = sorted(helpers, key=lambda h: tag ^ int.from_bytes(h.seed[1]))
    seed.federation.configured = (match.seed,)
    match.federation.configured = (seed.seed,)
    probe = pool_exchange.probe

    async def bootstrap(node):
        await probe(node)
        return []

    stack.enter_context(patch.object(pool_exchange, "probe", bootstrap))
    stack.enter_context(patch.object(pool_discovery, "seeds", return_value=[seed.seed]))
    print(f"Seed A {seed.seed[0]}, volunteer B {match.seed[0]}", flush=True)
    return seed, match


def check_roster(app, expected):
    table = app.nodes.table
    rows = [table.item(i, "values") for i in table.get_children()]
    members = sorted(app.share.members, key=lambda n: (n.pin != app.share.own_pin, n.pin))
    if (
        len(rows) != 3
        or {node.pin for node in members} != expected.keys()
        or len({node.port for node in members}) != 3
    ):
        raise RuntimeError("Expected the three contributor identities")
    for node, row in zip(members, rows, strict=True):
        if (
            row[0] != ("本机" if node.pin == app.share.own_pin else node.pin.hex()[:7])
            or (node.gpu, node.budget_bytes) != expected[node.pin]
            or (node.capacity, node.layers) != (12, 36)
            or node.ip != LOCAL
            or not node.port
            or row[1:5] != (LOCAL, str(node.port), node.gpu, hall_ui.size(node.budget_bytes))
            or not row[5].startswith("12/36 ")
        ):
            raise RuntimeError(f"Incorrect roster row {row}")


async def exercise(stack, temporary, model, gpu):
    seed, match = await directories(stack, model)
    root = tk.Tk()
    root.withdraw()
    stack.callback(root.destroy)
    apps = []
    profile = ContextVar("profile")
    clients = {}
    reserve = gpu_lease.reserve
    contribute = hall_share._contribute

    async def sharing(job, *args):
        profile.set(clients[job.events])
        await contribute(job, *args)

    # Keep the device key, peer cache and lease isolated per hall activity.
    keys = {temporary / str(i): Ed25519PrivateKey.generate() for i in range(3)}
    stack.enter_context(patch.object(hall_share, "_contribute", sharing))
    stack.enter_context(patch.object(peer, "device_key", lambda: keys[profile.get()]))
    stack.enter_context(patch.object(gpu_lease, "reserve", lambda: reserve(profile.get() / "gpu")))
    stack.enter_context(
        patch.object(pool_bootstrap, "_cache_path", lambda: profile.get() / "peers")
    )
    stack.enter_context(patch.object(hall_local, "capacity", return_value=12))

    async def wait(condition, timeout=150):
        until = asyncio.get_running_loop().time() + timeout
        while True:
            root.update()
            if condition():
                return
            if asyncio.get_running_loop().time() >= until:
                raise RuntimeError([(a.status.get(), a.share.progress.get()) for a in apps])
            await asyncio.sleep(0.01)

    async def ask(app, question, expected):
        panel = app.share
        panel.prompt.insert(0, f"What is {question}? Give only the number.")
        panel.send_btn.invoke()
        panel.back_btn.invoke()
        if app.page != "global" or not panel.job or not app.nodes.winfo_manager():
            raise RuntimeError("Returning to the lobby interrupted sharing")

        def answer():
            return panel.answer.get("1.0", "end").partition("\n\n")[2].strip()

        await wait(lambda: answer() and all(not a.share.busy for a in apps))
        if answer() != expected:
            raise RuntimeError(f"{question} returned {answer()!r}")
        app.tabs["share"][0].invoke()
        if app.page != "share" or answer() != expected or not panel.chat.winfo_manager():
            raise RuntimeError("The answer was lost while browsing")
        print(f"{question} = {expected}, retained after returning to the lobby", flush=True)

    try:
        for path in keys:
            window = tk.Toplevel(root)
            window.withdraw()
            with patch.object(desktop_settings, "profile_dir", return_value=path / "groups"):
                app = hall_ui.Hall(window, start=False)
            apps.append(app)
            clients[app.events] = path
            app.select(app.catalog.accept(model))
            app.gpu = gpu
            app.share.upnp.set(False)
            app.share.relay.set(False)
            app.navigate("share")
            app.save_btn.invoke()
        await wait(lambda: all(a.share.ready and len(a.share.members or ()) == 3 for a in apps))
        expected = {
            hashlib.sha256(key.public_key().public_bytes_raw()).digest(): app.share.hardware[1]
            for app, key in zip(apps, keys.values(), strict=True)
        }
        sessions = [a.share.job.session for a in apps]
        if len({s.path_id for s in sessions}) != 1 or {s.index for s in sessions} != {0, 1, 2}:
            raise RuntimeError("Expected a single three-client route")
        for app, session in zip(apps, sessions, strict=True):
            check_roster(app, expected)
            if app.share.pool_seed != match.seed or app.share.pool_mode != "peers":
                raise RuntimeError("Expected peer negotiation through DHT volunteer B")
            if any(link.route != "punch" for link in session.links):
                raise RuntimeError("Expected direct QUIC links")
            worker = session.worker
            if (
                worker.side != ("head", "middle", "tail")[session.index]
                or not worker.gpu
                or worker.loaded_layers != 12
                or app.share.loaded != 12
            ):
                raise RuntimeError("Expected three real 12-layer Vulkan workers")
        print(
            "DHT A -> B, peer negotiation, three complete rosters, Vulkan [12, 12, 12]", flush=True
        )
        await ask(apps[0], "17 + 25", "42")
        async with asyncio.timeout(10):
            await seed.close()
            await match.close()
        print("Stopped both bootstrap A and rendezvous B", flush=True)
        await wait(lambda: all(a.share.pool_mode == "direct" and a.share.members for a in apps), 35)
        for app in apps:
            if not app.share.ready or app.share.pool_seed is not None:
                raise RuntimeError("Helper loss interrupted a direct route")
            check_roster(app, expected)
            if app.listing.pool_status.get(model.digest) != (3, 1, 36, 36):
                raise RuntimeError("Incorrect coverage for the surviving route")
        print("Direct mode, three contributors, one idle route covering 36/36 layers", flush=True)
        await ask(apps[1], "15 + 16", "31")
        if [a.share.job.session for a in apps] != sessions:
            raise RuntimeError("The original direct route was replaced")
        for app in apps:
            app.save_btn.invoke()
        await wait(lambda: all(not a.share.job for a in apps), 30)
        if any(s.worker._proc.returncode is None for s in sessions) or any(
            a.share.ready or a.nodes.table.get_children() for a in apps
        ):
            raise RuntimeError("A worker or roster remained active after shutdown")
    finally:
        for app in apps:
            app.close()
        await wait(lambda: not any(a.root.winfo_exists() for a in apps), 30)


async def main():
    if len(sys.argv) > 1:
        path = Path(sys.argv[1]).absolute()
    else:
        models = hall_local.discover(hall_local.model_dir())
        path = next((p for p in models if p.name == "sha256-" + _QWEN_3B), None)
    if not path:
        raise SystemExit("Pass the local Qwen2.5-3B-Instruct Q4_K_M path.")
    model = hall_local.inspect(path)
    if model.digest != _QWEN_3B or model.layers != 36:
        raise SystemExit("Only the checked 3B diagnostic file is supported.")
    gpu = await runtime.probe(desktop_settings.runtime_dir())
    if not gpu or gpu.free_bytes < 3500 << 20:
        raise SystemExit("Free at least 3500 MiB on a Vulkan GPU first.")
    print(f"{gpu.name}, {model.digest}", flush=True)
    async with AsyncExitStack() as stack:
        tmp = stack.enter_context(TemporaryDirectory(prefix="cc-hall-"))
        stack.enter_context(patch.dict(os.environ, LOCALAPPDATA=tmp, CC_TEST_CHAIN_CONFIG=""))
        await exercise(stack, Path(tmp), model, gpu)
    print("PASS: three halls, live route after helper loss, clean shutdown")


if __name__ == "__main__":
    asyncio.run(main())
