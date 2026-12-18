"""Desktop boundaries. Only the Windows suite needs a real (hidden) window."""

import json
import subprocess
import sys
import time

import pytest

from mycellm.cluster import desktop, desktop_settings as settings
from mycellm.cluster.session import Answer, Entry, Key, Route


def test_lobby():
    key = Key("a" * 64, "Q4_K_M", 2048, 10)
    path = Route(key, ("host", "peer"), (4, 6), 1)
    entry = Entry(
        key,
        "小模型",
        1 << 30,
        123,
        23,
        1,
        (8, 9),
        (1,) * 8 + (0, 0),
        2,
        4,
        (),
        (path,),
        (path,),
        0,
        0,
    )
    summary = desktop.summary(entry)
    assert "还缺" in summary and "2 层" in summary and "预计 1 层" in summary
    assert "空闲 0" in summary and "就绪 1" in summary
    assert "host 1–4" in desktop.route_text(path)
    assert "peer 5–10" in desktop.route_text(path)


def test_no_location():
    region = settings.location_result(b"")
    assert region is None
    assert settings.location_result(b"22.726,114.032") is None
    assert settings.location_result(b"-12,134\r\n") == (-12, 134)
    assert settings.location_result(b"91,114") is None


def test_show_local_only(tmp_path):
    model = tmp_path / "blob 1"
    model.write_bytes(b"bad")
    assert settings.local_from("local", {"modelfile": f'FROM "{model}"'}) == model
    for row in [
        {"modelfile": "FROM //host/share/gguf"},
        {"modelfile": "FROM model:latest"},
        {"remote_model": "remote", "modelfile": f"FROM {model}"},
        {"modelfile": f"FROM {model}\nFROM other"},
    ]:
        with pytest.raises(ValueError):
            settings.local_from("local", row)
    with pytest.raises(ValueError):
        settings.read_model(model)


def test_partial_output():
    result = desktop.answer_status(Answer("order", "partial"))
    assert "不完整" in result and "完成" not in result
    assert "首字" in desktop.answer_status(Answer("order", "done", True, 10, 2, 0.75, 3))


windows = pytest.mark.skipif(sys.platform != "win32", reason="Tk on Windows")


@windows
def test_frozen_check(tmp_path, monkeypatch):
    profile = tmp_path / "groups"
    monkeypatch.setenv("CC_PROFILE_DIR", str(profile))
    target = tmp_path / "check.json"
    subprocess.run(
        [sys.executable, "-m", "mycellm.cc_windows", "--check", target], check=True, timeout=20
    )
    report = json.loads(target.read_text(encoding="utf8"))
    assert report["window"] == "ok"
    assert report["lobby"] == "ok"
    assert report["hall"] == "ok"
    assert report["ledger"] == [6000000000, 4000000000, 2000000000]
    assert report["pool_ledger"] == {
        "held": 6_000_000_000,
        "paid": 3_000_000_000,
        "refund": 3_000_000_000,
        "payouts": {"first": 500_000_000, "middle": 1_000_000_000, "last": 1_500_000_000},
        "failed_refund": 6_000_000_000,
    }
    assert not profile.exists()


@pytest.fixture(scope="module")
def tk_root():
    # Keep a single Tcl interpreter for this process, as the real desktop does.
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def hidden_window(tk_root):
    import tkinter as tk

    window = tk.Toplevel(tk_root)
    window.withdraw()
    yield window
    if window.winfo_exists():
        window.destroy()


@windows
def test_private_lifecycle(tmp_path, monkeypatch, hidden_window):
    import tkinter as tk

    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "groups"))
    monkeypatch.setenv("CC_RUNTIME_DIR", str(tmp_path / "missing-runtime"))
    root = hidden_window
    app = desktop.Lobby(root)

    def wait(condition):
        until = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < until, app.status.get()
            root.update()
            time.sleep(0.01)

    try:
        assert not app.connected and not app.profiles
        app.create("8.8.8.8")
        wait(lambda: not app.busy)
        assert not app.connected and not app.profiles
        app.create("127.0.0.1")
        wait(lambda: app.connected and not app.busy)
        assert len(app.profiles) == 1
        assert app.share["state"] == "disabled"
        root.update_idletasks()
        assert app.online.winfo_reqheight() <= app.sidebar.winfo_height()
        key = Key("a" * 64, "Q4", 2048, 2)
        app._table([Entry(key, "demo", 1024, 512, 256, 0, (1,), (1, 0), 1, 1, (), (), (), 0, 0)])
        app.show_details()
        app.show_details()
        details = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        assert len(details) == 2
        for win in details:
            win.withdraw()
        app.disconnect()
        wait(lambda: not app.connected and not app.busy)
        assert not any(w.winfo_exists() for w in details)
        assert len(app.profiles) == 1
        app.resume()
        wait(lambda: app.connected and not app.busy)
        app.disconnect(forget=True)
        wait(lambda: not app.connected and not app.busy)
        assert not app.profiles
    finally:
        app.close()
        wait(lambda: not root.winfo_exists())
        assert not app.thread.is_alive()


