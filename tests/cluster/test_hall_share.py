"""Exercise the actual hall controls, socket lifecycle and dual consent on Windows."""

import asyncio
import gc
import json
import sys
import time
from contextlib import nullcontext
from threading import Event

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import (
    hall_local,
    hall_ui,
    peer,
    pool_bootstrap,
    pool_discovery,
    pool_exchange,
    public_pool,
    runtime,
)
from tests.cluster.test_engine import gguf
from tests.cluster.test_paired import workers  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")


def wait(app, predicate, seconds=9):
    deadline = time.monotonic() + seconds
    while not predicate():
        app.root.update()
        assert time.monotonic() < deadline, app.status.get()
        time.sleep(0.01)


def visible(container):
    for child in container.winfo_children():
        if child.winfo_manager():
            yield child
            yield from visible(child)


@pytest.fixture
def clipboard(monkeypatch):
    import tkinter as tk

    contents = []
    monkeypatch.setattr(tk.Misc, "clipboard_clear", lambda self: contents.clear())
    monkeypatch.setattr(tk.Misc, "clipboard_append", lambda self, text: contents.append(text))
    return contents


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
def windows(root, monkeypatch, tmp_path, clipboard):
    import tkinter as tk
    from mycellm.cluster import hall_share, pool_upnp

    def no_router(**kwargs):
        raise AssertionError("No router access allowed during UI tests")

    async def empty_manifest():
        return []

    async def verify_seed(seed, **kwargs):
        assert seed[0][0] == "127.0.0.1"
        return []

    monkeypatch.setattr(pool_bootstrap, "_download", empty_manifest)
    monkeypatch.setattr(pool_exchange, "probe", verify_seed)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [])
    monkeypatch.setattr(pool_exchange, "scope", lambda ip: "wan" if ip == "127.0.0.1" else "")
    valid_seed = pool_exchange.valid_seed
    monkeypatch.setattr(pool_exchange, "valid_seed", lambda seed: (
        seed[0][0] == "127.0.0.1" or valid_seed(seed)
    ))
    monkeypatch.setattr(peer, "device_key", Ed25519PrivateKey.generate)
    monkeypatch.setattr(public_pool.gpu_lease, "reserve", nullcontext)
    monkeypatch.setattr(pool_discovery, "local_seed", lambda node: node[0][0] == "127.0.0.1")
    monkeypatch.setattr(hall_share, "local_addresses", lambda: [])
    monkeypatch.setattr(pool_upnp, "mapping", no_router)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "profile"))
    monkeypatch.delenv("CC_TEST_CHAIN_CONFIG", raising=False)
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


@pytest.mark.parametrize("offline", [False, True])
def test_empty_seed_list_shows_real_network_state_without_exposing_codes(
    windows,
    monkeypatch,
    offline,
    workers,  # noqa: F811
):
    import tkinter as tk

    downloads = []

    async def download():
        downloads.append(True)
        if offline:
            raise OSError
        return []

    monkeypatch.setattr(pool_bootstrap, "_download", download)
    monkeypatch.setattr(pool_bootstrap, "_GITHUB_RETRY", 0.01)
    monkeypatch.setattr(pool_bootstrap, "_TICK", 0.01)
    app = windows()
    app.navigate("share")
    app.share.upnp.set(False)
    assert not downloads
    assert not any(
        isinstance(w, tk.Button) and "导出" in w["text"] for w in visible(app.share.page)
    )
    app.save_btn.invoke()
    wait(
        app,
        lambda: (len(downloads) >= 2 and "GitHub" in app.share.progress.get()) or not app.share.job,
    )
    assert app.share.job and len(downloads) >= 2
    progress = app.share.progress.get()
    assert "GitHub" in progress and "重试" in progress
    assert ("无法读取" if offline else "为空") in progress
    assert app.network.get() == "发现中"
    assert not app.share.ready and not workers
    assert app.share.prompt not in app.share.page.pack_slaves()
    assert app.share.send_btn["state"] == "disabled"

    assert not any(isinstance(w, tk.Entry) for w in visible(app.share.page))
    app.save_btn.invoke()
    wait(app, lambda: not app.share.job)
    assert app.network.get() == "未共享"


