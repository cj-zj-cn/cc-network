"""Blocking, user-initiated installation of the catalog's pinned Qwen GGUF."""

from __future__ import annotations

import hashlib
import ctypes
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from contextlib import ExitStack, suppress
from pathlib import Path
from time import monotonic
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from . import desktop_settings, runtime

MODEL_NAME = "Qwen2.5-14B-Instruct-Q4_K_M.gguf"
MODEL_SHA256 = "f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a"
MODEL_BYTES = 8_988_110_272
SOURCES = {
    "ModelScope": "https://modelscope.cn/models/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/master",
    "Hugging Face": "https://huggingface.co/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/main",
    "HF Mirror": "https://hf-mirror.com/Qwen/Qwen2.5-14B-Instruct-GGUF/resolve/main",
}
_PARTS = (
    (
        "qwen2.5-14b-instruct-q4_k_m-00001-of-00003.gguf",
        3_991_999_872,
        "a09ea5e7b1eafb1b30b241726c3cc3c905c96f14ad41e246ffa5f44e53904f68",
    ),
    (
        "qwen2.5-14b-instruct-q4_k_m-00002-of-00003.gguf",
        3_989_373_504,
        "21b9457d079680d284e90ef69607c4b2d8ef64a09d4729cb7b5e1357bdba41ae",
    ),
    (
        "qwen2.5-14b-instruct-q4_k_m-00003-of-00003.gguf",
        1_006_737_120,
        "c8d37006760a387a35216e070e6664d7da927f10be8eb870fef2e3d4833d9976",
    ),
)
_CACHE = ".cc-qwen-14b-q4-k-m"
_BLOCK = 4 << 20
_PROGRESS_INTERVAL = 0.25


def windows_geoid() -> int | None:
    if os.name != "nt":
        return None
    try:
        geoid = ctypes.windll.kernel32.GetUserGeoID(16)  # GEOCLASS_NATION
    except (AttributeError, OSError):
        return None
    return geoid if geoid > 0 else None


def source_order(geoid: int | None) -> tuple[str, ...]:
    if geoid == 45:  # China
        return "ModelScope", "HF Mirror", "Hugging Face"
    if geoid is None:
        return "ModelScope", "Hugging Face", "HF Mirror"
    return "Hugging Face", "ModelScope", "HF Mirror"


def source_page(url: str, modelscope: str, geoid: int | None) -> str:
    if geoid != 45:
        return url
    if modelscope:
        return modelscope
    source = urlsplit(url)
    if source.netloc == "huggingface.co":
        return source._replace(netloc="hf-mirror.com").geturl()
    return url


class Progress(Protocol):
    """Only network transfers pass a fourth argument, in bytes per second."""

    def __call__(self, title: str, done: int, total: int, rate: float = ..., /) -> None: ...


def _check_cancel(cancel):
    if cancel.is_set():
        raise InterruptedError("已取消下载")


def _size(path: Path, *, folder=False) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    attrs = getattr(info, "st_file_attributes", 0)
    valid = stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode)
    if not valid or attrs & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
        raise ValueError("请使用本机普通文件夹，避开链接和网盘占位文件")
    return info.st_size


def required_bytes(directory: Path) -> int:
    """Quick preflight. Cached sizes are hints only, hashes are checked by download."""
    desktop_settings.check_drive(directory)
    if ".." in directory.parts:
        raise ValueError("请选择本机模型目录")
    for parent in (*reversed(directory.parents), directory):
        _size(parent, folder=True)
    if _size(directory / MODEL_NAME) is not None:
        return 0  # Existing files are checked in place and never replaced.
    cache = directory / _CACHE
    _size(cache, folder=True)
    return MODEL_BYTES + sum(size for name, size, _ in _PARTS if _size(cache / name) != size)


def _space(directory, needed):
    if shutil.disk_usage(directory).free < needed:
        raise ValueError("磁盘空间不足，请清理空间或选择其他磁盘")


def _verify(path, size, sha, status, progress, cancel):
    if _size(path) != size:
        return False
    digest = hashlib.sha256()
    progress(status, 0, size)
    with path.open("rb") as file:
        while data := file.read(_BLOCK):
            _check_cancel(cancel)
            digest.update(data)
            progress(status, file.tell(), size)
    _check_cancel(cancel)
    return digest.hexdigest() == sha


def _trusted_request(request):
    # HTTPX runs this before every hop, including signed CDN redirects.
    url = request.url
    if (
        url.scheme != "https"
        or url.port not in (None, 443)
        or url.userinfo
        or not any(
            url.host == host or url.host.endswith("." + host)
            for host in ("modelscope.cn", "huggingface.co", "hf.co", "hf-mirror.com")
        )
    ):
        raise httpx.RequestError("非官方下载地址")


