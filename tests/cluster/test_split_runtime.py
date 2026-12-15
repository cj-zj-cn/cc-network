from contextlib import ExitStack

import pytest

from mycellm.cluster import split_runtime


@pytest.fixture
def worker(tmp_path):
    folder = tmp_path / "split"
    folder.mkdir()
    for name in (
        "cc-split.exe",
        "ggml-vulkan.dll",
        "ggml.dll",
        "ggml-base.dll",
        "libomp.dll",
        "ggml-cpu-x64.dll",
    ):
        (folder / name).write_bytes(name.encode())
    return folder


async def test_split_runtime_pins_worker_and_dll_snapshot(worker):
    expected = split_runtime.digest(worker)
    with ExitStack() as resources:
        exe = await split_runtime.prepare_worker(worker, resources, expected)
        assert exe.name == "cc-split.exe" and exe.parent != worker
        assert exe.is_file()
        assert split_runtime.digest(exe.parent) == expected
        (worker / "ggml-rpc.dll").write_bytes(b"extra")
        assert not (exe.parent / "ggml-rpc.dll").exists()
    assert not exe.parent.exists()


@pytest.mark.parametrize("name", ["cc-split.exe", "ggml-vulkan.dll", "ggml-rpc.dll", "tool.exe"])
async def test_split_runtime_rejects_change_or_injected_backend(worker, name):
    expected = split_runtime.digest(worker)
    (worker / name).write_bytes(b"changed")
    with ExitStack() as resources, pytest.raises(ValueError):
        await split_runtime.prepare_worker(worker, resources, expected)


async def test_split_runtime_packaged_check_never_uses_neighbor_manifest(
    worker, tmp_path, monkeypatch
):
    import sys

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    expected = split_runtime.digest(worker)
    (worker / "cc-split.sha256").write_text(expected)
    with ExitStack() as resources:
        with pytest.raises(ValueError):
            await split_runtime.prepare_worker(worker, resources)
        (tmp_path / "cc-split.sha256").write_text(expected)
        exe = await split_runtime.prepare_worker(worker, resources)
        assert exe.is_file()


def test_split_runtime_incomplete_bundle_rejected(worker):
    (worker / "ggml-vulkan.dll").unlink()
    with pytest.raises(ValueError):
        split_runtime.digest(worker)