@pytest.fixture
def network(windows, monkeypatch):
    helper = windows(loaded=False)
    helper.navigate("share")

    async def start(*, allow_relay):
        return await peer.assist("127.0.0.1", allow_relay=allow_relay, allow_match=True)

    monkeypatch.setattr(helper.share, "start_node", start)
    helper.share.upnp.set(False)
    helper.share.node_btn.invoke()
    wait(helper, lambda: helper.share.seed)
    yield helper


def contribute(app, helper, monkeypatch):
    seed = helper.share.seed

    async def download():
        return [seed]

    monkeypatch.setattr(pool_bootstrap, "_download", download)
    app.share.upnp.set(False)
    app.save_btn.invoke()
    assert app.save_btn["text"] == "停止共享"


def test_browse_during_share_keeps_model_chat_and_live_nodes(
    windows, network, monkeypatch, workers,  # noqa: F811
):
    a, b = windows(), windows()
    active = a.selected
    contribute(a, network, monkeypatch)
    job = a.share.job
    wait(a, lambda: a.network.get() == "已加入" or not a.share.job)
    assert job is a.share.job
    a.tabs["global"][0].invoke()
    assert a.page == "global"
    assert a.nodes.winfo_manager()
    assert a.slider["state"] == "disabled"
    assert a.tabs["downloads"][0]["state"] == "disabled"
    a.search.set("32B")
    assert a.selected.scale == "32B" and a.share.model == active.model
    a.search.set("no such model")
    assert a.side.winfo_manager()
    a.tabs["local"][0].invoke()
    assert a.page == "local"
    contribute(b, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    wait(a, lambda: len(a.nodes.table.get_children()) == 2)
    table = a.nodes.table
    rows = [table.item(i, "values") for i in table.get_children()]
    assert rows[0][0] == "本机"
    assert all(row[1] == "127.0.0.1" and int(row[2]) > 0 and row[3] == "test" for row in rows)
    # Both devices can hold 2 layers. Their active route uses just 1 layer each.
    assert all("0.80" in row[4] and "2/2" in row[5] for row in rows), rows
    assert a.share.loaded == 1
    assert a.listing.pool_status[active.digest][0] == 2
    a._finish("pool", True, (a._pool_epoch, ({active.digest: (0, 0, 0, 0)}, "")))
    assert a.listing.pool_status[active.digest][0] == 2
    assert a.page == "local"
    a.tabs["share"][0].invoke()
    assert a.page == "share" and a.share.job is job and a.share.chat.winfo_manager()
    a.share.prompt.insert(0, "17 + 25")
    a.share.send_btn.invoke()
    a.share.back_btn.invoke()
    assert a.page == "global" and a.share.job is job
    wait(a, lambda: "42" in a.share.answer.get("1.0", "end"))
    a.select(a.catalog.first)
    a.tabs["share"][0].invoke()
    assert a.selected.digest == active.digest and "42" in a.share.answer.get("1.0", "end")
    a.share.back_btn.invoke()
    a.select(a.catalog.first)
    b.save_btn.invoke()
    wait(a, lambda: len(table.get_children()) == 1)
    assert a.share.job is job
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job)
    assert a.page == "global" and not table.get_children() and not a.nodes.winfo_manager()
    assert a.save_btn["text"] == "开始共享" and a.slider["state"] == "normal"


def test_return_while_still_discovering_never_claims_online(windows, workers):  # noqa: F811
    app = windows()
    app.share.upnp.set(False)
    app.save_btn.invoke()
    wait(app, lambda: "清单为空" in app.share.progress.get())
    app.share.back_btn.invoke()
    assert app.share.job and app.page == "global"
    assert "清单为空" in app.pool_info["text"]
    assert "待登记" in app.nodes.note["text"]
    assert app.selected.digest not in app.listing.pool_status
    app.tabs["share"][0].invoke()
    assert app.share.pending.winfo_manager() and "清单为空" in app.share.progress.get()
    app.save_btn.invoke()
    wait(app, lambda: not app.share.job)


