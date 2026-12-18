"""The model hall's persistent contribution and directory client."""

from __future__ import annotations

import asyncio
import hashlib
import struct
from contextlib import AsyncExitStack, asynccontextmanager

import httpx

from . import directory_sync, gpu_lease, peer, pool_bootstrap, pool_discovery, pool_roster
from . import model_dht, pool_agreement
from . import public_directory as protocol
from .paired import _model_key
from .public_inference import Route


@asynccontextmanager
async def _connect(seed, relay):
    endpoint, address, pin = peer.pool_endpoint(seed, pool_discovery.local_seed(seed), relay)
    try:
        async with asyncio.timeout(peer.CONNECT_TIMEOUT):
            await endpoint.helper.establish(endpoint.transport, pin)
        yield endpoint.helper, pin
    finally:
        await endpoint.shutdown()


async def status(seed, digest):
    async with _connect(seed, True) as (channel, pin):
        async with asyncio.timeout(peer.CONNECT_TIMEOUT):
            channel.write(b"S\x01" + directory_sync.model_tag(digest))
            return protocol.STATUS.unpack(await channel.read(protocol.STATUS.size))


# Reserve time for known directories, a manifest fallback and new directories
# within one 12-second refresh. A single stalled seed cannot consume a phase.
_BROWSE_PHASE = 4
_BROWSE_STAGGER = 0.3
_BROWSE_SLOTS = 4
# Separate cursors for downloaded seeds (0), known seeds (1), and known + active (2).
_browse_offsets = {}
_INCOMPATIBLE = "目录版本不兼容"


async def _browse_seeds(seeds, digests, preferred=0):
    slots = asyncio.Semaphore(_BROWSE_SLOTS)
    tail = seeds[preferred:]
    if len(seeds) > _BROWSE_SLOTS:
        offset = _browse_offsets.get(preferred, 0) % len(tail)
        seeds = seeds[:preferred] + tail[offset:] + tail[:offset]

    # A shared gate preserves queue order even with low-resolution Windows timers.
    ready = asyncio.Event()
    timer = asyncio.get_running_loop().call_later(_BROWSE_STAGGER, ready.set)

    async def query(index, seed):
        if index:
            # Prefer the packaged directory if it answers promptly. An isolated
            # local helper can otherwise win every race with an empty snapshot.
            await ready.wait()
        async with slots, asyncio.timeout(_BROWSE_PHASE / 2), _connect(seed, True) as (channel, _):
            channel.limit = 1024
            channel.write(b"V\x01" + bytes((len(digests),)))
            try:
                if await channel.read(1) != b"+":
                    return None
            except (ConnectionError, EOFError):
                # Older matching helpers close on the V header before receiving any model tags.
                return None
            channel.write(b"".join(directory_sync.model_tag(digest) for digest in digests))
            raw = await channel.read(len(digests) * protocol.STATUS.size)
            return dict(zip(digests, protocol.STATUS.iter_unpack(raw), strict=True))

    reason = "目录未响应"
    tasks = [asyncio.create_task(query(i, seed)) for i, seed in enumerate(seeds)]
    try:
        async with asyncio.timeout(_BROWSE_PHASE):
            for reply in asyncio.as_completed(tasks):
                try:
                    statuses = await reply
                except (OSError, EOFError, ValueError, RuntimeError, struct.error):
                    continue
                if statuses is not None:
                    return statuses, ""
                reason = _INCOMPATIBLE
    except TimeoutError:
        pass
    finally:
        timer.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if len(seeds) > _BROWSE_SLOTS:
        _browse_offsets[preferred] = offset + _BROWSE_SLOTS
    return {}, reason


async def browse_report(digests, own=None):
    """Read the first authenticated directory snapshot without enrolling a device."""
    digests = tuple(dict.fromkeys(digests))[:64]
    if not digests:
        return {}, ""

    reason = "节点清单为空"
    try:
        published = pool_discovery.seeds()
    except ValueError:
        published = []
        reason = "节点清单读取失败"
    # Give a running session a slot even if many packaged seeds are offline.
    first = pool_discovery.combine(published[:1], own)
    known = {seed[0]: seed for seed in first}
    # A stale cache entry must never substitute a different pin for a known address.
    for seed in [*published[1:], *pool_bootstrap.cached_seeds()]:
        known.setdefault(seed[0], seed)
    if known:
        statuses, reason = await _browse_seeds(list(known.values()), digests, max(1, len(first)))
        if statuses:
            return statuses, ""

    try:
        async with asyncio.timeout(_BROWSE_PHASE):
            downloaded = await pool_bootstrap._download()
    except (OSError, ValueError, RecursionError, httpx.HTTPError):
        return {}, reason if known else "节点清单读取失败"
    fresh = [seed for seed in downloaded if seed[0] not in known]
    if fresh:
        statuses, error = await _browse_seeds(fresh, digests)
        if statuses or reason != _INCOMPATIBLE:
            return statuses, error
    return {}, reason


