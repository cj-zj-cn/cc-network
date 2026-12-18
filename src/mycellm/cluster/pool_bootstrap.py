"""Opt-in CC network bootstrap. Only fresh, directly verified peers reach matching."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
import json
import os
from pathlib import Path
import stat
import tempfile
from threading import Lock
from time import monotonic, time

import httpx

from . import pool_discovery, pool_exchange
from .hall_local import _local_stat
from .peer_helper import Seed, resolve_seed

_URL = (
    "https://raw.githubusercontent.com/cj-zj-cn/cc-network/refs/heads/"
    "codex/windows-cc-v01/discovery/seeds-v1.json"
)
_GITHUB_RETRY = 60
_TICK = 0.5
_REFRESH = 90
_CACHE_TTL = 7 * 86400
_CACHE_SIZE = 32
_PROBES = 4
_CANDIDATES = 64
_HINT_RETRY = 10


async def _download():
    limit = pool_discovery.MANIFEST_LIMIT
    headers = {"Accept-Encoding": "identity", "User-Agent": "CC-Network"}
    async with asyncio.timeout(10):
        async with httpx.AsyncClient(trust_env=False, timeout=6, follow_redirects=False) as client:
            async with client.stream("GET", _URL, headers=headers) as response:
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity") != "identity"
                    or int(response.headers.get("content-length", "0")) > limit
                ):
                    raise ValueError
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        raise ValueError
                    data.extend(chunk)
                return pool_discovery.parse_manifest(data)


def _cache_path():
    base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    return base / "CC Network" / "pool" / "peers-v1.json"


def _load(path):
    try:
        info = _local_stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return {}
        with path.open("rb") as stream:
            data = stream.read(8193)
        if len(data) > 8192:
            return {}
        rows = json.loads(data)
        if not isinstance(rows, list) or len(rows) > _CACHE_SIZE:
            return {}
        now = int(time())
        cached = {}
        for row in rows:
            if not isinstance(row, dict):
                return {}
            seen = row.pop("seen", None)
            if type(seen) is int and now - _CACHE_TTL < seen <= now:
                cached[pool_discovery.parse_node(row)] = seen
        return cached
    except (ValueError, OSError, RecursionError):
        return {}


def cached_seeds() -> list[Seed]:
    """Fresh public address/pin pairs. Callers must still authenticate each connection."""
    return list(_load(_cache_path()))


def _save(path, verified):
    rows = [
        {"ip": ip, "port": port, "sha256": pin.hex(), "seen": seen}
        for ((ip, port), pin), seen in verified
    ]
    try:
        try:
            _local_stat(path.parent)
        except FileNotFoundError:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _local_stat(path.parent)
        temp = tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="ascii", delete=False)
        try:
            with temp:
                json.dump(rows, temp)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    except (ValueError, OSError):
        pass  # A read-only user profile must not prevent a live session.


@dataclass
class _Candidate:
    seen: int = 0  # Wall-clock time for cache expiry, never evidence of liveness.
    due: float = 0
    failures: int = 0
    live: bool = False
    trusted: bool = False
    published: bool = False  # A cached or referred volunteer is not a shared bootstrap.


class Discovery:
    def __init__(self, helper, emit):
        self._helper = helper
        self._emit = emit
        self._visible = ()
        self._published = ()
        own = getattr(helper, "seed", None)
        self._own = (resolve_seed(own),) if own and pool_exchange.valid_seed(own) else ()
        self._bindings = self._own
        self._nodes: dict[Seed, _Candidate] = {}
        self._retired = deque(maxlen=_CANDIDATES)
        self._inbox: dict[Seed, None] = {}
        self._lock = Lock()
        self._replace_after = 0
        self._status = ""
        self._path = _cache_path()

    def snapshot(self) -> list[Seed]:
        # A separate hall job may read this immutable snapshot from its own loop.
        now = monotonic()
        return [seed for seed, expiry in self._visible if expiry > now]

    def bindings(self) -> dict[tuple[str, int], bytes]:
        """Return protected public address pins. A binding alone is not a live peer."""
        return dict(self._bindings)

    def published(self) -> tuple[Seed, ...]:
        """Accepted manifest bindings for ranking, never evidence of liveness."""
        return self._published

    def introduce(self, seeds: Iterable[Seed]) -> None:
        """Queue authenticated referrals from any loop. Only run() can probe them."""
        valid = [
            resolve_seed(seed)
            for seed in islice(seeds, _CANDIDATES)
            if pool_exchange.valid_seed(seed)
        ]
        with self._lock:
            for seed in valid:
                if len(self._inbox) >= _CANDIDATES:
                    break
                self._inbox[seed] = None

    def _publish(self, message):
        # A referral must not substitute another key even for an offline peer.
        trusted = (s for s, node in self._nodes.items() if node.trusted)
        self._bindings = (*self._own, *self._retired, *trusted)
        self._published = tuple(s for s, node in self._nodes.items() if node.published)
        # Allow one refresh interval for queued rechecks. A failed probe removes
        # the peer immediately, even when its previous proof has time left.
        now = monotonic()
        self._visible = tuple(
            (s, node.due + _REFRESH)
            for s, node in self._nodes.items()
            if node.live and node.due + _REFRESH > now
        )
        if self._visible:
            message = f"已验证 {len(self._visible)} 个 CC 节点，等待共享同一模型的伙伴。"
        if message != self._status:
            self._status = message
            self._emit("discovery", message)

    def _active(self):
        helper = self._helper
        if helper is None or helper.exchange is None or helper._closed_helper:
            return None
        reader = helper._transport.reader
        if reader.get_loop() is asyncio.get_running_loop() and not reader.done():
            return helper
        return None

    def _offer(self, seed, seen=0, *, published=False, pending=()):
        if not pool_exchange.valid_seed(seed):
            return
        seed = resolve_seed(seed)
        address, pin = seed
        if self._helper:
            own, key = self._helper.seed
            if address == own or pin == key:
                return
        if any(addr == address and key != pin for addr, key in self._retired):
            return
        superseded = []
        for old, other in self._nodes.items():
            addr, key = old
            if old == seed:
                if published:
                    other.trusted = True
                    other.published = True
                return
            if published and not other.trusted and (addr == address or key == pin):
                superseded.append(old)
                continue
            # No key substitution. A published alternative can recover a
            # known key whose cached IP stopped working. Keep its old binding.
            if addr == address or key == pin and not (published and other.seen):
                return
        # Only discard hints once every trusted binding has been checked.
        for old in superseded:
            del self._nodes[old]
        if len(self._nodes) >= _CANDIDATES:
            # Allow slow turnover of failed, never-verified hints. Only reviewed
            # entries can evict a trusted binding. Never replace an active probe.
            if not published and monotonic() < self._replace_after:
                return
            failed = [
                (s, n)
                for s, n in self._nodes.items()
                if n.failures and (published or not n.trusted) and s not in pending
            ]
            if not failed:
                return
            old, node = min(failed, key=lambda pair: (pair[1].trusted, pair[1].seen))
            if node.trusted:
                self._retired.append(old)
            if not published:
                self._replace_after = monotonic() + _HINT_RETRY
            del self._nodes[old]
        self._nodes[seed] = _Candidate(seen, trusted=published or bool(seen), published=published)

    async def _probe(self, seed):
        helper = self._active()
        if helper is not None:
            try:
                return await pool_exchange.probe(seed, helper=helper)
            except asyncio.CancelledError:
                # Closing the volunteer socket cancels its pending futures.
                # An independent sharing job can still make outbound queries.
                if asyncio.current_task().cancelling():
                    raise
            except TimeoutError:
                if helper.seed == helper.local_seed:
                    raise
                # NAT may rewrite our mapped source port. Try once anonymously.
        return await pool_exchange.probe(seed)

    def _verified(self, seed, hints, now, pending):
        for other, previous in self._nodes.items():
            if other[1] == seed[1]:
                previous.seen = 0
        node = self._nodes[seed]
        node.trusted = True
        node.live, node.failures = True, 0
        node.seen, node.due = int(time()), now + _REFRESH
        for hint in hints:
            self._offer(hint, pending=pending)

    async def run(self):
        """Start only on opt-in. The caller owns this task and the helper's lifetime."""
        self._nodes.clear()
        self._retired.clear()
        self._replace_after = 0
        for seed, seen in _load(self._path).items():
            self._offer(seed, seen)
        try:
            for seed in pool_discovery.seeds():
                self._offer(seed, published=True)
        except ValueError:
            pass  # An invalid legacy file cannot block the independent HTTPS path.
        self._publish("正在寻找 CC 节点…")
        pending = {}
        github_at = 0
        try:
            while True:
                with self._lock:
                    inbox, self._inbox = self._inbox, {}
                for seed in inbox:
                    self._offer(seed, pending=pending.values())
                if helper := self._active():
                    for seed in helper.exchange.recent():
                        self._offer(seed, pending=pending.values())
                now = monotonic()
                live = {seed[1] for seed in self.snapshot()}
                # Try every known contact once before HTTPS. Slow probes can
                # outlast the first retry delay, so don't wait for an empty
                # queue when all contacts have already failed.
                if (
                    not live
                    and now >= github_at
                    and len(pending) < _PROBES
                    and None not in pending.values()
                    and all(node.failures for node in self._nodes.values())
                ):
                    pending[asyncio.create_task(_download())] = None
                probing = {seed[1] for seed in pending.values() if seed is not None}
                for seed, node in sorted(self._nodes.items(), key=lambda item: item[1].due):
                    if len(pending) >= _PROBES or node.due > now:
                        break
                    pin = seed[1]
                    if pin not in probing and (node.live or pin not in live):
                        probing.add(pin)
                        pending[asyncio.create_task(self._probe(seed))] = seed
                if not pending:
                    await asyncio.sleep(_TICK)
                    continue
                done, _ = await asyncio.wait(
                    pending, timeout=_TICK, return_when=asyncio.FIRST_COMPLETED
                )
                if not done:
                    continue
                now = monotonic()
                changed = False
                message = "暂未验证到可用的 CC 节点，将自动重试。"
                for task in done:
                    seed = pending.pop(task)
                    if seed is None:
                        github_at = now + _GITHUB_RETRY
                        try:
                            published = task.result()
                        except (httpx.HTTPError, OSError, ValueError, RecursionError):
                            message = "暂时无法读取 GitHub 节点清单，将自动重试。"
                        else:
                            for entry in published:
                                self._offer(entry, published=True, pending=pending.values())
                            for probe, target in pending.items():
                                if target not in self._nodes:
                                    probe.cancel()
                            if not published:
                                message = "GitHub 首批节点清单为空，将自动重试。"
                            elif any(node.due <= now for node in self._nodes.values()):
                                message = "正在验证 CC 节点…"
                        continue
                    # A superseded probe still counts towards the concurrency
                    # limit until it settles. Even a late success is obsolete.
                    if seed not in self._nodes:
                        if not task.cancelled():
                            task.exception()
                        continue
                    try:
                        hints = task.result()
                    except (OSError, ValueError, asyncio.CancelledError):
                        node = self._nodes[seed]
                        node.live = False
                        node.failures = min(5, node.failures + 1)
                        node.due = now + 10 * 2 ** (node.failures - 1)
                    else:
                        self._verified(seed, hints, now, pending.values())
                        changed = True
                if changed:
                    verified = [(s, c.seen) for s, c in self._nodes.items() if c.seen]
                    verified.sort(key=lambda item: item[1], reverse=True)
                    _save(self._path, verified[:_CACHE_SIZE])
                self._publish(message)
        finally:
            self._visible = ()
            self._published = ()
            self._bindings = self._own
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