def test_directory_loss_removes_peer_details_and_disables_chat(
    windows, network, monkeypatch, workers,  # noqa: F811
):
    a, b = windows(), windows()
    for app in (a, b):
        app.navigate("share")
        app.share.legacy_btn.invoke()
        assert app.share.legacy.get()
        contribute(app, network, monkeypatch)
        assert app.share.legacy_btn["state"] == "disabled"
    a.share.back_btn.invoke()
    wait(a, lambda: a.share.ready and len(a.nodes.table.get_children()) == 2)
    assert a.share.pool_mode == "legacy" and "旧版目录" in a.nodes.note["text"]
    network.share.node_btn.invoke()
    wait(a, lambda: not network.share.node and not a.share.ready and not a.share.pool_seed)
    assert a.network.get() == "重连中"
    assert not a.share.pool_mode and "旧版目录" not in a.nodes.note["text"]
    assert len(a.nodes.table.get_children()) == 1
    assert a.share.model.digest not in a.listing.pool_status
    assert a.share.send_btn["state"] == "disabled"
    assert a.share.job
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job)
    assert a.share.legacy_btn["state"] == "normal"


def test_negotiated_route_keeps_chat_and_only_its_nodes_after_directory_loss(
    windows, network, monkeypatch, workers,  # noqa: F811
):
    a, b = windows(), windows()
    for app in (a, b):
        assert not app.share.legacy.get()
        contribute(app, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    assert a.share.pool_mode == "peers"
    assert "节点协商" in a.share.mode_note.get() and "DHT" in a.nodes.note["text"]
    job = a.share.job
    digest = a.share.model.digest
    a.share.back_btn.invoke()
    a.share.handle("offline", "请检查 UDP 47681")
    network.share.node_btn.invoke()
    wait(a, lambda: a.share.pool_mode == b.share.pool_mode == "direct")
    assert a.share.job is job and a.share.ready and not a.share.pool_seed
    assert a.network.get() == "共享中" and "47681" in a.share.node_message.get()
    assert "仅当前直连路径" in a.nodes.note["text"]
    assert "上次登记" in a.list_hint["text"] and "直连" in a.list_hint["text"]
    assert len(a.nodes.table.get_children()) == 2
    assert a.listing.pool_status[digest] == (2, 1, 2, 2)

    availability = []
    update = a.update_pool_status

    def observe(model, status):
        update(model, status)
        if model == digest and status:
            availability.append(a.listing.pool_status[model][1])

    monkeypatch.setattr(a, "update_pool_status", observe)
    a.tabs["share"][0].invoke()
    assert "直连" in a.share.mode_note.get() and a.share.send_btn["state"] == "normal"
    a.share.prompt.insert(0, "17 + 25")
    a.share.send_btn.invoke()
    wait(a, lambda: "42" in a.share.answer.get("1.0", "end") and not a.share.busy)
    assert 0 in availability and availability[-1] == 1
    a.share.back_btn.invoke()
    assert "上次登记" in a.list_hint["text"]
    b.save_btn.invoke()
    wait(a, lambda: not a.share.ready and not a.share.pool_mode)
    assert not a.share.members and digest not in a.listing.pool_status
    assert "上次登记" not in a.list_hint["text"]
    assert not a.share.mode_note.get() and a.share.send_btn["state"] == "disabled"


def test_test_chain_uses_legacy_directory_without_manual_selection(
    windows, monkeypatch, workers,  # noqa: F811
):
    seen = []

    async def register(*args):
        seen.append(args[-1])

    monkeypatch.setenv("CC_TEST_CHAIN_CONFIG", "local-test.json")
    monkeypatch.setattr(public_pool, "contribute", register)
    app = windows()
    app.share.upnp.set(False)
    app.save_btn.invoke()
    wait(app, lambda: not app.share.job)
    assert seen == [False]


def test_rejected_enrollment_shows_failure_while_retrying(
    windows, network, monkeypatch, workers,  # noqa: F811
):
    async def reject(*args):
        raise ConnectionError

    monkeypatch.setattr(public_pool, "_enroll", reject)
    a = windows()
    contribute(a, network, monkeypatch)
    a.share.back_btn.invoke()
    wait(a, lambda: "登记失败" in a.pool_info["text"])
    assert a.share.job and not a.share.members and not a.share.pool_seed
    assert "重试" in a.share.progress.get()


def test_one_click_hall_to_hall_ask_and_revoke(windows, network, monkeypatch, workers):  # noqa: F811
    a, b = windows(), windows()
    monkeypatch.setattr(pool_bootstrap, "_GITHUB_RETRY", 0.05)
    a.share.upnp.set(False)
    a.save_btn.invoke()
    assert hall_ui.Preferences.load(a.profile).percent == 80
    wait(a, lambda: "清单为空" in a.share.progress.get() or not a.share.job)
    assert a.share.job and not workers and not a.share.ready
    contribute(b, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    assert set(workers) == {"head", "tail"}
    a.share.handle("discovery", ("GitHub 首批节点清单为空，将自动重试。", 0))
    assert "试算通过" in a.share.progress.get() and a.network.get() == "共享中"
    for app in (a, b):
        assert app.share.loaded == 1
        assert app.share.send_btn["state"] == "normal"
        app.share.prompt.insert(0, "17 + 25")
        app.share.send_btn.invoke()
        wait(app, lambda: "42" in app.share.answer.get("1.0", "end"))
        wait(app, lambda: not a.share.busy and not b.share.busy)
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.ready)
    wait(b, lambda: b.listing.pool_status.get(b.selected.digest, (0,))[0] == 1)
    assert b.share.job and b.network.get() == "已加入"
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
    from mycellm.cluster import public_inference

    monkeypatch.setattr(public_inference, "MAX_JOBS", 1)
    a, b = windows(), windows()
    for app in (a, b):
        contribute(app, network, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    a.share.prompt.insert(0, "17 + 25")
    a.share.send_btn.invoke()
    wait(a, lambda: not a.share.ready and not b.share.ready
         and all(worker.closed.is_set() for worker in workers.values()))
    assert all(worker.closed.is_set() for worker in workers.values())
    assert "42" in a.share.answer.get("1.0", "end") and a.share.chat.winfo_manager()
    assert "42" not in b.share.answer.get("1.0", "end")
    assert a.share.send_btn["state"] == "disabled"


def test_close_cancels_matching(windows, network, monkeypatch, workers):  # noqa: F811
    app = windows()
    contribute(app, network, monkeypatch)
    wait(app, lambda: app.network.get() == "已加入")
    assert "等待" in app.share.progress.get()
    wait(app, lambda: len(network.share.helper.directory.devices) == 1)
    app.close()
    wait(app, lambda: not app.root.winfo_exists())
    assert not app.share.job and not workers
    wait(network, lambda: not network.share.helper.directory.devices)


def test_different_model_never_matches(windows, network, monkeypatch, workers):  # noqa: F811
    from dataclasses import replace

    a, b = windows(), windows()
    b.selected.model = replace(b.selected.model, digest="b" * 64)
    for app in (a, b):
        contribute(app, network, monkeypatch)
    wait(a, lambda: len(network.share.helper.directory.devices) == 2)
    assert not a.share.ready and not b.share.ready and not workers
    a.save_btn.invoke()
    b.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.job)
    wait(a, lambda: not network.share.helper.directory.devices)


def test_volunteer_and_one_peer_can_share(windows, network, monkeypatch, workers):  # noqa: F811
    a, b = network, windows()
    a.select(b.selected)
    a.gpu = b.gpu
    a.percent.set(80)
    assert a.share.legacy_btn["state"] == "normal"
    for app in (a, b):
        contribute(app, network, monkeypatch)
    assert a.share.legacy_btn["state"] == "disabled"
    wait(a, lambda: a.share.ready and b.share.ready)
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.ready)
    assert a.share.node and all(w.closed.is_set() for w in workers.values())
    assert a.share.legacy_btn["state"] == "normal"