def _fetch(client, source, path, size, offset, total, progress, cancel):
    status = f"正在从 {source} 下载分片"
    progress(status, offset, total, 0.0)
    _check_cancel(cancel)
    with client.stream("GET", f"{SOURCES[source]}/{path.name}") as reply:
        reply.raise_for_status()
        if (
            reply.status_code != 200
            or reply.headers.get("content-length", str(size)) != str(size)
            or reply.headers.get("content-encoding", "identity") != "identity"
        ):
            raise httpx.RequestError("分片大小不符")
        with ExitStack() as pending:
            file = path.open("xb")
            pending.callback(path.unlink, missing_ok=True)
            with file:
                done = last_done = 0
                last_time = monotonic()
                rate = 0.0
                for data in reply.iter_bytes():
                    _check_cancel(cancel)
                    if done + len(data) > size:
                        raise httpx.RequestError("分片过大")
                    file.write(data)
                    done += len(data)
                    now = monotonic()
                    elapsed = now - last_time
                    if elapsed >= _PROGRESS_INTERVAL:
                        rate = (done - last_done) / elapsed
                        last_done, last_time = done, now
                    elif done < size:
                        continue
                    # Flush short tails with the last stable rate.
                    progress(status, offset + done, total, rate)
            pending.pop_all()


def _parts(cache, sources, locks, progress, cancel):
    total = sum(size for _, size, _ in _PARTS)
    offset = 0
    with httpx.Client(
        trust_env=False,
        timeout=15,
        follow_redirects=True,
        max_redirects=6,
        headers={"Accept-Encoding": "identity"},
        event_hooks={"request": [_trusted_request]},
    ) as client:
        for index, (name, size, digest) in enumerate(_PARTS, 1):
            path = cache / name
            status = f"正在校验第 {index} 个分片"
            # Keep validated inputs read-locked through the native merge.
            attempts = ([None] if _size(path) is not None else []) + sources
            for source in attempts:
                _check_cancel(cancel)
                try:
                    if source:
                        _space(cache, size + MODEL_BYTES)
                        _fetch(client, source, path, size, offset, total, progress, cancel)
                    with ExitStack() as lock:
                        lock.enter_context(runtime.read_lock(path))
                        if _verify(path, size, digest, status, progress, cancel):
                            locks.enter_context(lock.pop_all())
                            if source:
                                sources.remove(source)
                                sources.insert(0, source)
                            break
                    path.unlink()
                    error = "分片大小或 SHA-256 不符"
                except httpx.HTTPError:
                    _check_cancel(cancel)
                    error = "无法从所选来源下载，请检查网络"
            else:
                raise ValueError(error)
            offset += size


def _merge(stage, output, progress, cancel):
    # Keep cwd empty and arguments ASCII even if the parent folder is Chinese.
    first = Path("..") / _PARTS[0][0]
    progress("正在合并模型", 0, MODEL_BYTES)
    _check_cancel(cancel)
    child = subprocess.Popen(
        [stage / "llama-gguf-split.exe", "--merge", first, output.name],
        cwd=output.parent,
        env={k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "TEMP", "TMP"}},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        while child.poll() is None:
            cancel.wait(0.3)
            _check_cancel(cancel)
            progress("正在合并模型", min(_size(output) or 0, MODEL_BYTES), MODEL_BYTES)
    finally:
        if child.returncode is None:
            child.kill()
            child.wait()
    if child.returncode:
        raise ValueError("合并失败，请检查磁盘空间和客户端完整性")


def download(
    directory: Path,
    source: str | None,
    progress: Progress,
    cancel: threading.Event,
) -> Path:
    """Run on a worker thread. Auto mode starts with the regional source order."""
    if source is not None and source not in SOURCES:
        raise ValueError("请选择已知的官方下载来源")
    _check_cancel(cancel)
    needed = required_bytes(directory)
    target = directory / MODEL_NAME
    if not needed:
        with runtime.read_lock(target):
            if _verify(target, MODEL_BYTES, MODEL_SHA256, "正在校验本地模型", progress, cancel):
                return target
        raise ValueError("同名文件校验不符，已保留原文件，请选择其他目录")

    cache = directory / _CACHE
    cache.mkdir(parents=True, exist_ok=True)
    _space(directory, needed)
    with ExitStack() as resources:
        progress("正在校验合并工具", 0, 1)
        stage = runtime._stage_runtime(desktop_settings.runtime_dir(), resources)
        _parts(cache, [source] if source else list(source_order(windows_geoid())),
               resources, progress, cancel)
        _space(cache, MODEL_BYTES)
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            output = Path(tmp) / "merged.gguf"
            _merge(stage, output, progress, cancel)
            with runtime.read_lock(output):
                if not _verify(
                    output, MODEL_BYTES, MODEL_SHA256, "正在校验完整模型", progress, cancel
                ):
                    raise ValueError("合并模型大小或 SHA-256 不符，已保留分片供重试")
            _check_cancel(cancel)
            if os.name == "nt":
                output.rename(target)  # Windows refuses to replace an existing destination.
            else:
                os.link(output, target)

    for name, _, _ in _PARTS:
        with suppress(OSError):
            (cache / name).unlink()
    with suppress(OSError):
        cache.rmdir()
    return target
