"""Local desktop inventory and VRAM estimates without a GPU, UI or Ollama server."""

import hashlib
import json
import stat
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from mycellm.cluster import hall_local as local
from tests.cluster.test_engine import gguf


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "app" / "CC-Network.exe"))
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    return tmp_path


def write(path, data=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gguf() if data is None else data)
    return path


def test_discovery_is_shallow_and_does_not_hash_or_create_folders(home, monkeypatch):
    directory = local.model_dir()
    assert directory == home / "Downloads" / "CC Network" / "Models"
    assert local.discover(directory) == []
    assert not directory.exists()
    favorite = write(directory / "中文.GGUF")
    bundled = write(home / "app" / "Models" / "local.gguf")
    old = write(home / "CC-Network-GEO-Windows-x64" / "Models" / "official.gguf")
    write(directory / "unrelated" / "private.gguf")
    write(directory / "wrong.gguf", b"not a GGUF")
    write(directory / "wrong-arch.gguf", gguf(**{"general.architecture": "llama"}))
    write(directory / "short-context.gguf", gguf(**{"qwen2.context_length": 256}))
    write(directory / "adapter.gguf", gguf(**{"general.type": "adapter"}))
    write(directory / "shard.gguf", gguf(**{"split.count": 3}))
    write(directory / "unmerged-00001-of-00003.gguf")
    write(directory / "download.gguf.part")
    monkeypatch.setattr(hashlib, "file_digest", lambda *args: pytest.fail("hashed at startup"))
    assert local.discover(directory) == [favorite, bundled, old]
    assert local.discover(bundled.parent) == [bundled, old]


def test_checkout_discovers_sibling(home, monkeypatch):
    monkeypatch.setattr(sys, "frozen", False)
    package = home / "cc-network"
    monkeypatch.setattr(local, "__file__", str(package / "src/mycellm/cluster/hall_local.py"))
    old = write(home / "CC-Network-GEO-Windows-x64" / "Models" / "official.gguf")
    assert local.discover(local.model_dir()) == [old]


def test_inspect_validates_local_model(home):
    path = write(home / "model.gguf")
    model = local.inspect(path)
    assert model.path == path and model.digest == hashlib.sha256(gguf()).hexdigest()
    assert model.layers == 2
    with pytest.raises(ValueError, match="2048"):
        local.inspect(write(path, gguf(**{"qwen2.context_length": 512})))
    with pytest.raises(ValueError, match="Qwen2"):
        local.inspect(write(path, gguf(**{"general.architecture": "qwen2vl"})))
    with pytest.raises(ValueError, match="GGUF"):
        local.inspect(write(path, gguf()[:-1]))
    with pytest.raises(ValueError, match="文件"):
        local.inspect(home / "missing.gguf")


@pytest.mark.parametrize("arch", ["glm4", "deepseek2"])
def test_inspect_admits_supported_text_architectures(home, arch):
    keys = {
        "general.architecture": arch,
        f"{arch}.context_length": 2048,
        f"{arch}.block_count": 2,
        f"{arch}.attention.head_count": 4,
        f"{arch}.attention.head_count_kv": 2,
        f"{arch}.embedding_length": 128,
    }
    path = write(home / "other.gguf", gguf(**keys))
    assert local.inspect(path).layers == 2
    keys[f"{arch}.nextn_predict_layers"] = 1
    with pytest.raises(ValueError, match="NextN"):
        local.inspect(write(path, gguf(**keys)))


def test_inspect_rejects_adapter_declared_after_tokenizer(home):
    metadata = {"tokenizer.ggml.model": "gpt2", "general.type": "adapter"}
    path = write(home / "adapter.gguf", gguf(**metadata))
    with pytest.raises(ValueError, match="完整的 GGUF 文本模型"):
        local.inspect(path)


def test_reject_unc_and_relative_paths_before_stat(monkeypatch):
    monkeypatch.setattr(Path, "lstat", lambda *a: pytest.fail("checked unsafe path"))
    for path in [Path("//server/share/file.gguf"), Path("relative.gguf")]:
        with pytest.raises(ValueError, match="本机"):
            local.inspect(path)


def test_reject_linked_ancestor_before_descent(home, monkeypatch):
    linked = home / "linked"
    path = write(linked / "subdir" / "model.gguf")
    original = Path.lstat

    def lstat(p):
        if p == linked:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        if linked in p.parents:
            pytest.fail("followed a junction")
        return original(p)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert local.discover(path.parent) == []
    with pytest.raises(ValueError, match="链接"):
        local.inspect(path)


