"""Local desktop model inventory. Discovery never hashes weights or starts a service."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import sys
from itertools import islice
from pathlib import Path

from mycellm.inference.local_models import is_cloud_model

from . import desktop_settings, runtime
from .gguf import Model, _Reader

_PREVIEW = 64 << 10
_MAX_ENTRIES = 512
_SPLIT_ARCHES = {"qwen2", "glm4", "deepseek2"}
_MODEL_LAYER = "application/vnd.ollama.image.model"
_TEXT_LAYERS = {
    "application/vnd.ollama.image." + name
    for name in ("model", "system", "template", "license", "params", "messages")
}


def model_dir() -> Path:
    """Return the user's model folder without provisioning it on startup."""
    return Path.home() / "Downloads" / "CC Network" / "Models"


def _local_stat(path: Path) -> os.stat_result:
    # Check ancestors from the drive down, before iterating or opening anything.
    try:
        desktop_settings.check_drive(path)
    except ValueError:
        raise ValueError("请选择本机磁盘上的完整 GGUF 文件") from None
    if ".." in path.parts or "\0" in str(path):
        raise ValueError("请使用本机文件的完整路径")
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attrs & (
            stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE
        ):
            raise ValueError("不能使用链接或网盘占位文件，请选择本机文件")
    return info


def _children(directory: Path):
    try:
        if stat.S_ISDIR(_local_stat(directory).st_mode):
            with os.scandir(directory) as entries:
                yield from sorted(directory / e.name for e in islice(entries, _MAX_ENTRIES))
    except (OSError, ValueError):
        return


def _header(path: Path, *, preview: bool) -> None:
    """Check the split worker's metadata requirements before hashing model weights."""
    with path.open("rb") as file:
        reader = _Reader(io.BytesIO(file.read(_PREVIEW)) if preview else file)
        magic, version, tensors, fields = reader.unpack("4sIQQ")
        if magic != b"GGUF" or version != 3 or not 1 <= tensors <= 100_000 or fields > 10_000:
            raise ValueError("仅支持单文件 GGUF v3")
        arch = None
        split_metadata = {}
        for _ in range(fields):
            key = reader.string(256)
            # Only inventory can skip the vocabulary. Model type may follow it.
            if preview and key.startswith("tokenizer."):
                break
            value = reader.value()
            if key == "general.architecture":
                arch = value
            if key == "general.type" and value != "model":
                raise ValueError("请选择完整的 GGUF 文本模型")
            if key == "split.count" and value not in (0, 1):
                raise ValueError("请先合并 GGUF 分片")
            if key.endswith((".context_length", ".nextn_predict_layers", ".rope.dimension_sections")):
                split_metadata[key] = value
        if not isinstance(arch, str) or arch not in _SPLIT_ARCHES:
            raise ValueError("分层推理仅支持 Qwen2、GLM-4 和 DeepSeek2 架构的单文件 GGUF v3 文本模型")
        context = split_metadata.get(f"{arch}.context_length", 2048)
        if type(context) is not int or context < 2048:
            raise ValueError("本机模型须支持至少 2048 个 token 的上下文")
        nextn = split_metadata.get(f"{arch}.nextn_predict_layers", 0)
        if type(nextn) is not int or nextn != 0:
            raise ValueError("分层推理需要不含额外 NextN 层的文本 GGUF")
        sections = split_metadata.get(f"{arch}.rope.dimension_sections")
        if isinstance(sections, list) and len(sections) >= 2 and all(
            type(section) is int and section > 0 for section in sections[:2]
        ):
            raise ValueError("分层推理暂不支持使用多模态位置编码的 GGUF")


def _file_size(path: Path) -> int:
    info = _local_stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("请选取本机文件")
    return info.st_size


def _blob(root: Path, descriptor: dict) -> Path:
    # Never take a path or URL from a manifest.
    digest = descriptor["digest"]
    if not re.fullmatch("sha256:[a-f0-9]{64}", digest):
        raise ValueError
    path = root / "blobs" / digest.replace(":", "-")
    if _file_size(path) != descriptor["size"]:
        raise ValueError
    return path


