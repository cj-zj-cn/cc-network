"""Exclusive reservation of this device's Vulkan worker across client processes."""

import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def reserve(path=None):
    if path is None:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        path = base / "CC Network" / "pool" / "Vulkan0.lease"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise PermissionError("本机显卡已有推理预约，等待释放后可重新匹配") from error
        yield
