"""Build a portable client kit that retains the release's public discovery nodes."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
import zipfile
from collections.abc import Iterable
from contextlib import ExitStack
from pathlib import Path

from . import pool_discovery, runtime, split_runtime
from .hall_local import _local_stat
from .peer_helper import Seed, resolve_seed
from .peer_wire import scope

_PROGRAM = "CC-Network.exe"
_DOCUMENTS = ("LICENSE", "NOTICE", "WINDOWS.md", "UPnP-NOTICE.txt")
_LICENSES = ("LICENSE-LLVM-OpenMP", "llama-b13304-LICENSE.txt")


def _public(seed: Seed) -> Seed:
    if not isinstance(seed, tuple):
        raise ValueError("请选择已验证的公共节点")
    address, pin = resolve_seed(seed)
    if scope(address[0]) != "wan":
        raise ValueError("仅可导出已验证的公网节点")
    return address, pin


def manifest(seed: Seed, *, existing: Iterable[Seed] = ()) -> bytes:
    """Keep first-seen pin order so old and new clients try common nodes first."""
    by_pin = {}
    for entry in existing:
        address, pin = _public(entry)
        by_pin.setdefault(pin, address)
    address, pin = _public(seed)
    by_pin[pin] = address  # Refresh in place, or append a new operator.
    if len(by_pin) > 16:
        raise ValueError("公共节点清单最多容纳 16 个节点，无法添加新节点")
    nodes = [{"ip": ip, "port": port, "sha256": key.hex()} for key, (ip, port) in by_pin.items()]
    return (json.dumps({"version": 1, "nodes": nodes}, indent=2) + "\n").encode("ascii")


def _size(path: Path, limit: int) -> int:
    info = _local_stat(path)
    if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= limit):
        raise ValueError("客户端文件不完整、存在链接或超出大小限制")
    return info.st_size


def _existing(path: Path) -> list[Seed]:
    try:
        _size(path, 8192)
    except FileNotFoundError:
        return []
    with runtime.read_lock(path):
        return pool_discovery.seeds(path)


def _verified_files(root: Path, embedded: Path, locks: ExitStack) -> list[Path]:
    """Keep Windows read locks from before hashing through the last ZIP write."""
    remaining = 384 << 20

    def checked(path: Path, limit: int) -> Path:
        nonlocal remaining
        remaining -= _size(path, min(limit, remaining))
        locks.enter_context(runtime.read_lock(path))
        return path

    files = [checked(root / _PROGRAM, 128 << 20)]
    files.extend(checked(root / name, 1 << 20) for name in _DOCUMENTS)
    for folder in (root / "runtime", root / "split"):
        if not stat.S_ISDIR(_local_stat(folder).st_mode):
            raise ValueError("无效的客户端运行库目录")
        files.extend(checked(folder / name, 1 << 20) for name in _LICENSES)
        binaries = runtime._binaries(folder)
        if not 1 <= len(binaries) <= 128:
            raise ValueError("运行库文件数量异常")
        for binary in binaries:
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}\.(dll|exe)", binary.name):
                raise ValueError("运行库文件名无效")
            files.append(checked(binary, 64 << 20))

    # Both binary sets are pinned by this running executable. A substituted
    # worker and a matching external checksum cannot authorize one another.
    supplied = checked(root / "split" / split_runtime.MANIFEST, 66)
    trusted = checked(embedded / split_runtime.MANIFEST, 66)
    expected = trusted.read_text(encoding="ascii").strip()
    runtime.verify_runtime(root / "runtime")
    if (
        supplied.read_text(encoding="ascii").strip() != expected
        or split_runtime.digest(root / "split") != expected
    ):
        raise ValueError("分层引擎与当前客户端不匹配")
    files.append(supplied)
    return files


def build(target: Path, seed: Seed) -> None:
    """Export only the running frozen distribution. Never replace an existing file."""
    exe = Path(sys.executable)
    if (
        not getattr(sys, "frozen", False)
        or not getattr(sys, "_MEIPASS", None)
        or exe.name != _PROGRAM
    ):
        raise ValueError("请从完整的 Windows 便携客户端导出")
    if (
        target.suffix.lower() != ".zip"
        or any(c in target.name for c in (":", "\\", "\0"))
        or not stat.S_ISDIR(_local_stat(target.parent).st_mode)
    ):
        raise ValueError("请在本机目录中指定新的 ZIP 文件")
    if os.path.lexists(target):
        raise FileExistsError("目标文件已存在，请选择新的文件名")

    data = manifest(seed, existing=_existing(exe.parent / "cc-nodes.json"))
    with ExitStack() as stack:
        files = _verified_files(exe.parent, Path(sys._MEIPASS), stack)
        work = stack.enter_context(tempfile.TemporaryDirectory(dir=target.parent))
        staged = Path(work) / "client.zip"
        with zipfile.ZipFile(
            staged, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3
        ) as package:
            for path in files:
                package.write(path, path.relative_to(exe.parent).as_posix())
            package.writestr("cc-nodes.json", data)

        # Publish the complete archive atomically, even if another process
        # created the destination while we were verifying or compressing.
        if os.name == "nt":
            staged.rename(target)
        else:
            os.link(staged, target)
