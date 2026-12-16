"""The public catalog is a UI. It cannot mint credits or invent live capacity."""

from pathlib import Path

from mycellm.cluster.gguf import Model
from mycellm.cluster.hall_catalog import Catalog, Preferences


def model(path: Path, digest="c" * 64):
    return Model(path, digest, "sample", "Q4_K_M", 2048, 100, (10,) * 12, 20)


def test_catalog_search_and_verified_identity(tmp_path):
    catalog = Catalog()
    official = catalog.first
    assert "14B" in official.title
    assert catalog.visible(local=True) == []
    assert catalog.visible(query=" qwen 14b ") == [official]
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
