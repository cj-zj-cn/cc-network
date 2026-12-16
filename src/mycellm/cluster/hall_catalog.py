"""Catalog entries identify a model by its bytes. Paths and budgets stay local."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tempfile

from . import hall_download
from .desktop_settings import check_drive
from .gguf import Model

# Reference Ollama file exercised by our real multi-worker GPU tests.
_QWEN_3B = "5ee4f07cdb9beadbbb293e85803c569b01bd37ed059d2715faa7bb405f31caa6"


@dataclass(eq=False)
class Item:
    title: str
    scale: str
    digest: str = ""
    model: Model | None = None
    tag: str = ""

    @property
    def filename(self):
        if self.model and not self.scale:
            return self.model.path.name if not self.tag else self.tag
        if self.scale == "14B":
            return hall_download.MODEL_NAME
        return self.title + "-GGUF"

    @property
    def url(self):
        if self.scale:
            return f"https://huggingface.co/Qwen/Qwen2.5-{self.scale}-Instruct-GGUF/tree/main"
        return ""

    @property
    def automatic(self):
        return self.digest == hall_download.MODEL_SHA256

    @property
    def size(self):
        return (
            self.model.size_bytes
            if self.model
            else (hall_download.MODEL_BYTES if self.automatic else 0)
        )


class Catalog:
    def __init__(self):
        pinned = {"14B": hall_download.MODEL_SHA256, "3B": _QWEN_3B}
        self.items = [
            Item(f"Qwen2.5-{scale}-Instruct", scale, pinned.get(scale, ""))
            for scale in ("14B", "3B", "7B", "32B", "72B")
        ]
        self.first = self.items[0]

    def visible(self, query="", local=False):
        terms = query.casefold().split()
        result = []
        for item in self.items:
            if local and not item.model:
                continue
            text = f"{item.title} {item.filename} {item.tag} {item.digest}"
            if item.model:
                text += f" {item.model.quantization} {item.model.path.name}"
            if all(term in text.casefold() for term in terms):
                result.append(item)
        return result

    def forget(self, path):
        for item in self.items.copy():
            if item.model and item.model.path == path:
                if item.scale:
                    item.model, item.tag = None, ""
                else:
                    self.items.remove(item)

    def accept(self, model: Model, tag=""):
        for current in self.items.copy():
            if (
                current.model
                and current.model.path == model.path
                and current.digest != model.digest
            ):
                self.forget(model.path)
        item = next((entry for entry in self.items if entry.digest == model.digest), None)
        if item is None:
            item = Item(model.name, "", model.digest)
            self.items.append(item)
        item.model, item.tag = model, tag or item.tag
        return item


def _local(value):
    if isinstance(value, str) and value:
        try:
            path = Path(value)
            check_drive(path)
            return path
        except (ValueError, OSError):
            pass
    return None


@dataclass
class Preferences:
    percent: int = 85
    files: list[Path] = field(default_factory=list)
    directory: Path | None = None
    upnp: bool = True

    @classmethod
    def load(cls, path):
        try:
            if path.stat().st_size > 65536:
                return cls()
            data = json.loads(path.read_text(encoding="utf8"))
            if not isinstance(data, dict):
                return cls()
            percent = data.get("percent")
            files = data.get("files")
            return cls(
                percent if type(percent) is int and 1 <= percent <= 100 else 85,
                [p for f in files[:32] if (p := _local(f)) and p.suffix.lower() == ".gguf"]
                if isinstance(files, list)
                else [],
                _local(data.get("directory")),
                data.get("upnp", True) is True,
            )
        except (ValueError, OSError, RecursionError):
            return cls()

    def remember(self, path):
        self.files = [path] + [p for p in self.files if p != path][:31]

    def save(self, path):
        path.parent.mkdir(exist_ok=True, parents=True)
        values = {
            "percent": self.percent,
            "upnp": self.upnp,
            "directory": str(self.directory or ""),
            "files": [str(p) for p in self.files],
        }
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as stream:
            json.dump(values, stream)
        try:
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)
