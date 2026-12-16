"""Private lobby creation on controlled local networks, with a hidden Windows dialog."""

import gc
import sys

import pytest

from mycellm.cluster import desktop

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Tk on Windows")


@pytest.fixture(scope="module")
def tk_root():
    import tkinter as tk

    # Release Tk cycles on the main thread between desktop test modules.
    gc.collect()
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()
    gc.collect()


@pytest.fixture
def open_dialog(tk_root, monkeypatch):
    monkeypatch.setattr(desktop.simpledialog, "_place_window", lambda *args: None)
    for method in ("wait_visibility", "grab_set", "wait_window"):
        monkeypatch.setattr(desktop.CreateDialog, method, lambda *args: None)
    return lambda addresses: desktop.CreateDialog(tk_root, addresses)


def test_creation_defaults_to_private_ipv4_without_typing(open_dialog):
    dialog = open_dialog(["8.8.8.8", "fd00::2", "192.168.1.82"])
    assert str(dialog.box["state"]) == "readonly"
    assert "192.168.1.82" in dialog.box.get()
    assert all("8.8.8.8" not in item and "fd00:" not in item for item in dialog.box["values"])
    dialog.ok()
    assert dialog.result == "192.168.1.82"


def test_can_switch_to_another_detected_network(open_dialog):
    dialog = open_dialog(["192.168.1.82", "10.0.0.3"])
    dialog.box.current(1)
    dialog.ok()
    assert dialog.result == "10.0.0.3"


def test_no_private_ipv4_requires_explicit_self_test(open_dialog):
    dialog = open_dialog(["8.8.8.8", "fd00::2"])
    assert dialog.confirm["state"] == "disabled"
    dialog.ok()  # Enter must not bypass the disabled button.
    assert dialog.result is None
    dialog.box.current(1)
    dialog.box.event_generate("<<ComboboxSelected>>")
    dialog.confirm.invoke()
    assert dialog.result == "127.0.0.1"
