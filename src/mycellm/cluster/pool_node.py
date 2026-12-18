"""Run a matching-only CC node and publish its pinned public endpoint."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
import signal
import sys
import tempfile
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .directory_sync import read_peers
from .peer_helper import Helper, assist, mapped_address
from .peer_identity import _dpapi
from .peer_wire import scope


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


async def _run_cli(bind: str, public_ipv4: str, output: Path, *, allow_relay: bool, peers=()) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM) if os.name != "nt" else ()
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        helper = await serve(bind, public_ipv4, allow_relay=allow_relay)
        try:
            if peers:
                helper.federation.configured = peers
            export(helper, output)
            (ip, port), _ = helper.seed
            mode = "discovery and encrypted relay" if allow_relay else "discovery only"
            print(f"CC {mode} listening on {bind}, advertising {ip} UDP {port}", flush=True)
            print(f"Windows seed manifest: {output.resolve()}", flush=True)
            await stop.wait()
        finally:
            await helper.close()
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)


def _detect_public_ipv4() -> str:
    # An HTTP proxy may report its own egress address instead of the server's.
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open("https://api.ipify.org", timeout=5) as response:
            ip = str(ipaddress.IPv4Address(response.read(64).decode("ascii").strip()))
        if scope(ip) == "wan":
            return ip
    except (OSError, ValueError):
        pass
    raise ValueError("could not detect a public IPv4 address; supply --public-ipv4")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a CC discovery and encrypted relay node.")
    parser.add_argument(
        "--bind",
        default="0.0.0.0",
        type=ipaddress.ip_address,
        help="local IP address (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--public-ipv4",
        type=ipaddress.IPv4Address,
        help="override the detected public IPv4 advertised on UDP 47681",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("cc-nodes.json"),
        help="Windows seed manifest path",
    )
    parser.add_argument("--peer-manifest", type=Path, help="Pinned volunteer directories in seed manifest format")
    parser.add_argument("--no-relay", action="store_true", help="run discovery only")
    args = parser.parse_args(argv)
    bind = str(args.bind)
    public_ipv4 = str(args.public_ipv4) if args.public_ipv4 else ""
    try:
        if bind == "0.0.0.0" and not public_ipv4:
            public_ipv4 = _detect_public_ipv4()
        if public_ipv4:
            mapped_address((bind, 47681), public_ipv4, _operator=True)
        elif scope(bind) != "wan":
            raise ValueError("a private bind address requires --public-ipv4 and a UDP mapping")
    except ValueError as exc:
        parser.error(str(exc))
    try:
        options = {"peers": read_peers(args.peer_manifest)} if args.peer_manifest else {}
        asyncio.run(_run_cli(bind, public_ipv4, args.output, allow_relay=not args.no_relay, **options))
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        print(f"CC node: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
