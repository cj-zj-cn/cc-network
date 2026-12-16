"""Exercise the actual hall controls, socket lifecycle and dual consent on Windows."""

import gc
import sys
import time

import pytest

from mycellm.cluster import hall_local, hall_ui, runtime
from tests.cluster.test_engine import gguf
from tests.cluster.test_paired import workers  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")


def wait(app, predicate, seconds=9):
    deadline = time.monotonic() + seconds
    while not predicate():
        app.root.update()
        assert time.monotonic() < deadline, app.status.get()
        time.sleep(0.01)


@pytest.fixture(scope="module")
def root():
    import tkinter as tk

    gc.collect()
    main = tk.Tk()
    main.withdraw()
    yield main
    main.destroy()
    gc.collect()


@pytest.fixture
def windows(root, monkeypatch, tmp_path):
    import tkinter as tk

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "profile"))
    path = tmp_path / "sample.gguf"
    path.write_bytes(gguf())
    model = hall_local.inspect(path)
    apps = []

    def create(*, loaded=True):
        window = tk.Toplevel(root)
        window.withdraw()
        app = hall_ui.Hall(window, start=False)
        apps.append(app)
        if loaded:
            app.select(app.catalog.accept(model))
            app.gpu = runtime.GPU("Vulkan0", "test", 1 << 30, 1 << 30)
            app.percent.set(80)
        return app

    yield create
    for app in apps:
        if app.root.winfo_exists():
            app.close()
    until = time.monotonic() + 6
    while any(a.root.winfo_exists() for a in apps):
        root.update()
        assert time.monotonic() < until
        time.sleep(0.01)
    gc.collect()


def test_start_redirects_to_model_then_checks_budget_before_listening(windows):
    app = windows(loaded=False)
    assert app.save_btn["text"] == "开始共享"
    app.save_btn.invoke()
    assert app.page == "downloads" and not app.downloading and not app.share.job
    small = windows()
    small.percent.set(1)
    small.save_btn.invoke()
    assert not small.share.job and "显存" in small.status.get()


def test_empty_seed_list_shows_real_network_state_without_exposing_codes(
    windows,
    monkeypatch,
    workers,  # noqa: F811
):
    import tkinter as tk
    from mycellm.cluster import pool_discovery

    monkeypatch.setattr(pool_discovery, "seeds", lambda: [])
    app = windows()
    app.save_btn.invoke()
    wait(app, lambda: not app.share.job)
    assert "发现节点" in app.status.get()
    assert not app.share.ready and not workers
    assert app.share.prompt not in app.share.page.pack_slaves()
    assert app.share.send_btn["state"] == "disabled"

    def visible(container):
        for child in container.winfo_children():
            if child.winfo_manager():
                yield child
                yield from visible(child)

    assert not any(isinstance(w, tk.Entry) for w in visible(app.share.page))


@pytest.fixture
def network(windows, monkeypatch):
    from mycellm.cluster import pool_node

    helper = windows(loaded=False)
    helper.navigate("share")

    async def start(*, allow_relay):
        return await pool_node.serve("127.0.0.1:47681", allow_relay=allow_relay)

    monkeypatch.setattr(helper.share, "start_node", start)
    helper.share.node_btn.invoke()
    wait(helper, lambda: helper.share.seed)
    yield helper


def contribute(app, helper, monkeypatch):
    # Only the test fixture supplies local endpoints. Production manifests are WAN-only.
    from mycellm.cluster import pool_discovery

    monkeypatch.setattr(pool_discovery, "seeds", lambda: [helper.share.seed])
    monkeypatch.setattr(pool_discovery, "local_seed", lambda node: node == helper.share.seed)
    app.save_btn.invoke()
    assert app.save_btn["text"] == "停止共享"


def test_one_click_hall_to_hall_ask_and_revoke(windows, network, monkeypatch, workers):  # noqa: F811
    a, b = windows(), windows()
    contribute(a, network, monkeypatch)
    assert hall_ui.Preferences.load(a.profile).percent == 80
    wait(a, lambda: "等待" in a.share.progress.get())
    assert not workers and not a.share.ready
    contribute(b, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    assert set(workers) == {"head", "tail"}
    for app in (a, b):
        assert app.share.loaded == 1
        assert app.share.send_btn["state"] == "normal"
        app.share.prompt.insert(0, "17 + 25")
        app.share.send_btn.invoke()
        wait(app, lambda: "42" in app.share.answer.get("1.0", "end"))
        wait(app, lambda: not a.share.busy and not b.share.busy)
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.job)
    assert not a.share.ready and not b.share.ready
    assert all(worker.closed.is_set() for worker in workers.values())
    assert a.save_btn["text"] == "开始共享"
    assert "CC-" not in a.profile.read_text(encoding="utf8")
    assert network.share.seed
    network.navigate("global")
    assert network.node_stop.winfo_manager()
    network.node_stop.invoke()
    wait(a, lambda: not network.share.node)
    assert not network.node_stop.winfo_manager()