def test_stopping_volunteer_ends_pending_match(windows, network, workers):  # noqa: F811
    app, peer = network, windows()
    app.select(peer.selected)
    app.gpu = peer.gpu
    app.percent.set(80)
    app.save_btn.invoke()
    wait(app, lambda: len(app.share.helper.directory.devices) == 1 and app.network.get() == "已加入")
    assert "等待" in app.share.progress.get()
    app.node_stop.invoke()
    wait(app, lambda: not app.share.node and not app.share.job)
    assert app.network.get() == "未共享" and not workers


@pytest.mark.parametrize("standalone", [False, True])
def test_discovery_crash_clears_verified_state_and_recovers(
    windows,
    monkeypatch,
    standalone,
    workers,  # noqa: F811
):
    from types import SimpleNamespace
    from mycellm.cluster import hall_share, pool_node

    own = (("127.0.0.2", 47681), b"a" * 32)
    remote = (("127.0.0.1", 47681), b"b" * 32)
    fail, closed = Event(), Event()

    async def close():
        closed.set()

    async def serve(*args, **kwargs):
        return SimpleNamespace(seed=own, local_seed=own, exchange=None, close=close)

    async def probe(seed):
        if fail.is_set():
            fail.clear()
            raise RuntimeError("private error details")
        return []

    async def register(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(hall_share, "local_addresses", lambda: ["8.8.8.8"])
    monkeypatch.setattr(pool_node, "serve", serve)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [remote])
    monkeypatch.setattr(public_pool, "contribute", register)
    monkeypatch.setattr(pool_exchange, "probe", probe)
    monkeypatch.setattr(pool_bootstrap, "_REFRESH", 0.05)
    monkeypatch.setattr(pool_bootstrap, "_TICK", 0.02)
    app = windows()
    app.navigate("share")
    if standalone:
        app.share.node_btn.invoke()
        wait(app, lambda: app.share.seed)
    app.save_btn.invoke()
    wait(app, lambda: "已验证" in app.share.progress.get())
    fail.set()
    wait(app, lambda: "重试" in app.share.progress.get(), 2)
    assert app.network.get() == "发现中" and "private" not in app.share.progress.get()
    if standalone:
        assert "重试" in app.share.volunteer_status.get() and not app.share.discovery.snapshot()
    wait(app, lambda: "已验证" in app.share.progress.get())
    assert app.network.get() == "匹配中" and not workers and not closed.is_set()
    app.close()
    wait(app, lambda: not app.root.winfo_exists())
    assert closed.is_set()


