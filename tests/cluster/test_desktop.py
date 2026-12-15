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
    assert report["ledger"] == [6000000000, 4000000000, 2000000000]
    assert not profile.exists()


@windows
def test_private_lifecycle(tmp_path, monkeypatch):
    import tkinter as tk

    monkeypatch.setenv("CC_PROFILE_DIR", str(tmp_path / "groups"))
    monkeypatch.setenv("CC_RUNTIME_DIR", str(tmp_path / "missing-runtime"))
    root = tk.Tk()
    root.withdraw()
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
        app.disconnect()
        wait(lambda: not app.connected and not app.busy)
        assert len(app.profiles) == 1
        app.resume()
        wait(lambda: app.connected and not app.busy)
        app.disconnect(forget=True)
        wait(lambda: not app.connected and not app.busy)
        assert not app.profiles
    finally:
        app.close()
        wait(lambda: not app.thread.is_alive())
        root.update()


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