def test_quota_keeps_last_local_answer_and_releases_workers(windows, network, monkeypatch, workers):  # noqa: F811
    from mycellm.cluster import paired

    monkeypatch.setattr(paired, "MAX_JOBS", 1)
    a, b = windows(), windows()
    for app in (a, b):
        contribute(app, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    a.share.prompt.insert(0, "17 + 25")
    a.share.send_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.job)
    assert all(worker.closed.is_set() for worker in workers.values())
    assert "42" in a.share.answer.get("1.0", "end") and a.share.chat.winfo_manager()
    assert "42" not in b.share.answer.get("1.0", "end")
    assert a.share.send_btn["state"] == "disabled"


def test_close_cancels_matching(windows, network, monkeypatch, workers):  # noqa: F811
    app = windows()
    contribute(app, network, monkeypatch)
    wait(app, lambda: "等待" in app.share.progress.get())
    app.close()
    wait(app, lambda: not app.root.winfo_exists())
    assert not app.share.job and not workers


def test_different_model_never_matches(windows, network, monkeypatch, workers):  # noqa: F811
    from dataclasses import replace

    a, b = windows(), windows()
    b.selected.model = replace(b.selected.model, digest="b" * 64)
    for app in (a, b):
        contribute(app, network, monkeypatch)
    wait(a, lambda: network.share.helper.pair_count == 2)
    assert not a.share.ready and not b.share.ready and not workers
    a.save_btn.invoke()
    b.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.job)
    wait(a, lambda: network.share.helper.pair_count == 0)


def test_volunteer_and_one_peer_can_share(windows, network, monkeypatch, workers):  # noqa: F811
    a, b = network, windows()
    a.select(b.selected)
    a.gpu = b.gpu
    a.percent.set(80)
    for app in (a, b):
        contribute(app, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.job)
    assert a.share.node and all(w.closed.is_set() for w in workers.values())


def test_upnp_is_opt_in_bound_first_and_released_before_socket_close(windows, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from mycellm.cluster import pool_node, pool_upnp

    events = []

    async def close():
        events.append("closed")

    async def serve(bind, advertised, *, allow_relay):
        assert (bind, advertised, allow_relay) == ("192.168.0.1", "8.8.8.8", True)
        events.append("bound")
        return SimpleNamespace(local_seed=(("192.168.0.1", 47681), b"s" * 32), close=close)

    @asynccontextmanager
    async def mapping(*, prepare):
        await prepare("192.168.0.1", "8.8.8.8")
        events.append("mapped")
        try:
            yield object()
        finally:
            events.append("released")

    monkeypatch.setattr(pool_upnp, "mapping", mapping)
    monkeypatch.setattr(pool_node, "serve", serve)
    app = windows(loaded=False)
    app.navigate("share")
    assert not app.share.upnp.get() and not events
    app.share.upnp.set(True)
    app.share.node_btn.invoke()
    wait(app, lambda: app.share.seed or not app.share.node)
    assert app.share.seed and events == ["bound", "mapped"]
    app.share.node_btn.invoke()
    wait(app, lambda: not app.share.node)
    assert events == ["bound", "mapped", "released", "closed"]


def test_mapped_local_contributor_needs_relay_consent(windows):
    app = windows()
    app.navigate("share")
    app.share.seed = (("192.168.0.1", 47681), b"s" * 32)
    app.share.relay.set(False)
    app.save_btn.invoke()
    assert app.share.job is None and "中继" in app.status.get()


def test_mapping_cleanup_error_reaches_operator(windows, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from mycellm.cluster import pool_node, pool_upnp

    async def close():
        pass

    async def serve(*args, **kwargs):
        return SimpleNamespace(local_seed=(("192.168.0.1", 47681), b"s" * 32), close=close)

    @asynccontextmanager
    async def mapping(*, prepare):
        await prepare("192.168.0.1", "8.8.8.8")
        try:
            yield object()
        finally:
            raise RuntimeError("无法确认已删除映射，请检查路由器的 UDP 47681")

    monkeypatch.setattr(pool_upnp, "mapping", mapping)
    monkeypatch.setattr(pool_node, "serve", serve)
    app = windows(loaded=False)
    app.navigate("share")
    app.share.upnp.set(True)
    app.share.node_btn.invoke()
    wait(app, lambda: app.share.seed)
    app.share.node_btn.invoke()
    wait(app, lambda: not app.share.node)
    assert "47681" in app.share.volunteer_status.get()