def test_upnp_defaults_on_but_waits_for_click_and_releases_before_close(
    windows, monkeypatch, clipboard
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from mycellm.cluster import peer_wire, pool_node, pool_upnp

    events = []

    async def close():
        events.append("closed")

    async def download():
        events.append("query")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("cancelled")

    async def serve(bind, advertised, *, allow_relay):
        assert (bind, advertised, allow_relay) == ("192.168.0.1", "8.8.8.8", True)
        events.append("bound")
        return SimpleNamespace(
            local_seed=((bind, 47681), b"s" * 32),
            seed=((advertised, 47681), b"s" * 32),
            exchange=None,
            close=close,
        )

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
    monkeypatch.setattr(pool_bootstrap, "_download", download)
    monkeypatch.setattr(pool_exchange, "scope", peer_wire.scope)
    app = windows(loaded=False)
    app.navigate("share")
    assert app.share.upnp.get() and not events
    app.share.node_btn.invoke()
    wait(app, lambda: app.share.seed and "query" in events or not app.share.node)
    assert app.share.seed and events == ["bound", "mapped", "query"]
    assert not clipboard and app.share.copy_btn.winfo_manager()
    app.share.copy_btn.invoke()
    assert len(clipboard) == 1 and json.loads(clipboard[0]) == {
        "ip": "8.8.8.8",
        "port": 47681,
        "sha256": "73" * 32,
    }
    app.share.node_btn.invoke()
    assert not app.share.copy_btn.winfo_manager()
    wait(app, lambda: not app.share.node)
    assert events == ["bound", "mapped", "query", "cancelled", "released", "closed"]


def test_mapped_local_contributor_needs_relay_consent(windows, monkeypatch):
    monkeypatch.setattr(pool_discovery, "local_seed", lambda node: True)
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
        return SimpleNamespace(
            local_seed=(("192.168.0.1", 47681), b"s" * 32),
            seed=(("8.8.8.8", 47681), b"s" * 32),
            exchange=None,
            close=close,
        )

    @asynccontextmanager
    async def mapping(*, prepare):
        await prepare("192.168.0.1", "8.8.8.8")
        try:
            yield object()
        finally:
            raise pool_upnp.CleanupError("无法确认已删除映射，请检查路由器的 UDP 47681")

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


def test_auto_node_lives_only_while_sharing(windows, monkeypatch, workers):  # noqa: F811
    from contextlib import asynccontextmanager
    from mycellm.cluster import pool_node, pool_upnp

    events = []
    async def serve(bind, public, *, allow_relay):
        return await peer.assist("127.0.0.1", allow_relay=allow_relay, allow_match=True)

    @asynccontextmanager
    async def mapping(*, prepare):
        events.append("prepared")
        await prepare("192.168.0.1", "8.8.8.8")
        try:
            yield object()
        finally:
            events.append("released")

    monkeypatch.setattr(pool_upnp, "mapping", mapping)
    monkeypatch.setattr(pool_node, "serve", serve)
    a, b = windows(), windows()
    assert a.share.upnp.get() and not events
    a.save_btn.invoke()
    wait(
        a,
        lambda: (
            a.share.helper
            and len(a.share.helper.directory.devices) == 1
            and a.network.get() == "已加入"
        ),
    )
    assert "等待" in a.share.progress.get()
    assert not a.share.copy_btn.winfo_manager()
    assert a.public_btn["state"] == "disabled"
    assert events == ["prepared"]
    contribute(b, a, monkeypatch)
    wait(a, lambda: a.share.ready and b.share.ready)
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.ready)
    assert events == ["prepared", "released"]
    assert not a.share.node and not a.share.helper and not a.share.seed
    assert a.public_btn["state"] == "normal"
    assert not hall_ui.Preferences.load(b.profile).upnp


