"""The public peer runtime receives only pinned GGML plugins and our worker."""

import hashlib
import runpy
import subprocess
import sys
import zipfile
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


@pytest.fixture
def package(tmp_path, bundle, monkeypatch):
    dist, worker = bundle
    archive = tmp_path / "runtime.zip"
    with zipfile.ZipFile(archive, "w") as package:
        for file in (dist / "runtime").iterdir():
            package.write(file, file.name)
    monkeypatch.setattr(runtime, "RUNTIME_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest())
    root = tmp_path / "checkout"
    root.mkdir()
    for name in ("LICENSE", "NOTICE", "WINDOWS.md", "UPnP-NOTICE.txt", "llama-b13304-LICENSE.txt"):
        (root / name).write_text(name)
    monkeypatch.setitem(build["main"].__globals__, "ROOT", root)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "path", sys.path.copy())

    def freeze(args, *, cwd, check):
        output = cwd / "dist"
        output.mkdir(exist_ok=True)
        (output / "CC-Network.exe").write_bytes(b"desktop")

    monkeypatch.setattr(subprocess, "run", freeze)

    def run(mode):
        args = ["build_windows.py"]
        if mode != "desktop":
            args.extend(["--runtime-zip", str(archive)])
        if mode == "split":
            args.extend(["--split-worker", str(worker)])
        monkeypatch.setattr(sys, "argv", args)
        build["main"]()
        return root / "dist"

    return run


@pytest.mark.parametrize(
    "mode,extra",
    [
        ("desktop", "Models/private.gguf"),
        ("desktop", "runtime/old.dll"),
        ("runtime", "split/old.exe"),
        ("runtime", "runtime/profile.json"),
        ("split", "split/device.dpapi"),
        ("split", "keys.txt"),
    ],
)
def test_repeat_build_refuses_unrelated_files_without_removing_them(package, mode, extra):
    dist = package(mode)
    assert (dist / "UPnP-NOTICE.txt").read_text() == "UPnP-NOTICE.txt"
    package(mode)
    path = dist / extra
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"private")
    with pytest.raises(ValueError, match="clean"):
        package(mode)
    assert path.read_bytes() == b"private"


def test_build_does_not_overwrite_user_file_linked_into_dist(package, tmp_path):
    dist = package("desktop")
    private = tmp_path / "personal.txt"
    private.write_text("private")
    (dist / "NOTICE").unlink()
    (dist / "NOTICE").hardlink_to(private)
    with pytest.raises(ValueError, match="clean"):
        package("desktop")
    assert private.read_text() == "private"
