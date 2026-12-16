"""Bootstrapping from public CC nodes distributed with the application."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys

from . import desktop_settings, peer
from .peer_wire import pack_address, scope


def seeds(path=None):
    # Never read a peer-supplied file, URL, or the process working directory.
    if path is None:
        home = (
            Path(sys.executable).parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parents[3] / "dist"
        )
        path = home / "cc-nodes.json"
    try:
        desktop_settings.check_drive(path)
        if not path.exists():
            return []
        if path.is_symlink() or not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(8193)
        if len(data) > 8192:
            raise ValueError
        doc = json.loads(data)
        if (
            not isinstance(doc, dict)
            or set(doc) != {"version", "nodes"}
            or type(doc["version"]) is not int
            or doc["version"] != 1
            or not isinstance(doc["nodes"], list)
            or len(doc["nodes"]) > 16
        ):
            raise ValueError
        result = []
        for node in doc["nodes"]:
            if not isinstance(node, dict) or set(node) != {"ip", "port", "sha256"}:
                raise ValueError
            address = node["ip"], node["port"]
            if (
                not isinstance(node["ip"], str)
                or scope(node["ip"]) != "wan"
                or type(node["port"]) is not int
                or not isinstance(node["sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", node["sha256"])
            ):
                raise ValueError
            pack_address(address)
            result.append((address, bytes.fromhex(node["sha256"])))
        return list(dict.fromkeys(result))
    except (ValueError, OSError, RecursionError, TypeError):
        raise ValueError("公共节点清单无效，请使用完整且可信的客户端。") from None


def sources(own):
    return combine(seeds(), own)


def combine(published, own):
    """Keep the shared release order even when volunteering another node."""
    nodes = list(published)
    if own is None:
        return nodes
    for index, node in enumerate(nodes):
        if node[1] == own[1]:
            nodes[index] = own
            return nodes
    return [*nodes, own]


def local_seed(node):
    # Public releases are strictly WAN-only. The only other source is this
    # process's own explicitly started volunteer service (behind its router).
    return scope(node[0][0]) == "lan"


async def find(nodes, digest, layers, capacity, relay):
    if not nodes:
        raise ValueError("此版本尚无可用的 CC 发现节点。请使用已接入网络的版本，或自愿提供节点。")

    # Allow the preferred node a head start. A live but empty discovery
    # service must not prevent two clients meeting through another one.
    async def attempt(index, node):
        if index:
            await asyncio.sleep(index)
        return await peer.match(
            node,
            digest,
            layers,
            capacity,
            allow_lan=local_seed(node),
            allow_relay=relay,
            preferred_port=47681,
        )

    tasks = [asyncio.create_task(attempt(i, node)) for i, node in enumerate(nodes)]
    winner = None

    async def retire():
        for task in tasks:
            task.cancel()
        replies = await asyncio.gather(*tasks, return_exceptions=True)
        for result in replies:
            if isinstance(result, tuple) and result is not winner:
                await result[0].close()

    try:
        for reply in asyncio.as_completed(tasks):
            try:
                winner = await reply
                return winner
            except (OSError, ValueError):
                continue
        raise ValueError("未找到可用算力。可能是发现节点离线、等待超时或对方显存不足，请稍后重试。")
    finally:
        # No model grant is sent until every unused registration is closed.
        cleanup = asyncio.create_task(retire())
        try:
            await asyncio.shield(cleanup)
        except BaseException:
            await cleanup
            if winner:
                await winner[0].close()
            raise