async def browse(digests, own=None):
    """Return only the model status map for callers that don't display diagnostics."""
    statuses, _ = await browse_report(digests, own)
    return statuses


def sources(discovery, own, digest):
    # Rendezvous ranking gives all devices with the same model and reachable
    # volunteers the same preference, while spreading models among volunteers.
    model = directory_sync.model_tag(digest)
    return sorted(pool_discovery._ranked(discovery, own),
                  key=lambda node: hashlib.sha256(model + node[1]).digest())


async def browse_hall(digests, own=None):
    """Fill gaps in the first aggregate snapshot using verified model providers."""
    digests = tuple(dict.fromkeys(digests))[:64]
    statuses, reason = await browse_report(digests, own)
    missing = [d for d in digests if not statuses.get(d, (0,))[0]]
    if not missing:
        return statuses, reason
    try:
        published = pool_discovery.seeds()
    except ValueError:
        published = []
    seeds = pool_discovery.combine(published, own) + list(pool_bootstrap.cached_seeds())
    bindings = dict(reversed(seeds))
    if not seeds:
        return statuses, reason

    async def fill(digest):
        # Only request the public aggregate. Never sum overlapping snapshots.
        _, providers = await model_dht.lookup(
            seeds, directory_sync.model_tag(digest), own=own, timeout=2, bindings=bindings
        )
        if providers:
            snapshot, _ = await _browse_seeds(list(providers), (digest,))
            if snapshot.get(digest, (0,))[0]:
                statuses.update(snapshot)

    # The selected model comes first. Bound the network cost of a long catalog.
    await asyncio.gather(*(fill(d) for d in missing[:2]))
    return statuses, reason if not statuses else ""


class _Search:
    """Keep verified contacts across a lost bootstrap, rechecking before each use."""

    def __init__(self, discovery, own, digest):
        self.discovery, self.own, self.digest = discovery, own, digest
        self.tag = directory_sync.model_tag(digest)
        self.recent = ()
        self.retry_after = {}
        self.published = frozenset()

    def available(self, seeds):
        now = asyncio.get_running_loop().time()
        self.retry_after = {s: end for s, end in self.retry_after.items() if end > now}
        return [s for s in seeds if s not in self.retry_after]

    def known(self):
        return self.available(sources(self.discovery, self.own, self.digest))

    def rank(self, seed):
        # Both ends must prefer the same rendezvous. A volunteer can reach its
        # own listener even when the other GPU has no route back to it.
        return seed not in self.published, int.from_bytes(seed[1]) ^ int.from_bytes(self.tag)

    def should_move(self, current, contacts, providers, *, alone):
        if providers and self.rank(providers[0]) < self.rank(current):
            return True
        # Our own registration makes an isolated helper advertise this model.
        # If no other provider is visible, meet at a verified shared entry even
        # when it is still empty. Never move a group to an empty directory.
        return (
            alone and current == self.own and current not in self.published
            and not any(s != current for s in providers)
            and any(s in self.published for s in contacts)
        )

    async def locate(self):
        seeds = self.known() + self.available(self.recent)
        if hasattr(self.discovery, "published"):
            self.published = frozenset(self.discovery.published())
        # An inbound volunteer socket may miss discovery replies while an
        # outbound pinned QUIC connection works. Probe a common entry directly.
        shared = self.available(self.published)
        bootstrap = min(shared, key=self.rank, default=None)
        if bootstrap and (self.own or bootstrap in seeds):
            seeds.insert(0, bootstrap)
        bindings = {address: pin for address, pin in self.retry_after}
        bindings.update(self.recent)
        if hasattr(self.discovery, "bindings"):
            bindings.update(self.discovery.bindings())
        contacts, providers = await model_dht.lookup(
            seeds, self.tag, own=self.own, bindings=bindings, bootstrap=bootstrap,
        )
        if hasattr(self.discovery, "bindings"):
            # Discovery may have verified a published binding while we were waiting.
            latest = self.discovery.bindings()
            contacts = tuple(s for s in contacts if s == self.own or latest.get(s[0], s[1]) == s[1])
            providers = tuple(s for s in providers if s in contacts)
        if contacts:
            self.recent = contacts
            if hasattr(self.discovery, "introduce"):
                self.discovery.introduce(contacts)
        # Only rank verified K1 replies. Active providers still precede empty
        # contacts, and an absent manifest leaves the ordinary XOR order intact.
        return (sorted(self.available(contacts), key=self.rank),
                sorted(self.available(providers), key=self.rank))