def test_upnp_failure_still_joins_through_published_node(windows, network, monkeypatch, workers):  # noqa: F811
    from contextlib import asynccontextmanager
    from mycellm.cluster import pool_upnp

    @asynccontextmanager
    async def fail(*, prepare):
        raise pool_upnp.MappingError("未找到 UPnP 网关")
        yield

    monkeypatch.setattr(pool_upnp, "mapping", fail)
    a, b = windows(), windows()
    contribute(b, network, monkeypatch)
    a.share.upnp.set(True)
    a.save_btn.invoke()
    wait(a, lambda: a.share.ready and b.share.ready)
    assert "未找到 UPnP 网关" in a.share.node_message.get()
    assert "主动" in a.share.node_message.get() and not a.share.helper
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job and not b.share.ready)


def test_upnp_diagnosis_without_seed_or_manual_start(windows, monkeypatch, workers):  # noqa: F811
    from contextlib import asynccontextmanager
    from mycellm.cluster import pool_upnp

    @asynccontextmanager
    async def fail(*, prepare):
        raise pool_upnp.MappingError("路由器只支持永久映射")
        yield

    monkeypatch.setattr(pool_upnp, "mapping", fail)
    a = windows()
    a.save_btn.invoke()
    wait(a, lambda: "清单为空" in a.share.progress.get() or not a.share.job)
    assert a.share.job and "永久映射" in a.share.node_message.get()
    assert "主动" in a.share.node_message.get()
    assert not a.share.ready and not workers
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job)
    a.share.node_btn.invoke()
    wait(a, lambda: not a.share.node)
    assert "永久映射" in a.share.volunteer_status.get()
    assert "开始共享" in a.share.volunteer_status.get()
    assert not a.share.helper and not a.share.copy_btn.winfo_manager()


def test_failed_volunteer_cleanup_does_not_suggest_retrying(windows, monkeypatch):
    from contextlib import asynccontextmanager
    from mycellm.cluster import pool_upnp

    @asynccontextmanager
    async def fail(*, prepare):
        raise pool_upnp.CleanupError("无法确认清理结果，请检查原路由器上的 UDP 47681 映射。")
        yield

    monkeypatch.setattr(pool_upnp, "mapping", fail)
    app = windows(loaded=False)
    app.navigate("share")
    app.share.node_btn.invoke()
    wait(app, lambda: not app.share.node)
    note = app.share.volunteer_status.get()
    assert "清理" in note and "47681" in note and "开始共享" not in note


