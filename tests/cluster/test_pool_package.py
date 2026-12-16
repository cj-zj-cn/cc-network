"""Public client exports are local, bounded and independent of the operator profile."""

import hashlib
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from mycellm.cluster import pool_discovery, pool_package, runtime, split_runtime

SEED = (("1.1.1.1", 47681), bytes(range(32)))
DOCS = ("LICENSE", "NOTICE", "WINDOWS.md", "UPnP-NOTICE.txt")
THIRD_PARTY = ("LICENSE-LLVM-OpenMP", "llama-b13304-LICENSE.txt")
LIBS = ("ggml.dll", "ggml-base.dll", "ggml-vulkan.dll", "ggml-cpu-x64.dll", "libomp.dll")


@pytest.fixture
def kit(monkeypatch, tmp_path):
    root = tmp_path / "CC Network"
    frozen = tmp_path / "_MEI0001"
    frozen.mkdir()
    (root / "runtime").mkdir(parents=True)
    (root / "split").mkdir()
    for name in ("CC-Network.exe", *DOCS):
        (root / name).write_bytes(name.encode())
    for folder, program in (("runtime", "llama-server.exe"), ("split", "cc-split.exe")):
        for name in (program, *LIBS, *THIRD_PARTY):
            (root / folder / name).write_bytes(name.encode())
    trusted = hashlib.sha256()
    for name in sorted((*LIBS, "llama-server.exe")):
        trusted.update(name.encode() + hashlib.sha256(name.encode()).digest())
    monkeypatch.setattr(runtime, "_BINARIES", trusted.hexdigest())
    digest = split_runtime.digest(root / "split")
    for directory in (root / "split", frozen):
        (directory / "cc-split.sha256").write_text(digest, encoding="ascii")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(frozen), raising=False)
    monkeypatch.setattr(sys, "executable", str(root / "CC-Network.exe"))
    return root, tmp_path / "共享客户端.zip"


def test_public_kit_contains_only_verified_program_and_new_public_seed(kit):
    root, target = kit
    for name in (
        "operator.dpapi",
        "device.key",
        "Models/private.gguf",
        "settings/hall.json",
        "unrelated.exe",
        "runtime/private.log",
        "split/secrets.txt",
    ):
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"personal")
    pool_package.build(target, SEED)
    expected = {
        "CC-Network.exe",
        *DOCS,
        *(f"runtime/{n}" for n in (*LIBS, *THIRD_PARTY, "llama-server.exe")),
        *(f"split/{n}" for n in (*LIBS, *THIRD_PARTY, "cc-split.exe", "cc-split.sha256")),
    }
    with zipfile.ZipFile(target) as archive:
        assert sorted(archive.namelist()) == sorted([*expected, "cc-nodes.json"])
        for name in expected:
            assert archive.read(name) == (root / name).read_bytes()
        assert json.loads(archive.read("cc-nodes.json")) == {
            "version": 1,
            "nodes": [{"ip": "1.1.1.1", "port": 47681, "sha256": SEED[1].hex()}],
        }
    assert not (root / "cc-nodes.json").exists()


def existing(root, entries):
    path = root / "cc-nodes.json"
    nodes = [{"ip": ip, "port": port, "sha256": pin.hex()} for (ip, port), pin in entries]
    path.write_text(json.dumps({"version": 1, "nodes": nodes}), encoding="utf-8")
    return path


def exported(target):
    # Read the new file through the same validation as a receiving client.
    path = target.with_name("published.json")
    with zipfile.ZipFile(target) as archive:
        assert archive.namelist().count("cc-nodes.json") == 1
        path.write_bytes(archive.read("cc-nodes.json"))
    return pool_discovery.seeds(path)


def test_reexport_preserves_order_and_adds_new_volunteer_last(kit):
    root, target = kit
    first = (("8.8.8.8", 47681), b"a" * 32)
    duplicate = (("8.8.4.4", 47682), first[1])
    second = (("2606:4700:4700::1111", 47683), b"b" * 32)
    path = existing(root, [first, duplicate, second])
    original = path.read_bytes()
    pool_package.build(target, SEED)
    assert exported(target) == [first, second, SEED]
    assert path.read_bytes() == original


def test_reexport_refreshes_own_address_in_place_at_limit(kit):
    root, target = kit
    sources = [(("8.8.8.8", 47000 + i), bytes([i]) * 32) for i in range(16)]
    sources[3] = (("8.8.4.4", 54321), SEED[1])
    existing(root, sources)
    pool_package.build(target, SEED)
    assert exported(target) == [*sources[:3], SEED, *sources[4:]]


def test_reexport_never_evicts_a_public_node_to_make_room(kit):
    root, target = kit
    existing(root, [(("8.8.8.8", 47000 + i), bytes([i]) * 32) for i in range(16)])
    with pytest.raises(ValueError, match="16"):
        pool_package.build(target, SEED)
    assert not target.exists()