async def contribute(job, model, percent, relay, discovery, own, capacity, gpu_info=None,
                     use_peers=False):
    key = peer.device_key()
    loop = asyncio.get_running_loop()
    search = _Search(discovery, own, model.digest)
    auto = use_peers and gpu_info is not None
    while True:
        candidates = search.known()
        contacts, providers = [], []
        if auto:
            contacts, providers = await search.locate()
            if contacts:
                candidates = list(dict.fromkeys(providers + contacts))
            else:
                # A failed refresh cannot downgrade a recently verified volunteer.
                candidates = [s for s in candidates if s not in search.recent]
        for seed in candidates:
            joined = False
            negotiated = bool(contacts)
            try:
                async with _connect(seed, relay) as (channel, pin):
                    roster = await _enroll(channel, pin, key, model, relay, capacity, gpu_info, negotiated)
                    joined = True
                    job.emit("pool_seed", seed)
                    job.emit("pool_mode", ("peers" if negotiated else "legacy", len(contacts)))

                    def preferred():
                        current = search.known()
                        return current[0] if current else seed

                    await _participate(channel, seed, key, model, percent, capacity, relay, job,
                                       preferred=None if negotiated else preferred, roster=roster,
                                       negotiated=negotiated, search=search if auto else None)
            except (OSError, EOFError, ValueError, RuntimeError):
                search.retry_after[seed] = loop.time() + 10
                if joined:
                    job.emit("pool_wait", "公共算力池连接暂时中断，正在重新加入…")
                else:
                    job.emit("pool_rejected", "算力登记失败，请检查目录版本和连接。正在自动重试…")
            else:
                break
        await asyncio.sleep(2)


async def _enroll(channel, pin, key, model, relay, capacity, gpu_info=None, negotiated=False) -> bool:
    """Return whether this registration negotiated contributor details."""
    public = key.public_key().public_bytes_raw()
    raw = protocol.JOIN.pack(directory_sync.model_tag(model.digest), _model_key(model),
                             model.layers, capacity, public)
    channel.limit = 16384
    async with asyncio.timeout(peer.CONNECT_TIMEOUT):
        channel.write((b"C" if negotiated else b"N") + bytes((relay,)) + raw)
        challenge = await channel.read(32)
        if negotiated:
            if gpu_info is None or not challenge.startswith(pool_agreement.CHALLENGE_PREFIX):
                raise ValueError("节点没有启用分层协商")
            channel.limit += pool_agreement.MAX_BYTES
        channel.write(key.sign(protocol.proof(challenge, raw, pin)))
        if await channel.read(1) != b"+":
            raise ConnectionError("公共算力池登记失败")
        if gpu_info is not None and (negotiated or challenge.startswith(pool_roster.PREFIX)):
            channel.limit += pool_roster.MAX_BYTES
            channel.write(b"U" + pool_roster.encode_info(*gpu_info))
            return True
        return False


async def _read(channel, model, capacity, status_tag=b"S", negotiated=False):
    tag = await channel.read(1)
    if tag == status_tag:
        status = protocol.STATUS.unpack(await channel.read(protocol.STATUS.size))
        nodes = await pool_roster.read_nodes(channel) if tag == b"L" else None
        value = status, nodes, await pool_agreement.read_ballot(channel) if negotiated else None
    elif tag == b"X":
        value = await channel.read(16)
    elif tag == b"A":
        path, index, size = protocol.ASSIGNMENT.unpack(await channel.read(protocol.ASSIGNMENT.size))
        if not 2 <= size <= protocol.MAX_PARTS or not 0 <= index < size:
            raise ValueError("公共路径的节点分配无效")
        counts = struct.unpack(f"!{size}H", await channel.read(2 * size))
        if min(counts) < 1 or sum(counts) != model.layers or counts[index] > capacity:
            raise ValueError("公共路径的层数分配无效")
        edges = []
        for _ in range(1 if index else size - 1):
            edge = await channel.read(protocol.EDGE_SIZE)
            edges.append((edge[:32], edge[32:]))
        value = path, index, counts, edges
    else:
        raise ValueError("公共算力池协议不兼容")
    return tag, value