@pytest.mark.parametrize("case", ["mapped", "ipv6", "no_relay", "failed", "cleanup"])
async def test_public_ipv6_does_not_hide_shared_ipv4_router(monkeypatch, case):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from mycellm.cluster import hall_share, pool_node, pool_upnp

    # The ordinary peer list deliberately excludes shared-space addresses.
    monkeypatch.setattr(hall_share, "local_addresses", lambda: ["2606:4700::1"])

    @asynccontextmanager
    async def mapping(*, prepare):
        assert case != "no_relay"
        if case == "ipv6":
            raise pool_upnp.MappingError("没有适合 UPnP 的 IPv4 网关")
        await prepare("100.64.7.8", "1.1.1.1")
        if case == "failed":
            raise pool_upnp.MappingError("路由器只支持永久映射")
        if case == "cleanup":
            raise pool_upnp.CleanupError("无法确认清理结果")
        yield lease

    helper = SimpleNamespace(close=AsyncMock())
    direct = SimpleNamespace(close=AsyncMock())
    lease = object()
    start = AsyncMock(return_value=direct)
    serve = AsyncMock(return_value=helper)
    monkeypatch.setattr(pool_node, "serve", serve)
    monkeypatch.setattr(pool_upnp, "mapping", mapping)
    relay = case != "no_relay"
    if case == "cleanup":
        with pytest.raises(pool_upnp.CleanupError):
            async with hall_share._service(start, True, relay, sharing=True):
                pytest.fail("uncertain cleanup must not switch to a different listener")
        start.assert_not_awaited()
        helper.close.assert_awaited_once()
        return
    async with hall_share._service(start, True, relay, sharing=True) as (node, mapped):
        assert node is (helper if case == "mapped" else direct)
        assert mapped is (lease if case == "mapped" else None)
        if case == "failed":
            helper.close.assert_awaited_once()
    if case == "mapped":
        start.assert_not_awaited()
        serve.assert_awaited_once_with("100.64.7.8", "1.1.1.1", allow_relay=True)
        helper.close.assert_awaited_once()
    else:
        start.assert_awaited_once_with(allow_relay=relay)
        direct.close.assert_awaited_once()
        if case != "failed":
            serve.assert_not_awaited()


def test_direct_ipv4_skips_router(windows, monkeypatch):
    from mycellm.cluster import hall_share, pool_node

    monkeypatch.setattr(hall_share, "local_addresses", lambda: ["8.8.8.8"])
    async def serve(ip, *, allow_relay):
        assert ip == "8.8.8.8"
        return await peer.assist("127.0.0.1", allow_relay=allow_relay, allow_match=True)

    monkeypatch.setattr(pool_node, "serve", serve)
    a = windows(loaded=False)
    a.navigate("share")
    a.share.node_btn.invoke()
    wait(a, lambda: a.share.seed or not a.share.node)
    assert a.share.seed and "公网" in a.share.volunteer_status.get()


