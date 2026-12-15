"""Pin the local-only split worker separately from the legacy private RPC bundle."""

from __future__ import annotations

import hashlib
import re
import sys
from contextlib import ExitStack
from pathlib import Path

from . import runtime

EXE = "cc-split.exe"
MANIFEST = "cc-split.sha256"
_REQUIRED = frozenset({EXE, "ggml.dll", "ggml-base.dll", "ggml-vulkan.dll", "libomp.dll"})


def digest(directory: Path) -> str:
    """Canonical package fingerprint, including every executable and library name."""
    binaries = runtime._binaries(directory)
    names = {path.name for path in binaries}
    other = names - _REQUIRED
    if (
        not _REQUIRED <= names
        or not other
        or not all(re.fullmatch(r"ggml-cpu-[a-zA-Z0-9_-]+\.dll", name) for name in other)
    ):
        raise ValueError("分层引擎缺少组件或存在未授权模块，请重新解压完整客户端")
    result = hashlib.sha256()
    for binary in binaries:
        if binary.is_symlink() or not binary.is_file():
            raise ValueError("分层引擎文件无效")
        result.update(binary.name.encode("ascii") + b"\0")
        with binary.open("rb") as stream:
            result.update(hashlib.file_digest(stream, "sha256").digest())
    return result.hexdigest()


async def prepare_worker(
    directory: Path, resources: ExitStack, expected: str | None = None
) -> Path:
    """The frozen application trusts only its embedded hash. Keep resources until exit."""
    if getattr(sys, "frozen", False):
        try:
            expected = (Path(sys._MEIPASS) / MANIFEST).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as error:
            raise ValueError("当前客户端未包含分层引擎校验信息") from error
    elif expected is None:
        # A source checkout trusts its own local build, like the Python source itself.
        try:
            expected = (directory / MANIFEST).read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as error:
            raise ValueError("请先构建含校验信息的本地分层引擎") from error

    def stage(root, stack):
        snapshot = runtime._snapshot(root, stack)
        if digest(snapshot) != expected:
            raise ValueError("分层引擎与客户端版本不匹配，请重新解压完整客户端")
        return snapshot / EXE

    return await runtime._prepare(directory, resources, stage_fn=stage)
