"""Hidden desktop tests using only real loopback networking and simulated Vulkan workers."""

import sys
import time

import pytest

from mycellm.cluster import desktop, paired_ui

pytest_plugins = ["tests.cluster.test_paired"]

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Tk on Windows")


@pytest.fixture(scope="module")
def tk_root():
    import tkinter as tk

    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def windows(tk_root, monkeypatch, tmp_path):
    import tkinter as tk

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "profile"))
    opened = []

    def view():
        parent = tk.Toplevel(tk_root)
        parent.withdraw()
        window = paired_ui.open_paired(parent)
        window.window.withdraw()
        opened.append(window)
        return window

    yield view
    for window in opened:
        window.close()
    wait(tk_root, lambda: not any(w.window.winfo_exists() for w in opened))
    for parent in tk_root.winfo_children():
        parent.destroy()


def wait(root, condition, *views):
    until = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < until, [v.status.get() for v in views]
        root.update()
        time.sleep(0.01)


def enabled(button):
    return str(button["state"]) == "normal"


def test_lobby_single_paired_window_closes_live_helper(tk_root, tmp_path, monkeypatch):
    import tkinter as tk

    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "empty"))
    parent = tk.Toplevel(tk_root)
    parent.withdraw()
    lobby = desktop.Lobby(parent)
    lobby.paired_btn.invoke()
    view = paired_ui.open_paired(parent)
    view.window.withdraw()
    assert len([w for w in parent.winfo_children() if isinstance(w, tk.Toplevel)]) == 1
    assert not enabled(view.stop_btn)
    assert not view.lan.get()
    assert not enabled(view.ask_btn)
    view.bind_ip.set("127.0.0.1")
    view.lan.set(True)
    view.limit_pairs.set("0")
    view.assist_btn.invoke()
    assert not enabled(view.stop_btn)
    view.limit_pairs.set("1")
    view.assist_btn.invoke()
    try:
        wait(tk_root, lambda: view.invite.get().startswith("CC-H1."), view)
        assert enabled(view.copy_btn)
    finally:
        lobby.close()
        wait(tk_root, lambda: not parent.winfo_exists())
    assert not view.invite.get()


def test_controls_fit_minimum_size(tk_root, windows):
    view = windows()
    view.window.attributes("-alpha", 0.0)
    width, height = view.window.minsize()
    view.window.geometry(f"{width}x{height}")
    view.window.deiconify()
    tk_root.update()
    for control in (view.assist_btn, view.ask_btn, view.confirm_btn, view.host_btn, view.stop_btn):
        assert control.winfo_height() >= control.winfo_reqheight()
        assert control.winfo_width() >= control.winfo_reqwidth()


def test_quota_releases_workers_but_keeps_last_answer(tk_root, windows, model, workers, monkeypatch):
    from mycellm.cluster import paired

    monkeypatch.setattr(paired, "MAX_JOBS", 1)
    a, b = windows(), windows()
    for view in (a, b):
        view.lan.set(True)
        view.select(model.path)
        wait(tk_root, lambda: enabled(view.host_btn), view)
    a.bind_ip.set("127.0.0.1")
    a.host_btn.invoke()
    wait(tk_root, lambda: a.invite.get().startswith("CC-P1."), a)
    b.invite.set(a.invite.get())
    b.join_btn.invoke()
    wait(tk_root, lambda: enabled(a.confirm_btn) and enabled(b.confirm_btn), a, b)
    for view in (a, b):
        view.code.set(view.fingerprint.get()[-20:])
        view.confirm_btn.invoke()
    wait(tk_root, lambda: enabled(a.share_btn) and enabled(b.share_btn), a, b)
    for view in (a, b):
        view.share_btn.invoke()
    wait(tk_root, lambda: enabled(a.ask_btn) and enabled(b.ask_btn), a, b)
    b.prompt.insert("1.0", "计算 17 加 25")
    b.ask_btn.invoke()
    wait(tk_root, lambda: not enabled(a.stop_btn) and not enabled(b.stop_btn), a, b)
    assert not b.fingerprint.get() and not b.invite.get()
    assert not enabled(b.ask_btn) and not b.prompt.get("1.0", "end").strip()
    assert all(worker.closed.is_set() for worker in workers.values())
    assert b.output.get("1.0", "end").strip() == "42"
    assert not a.output.get("1.0", "end").strip()


def test_closed_loopback_and_explicit_consent(tk_root, windows, model, workers, tmp_path):
    a, b = windows(), windows()
    a.bind_ip.set("127.0.0.1")
    a.select(model.path)
    wait(tk_root, lambda: enabled(a.host_btn), a)
    a.host_btn.invoke()
    assert not enabled(a.stop_btn)
    a.lan.set(True)
    a.host_btn.invoke()
    wait(tk_root, lambda: a.invite.get().startswith("CC-P1."), a)
    invite = a.invite.get()
    assert invite not in a.status.get()
    b.invite.set(invite)
    b.join_btn.invoke()
    wait(tk_root, lambda: enabled(b.join_btn), b)
    assert not b.fingerprint.get()
    b.lan.set(True)
    b.invite.set(invite)
    b.join_btn.invoke()
    wait(tk_root, lambda: enabled(a.confirm_btn) and enabled(b.confirm_btn), a, b)
    assert not a.invite.get() and not b.invite.get()
    assert a.fingerprint.get() == b.fingerprint.get()
    assert len(a.fingerprint.get()) >= 20 and "直连" in a.route.get()
    assert not enabled(b.share_btn)
    for view in (a, b):
        view.code.set(view.fingerprint.get()[-20:])
        view.confirm_btn.invoke()
    wait(tk_root, lambda: enabled(a.share_btn), a, b)
    assert not enabled(b.share_btn)
    bad = tmp_path / "other.gguf"
    bad.write_bytes(model.path.read_bytes()[:-1] + b"X")
    b.select(bad)
    wait(tk_root, lambda: enabled(b.choose_btn), b)
    assert "不符" in b.status.get() and not enabled(b.share_btn)
    b.select(model.path)
    wait(tk_root, lambda: enabled(b.share_btn), b)
    a.share_btn.invoke()
    b.share_btn.invoke()
    wait(tk_root, lambda: enabled(a.ask_btn) and enabled(b.ask_btn), a, b)
    for view in (b, a):
        wait(tk_root, lambda: enabled(view.ask_btn), a, b)
        view.prompt.insert("1.0", "计算 17 加 25")
        view.ask_btn.invoke()
        wait(tk_root, lambda: "42" in view.output.get("1.0", "end"), a, b)
    b.stop_btn.invoke()
    wait(tk_root, lambda: not enabled(a.stop_btn) and not enabled(b.stop_btn), a, b)
    assert not enabled(a.ask_btn) and not enabled(b.ask_btn)
    assert not a.fingerprint.get() and not b.fingerprint.get()
    assert all(worker.closed.is_set() for worker in workers.values())
    assert not a.output.get("1.0", "end").strip() and not b.prompt.get("1.0", "end").strip()
