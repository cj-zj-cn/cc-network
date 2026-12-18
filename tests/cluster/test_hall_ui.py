"""Single-window UI tests. No outbound traffic, model downloads or real device needed."""

import gc
import sys
from threading import Event
import time

import pytest

from mycellm.cluster import hall_ui
from mycellm.cluster.gguf import Model
from mycellm.cluster.runtime import GPU

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Tk")


@pytest.fixture(scope="module")
def tk_root():
    import tkinter as tk

    gc.collect()
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()
    gc.collect()


@pytest.fixture
def app(tk_root, tmp_path, monkeypatch):
    import tkinter as tk

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "profile"))
    root = tk.Toplevel(tk_root)
    root.withdraw()
    window = hall_ui.Hall(root, start=False)
    yield window
    window.close()
    gc.collect()


def wait(app, check):
    until = time.monotonic() + 8
    while not check():
        assert time.monotonic() < until, app.status.get()
        app.root.update()
        time.sleep(0.01)


def fake(path, digest="f" * 64):
    return Model(path, digest, "Sample Instruct", "Q4_K_M", 2048, 123, (1024**2,) * 48, 10 << 20)


def test_lobby_is_single_window_and_browsing_requires_no_gpu(app):
    import tkinter as tk

    assert app.page == "global" and app.selected.automatic
    assert not app.gpu and len(app.rows()) >= 4
    app.search.set("32B")
    assert len(app.rows()) == 1 and app.selected.scale == "32B"
    app.search.set("absent")
    assert not app.rows()
    app.search.set("")
    app.use()
    assert app.page == "use" and not app.chat_enabled
    app.navigate("local")
    assert not app.rows()
    assert not any(isinstance(w, tk.Toplevel) for w in app.root.winfo_children())


def test_local_file_changes_budget_without_publishing_anything(app, monkeypatch, tmp_path):
    path = tmp_path / "one.gguf"
    monkeypatch.setattr(hall_ui.hall_local, "inspect", fake)
    app.gpu = GPU("Vulkan0", "GPU", 40 << 20, 60 << 20)
    app.load_file(path)
    wait(app, lambda: app.selected.model is not None)
    assert app.percent.get() == 85 and app.layer_count() == 24
    app.percent.set(100)
    assert app.layer_count() == 30
    app.save_budget()
    assert hall_ui.Preferences.load(app.profile).percent == 100
    app.navigate("local")
    assert len(app.rows()) == 1
    app.navigate("downloads")
    assert app.page == "downloads" and not app.downloading


def test_catalog_explains_lookup_failures_and_real_zero(app):
    digest = app.selected.digest
    assert "查询" in app.pool_info["text"]
    app._finish("pool", True, (app._pool_epoch, ({}, "节点清单读取失败")))
    assert "节点清单读取失败" in app.pool_info["text"]
    app._finish("pool", True, (app._pool_epoch, ({digest: (0, 0, 0, 0)}, "")))
    assert "在线 0" in app.pool_info["text"]
    app.search.set("32B")
    assert "校验" in app.pool_info["text"]
    assert "暂不可查" not in app.pool_info["text"]


def test_startup_scan_queries_new_file_and_ignores_late_results(app, tmp_path, monkeypatch):
    model = fake(tmp_path / "local.gguf")
    calls = []

    async def query(digests, seed):
        calls.append(digests)
        return dict.fromkeys(digests, (1, 0, 6, 48)), ""

    monkeypatch.setattr(hall_ui.public_pool, "browse_hall", query)
    app._pool_refresh = time.monotonic() + 60
    epoch = app._pool_epoch
    app.events.put(("scan", "found", (model, "")))
    app.events.put(("scan", "done", 0))
    wait(app, lambda: model.digest in app.listing.pool_status)
    assert model.digest in calls[-1]
    app._finish("pool", True, (epoch, ({}, "目录未响应")))
    assert app.listing.pool_status[model.digest][0] == 1


