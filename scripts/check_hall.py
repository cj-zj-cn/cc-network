"""Local Windows acceptance test. Two halls use a single GPU and QUIC over loopback."""

import asyncio
import gc
import os
import sys
import time
import tkinter as tk
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mycellm.cluster import (
    desktop_settings,
    hall_local,
    hall_share,
    hall_ui,
    peer,
    pool_bootstrap,
    pool_discovery,
    pool_exchange,
    pool_upnp,
    runtime,
)
from mycellm.cluster.hall_catalog import _QWEN_3B


def exercise(root, model, gpu, route):
    apps = []

    def create():
        window = tk.Toplevel(root)
        window.withdraw()
        app = hall_ui.Hall(window, start=False)
        app.share.upnp.set(False)  # This diagnostic must never touch a real router.
        apps.append(app)
        app.select(app.catalog.accept(model))
        app.gpu = gpu
        app.percent.set(85)
        app.navigate("share")
        return app

    def wait(check, timeout=90):
        until = time.monotonic() + timeout
        last = None
        while not check():
            progress = [a.share.progress.get() for a in apps]
            if progress != last:
                print(progress, flush=True)
                last = progress
            if time.monotonic() > until:
                raise RuntimeError([(app.status.get(), app.share.detail.get()) for app in apps])
            root.update()
            time.sleep(0.01)

    a, b = create(), create()
    try:
        # The first computer volunteers as a discovery node and also shares.
        a.share.node_btn.invoke()
        wait(lambda: a.share.seed, 10)
        with patch.object(pool_bootstrap, "_download", return_value=[a.share.seed]):
            a.save_btn.invoke()
            b.save_btn.invoke()
            wait(lambda: a.share.ready and b.share.ready)
        for app in (a, b):
            if app.share.route.split("   ")[0] != hall_share._ROUTES[route]:
                raise RuntimeError("wrong route")
        counts = [app.share.loaded for app in (a, b)]
        if min(counts) <= 0 or sum(counts) != model.layers:
            raise RuntimeError("partial model")
        print(f"{route} Vulkan layers {counts}", flush=True)
        for app, question, expected in ((a, "17 + 25", "42"), (b, "15 + 16", "31")):
            started = time.monotonic()
            app.share.prompt.insert(0, f"Return only the number {question}.")
            app.share.send_btn.invoke()
            wait(lambda: app.share.answer.get("1.0", "end").split()[-1:] == [expected])
            wait(lambda: not a.share.busy and not b.share.busy)
            print(f"{question} = {expected}, {time.monotonic() - started:.2f} s", flush=True)
        a.share.prompt.insert(0, "List the numbers from 1 to 200.")
        a.share.send_btn.invoke()
        wait(lambda: a.share.busy and b.share.busy)
        b.save_btn.invoke()
        wait(lambda: not a.share.job and not b.share.job, 20)
        if a.share.ready or b.share.ready or a.share.answer.get("1.0", "end").strip():
            raise RuntimeError("interrupted answer or stale state")
        print(f"PASS {route}: both directions and mid-request stop", flush=True)
    finally:
        for app in apps:
            app.close()
        wait(lambda: not any(app.root.winfo_exists() for app in apps), 30)


def main():
    path = next(
        (p for p in hall_local.discover(hall_local.model_dir()) if p.name == "sha256-" + _QWEN_3B),
        None,
    )
    if len(sys.argv) > 1:
        path = Path(sys.argv[1]).absolute()
    if not path:
        raise SystemExit("Pass the local Qwen2.5-3B-Instruct Q4_K_M path.")
    model = hall_local.inspect(path)
    if model.digest != _QWEN_3B:
        raise SystemExit("Only the checked 3B diagnostic file is supported.")
    gpu = asyncio.run(runtime.probe(desktop_settings.runtime_dir()))
    if not gpu or gpu.free_bytes < 3500 << 20:
        raise SystemExit("Free at least 3500 MiB on a Vulkan GPU first.")
    root = tk.Tk()
    root.withdraw()
    try:
        with TemporaryDirectory() as tmp, ExitStack() as sandbox:
            sandbox.enter_context(
                patch.dict(os.environ, LOCALAPPDATA=tmp, CC_PROFILE_DIR=str(Path(tmp) / "profile"))
            )
            sandbox.enter_context(
                patch.object(hall_share, "local_addresses", return_value=["127.0.0.1"])
            )
            sandbox.enter_context(
                patch.object(hall_share, "pick_address", return_value="127.0.0.1")
            )
            sandbox.enter_context(
                patch.object(pool_discovery, "local_seed", lambda n: n[0][0] == "127.0.0.1")
            )
            sandbox.enter_context(patch.object(pool_discovery, "seeds", return_value=[]))
            sandbox.enter_context(patch.object(pool_bootstrap, "_download", return_value=[]))
            sandbox.enter_context(
                patch.object(pool_exchange, "scope", lambda ip: "wan" if ip == "127.0.0.1" else "")
            )
            sandbox.enter_context(
                patch.object(pool_upnp, "mapping", side_effect=AssertionError("UPnP disabled"))
            )
            for route in ("punch", "relay"):
                if route == "relay":
                    sandbox.enter_context(
                        patch.object(peer._Endpoint, "_send_direct", lambda *_: None)
                    )
                exercise(root, model, gpu, route)
                gc.collect()
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