def _json(path: Path, *, config=False) -> dict:
    if _file_size(path) > _PREVIEW:
        raise ValueError
    with path.open("rb") as file:
        data = file.read(_PREVIEW + 1)
    if len(data) > _PREVIEW or (config and hashlib.sha256(data).hexdigest() != path.name[7:]):
        raise ValueError
    doc = json.loads(data)
    if not isinstance(doc, dict):
        raise ValueError
    return doc


def ollama_tags() -> dict[Path, str]:
    """Map installed standard library blobs to local text tags, without contacting Ollama."""
    root = Path(os.environ.get("OLLAMA_MODELS", Path.home() / ".ollama" / "models"))
    library = root / "manifests" / "registry.ollama.ai" / "library"
    manifests = (p for folder in _children(library) for p in _children(folder))
    tags = {}
    for manifest in islice(manifests, _MAX_ENTRIES):
        if not all(
            re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", s) for s in manifest.parts[-2:]
        ):
            continue
        tag = f"{manifest.parent.name}:{manifest.name}"
        try:
            doc = _json(manifest)
            if doc["schemaVersion"] != 2 or is_cloud_model(tag, doc):
                continue
            layers = doc["layers"]
            if any(layer["mediaType"] not in _TEXT_LAYERS for layer in layers):
                continue
            (weights,) = (layer for layer in layers if layer["mediaType"] == _MODEL_LAYER)
            info = _json(_blob(root, doc["config"]), config=True)
            if (
                info["model_format"] != "gguf"
                or info["model_family"] != "qwen2"
                or info["model_families"] != ["qwen2"]
                or is_cloud_model(tag, info)
            ):
                continue
            path = _blob(root, weights)
            _header(path, preview=True)
            tags.setdefault(path, tag)
        except (KeyError, OSError, RecursionError, TypeError, ValueError):
            continue
    return tags


def discover(directory: Path) -> list[Path]:
    """List candidates in priority order. Never recurse through the user's disk."""
    folders = [directory]
    frozen = getattr(sys, "frozen", False)
    package = Path(sys.executable).parent if frozen else Path(__file__).parents[3]
    if frozen or package.name.casefold() == "cc-network":
        folders.extend(
            [package / "Models", package.parent / "CC-Network-GEO-Windows-x64" / "Models"]
        )
    paths = []
    for folder in dict.fromkeys(folders):
        for path in _children(folder):
            if path.suffix.lower() != ".gguf" or re.search(r"-[0-9]+-of-[0-9]+$", path.stem, re.I):
                continue
            try:
                if 24 <= _file_size(path) <= 1 << 40:
                    _header(path, preview=True)
                    paths.append(path)
            except (OSError, ValueError):
                continue
    return list(dict.fromkeys([*paths, *ollama_tags()]))


def inspect(path: Path, *, cancel=None) -> Model:
    """Fully validate and hash a selected file on a background thread."""
    try:
        if not 24 <= _file_size(path) <= 1 << 40:
            raise ValueError("GGUF 文件大小无效")
        with runtime.read_lock(path):
            _header(path, preview=False)
            model = desktop_settings.read_model(path, cancel=cancel)
    except InterruptedError:
        raise
    except OSError as exc:
        raise ValueError("无法读取本机模型文件，请检查路径和访问权限") from exc
    except UnicodeError as exc:
        raise ValueError("GGUF 元数据编码无效") from exc
    if model.context < 2048:
        raise ValueError("本机模型须支持至少 2048 个 token 的上下文")
    if path.parent.name == "blobs" and re.fullmatch("sha256-[a-f0-9]{64}", path.name):
        if path.name[7:] != model.digest:
            raise ValueError("本机 Ollama 模型 SHA-256 不符，请检查文件")
    return model


def budget(free_bytes: int, percent: int = 85) -> int:
    if type(percent) is not int or not 1 <= percent <= 100:
        raise ValueError("空闲显存比例须为 1 到 100 之间的整数")
    if type(free_bytes) is not int:
        raise ValueError("空闲显存字节数无效")
    return max(0, free_bytes) * percent // 100


def capacity(model: Model, free_bytes: int, percent: int = 85) -> int:
    """Exclude only the native worker's CPU input from the shared GPU reservation."""
    return model.capacity(budget(free_bytes, percent) + model.cpu_embedding_bytes)