@pytest.mark.parametrize("bad", [b"personal", b'{"version":1,"nodes":[],"key":"private"}'])
def test_reexport_refuses_invalid_or_private_seed_files(kit, bad):
    root, target = kit
    path = root / "cc-nodes.json"
    path.write_bytes(bad)
    with pytest.raises(ValueError):
        pool_package.build(target, SEED)
    assert not target.exists()
    assert path.read_bytes() == bad


def test_public_manifest_uses_canonical_ipv6():
    data = pool_package.manifest((("2606:4700:4700:0:0:0:0:1111", 65535), SEED[1]))
    assert json.loads(data.decode()) == {
        "version": 1,
        "nodes": [{"ip": "2606:4700:4700::1111", "port": 65535, "sha256": SEED[1].hex()}],
    }


@pytest.mark.parametrize(
    "seed",
    [
        (("127.0.0.1", 47681), SEED[1]),
        (("192.168.0.1", 47681), SEED[1]),
        (("::ffff:1.1.1.1", 47681), SEED[1]),
        (("example.org", 47681), SEED[1]),
        (("1.1.1.1", 22), SEED[1]),
        (("1.1.1.1", 65536), SEED[1]),
        (SEED[0], b"short"),
        (SEED[0], SEED[1].hex()),
        "not a seed",
    ],
)
def test_invalid_or_private_seeds_cannot_be_exported(kit, seed):
    _, target = kit
    with pytest.raises(ValueError):
        pool_package.manifest(seed)
    with pytest.raises(ValueError):
        pool_package.build(target, seed)
    assert not target.exists()


@pytest.mark.parametrize(
    "modified",
    ["runtime/ggml.dll", "split/cc-split.exe", "runtime/extra.dll", "split/cc-split.sha256"],
)
def test_kit_refuses_untrusted_binaries_and_manifests(kit, modified):
    root, target = kit
    (root / modified).write_bytes(b"modified")
    if modified == "split/cc-split.exe":
        # A replacement worker with its own matching file is still untrusted.
        (root / "split/cc-split.sha256").write_text(split_runtime.digest(root / "split"))
    with pytest.raises(ValueError):
        pool_package.build(target, SEED)
    assert not target.exists()


@pytest.mark.parametrize("problem", ["source", "renamed", "empty", "large", "hardlink", "license"])
def test_kit_rejects_invalid_distributions(kit, monkeypatch, problem):
    root, target = kit
    if problem == "source":
        monkeypatch.delattr(sys, "frozen")
    elif problem == "renamed":
        program = root / "other.exe"
        program.write_bytes(b"other")
        monkeypatch.setattr(sys, "executable", str(program))
    elif problem == "empty":
        (root / "CC-Network.exe").write_bytes(b"")
    elif problem == "large":
        (root / "WINDOWS.md").write_bytes(bytes(2 << 20))
    elif problem == "hardlink":
        (root / "private").hardlink_to(root / "NOTICE")
    else:
        (root / "UPnP-NOTICE.txt").unlink()
    with pytest.raises((ValueError, OSError)):
        pool_package.build(target, SEED)
    assert not target.exists()


@pytest.mark.parametrize("relative", [".", "runtime", "split/ggml.dll", "LICENSE", "cc-nodes.json"])
def test_kit_never_follows_reparse_points(kit, monkeypatch, relative):
    root, target = kit
    existing(root, [SEED])
    linked = root / relative
    lstat = Path.lstat

    def fake_stat(path):
        if path == linked:
            return SimpleNamespace(st_mode=lstat(path).st_mode, st_file_attributes=0x400)
        if linked in path.parents:
            pytest.fail("descended through a reparse point")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", fake_stat)
    with pytest.raises(ValueError):
        pool_package.build(target, SEED)
    assert not target.exists()


def test_kit_never_replaces_existing_destination(kit):
    _, target = kit
    target.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        pool_package.build(target, SEED)
    assert target.read_bytes() == b"existing"


def test_kit_cleans_partial_archive_after_failure(kit, monkeypatch):
    _, target = kit
    before = set(target.parent.iterdir())

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(zipfile.ZipFile, "open", full)
    with pytest.raises(OSError, match="disk full"):
        pool_package.build(target, SEED)
    assert set(target.parent.iterdir()) == before


@pytest.mark.parametrize("name", ["wrong.exe", "file:alternate.zip", "../escape.zip"])
def test_kit_checks_destination_before_writing(kit, name):
    _, target = kit
    with pytest.raises(ValueError):
        pool_package.build(target.parent / name, SEED)


def test_kit_refuses_an_existing_target_created_during_compression(kit, monkeypatch):
    _, target = kit
    write = zipfile.ZipFile.writestr

    def concurrent_write(*args, **kwargs):
        target.write_bytes(b"independent file")
        return write(*args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", concurrent_write)
    before = set(target.parent.iterdir())
    with pytest.raises(FileExistsError):
        pool_package.build(target, SEED)
    assert target.read_bytes() == b"independent file"
    assert set(target.parent.iterdir()) == before | {target}