def test_bundle_rejects_unverified_runtime(tmp_path):
    from scripts.build_windows import bundle_runtime

    archive = tmp_path / "runtime.zip"
    archive.write_bytes(b"bad")
    with pytest.raises(ValueError, match="SHA-256"):
        bundle_runtime(archive, tmp_path / "dist")
    assert not (tmp_path / "dist").exists()


def test_projection_not_double_counted():
    key = Key("a" * 64, "Q4", 2048, 10)
    entry = Entry(key, "demo", 1 << 30, 123, 23, 2, (8, 9), (1,) * 10, 1, 2, (), (), (), 0, 0)
    summary = desktop.summary(entry, pledged=1)
    assert "加入后" not in summary
    assert "预计上限 2 层" in summary and "已登记 1 层" in summary


async def test_location_can_clear_active_pledge(tmp_path):
    from mycellm.cluster.session import Session

    session = Session(tmp_path, tmp_path)
    session.set_region((22, 114))
    session.key = Key("a" * 64, "Q4", 2048, 10)
    await desktop.locate(session, "不使用位置")
    assert session.region is None
    assert session.key is None


@windows
def test_disconnect_while_confirming_exit_keeps_both_profiles(tmp_path, monkeypatch, hidden_window):

    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path))
    monkeypatch.setenv("CC_RUNTIME_DIR", str(tmp_path / "no-runtime"))
    root = hidden_window
    app = desktop.Lobby(root)

    def settle():
        until = time.monotonic() + 10
        while app.busy:
            assert time.monotonic() < until, app.status.get()
            root.update()
            time.sleep(0.01)

    try:
        for _ in range(2):
            app.create("127.0.0.1")
            settle()
            assert app.connected
            app.disconnect()
            settle()
        first, second = list(app.profiles)
        app.groups.current(1)
        app.resume()
        settle()
        assert app.session.profile == second
        name = app.groups.get()
        confirmations = []

        def lost(title, message, **kwargs):
            confirmations.append(message)
            app.disconnect(lost=True)
            settle()
            return True

        monkeypatch.setattr(desktop.messagebox, "askyesno", lost)
        app.forget()
        settle()
        assert (first / "membership.json").exists() and (second / "membership.json").exists()
        assert name in confirmations[0]

        def changed_selection(*args, **kwargs):
            app.groups.current(1)
            return True

        app.groups.current(0)
        monkeypatch.setattr(desktop.messagebox, "askyesno", changed_selection)
        app.forget()
        settle()
        assert len(app.profiles) == 2
        monkeypatch.setattr(desktop.messagebox, "askyesno", lambda *args, **kwargs: True)
        app.forget()
        settle()
        assert list(app.profiles) == [first]
    finally:
        app.close()
        root.wait_window()
        assert not app.thread.is_alive()


def test_share_memory_estimate_uses_chosen_limit(tmp_path):
    from mycellm.cluster.engine import Model

    host = Model(
        tmp_path / "test",
        "a" * 64,
        "demo",
        "Q4",
        2048,
        6 << 30,
        (1 << 30, 2 << 30, 1 << 30, 2 << 30),
        512 << 20,
    )
    # Use the same maximum per-layer cost as Model.capacity.
    host_estimate = desktop.share_estimate(host, 1)
    assert (
        "2.5 GiB" in host_estimate and "仅计本机" in host_estimate and "还缺 3 层" in host_estimate
    )
    key = Key("a" * 64, "Q4", 2048, 4)
    peer = Entry(
        key, "demo", 6 << 30, 512 << 20, 2 << 30, 3, (2, 3), (1, 1, 0, 0), 1, 1, (), (), (), 0, 0
    )
    estimate = desktop.share_estimate(peer, 2)
    assert "4.5 GiB" in estimate and "还缺 0 层" in estimate


def test_request_route_description():
    data = dict(
        order="0123456789",
        path=dict(devices=["host", "worker"], counts=[2, 3]),
        estimate=dict(rtt_ms=25),
        seconds=4.125,
        reason="speed",
    )
    text = desktop.selection_text(data)
    assert "预计耗时最短" in text and "4.12 秒" in text and "25 ms" in text
    assert "worker 3–5" in text


@windows
def test_share_dialog_validates_before_confirmation(monkeypatch, hidden_window):

    key = Key("a" * 64, "Q4", 2048, 4)
    peer = Entry(
        key, "demo", 6 << 30, 512 << 20, 2 << 30, 3, (2, 3), (1, 1, 0, 0), 1, 1, (), (), (), 0, 0
    )
    root = hidden_window
    # Keep the real dialog withdrawn and drive the Enter handler without a modal wait.
    monkeypatch.setattr(desktop.simpledialog, "_place_window", lambda *args: None)
    for method in ("wait_visibility", "grab_set", "wait_window"):
        monkeypatch.setattr(desktop.ShareDialog, method, lambda *args: None)
    dialog = desktop.ShareDialog(root, peer, 3)
    root.update_idletasks()
    assert dialog.winfo_reqheight() < 640
    assert "6.5 GiB" in dialog.preview.get()
    for invalid in ("", "-2", "0", "4", "2.5", "x"):
        dialog.limit.set(invalid)
        dialog.ok()
        assert dialog.result is None and dialog.confirm["state"] == "disabled"
    dialog.limit.set("2")
    assert "4.5 GiB" in dialog.preview.get()
    dialog.ok()
    assert dialog.result == 2