def test_download_requires_click_and_inspection_before_ready(app, monkeypatch, tmp_path):
    downloader = hall_ui.hall_download
    model = tmp_path / downloader.MODEL_NAME
    calls = []

    def download(directory, source, progress, cancel):
        calls.append(source)
        progress("模拟传输", 10, 20)
        return model

    monkeypatch.setattr(downloader, "download", download)
    monkeypatch.setattr(downloader, "required_bytes", lambda root: 0)
    monkeypatch.setattr(hall_ui.hall_local, "inspect", lambda p: fake(p, downloader.MODEL_SHA256))
    app.navigate("downloads")
    assert not calls
    app.begin_download()
    wait(app, lambda: not app.downloading)
    assert calls == [None] and app.catalog.first.model.path == model
    assert model in hall_ui.Preferences.load(app.profile).files
    app.navigate("global")
    assert app.catalog.first in app.rows()


@pytest.mark.parametrize(
    "count, expected",
    [(0, "0 B"), (640, "640 B"), (2048, "2.00 KiB"), (3 << 19, "1.50 MiB"), (2 << 30, "2.00 GiB")],
)
def test_download_units_are_readable_at_all_speeds(count, expected):
    assert hall_ui.transfer_size(count) == expected


def test_download_shows_cumulative_size_and_live_speed_only_during_transfer(app, monkeypatch):
    now = 100.0
    resume, verify = Event(), Event()

    def download(directory, source, progress, cancel):
        progress("正在下载", 2 << 30, 8 << 30, 12.5 * (1 << 20))
        assert resume.wait(5)
        progress("正在下载", 3 << 30, 8 << 30, 800 * 1024)
        assert verify.wait(5)
        progress("正在校验第 2 个分片", 1, 4)
        assert cancel.wait(5)
        raise InterruptedError

    monkeypatch.setattr(hall_ui, "monotonic", lambda: now)
    monkeypatch.setattr(hall_ui.hall_download, "download", download)
    monkeypatch.setattr(hall_ui.hall_download, "required_bytes", lambda root: 0)
    app.navigate("downloads")
    app.start_btn.invoke()
    try:
        wait(app, lambda: "25.0%" in app.dl_status.get() or not app.downloading)
        assert "25.0%" in app.dl_status.get() and app.progress["value"] == 25
        assert "2.00 GiB / 8.00 GiB" in app.dl_amount.get()
        assert "12.50 MiB/s" in app.dl_speed.get()
        now += 3
        wait(app, lambda: "0 B/s" in app.dl_speed.get())
        assert "2.00 GiB" in app.dl_amount.get()
        resume.set()
        wait(app, lambda: "800.00 KiB/s" in app.dl_speed.get())
        assert "3.00 GiB / 8.00 GiB" in app.dl_amount.get()
        verify.set()
        wait(app, lambda: "校验" in app.dl_status.get())
        assert not app.dl_speed.get() and not app.dl_amount.get()
    finally:
        resume.set()
        verify.set()
        app.cancel_btn.invoke()
        wait(app, lambda: not app.downloading)
    assert "取消" in app.dl_status.get()


def test_retry_and_cancel_clear_old_transfer_measurements(app, monkeypatch):
    def download(directory, source, progress, cancel):
        progress("换源前", 1 << 20, 8 << 20, 2048)
        progress("换源后", 0, 8 << 20, 0.0)
        assert cancel.wait(5)
        progress("迟到的进度", 1 << 20, 8 << 20, 2048)
        raise InterruptedError

    monkeypatch.setattr(hall_ui.hall_download, "download", download)
    monkeypatch.setattr(hall_ui.hall_download, "required_bytes", lambda root: 0)
    app.navigate("downloads")
    app.begin_download()
    wait(app, lambda: "换源后" in app.dl_status.get() or not app.downloading)
    assert "0 B / 8.00 MiB" in app.dl_amount.get() and "0 B/s" in app.dl_speed.get()
    app.cancel_download()
    assert not app.dl_speed.get() and not app.dl_amount.get()
    wait(app, lambda: not app.downloading)
    assert "取消" in app.dl_status.get() and not app.dl_speed.get()