def ollama(home, data=None, **config):
    root = home / ".ollama" / "models"

    def blob(payload, media_type):
        digest = hashlib.sha256(payload).hexdigest()
        path = write(root / "blobs" / ("sha256-" + digest), payload)
        return path, {"mediaType": media_type, "digest": "sha256:" + digest, "size": len(payload)}

    path, model = blob(gguf() if data is None else data, "application/vnd.ollama.image.model")
    metadata = {
        "model_format": "gguf",
        "model_family": "qwen2",
        "model_families": ["qwen2"],
        **config,
    }
    _, info = blob(json.dumps(metadata).encode(), "application/vnd.docker.container.image.v1+json")
    doc = {"schemaVersion": 2, "config": info, "layers": [model]}
    manifest = root / "manifests/registry.ollama.ai/library/qwen2.5/3b"
    return path, write(manifest, json.dumps(doc).encode())


def test_ollama_resolves_verified_local_blobs_and_rechecks_on_selection(home):
    path, manifest = ollama(home)
    write(manifest.parent / "latest", manifest.read_bytes())
    write(manifest.parent / "broken", b"bad")
    assert local.ollama_tags() == {path: "qwen2.5:3b"}
    assert local.discover(local.model_dir()) == [path]
    assert local.inspect(path).digest == path.name[7:]
    path.write_bytes(gguf()[:-1] + b"x")
    with pytest.raises(ValueError, match="SHA-256"):
        local.inspect(path)


def test_ollama_uses_only_local_roots_and_ignores_cloud_tags(home, monkeypatch):
    other = home / "second"
    path, manifest = ollama(other)
    monkeypatch.setenv("OLLAMA_MODELS", str(other / ".ollama" / "models"))
    assert local.ollama_tags() == {path: "qwen2.5:3b"}
    manifest.rename(manifest.parent / "3b-cloud")
    assert local.ollama_tags() == {}
    monkeypatch.setenv("OLLAMA_MODELS", "//server/share/models")
    monkeypatch.setattr(Path, "lstat", lambda *a: pytest.fail("stat on network share"))
    assert local.ollama_tags() == {}


@pytest.mark.parametrize(
    "config",
    [
        {"remote_model": "external"},
        {"remote_host": "https://example.org"},
        {"model_format": "other"},
        {"model_family": "qwen2vl"},
        {"model_families": ["qwen2", "clip"]},
    ],
)
def test_skip_incompatible_ollama_models(home, config):
    ollama(home, **config)
    assert local.ollama_tags() == {}


def test_ollama_does_not_trust_manifest_or_follow_arbitrary_paths(home):
    _, manifest = ollama(home, gguf(**{"general.architecture": "other"}))
    assert local.ollama_tags() == {}
    _, manifest = ollama(home)
    doc = json.loads(manifest.read_bytes())
    model = doc["layers"][0]
    for layers in (
        [model, model],
        [model, {"mediaType": "application/vnd.ollama.image.projector"}],
        [dict(model, digest="sha256:../other")],
        [dict(model, size=model["size"] - 1)],
    ):
        write(manifest, json.dumps(dict(doc, layers=layers)).encode())
        assert local.ollama_tags() == {}


def test_capacity_reserves_shared_weights_and_largest_layer_with_kv(home):
    model = local.inspect(write(home / "tiny.gguf"))
    cost = max(model.layer_bytes)
    assert cost == 32 + 2 * 2048 * 2 * (32 + 32)
    assert local.capacity(model, model.overhead_bytes + cost - 1, 100) == 0
    assert local.capacity(model, model.overhead_bytes + cost, 100) == 1
    assert local.capacity(model, model.overhead_bytes + cost) == 0
    assert local.capacity(model, 0) == 0
    uneven = replace(model, layer_bytes=(100, 200, 100, 200), overhead_bytes=100)
    assert local.capacity(uneven, 1000) == 3
    assert local.capacity(uneven, 1000, 100) == 4
    assert local.capacity(uneven, 1000, 1) == 0
    assert local.budget(999) == 849
    assert local.budget(999, 1) == 9
    assert local.budget(-10, 85) == 0


@pytest.mark.parametrize("percent", [True, 0, -1, 101, 1.5, "85"])
def test_invalid_percent_is_not_a_full_budget(percent):
    with pytest.raises(ValueError, match="1.*100"):
        local.budget(100, percent)
