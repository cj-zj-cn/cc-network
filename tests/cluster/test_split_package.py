"""The public peer runtime receives only pinned GGML plugins and our worker."""

import hashlib
import runpy
from pathlib import Path

import pytest

from mycellm.cluster import runtime, split_runtime

build = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/build_windows.py"))


def test_source_launcher_checks_and_installs_quic():
    launcher = (Path(__file__).resolve().parents[2] / "Start-CC.cmd").read_text()
    assert any("import " in line and "aioquic" in line for line in launcher.splitlines())
    assert any("pip install" in line and "aioquic" in line for line in launcher.splitlines())


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    trusted = dist / "runtime"
    trusted.mkdir(parents=True)
    manifest = hashlib.sha256()
    names = [
        "ggml.dll",
        "ggml-base.dll",
        "ggml-vulkan.dll",
        "ggml-cpu-x64.dll",
        "libomp.dll",
        "ggml-rpc.dll",
        "llama-server.exe",
    ]
    for name in sorted(names):
        (trusted / name).write_bytes(name.encode())
        manifest.update(name.encode() + hashlib.sha256(name.encode()).digest())
    monkeypatch.setattr(runtime, "_BINARIES", manifest.hexdigest())
    (trusted / "LICENSE-LLVM-OpenMP").write_text("runtime license")
    worker = tmp_path / "cc-split.exe"
    worker.write_bytes(b"local build")
    (tmp_path / "ggml-cpu-stale.dll").write_bytes(b"stale")
    return dist, worker


def test_bundle_worker_uses_pinned_dll_subset_and_includes_licenses(bundle):
    dist, worker = bundle
    manifest = build["bundle_split"](worker, dist)
    target = dist / "split"
    assert manifest.read_text().strip() == split_runtime.digest(target)
    assert (target / worker.name).read_bytes() == b"local build"
    assert (target / "ggml-cpu-x64.dll").read_bytes() == b"ggml-cpu-x64.dll"
    assert (target / "LICENSE-LLVM-OpenMP").is_file()
    assert (target / "llama-b13304-LICENSE.txt").is_file()
    assert not (target / "ggml-cpu-stale.dll").exists()
    assert not (target / "ggml-rpc.dll").exists()
    assert not (target / "llama-server.exe").exists()


def test_bundle_worker_refuses_extra_plugin_or_modified_dll(bundle):
    dist, worker = bundle
    out = dist / "split"
    out.mkdir()
    (out / "ggml-cpu-rogue.dll").write_bytes(b"unknown")
    with pytest.raises(ValueError):
        build["bundle_split"](worker, dist)
    (out / "ggml-cpu-rogue.dll").unlink()
    (dist / "runtime" / "ggml-vulkan.dll").write_bytes(b"unexpected")
    with pytest.raises(ValueError):
        build["bundle_split"](worker, dist)