def test_cancel_and_invalid_file_keep_existing_selection(app, monkeypatch, tmp_path):
    def failure(p):
        raise ValueError("bad file")

    monkeypatch.setattr(hall_ui.hall_local, "inspect", failure)
    app.load_file(tmp_path / "bad.gguf")
    wait(app, lambda: not app.importing)
    assert not app.selected.model
    assert "失败" in app.status.get() or "无效" in app.status.get()

    def cancelled(directory, source, progress, cancel):
        assert cancel.wait(3)
        raise InterruptedError

    monkeypatch.setattr(hall_ui.hall_download, "download", cancelled)
    monkeypatch.setattr(hall_ui.hall_download, "required_bytes", lambda root: 0)
    app.navigate("downloads")
    app.begin_download()
    app.cancel_download()
    wait(app, lambda: not app.downloading)
    assert not app.catalog.first.model and "取消" in app.status.get()


def test_ollama_reassigned_after_scan_cannot_send_to_different_weights(app, monkeypatch, tmp_path):
    from mycellm import cc_windows

    calls = []

    async def ask(tag, prompt, emit):
        calls.append(prompt)

    monkeypatch.setattr(cc_windows, "ask", ask)
    monkeypatch.setattr(app, "probe", lambda: None)
    tag = "sample:latest"
    blob = tmp_path / ("sha256-" + "f" * 64)
    tags = {blob: tag}
    monkeypatch.setattr(hall_ui.hall_local, "ollama_tags", lambda: tags)
    app.select(app.catalog.accept(fake(blob), tag))
    app.use()
    app.enable_chat()
    app.prompt.insert(0, "first")
    app.send()
    wait(app, lambda: not app.running)
    assert calls == ["first"]
    tags.clear()
    tags[tmp_path / ("sha256-" + "e" * 64)] = tag
    app.prompt.insert(0, "second")
    app.send()
    wait(app, lambda: not app.running)
    assert calls == ["first"]


def test_rescan_removes_deleted_ollama_tag_even_when_gguf_copy_remains(app, monkeypatch, tmp_path):
    blob = tmp_path / ("sha256-" + "f" * 64)
    item = app.catalog.accept(fake(blob), "sample:latest")
    monkeypatch.setattr(app, "probe", lambda: None)
    monkeypatch.setattr(hall_ui.hall_local, "ollama_tags", lambda: {})
    monkeypatch.setattr(hall_ui.hall_local, "discover", lambda _: [tmp_path / "copy.gguf"])
    monkeypatch.setattr(hall_ui.hall_local, "inspect", fake)
    app.refresh()
    wait(app, lambda: not app.running)
    assert item.model and not item.tag
    assert item.model.path.name == "copy.gguf"


def test_import_in_background_does_not_clear_open_chat(app, monkeypatch, tmp_path):
    monkeypatch.setattr(hall_ui.hall_local, "inspect", fake)
    item = app.catalog.accept(fake(tmp_path / "a.gguf", "b" * 64), "sample:latest")
    app.select(item)
    app.load_file(tmp_path / "new.gguf")
    app.use()
    app.enable_chat()
    app.prompt.insert(0, "draft")
    wait(app, lambda: not app.importing)
    assert app.selected is item and app.page == "use"
    assert app.prompt.get() == "draft"


def test_startup_verification_prevents_duplicate_14b_download(app, monkeypatch, tmp_path):
    downloader = hall_ui.hall_download
    calls = []
    monkeypatch.setattr(app, "probe", lambda: None)
    monkeypatch.setattr(hall_ui.hall_local, "ollama_tags", lambda: {})
    monkeypatch.setattr(hall_ui.hall_local, "discover", lambda _: [tmp_path / "old.gguf"])
    monkeypatch.setattr(hall_ui.hall_local, "inspect", lambda p: fake(p, downloader.MODEL_SHA256))
    monkeypatch.setattr(downloader, "download", lambda *args: calls.append(True))
    monkeypatch.setattr(downloader, "required_bytes", lambda _: 1)
    app.refresh()
    app.navigate("downloads")
    app.start_btn.invoke()
    wait(app, lambda: not app.running)
    assert app.catalog.first.model and not calls
    assert app.start_btn["state"] == "disabled"
