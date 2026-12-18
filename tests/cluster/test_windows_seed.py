"""A freshly extracted Windows release can discover a seed without GitHub DNS."""

from pathlib import Path
import runpy
import subprocess
import sys

import pytest

from mycellm.cluster import pool_discovery


ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def release(tmp_path, monkeypatch):
    main = runpy.run_path(str(ROOT / "scripts/build_windows.py"))["main"]
    dist = tmp_path / "release"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", ["build_windows.py", "--dist-dir", str(dist)])

    def freeze(args, *, cwd, check):
        (dist / "CC-Network.exe").write_bytes(b"desktop")

    monkeypatch.setattr(subprocess, "run", freeze)
    return main, dist


def test_release_includes_published_seeds_readable_by_frozen_client(release, monkeypatch):
    build, dist = release
    build()
    build()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(dist / "CC-Network.exe"))
    assert pool_discovery.seeds()
    assert (dist / "cc-nodes.json").read_bytes() == (ROOT / "discovery/seeds-v1.json").read_bytes()


@pytest.mark.parametrize("data", [
    b'{"version":1,"nodes":[]}',
    b'{"version":1,"nodes":[{"ip":"127.0.0.1","port":47681,"sha256":"' + b"a" * 64 + b'"}]}',
    b'{"version":1,"nodes":[{"ip":"1.1.1.1","port":47682,"sha256":"' + b"a" * 64 + b'"}]}',
])
def test_build_rejects_unusable_seed_before_freezing(release, tmp_path, monkeypatch, data):
    build, dist = release
    source = tmp_path / "seeds-v1.json"
    source.write_bytes(data)
    monkeypatch.setitem(build.__globals__, "SEED_SOURCE", source)
    with pytest.raises(ValueError):
        build()
    assert not (dist / "CC-Network.exe").exists()
    assert not (dist / "cc-nodes.json").exists()


def test_rebuild_refuses_to_overwrite_custom_manifest(release):
    build, dist = release
    build()
    manifest = dist / "cc-nodes.json"
    assert manifest.is_file()
    custom = b'{"version":1,"nodes":[{"ip":"1.1.1.1","port":47681,"sha256":"' + b"b" * 64 + b'"}]}'
    manifest.write_bytes(custom)
    with pytest.raises(ValueError, match="clean"):
        build()
    assert manifest.read_bytes() == custom