def test_volunteer_reports_ipv6_after_failed_ipv4_mapping(windows, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from mycellm.cluster import hall_share, pool_node, pool_upnp

    @asynccontextmanager
    async def unavailable(*, prepare):
        raise pool_upnp.MappingError("SSDP 未发现服务")
        yield

    ip = "2606:4700::1"
    seed = ((ip, 47681), b"a" * 32)
    node = SimpleNamespace(local_seed=seed, seed=seed, close=AsyncMock(), exchange=None)
    monkeypatch.setattr(hall_share, "local_addresses", lambda: [ip])
    monkeypatch.setattr(pool_upnp, "mapping", unavailable)
    monkeypatch.setattr(pool_node, "serve", AsyncMock(return_value=node))
    app = windows(loaded=False)
    app.navigate("share")
    app.share.node_btn.invoke()
    wait(app, lambda: app.share.seed or not app.share.node)
    message = app.share.volunteer_status.get()
    assert "公网 IPv6" in message and "外网可达性待验证" in message
    assert "映射已验证" not in message


def test_cancel_with_uncertain_cleanup_never_restarts_matching(windows, monkeypatch, workers):  # noqa: F811
    from contextlib import asynccontextmanager
    from mycellm.cluster import pool_upnp

    entered, matched = Event(), Event()

    @asynccontextmanager
    async def mapping(*, prepare):
        entered.set()
        try:
            await asyncio.Event().wait()
            yield
        finally:
            raise pool_upnp.CleanupError("清理 UDP 47681 失败")

    async def find(*args):
        matched.set()
        raise AssertionError

    monkeypatch.setattr(public_pool, "contribute", find)
    monkeypatch.setattr(pool_upnp, "mapping", mapping)
    a = windows()
    a.save_btn.invoke()
    wait(a, entered.is_set)
    a.save_btn.invoke()
    wait(a, lambda: not a.share.job)
    assert "清理 UDP" in a.share.detail.get()
    assert not matched.is_set()


def test_failed_renewal_stops_pending_discovery_and_keeps_cleanup_warning(
    windows,
    monkeypatch,
    workers,  # noqa: F811
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from mycellm.cluster import hall_share, pool_node, pool_upnp

    events = []
    seed = (("127.0.0.1", 47681), b"s" * 32)

    async def close():
        events.append("closed")

    async def serve(*args, **kwargs):
        return SimpleNamespace(local_seed=seed, seed=seed, exchange=None, close=close)

    async def query():
        try:
            await asyncio.Event().wait()
        finally:
            events.append("query cancelled")

    async def register(*args):
        try:
            await asyncio.Event().wait()
        finally:
            events.append("registration cancelled")

    async def renew():
        raise pool_upnp.MappingError("续租失败")

    @asynccontextmanager
    async def mapping(*, prepare):
        await prepare("192.168.0.1", "8.8.8.8")
        try:
            yield SimpleNamespace(renew=renew)
        finally:
            events.append("release")
            raise pool_upnp.CleanupError("请检查原路由器的 UDP 47681 规则")

    monkeypatch.setattr(pool_upnp, "mapping", mapping)
    monkeypatch.setattr(pool_node, "serve", serve)
    monkeypatch.setattr(pool_bootstrap, "_download", query)
    monkeypatch.setattr(public_pool, "contribute", register)
    monkeypatch.setattr(hall_share, "_RENEW_INTERVAL", 0.05)
    app = windows()
    app.save_btn.invoke()
    wait(app, lambda: not app.share.job)
    assert "47681" in app.share.detail.get()
    assert events == ["registration cancelled", "query cancelled", "release", "closed"]
    assert not workers and not app.share.helper


@pytest.mark.parametrize("cleanup_failure", [False, True])
async def test_renewal_failure_preserves_independent_link(monkeypatch, cleanup_failure):
    from types import SimpleNamespace
    from contextlib import AsyncExitStack
    from mycellm.cluster import hall_share, pool_upnp

    closed = asyncio.Event()
    notices = []

    async def renew():
        raise pool_upnp.MappingError("续租失败")

    async def session():
        await asyncio.wait_for(closed.wait(), 2)
        notices.append("finished")

    def release():
        closed.set()
        if cleanup_failure:
            raise pool_upnp.CleanupError("请检查 UDP 47681")

    monkeypatch.setattr(hall_share, "_RENEW_INTERVAL", 0.01)
    job = SimpleNamespace(session=object(), emit=lambda kind, value: notices.append((kind, value)))
    async with AsyncExitStack() as stack:
        stack.callback(release)
        await hall_share._supervise(SimpleNamespace(renew=renew), session(), job, stack)
    message = "请检查 UDP 47681" if cleanup_failure else "续租失败"
    assert notices == [("offline", message), "finished"]


async def test_stop_during_failed_renewal_always_cancels_link(monkeypatch):
    from types import SimpleNamespace
    from contextlib import AsyncExitStack
    from mycellm.cluster import hall_share, pool_upnp

    renewing, stopped = asyncio.Event(), asyncio.Event()

    async def renew():
        renewing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise pool_upnp.MappingError("续租失败") from None

    async def session():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(hall_share, "_RENEW_INTERVAL", 0.01)
    job = SimpleNamespace(emit=lambda *_: None)
    async with AsyncExitStack() as stack:
        task = asyncio.create_task(
            hall_share._supervise(SimpleNamespace(renew=renew), session(), job, stack)
        )
        await asyncio.wait_for(renewing.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 0.5)
        assert stopped.is_set()
