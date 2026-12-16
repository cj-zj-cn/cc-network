"""Validate public CC manifests and register with a changing set of matching nodes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys

from . import desktop_settings, peer, pool_exchange
from .peer_helper import _SharedLocalSeed, resolve_seed
from .peer_wire import scope

MANIFEST_LIMIT = 8192
_WAIT = 600
_SLOTS = 4
_STAGGER = 1.0
_POLL = 0.2
_ROTATE = 45
_RETRY = 5


def parse_node(node, *, legacy=False):
    if (
        not isinstance(node, dict)
        or set(node) != {"ip", "port", "sha256"}
        or not isinstance(node["sha256"], str)
        or not re.fullmatch("[0-9a-f]{64}", node["sha256"])
    ):
        raise ValueError
    seed = ((node["ip"], node["port"]), bytes.fromhex(node["sha256"]))
    if legacy:
        if not isinstance(node["ip"], str) or scope(node["ip"]) != "wan":
            raise ValueError
    elif not pool_exchange.valid_seed(seed):
        raise ValueError
    return resolve_seed(seed)  # Canonicalize IPv6 before checking for conflicts.


def parse_manifest(data, *, legacy=False):
    if len(data) > MANIFEST_LIMIT:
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
    seeds = list(dict.fromkeys(parse_node(node, legacy=legacy) for node in doc["nodes"]))
    if len({address for address, pin in seeds}) != len(seeds):
        raise ValueError
    return seeds


def seeds(path=None):
    # Never read a peer-supplied file, URL, or the process working directory.
    explicit = path is not None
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
            nodes = parse_manifest(stream.read(MANIFEST_LIMIT + 1), legacy=True)
        # Preserve explicit legacy ZIP exports. Never dial nonstandard ports.
        return nodes if explicit else [s for s in nodes if pool_exchange.valid_seed(s)]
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
    return isinstance(node, _SharedLocalSeed) or scope(node[0][0]) == "lan"


async def _retire(tasks, winner):
    async def retire():
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        replies = await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(r[0].close() for r in replies if isinstance(r, tuple) and r is not winner),
            return_exceptions=True,
        )

    # No model grant is sent until every unused registration is closed.
    cleanup = asyncio.create_task(retire())
    try:
        await asyncio.shield(cleanup)
    except BaseException:
        await cleanup
        if winner:
            await winner[0].close()
        raise


async def _match(node, digest, layers, capacity, relay):
    return await peer.match(
        node,
        digest,
        layers,
        capacity,
        allow_lan=local_seed(node),
        allow_relay=relay,
        preferred_port=47681,
    )


def _ranked(discovery, own):
    # An operator behind NAT uses a LAN endpoint. The public-key order is
    # identical on both sides even when neither operator knows its own WAN IP.
    by_pin = {own[1]: own} if own else {}
    for seed in discovery.snapshot():
        if pool_exchange.valid_seed(seed):
            by_pin.setdefault(seed[1], seed)
    return [by_pin[pin] for pin in sorted(by_pin)]


async def find_live(discovery, own, digest, layers, capacity, relay):
    """Consume snapshots from an independently running, possibly shared Discovery."""
    loop = asyncio.get_running_loop()
    active, due = {}, {}
    arrivals = set()
    next_start = loop.time()
    winner = None

    async def attempt(seed):
        # Hold our own listener open while rotating the other registrations.
        async with asyncio.timeout(None if seed == own else _ROTATE):
            return await _match(seed, digest, layers, capacity, relay)

    try:
        async with asyncio.timeout(_WAIT):
            while True:
                now = loop.time()
                nodes = _ranked(discovery, own)
                arrivals.intersection_update(nodes)
                if len(active) == _SLOTS:
                    arrivals.update(s for s in nodes if s not in due)
                # Re-rank *new* arrivals too. If two waiting volunteers learn
                # of one another, only the lower pin gets an immediate dial.
                due = {
                    seed: due.get(seed, now + min(rank, _SLOTS - 1) * _STAGGER)
                    for rank, seed in enumerate(nodes)
                }
                for seed in sorted(active, key=lambda s: s[1]):
                    task = active[seed]
                    if task.done():
                        if not task.cancelled():
                            try:
                                winner = task.result()
                                return winner
                            except (OSError, ValueError):
                                pass
                        del active[seed]
                        if seed in due:
                            due[seed] = now + _RETRY
                    elif seed not in due and not task.cancelling():
                        task.cancel()

                # Oldest waiting candidates first, so a quiet network cannot
                # occupy every slot indefinitely and starve later arrivals.
                ready = [s for s in due if s not in active and due[s] <= now]
                late = [s for s in ready if s in arrivals]
                if late and len(active) == _SLOTS and now >= next_start:
                    # Rotate the lowest-priority remote slot early. Wait for
                    # shutdown before binding another socket.
                    if not any(t.cancelling() for t in active.values()):
                        victim = max((s for s in active if s != own), key=lambda s: s[1])
                        active[victim].cancel()
                elif ready and len(active) < _SLOTS and now >= next_start:
                    seed = min(late or ready, key=due.get)
                    arrivals.discard(seed)
                    active[seed] = asyncio.create_task(attempt(seed))
                    # Stagger a backlog without resetting anyone else's wait.
                    # A lone local listener must not delay a new lower pin.
                    if len(ready) > 1:
                        next_start = now + _STAGGER
                if active:
                    await asyncio.wait(
                        active.values(), timeout=_POLL, return_when=asyncio.FIRST_COMPLETED
                    )
                else:
                    await asyncio.sleep(_POLL)
    except TimeoutError:
        raise ValueError("等待匹配超时。请确认网络可用，有伙伴共享同一模型且显存充足。") from None
    finally:
        await _retire(active.values(), winner)


async def find(nodes, digest, layers, capacity, relay):
    if not nodes:
        raise ValueError("此版本尚无可用的 CC 发现节点。请使用已接入网络的版本，或自愿提供节点。")

    # Allow the preferred node a head start. A live but empty discovery
    # service must not prevent two clients meeting through another one.
    async def attempt(index, node):
        if index:
            await asyncio.sleep(index)
        return await _match(node, digest, layers, capacity, relay)

    tasks = [asyncio.create_task(attempt(i, node)) for i, node in enumerate(nodes)]
    winner = None

    try:
        for reply in asyncio.as_completed(tasks):
            try:
                winner = await reply
                return winner
            except (OSError, ValueError):
                continue
        raise ValueError("未找到可用算力。可能是发现节点离线、等待超时或对方显存不足，请稍后重试。")
    finally:
        await _retire(tasks, winner)
