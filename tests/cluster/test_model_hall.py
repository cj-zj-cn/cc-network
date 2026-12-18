"""The public catalog is a UI. It cannot mint credits or invent live capacity."""

from pathlib import Path
from dataclasses import asdict, replace
import json

import httpx
import pytest

from mycellm.cluster import hall_catalog
from mycellm.cluster.gguf import Model
from mycellm.cluster.hall_catalog import Catalog, Preferences


def model(path: Path, digest="c" * 64):
    return Model(path, digest, "sample", "Q4_K_M", 2048, 100, (10,) * 12, 20)


def test_catalog_search_and_verified_identity(tmp_path):
    catalog = Catalog()
    official = catalog.first
    assert "14B" in official.title
    assert catalog.visible(local=True) == []
    assert [item for item in catalog.visible(query=" qwen 14b ") if not item.preview] == [official]
    assert catalog.visible(query="nonsense") == []
    # A lookalike basename is not an identity. Keep two incompatible files separate.
    other = catalog.accept(model(tmp_path / official.filename))
    assert other is not official
    assert catalog.visible(local=True) == [other]
    same = catalog.accept(model(tmp_path / "renamed.gguf"))
    assert same is other
    assert len(catalog.visible(local=True)) == 1
    official_model = model(tmp_path / "correct.gguf", official.digest)
    assert catalog.accept(official_model) is official
    assert official.model == official_model and len(catalog.visible(local=True)) == 2


def test_public_catalog_does_not_merge_a_changed_local_file(tmp_path):
    catalog = Catalog()
    path = tmp_path / "file.gguf"
    catalog.accept(model(path, catalog.first.digest))
    changed = catalog.accept(model(path))
    assert catalog.first.model is None
    assert catalog.visible(local=True) == [changed]


def test_online_catalog_updates_by_digest_and_keeps_local_files(tmp_path):
    catalog = Catalog()
    official = catalog.first
    local = catalog.accept(model(tmp_path / "local.gguf", official.digest))
    other = catalog.items[1].listing
    catalog.apply_online((replace(other, version="新版"), replace(other, sha256="b" * 64)))
    assert [item.digest for item in catalog.items] == [other.sha256, "b" * 64, official.digest]
    assert catalog.items[0].listing.version == "新版"
    assert catalog.visible(local=True) == [local]
    assert local is official and local.model.path == tmp_path / "local.gguf"
    catalog.forget(local.model.path)
    assert official not in catalog.items and not catalog.first.model


async def test_download_caches_only_valid_catalog(tmp_path, monkeypatch):
    cache = tmp_path / "profile" / "models-v1.json"
    listing = Catalog().items[1].listing
    document = {"version": 1, "models": [asdict(listing)]}
    client = httpx.AsyncClient

    def respond(request):
        assert request.url.scheme == "https" and request.url.host == "raw.githubusercontent.com"
        return httpx.Response(200, content=json.dumps(document).encode())

    monkeypatch.setattr(hall_catalog.httpx, "AsyncClient", lambda **options: client(
        **options, transport=httpx.MockTransport(respond)
    ))
    assert await hall_catalog.refresh_online(cache) == (listing,)
    assert hall_catalog.load_cached(cache) == (listing,)
    document["models"][0]["url"] = "file:///C:/model.gguf"
    with pytest.raises(ValueError, match="HTTPS"):
        await hall_catalog.refresh_online(cache)
    assert hall_catalog.load_cached(cache) == (listing,)


def test_older_online_preview_keeps_verified_glm_listing(tmp_path):
    catalog = Catalog()
    glm, = catalog.visible("glm-4")
    local = catalog.accept(model(tmp_path / glm.filename, glm.digest))
    old_preview = hall_catalog.Preview(glm.title, glm.scale, glm.url, "待验证")
    catalog.apply_online((catalog.first.listing, old_preview))
    assert catalog.visible("glm-4") == [local]
    assert catalog.visible("glm-4", local=True) == [local]
    assert "分层推理可用" in local.release_info


def test_catalog_rejects_duplicate_entries_and_unsupported_version():
    row = asdict(Catalog().first.listing)
    for version, rows in [(1, [row, row]), (2, [row])]:
        with pytest.raises(ValueError):
            hall_catalog.parse_manifest(json.dumps({"version": version, "models": rows}).encode())


def test_preferences_are_local_and_bounded(tmp_path):
    path = tmp_path / "hall.json"
    assert Preferences.load(path).percent == 85
    path.write_text('{"percent": 250, "files": "D:/whatever"}')
    defaults = Preferences.load(path)
    assert defaults.percent == 85 and not defaults.files
    path.write_text("corrupt")
    settings = Preferences.load(path)
    settings.percent = 100
    settings.directory = tmp_path
    settings.remember(tmp_path / "model.gguf")
    settings.remember(tmp_path / "model.gguf")
    settings.save(path)
    restored = Preferences.load(path)
    assert restored.percent == 100 and restored.directory == tmp_path
    assert restored.files == [tmp_path / "model.gguf"]
    assert not any(k in path.read_text() for k in ("invite", "ledger", "prompt"))
