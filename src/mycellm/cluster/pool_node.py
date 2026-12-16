"""Run a matching-only CC node and publish its pinned public endpoint."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .peer_helper import Helper, assist
from .peer_identity import _dpapi
from .peer_wire import bind_address, scope


def _operator_key(*, create=True) -> Ed25519PrivateKey:
    directory = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CC Network" / "pool"
    windows = os.name == "nt"
    path = directory / ("operator.dpapi" if windows else "operator.key")
    if create and not path.exists():
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = Ed25519PrivateKey.generate().private_bytes_raw()
        protected = _dpapi(raw, True) if windows else raw
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(protected)
    # An unreadable identity is an error. Never silently rotate a published pin.
    data = path.read_bytes()
    return Ed25519PrivateKey.from_private_bytes(_dpapi(data, False) if windows else data)


def sign_local(pin: bytes, offer, challenge: bytes) -> bytes:
    """Authenticate only the same user's local registration, never a remote challenge."""
    try:
        key = _operator_key(create=False)
    except (OSError, ValueError):
        raise PermissionError("无法验证本机公共节点身份") from None
    if hashlib.sha256(key.public_key().public_bytes_raw()).digest() != pin:
        raise PermissionError("公共节点不属于当前用户")
    return key.sign(offer.local_proof(challenge))


async def serve(bind: str, public_ipv4: str = "", *, allow_relay=True) -> Helper:
    """Bind a fixed UDP port with the operator identity, separate from inference devices."""
    ip, port = bind_address(bind)
    if not port:
        bind = f"[{ip}]:47681" if ":" in ip else f"{ip}:47681"
    return await assist(
        bind,
        public_ipv4=public_ipv4,
        allow_match=True,
        allow_relay=allow_relay,
        _operator_key=_operator_key(),
    )


def export(helper: Helper, path: Path) -> None:
    """Atomically publish one public seed, leaving unrelated files untouched."""
    (ip, port), pin = helper.seed
    if scope(ip) != "wan" or helper._operator_public is None:
        raise ValueError("仅能发布可供匹配的公网节点")
    if path.exists():
        if path.stat().st_size > 4096 or path.is_symlink():
            raise ValueError("请指定独立的公共节点清单文件")
        previous = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(previous, dict)
            or set(previous) != {"version", "nodes"}
            or previous["version"] != 1
            or not isinstance(previous["nodes"], list)
            or len(previous["nodes"]) > 1
            or any(
                not isinstance(node, dict)
                or set(node) != {"ip", "port", "sha256"}
                or node["sha256"] != pin.hex()
                for node in previous["nodes"]
            )
        ):
            raise ValueError("请指定独立的公共节点清单文件")
    seed = {"ip": ip, "port": port, "sha256": pin.hex()}
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    try:
        with temp:
            json.dump({"version": 1, "nodes": [seed]}, temp, indent=2)
            temp.write("\n")
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
