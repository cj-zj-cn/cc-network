"""Catalog entries identify a model by its bytes. Paths and budgets stay local."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

import httpx

from . import hall_download
from .desktop_settings import check_drive
from .gguf import Model

# Reference Ollama file exercised by our real multi-worker GPU tests.
_QWEN_3B = "5ee4f07cdb9beadbbb293e85803c569b01bd37ed059d2715faa7bb405f31caa6"
_BUILTIN = Path(__file__).with_name("models-v1.json")
_URL = (
    "https://raw.githubusercontent.com/cj-zj-cn/p2p-llm/refs/heads/"
    "codex/windows-cc-v01/src/mycellm/cluster/models-v1.json"
)
MAX_MODELS = 256
_MAX_BYTES = 256 << 10


@dataclass(frozen=True)
class Listing:
    title: str
    version: str
    scale: str
    quantization: str
    sha256: str
    filename: str
    source: str
    url: str
    modelscope: str = ""


@dataclass(frozen=True)
class Preview:
    title: str
    scale: str
    url: str
    reason: str


def _source_url(value: str):
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname
            or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]+", url.hostname)
            or url.username is not None or url.port not in (None, 443)
            or "\\" in value or any(char.isspace() for char in value)):
        raise ValueError("模型目录来源须为 HTTPS 网站")


def parse_manifest(data: bytes) -> tuple[Listing | Preview, ...]:
    if len(data) > _MAX_BYTES:
        raise ValueError("模型目录超出大小限制")
    doc = json.loads(data)
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] != 1:
        raise ValueError("模型目录版本不受支持")
    rows = doc.get("models")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_MODELS:
        raise ValueError("模型目录条目数无效")
    limits = dict(title=100, version=60, scale=16, quantization=24, sha256=64,
                  filename=160, source=60, url=512)
    listings, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("模型目录条目无效")
        fields = {}
        for key, limit in limits.items():
            value = row.get(key, "" if key == "scale" else None)
            if (not isinstance(value, str) or len(value) > limit or value != value.strip()
                    or (not value and key != "scale") or (value and not value.isprintable())):
                raise ValueError(f"模型目录字段无效（{key}）")
            fields[key] = value
        modelscope = row.get("modelscope", "")
        if not isinstance(modelscope, str) or len(modelscope) > 512:
            raise ValueError("ModelScope 来源无效")
        if modelscope:
            _source_url(modelscope)
            if urlsplit(modelscope).hostname not in ("modelscope.cn", "www.modelscope.cn"):
                raise ValueError("ModelScope 来源域名无效")
        entry = Listing(**fields, modelscope=modelscope)
        if (not re.fullmatch(r"[0-9a-f]{64}", entry.sha256) or entry.sha256 in seen
                or not entry.filename.lower().endswith(".gguf")
                or any(char in entry.filename for char in '/\\:')):
            raise ValueError("模型目录中的文件标识无效或重复")
        _source_url(entry.url)
        seen.add(entry.sha256)
        listings.append(entry)
    previews = doc.get("previews", [])
    if not isinstance(previews, list) or len(listings) + len(previews) > MAX_MODELS:
        raise ValueError("待支持模型条目数无效")
    titles = {entry.title.casefold() for entry in listings}
    for row in previews:
        limits = {"title": 100, "scale": 16, "url": 512, "reason": 100}
        if not isinstance(row, dict) or row.keys() != limits.keys() or any(
            not isinstance(row[key], str) or not 1 <= len(row[key]) <= size
            or not row[key].isprintable() or row[key] != row[key].strip()
            for key, size in limits.items()
        ):
            raise ValueError("待支持模型条目无效")
        entry = Preview(**row)
        if entry.title.casefold() in titles:
            raise ValueError("模型目录标题重复")
        titles.add(entry.title.casefold())
        _source_url(entry.url)
        listings.append(entry)
    return tuple(listings)


def load_cached(path: Path) -> tuple[Listing | Preview, ...]:
    try:
        with path.open("rb") as stream:
            return parse_manifest(stream.read(_MAX_BYTES + 1))
    except (OSError, ValueError, RecursionError):
        return ()


def _save(path: Path, data: bytes):
    path.parent.mkdir(exist_ok=True, parents=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="wb")
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


async def refresh_online(cache: Path) -> tuple[Listing | Preview, ...]:
    try:
        headers = {"Accept-Encoding": "identity", "Cache-Control": "no-cache"}
        async with asyncio.timeout(10), httpx.AsyncClient(
            trust_env=False, timeout=6, follow_redirects=False
        ) as client:
            async with client.stream("GET", _URL, headers=headers) as response:
                response.raise_for_status()
                if (response.headers.get("content-encoding", "identity") != "identity"
                        or int(response.headers.get("content-length", "0")) > _MAX_BYTES):
                    raise ValueError("模型目录响应无效")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > _MAX_BYTES:
                        raise ValueError("模型目录超出大小限制")
                    data.extend(chunk)
        entries = parse_manifest(data)
    except (OSError, httpx.HTTPError, RecursionError):
        raise ValueError("暂时无法连接模型目录") from None
    try:
        _save(cache, data)
    except OSError:
        pass  # The live catalog is still usable in a read-only profile.
    return entries


@dataclass(eq=False)
class Item:
    digest: str
    listing: Listing | Preview | None = None
    model: Model | None = None
    tag: str = ""

    @property
    def title(self):
        return self.listing.title if self.listing else self.model.name

    @property
    def scale(self):
        return self.listing.scale if self.listing else ""

    @property
    def filename(self):
        if self.preview:
            return ""
        return self.listing.filename if self.listing else self.tag or self.model.path.name

    @property
    def url(self):
        return self.listing.url if self.listing else ""

    @property
    def modelscope(self):
        return self.listing.modelscope if isinstance(self.listing, Listing) else ""

    @property
    def quantization(self):
        if self.preview:
            return "待支持"
        return self.model.quantization if self.model else self.listing.quantization

    @property
    def release_info(self):
        if self.preview:
            return self.listing.reason
        if self.listing:
            return f"{self.listing.version}   ·   {self.quantization}   ·   {self.listing.source}"
        return f"{self.quantization}   ·   本地 GGUF"

    @property
    def automatic(self):
        return self.digest == hall_download.MODEL_SHA256

    @property
    def preview(self):
        return isinstance(self.listing, Preview)

    @property
    def size(self):
        return (
            self.model.size_bytes
            if self.model
            else (hall_download.MODEL_BYTES if self.automatic else 0)
        )


class Catalog:
    def __init__(self):
        entries = parse_manifest(_BUILTIN.read_bytes())
        self._builtin_listings = {
            entry.title.casefold(): entry for entry in entries if isinstance(entry, Listing)
        }
        self.items = [Item(entry.sha256, entry) for entry in entries if isinstance(entry, Listing)]
        self.previews = [Item("", entry) for entry in entries if isinstance(entry, Preview)]
        self.first = next((item for item in self.items if item.automatic), None)
        if self.first is None:
            self.first = Item(hall_download.MODEL_SHA256, Listing(
                "Qwen2.5-14B-Instruct", "2.5 · 14B Instruct", "14B", "Q4_K_M",
                hall_download.MODEL_SHA256, hall_download.MODEL_NAME,
                " / ".join(hall_download.SOURCES),
                hall_download.SOURCES["Hugging Face"].replace("/resolve/main", "/tree/main"),
            ))
        self._published = {item.digest for item in self.items}

    def apply_online(self, entries):
        existing = {item.digest: item for item in [*self.items, self.first]}
        online = {entry.sha256: entry for entry in entries if isinstance(entry, Listing)}
        online_titles = {entry.title.casefold() for entry in online.values()}
        pending = []
        for entry in entries:
            if isinstance(entry, Preview):
                title = entry.title.casefold()
                builtin = self._builtin_listings.get(title)
                # Older catalog feeds can still list an already shipped model as a preview.
                if builtin is None:
                    pending.append(entry)
                elif title not in online_titles and builtin.sha256 not in online:
                    online[builtin.sha256] = builtin
        previews = {item.listing: item for item in self.previews}
        self.previews = [
            previews.get(entry) or Item("", entry) for entry in pending
        ]
        self._published = set(online)
        self.items = [
            existing.get(digest) or Item(digest, entry)
            for digest, entry in online.items()
        ]
        for item in self.items:
            item.listing = online[item.digest]
        for digest, item in existing.items():
            if digest not in online and item.model:
                if not item.automatic:
                    item.listing = None
                self.items.append(item)

    def visible(self, query="", local=False):
        terms = query.casefold().split()
        result = []
        for item in (self.items if local else [*self.items, *self.previews]):
            if local and not item.model:
                continue
            text = f"{item.title} {item.filename} {item.release_info} {item.tag} {item.digest} {item.url}"
            if item.model:
                text += f" {item.model.quantization} {item.model.path.name}"
            if all(term in text.casefold() for term in terms):
                result.append(item)
        return result

    def forget(self, path):
        for item in self.items.copy():
            if item.model and item.model.path == path:
                if item.digest in self._published or item.automatic:
                    item.model, item.tag = None, ""
                if item.digest not in self._published:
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
            item = self.first if model.digest == self.first.digest else Item(model.digest)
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
        values = {
            "percent": self.percent,
            "upnp": self.upnp,
            "directory": str(self.directory or ""),
            "files": [str(p) for p in self.files],
        }
        _save(path, json.dumps(values).encode("utf8"))