async def _participate(channel, seed, key, model, percent, capacity, relay, job, *,
                       preferred=None, roster=False, negotiated=False, search=None):
    own_pin = hashlib.sha256(key.public_key().public_bytes_raw()).digest()
    status_tag = b"L" if roster else b"S"
    received = asyncio.Event()
    work = path = agreement = None
    alone = False
    route_nodes = ()

    async def heartbeat():
        while True:
            # Only one list may be in flight. QUIC pings alone cannot prove
            # that the directory is still serving membership updates.
            received.clear()
            channel.write(status_tag)
            async with asyncio.timeout(2 * peer.CONNECT_TIMEOUT):
                await received.wait()
            await asyncio.sleep(2)

    async def refresh_contacts():
        await asyncio.sleep(6)
        if work is None and agreement is None:
            return await search.locate()
        return (), ()

    def read_next():
        return asyncio.create_task(_read(channel, model, capacity, status_tag, negotiated))

    job.emit("pool_wait", "已加入公共算力池，等待可用层段…")
    if not roster:
        job.emit("pool_nodes", (own_pin, None))
    poll = asyncio.create_task(heartbeat())
    inbox = read_next()
    refresh = asyncio.create_task(refresh_contacts()) if search else None
    try:
        while True:
            tasks = [inbox, poll]
            if refresh:
                tasks.append(refresh)
            if work:
                tasks.append(work)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if inbox in done:
                tag, value = inbox.result()
                inbox = read_next()
                if tag == status_tag:
                    received.set()
                    status, nodes, ballot = value
                    job.emit("pool_status", (model.digest, status))
                    if roster:
                        job.emit("pool_nodes", (own_pin, nodes))
                    if not work and preferred and preferred() != seed:
                        return
                    if not work and negotiated:
                        if ballot.members.get(own_pin, capacity) != capacity:
                            raise ValueError("本机可用层数与登记不符")
                        alone = status[0] == 1 and ballot.members == {own_pin: capacity}
                        raw, agreement = pool_agreement.vote(ballot, model.layers, own_pin)
                        if raw:
                            pins = dict(agreement.plan)
                            route_nodes = tuple(n for n in nodes if n.pin in pins)
                            channel.write(raw)
                elif tag == b"X" and value == path and work and not work.cancelling():
                    work.cancel()
                elif tag == b"A":
                    if work:
                        raise ValueError("上一条推理路径仍在使用")
                    if negotiated:
                        if agreement is None:
                            raise ValueError("未经本机确认的分层方案")
                        agreement.validate(value, own_pin)
                        agreement = None
                    path = value[0]
                    work = asyncio.create_task(
                        _serve(channel, seed, key, model, percent, relay, value, job, negotiated)
                    )
            if poll in done:
                poll.result()
            if refresh in done:
                contacts, providers = refresh.result()
                # A fresh roster or grant may have arrived in this same iteration.
                if contacts and not work and agreement is None and (
                    not negotiated or search.should_move(seed, contacts, providers, alone=alone)
                ):
                    return
                refresh = asyncio.create_task(refresh_contacts())
            if work in done:
                try:
                    if work.cancelled():
                        raise ConnectionError("分层路径已撤销")
                    work.result()
                except (OSError, ValueError, RuntimeError, ExceptionGroup):
                    job.emit("pool_wait", "共同推理路径已中断，正在等待重新分配…")
                else:
                    job.emit("pool_wait", "正在等待公共算力池分配可用路径…")
                channel.write(b"F" + path)
                work = path = None
    except (ConnectionError, TimeoutError, EOFError):
        # No fresh matches or global totals while disconnected. An authenticated
        # route that already loaded its layers can use its own QUIC streams.
        if (negotiated and work and not work.done() and not work.cancelling()
                and job.session and job.session.ready
                and all(link.route in ("punch", "direct") for link in job.session.links)):
            session = job.session
            session.state = lambda tag: None
            channel.close()
            for task in (poll, inbox, refresh):
                if task:
                    task.cancel()
            job.emit("pool_mode", ("direct", 0))
            job.emit("pool_status", (model.digest, (len(session.counts), 1, model.layers, model.layers)))
            job.emit("pool_nodes", (own_pin, route_nodes))
            await asyncio.wait([work])
        raise
    finally:
        job.emit("pool_status", (model.digest, None))
        tasks = [poll, inbox] + ([refresh] if refresh else []) + ([work] if work else [])
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _serve(channel, seed, key, model, percent, relay, assignment, job, negotiated=False):
    path, index, counts, edges = assignment
    job.emit("pool_plan", (counts[index], len(counts), sum(counts[:index])))
    async with AsyncExitStack() as resources:
        resources.enter_context(gpu_lease.reserve())

        async def connect(token, pin):
            link = await peer.pool_edge(seed, token, pin, key=key, head=index == 0,
                                        relay=relay, allow_lan=pool_discovery.local_seed(seed))
            resources.push_async_callback(link.close)
            return link

        async with asyncio.TaskGroup() as group:
            links = [group.create_task(connect(token, pin)) for token, pin in edges]
        def report(tag):
            try:
                channel.write(tag + path)
            except ConnectionError:
                # A busy/idle notification can race a control connection loss.
                if not negotiated or tag == b"R":
                    raise

        job.session = Route(model, percent, path, index, counts, [link.result() for link in links],
                            job.emit, report)
        try:
            await job.session.run()
        finally:
            job.session = None
