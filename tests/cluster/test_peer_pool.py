"""Independent model lookup, agreement and inference over pinned loopback QUIC."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import directory_sync, gpu_lease, peer, pool_bootstrap, pool_discovery
from mycellm.cluster import public_directory, public_inference, public_pool
from mycellm.cluster.gguf import Model
from tests.cluster.test_public_pool import Worker


async def wait_for(condition):
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.05)


@pytest.fixture
def local(monkeypatch, tmp_path):
    async def open_worker(route, resources):
        return Worker(route.index)

    async def no_internet():
        pytest.fail("a healthy volunteer must suffice")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(public_inference.Route, "_open_worker", open_worker)
    monkeypatch.setattr(gpu_lease, "reserve", nullcontext)
    monkeypatch.setattr(peer, "device_key", Ed25519PrivateKey.generate)
    monkeypatch.setattr(pool_discovery, "local_seed", lambda seed: True)
    monkeypatch.setattr(pool_discovery.pool_exchange, "valid_seed", lambda seed: seed[0][0] == "127.0.0.1")
    monkeypatch.setattr(pool_bootstrap, "cached_seeds", lambda: [])
    monkeypatch.setattr(pool_bootstrap, "_download", no_internet)
    return Model(tmp_path / "tiny.gguf", "c" * 64, "Qwen2", "Q4_K_M", 2048, 1024, (128,) * 3, 32)


async def test_discover_agree_and_continue_without_helpers(local, monkeypatch):
    entry = await peer.assist("127.0.0.1", allow_match=True)
    host = await peer.assist("127.0.0.1", allow_match=True)
    tasks, jobs, learned = [], [], []

    def join(seed):
        log = []
        job = SimpleNamespace(session=None, log=log, emit=lambda *event: log.append(event))
        jobs.append(job)
        discovery = SimpleNamespace(snapshot=lambda: [seed], introduce=learned.extend)
        tasks.append(asyncio.create_task(public_pool.contribute(
            job, local, 80, False, discovery, None, 1, ("GPU", 1 << 30), True
        )))

    try:
        # Make the first volunteer a bootstrap only. It has no federated counts.
        await entry.federation.close()
        entry.federation.configured = (host.seed,)
        monkeypatch.setattr(pool_discovery, "seeds", lambda: [entry.seed])
        join(host.seed)
        await wait_for(lambda: ("pool_seed", host.seed) in jobs[0].log)
        assert await public_pool.status(entry.seed, local.digest) == (0, 0, 0, 0)
        result, reason = await public_pool.browse_hall([local.digest])
        assert not reason and result[local.digest] == (1, 0, 1, 3)
        join(entry.seed)
        join(entry.seed)
        await wait_for(lambda: all(j.session and j.session.ready for j in jobs))
        assert all(("pool_seed", host.seed) in j.log for j in jobs)
        assert ("pool_mode", ("peers", 2)) in jobs[-1].log
        assert host.seed in learned
        assert all(link.route == "punch" for j in jobs for link in j.session.links)
        await entry.close()
        async with asyncio.timeout(10):
            assert await jobs[1].session.ask("17 + 25") == "42"
        await host.close()
        await wait_for(lambda: all(("pool_mode", ("direct", 0)) in j.log for j in jobs))
        for job in jobs:
            own, members = [event[1] for event in job.log if event[0] == "pool_nodes"][-1]
            assert len(members) == 3 and own in {m.pin for m in members}
            assert all(m.gpu == "GPU" for m in members)
        async with asyncio.timeout(10):
            assert await jobs[2].session.ask("17 + 25") == "42"
        tasks[0].cancel()
        await wait_for(lambda: all(j.session is None for j in jobs))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await entry.close()
        await host.close()


@pytest.mark.parametrize("legacy", [True, False])
async def test_idle_clients_converge_when_separate_pools_meet(local, legacy, monkeypatch):
    # Keep the legacy preference fixed even when it discovers the new contact.
    monkeypatch.setattr(public_pool, "sources", lambda d, *_: d.snapshot())
    helpers = [await peer.assist("127.0.0.1", allow_match=True) for _ in range(2)]
    tag = int.from_bytes(directory_sync.model_tag(local.digest))
    near, far = sorted(helpers, key=lambda h: tag ^ int.from_bytes(h.seed[1]))
    if legacy:
        await far.dht.close()
    seeds, events, tasks = [[far.seed], [near.seed]], [[], []], []
    try:
        for known, log in zip(seeds, events):
            job = SimpleNamespace(session=None, emit=lambda *event, log=log: log.append(event))
            tasks.append(asyncio.create_task(public_pool.contribute(
                job, local, 80, False, SimpleNamespace(snapshot=known.copy), None,
                1, ("GPU", 1 << 30), True,
            )))
        await wait_for(lambda: all(("pool_seed", s[0]) in log for s, log in zip(seeds, events)))
        assert ("pool_mode", ("legacy", 0) if legacy else ("peers", 1)) in events[0]
        seeds[0].append(near.seed)
        seeds[1].append(far.seed)
        await wait_for(lambda: ("pool_seed", near.seed) in events[0])
        assert ("pool_seed", far.seed) not in events[1]
        assert any(e[0] == "pool_mode" and e[1][0] == "peers" for e in events[0])
        assert await public_pool.status(near.seed, local.digest) == (2, 0, 2, 3)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for helper in helpers:
            await helper.close()


@pytest.mark.parametrize("both_volunteer", [False, True])
async def test_volunteer_rejoins_shared_directory_after_local_start(
    local, monkeypatch, both_volunteer
):
    """A NAT'd volunteer's helper can answer first and be unreachable by the other GPU."""
    local = replace(local, layer_bytes=(128,) * 48)

    class TwoPartWorker(Worker):
        async def tail(self, data):
            assert self.slot == 1 and data.startswith(b"\x00\x3c")
            self.position += len(data) // (2 * self.width)
            return 42 if self.position <= 2 else -1

    async def open_worker(route, resources):
        worker = TwoPartWorker(route.index)
        worker.layers = route.model.layers
        worker.loaded_layers = route.counts[route.index]
        return worker

    monkeypatch.setattr(public_inference.Route, "_open_worker", open_worker)
    helpers = [await peer.assist("127.0.0.1", allow_match=True) for _ in range(3)]
    tag = int.from_bytes(directory_sync.model_tag(local.digest))
    own, second, entry = sorted(helpers, key=lambda h: tag ^ int.from_bytes(h.seed[1]))
    tasks, jobs = [], []
    known = []
    try:
        other = (second.seed, known, 16) if both_volunteer else (None, [entry.seed], 16)
        for private, visible, capacity in ((own.seed, known, 33), other):
            events = []
            job = SimpleNamespace(session=None, log=events, emit=lambda *e, log=events: log.append(e))
            jobs.append(job)
            # A mapped listener may not receive ordinary discovery replies.
            snapshot = list if both_volunteer else visible.copy
            discovery = SimpleNamespace(snapshot=snapshot, published=visible.copy)
            tasks.append(asyncio.create_task(public_pool.contribute(
                job, local, 95, True, discovery, private, capacity, ("GPU", 7 << 30), True
            )))
        await wait_for(lambda: all(
            any(e[0] == "pool_nodes" and len(e[1][1]) == 1 for e in job.log) for job in jobs
        ))
        assert ("pool_seed", own.seed) in jobs[0].log
        assert ("pool_seed", second.seed if both_volunteer else entry.seed) in jobs[1].log

        # Each local pin wins plain XOR over the shared entry, which may be empty.
        known.append(entry.seed)
        await wait_for(lambda: all(j.session and j.session.ready for j in jobs))
        assert not own.directory.devices and not second.directory.devices
        assert len(entry.directory.devices) == 2
        assert all(("pool_seed", entry.seed) in j.log for j in jobs)
        assert sorted(jobs[0].session.counts) == [15, 33]
        if both_volunteer:
            # The next refresh must leave each granted route and its workers alone.
            sessions = [j.session for j in jobs]
            known[:] = [own.seed, second.seed]
            await asyncio.sleep(6.25)
            assert sessions == [j.session for j in jobs]
            assert all(j.session.ready for j in jobs)
        async with asyncio.timeout(6):
            assert await jobs[1].session.ask("17 + 25") == "42"
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for helper in helpers:
            await helper.close()


async def test_shared_entry_survives_closer_hints_but_still_needs_a_valid_pin(local):
    helpers = [await peer.assist("127.0.0.1", allow_match=True) for _ in range(5)]
    try:
        tag = int.from_bytes(directory_sync.model_tag(local.digest))
        own, *hints, entry = sorted((h.seed for h in helpers), key=lambda s: tag ^ int.from_bytes(s[1]))
        bindings = {entry[0]: entry[1]}
        discovery = SimpleNamespace(
            snapshot=hints.copy, published=lambda: (entry,), bindings=bindings.copy,
        )
        search = public_pool._Search(discovery, own, local.digest)
        contacts, providers = await search.locate()
        assert contacts[0] == entry and not providers
        assert search.should_move(own, contacts, [own], alone=True)
        assert not search.should_move(own, contacts, [own], alone=False)
        assert not search.should_move(entry, contacts, [own], alone=True)
        assert not search.should_move(own, [own], [own], alone=True)
        search.retry_after[entry] = asyncio.get_running_loop().time() + 60
        assert entry not in (await search.locate())[0]
        search.retry_after.clear()
        bindings[entry[0]] = bytes(32)
        assert entry not in (await search.locate())[0]
    finally:
        for helper in helpers:
            await helper.close()


async def test_published_pin_survives_offline_discovery_and_dht_referrals(local):
    entry = await peer.assist("127.0.0.1", allow_match=True)
    changed = await peer.assist("127.0.0.1", allow_match=True)
    try:
        entry.federation.configured = (changed.seed,)
        known = SimpleNamespace(snapshot=lambda: [entry.seed], bindings=lambda: {changed.seed[0]: bytes(32)})
        search = public_pool._Search(known, None, local.digest)
        assert await search.locate() == ([entry.seed], [])
        assert changed.seed not in search.recent
    finally:
        await entry.close()
        await changed.close()


async def test_unsolicited_grant_never_starts_a_worker(local):
    incoming = asyncio.StreamReader()
    path = bytes(16)
    incoming.feed_data(b"A" + public_directory.ASSIGNMENT.pack(path, 1, 2)
                       + b"\0\x02\0\x01" + bytes(public_directory.EDGE_SIZE))
    channel = SimpleNamespace(read=incoming.readexactly, write=lambda raw: None)
    events = []
    job = SimpleNamespace(session=None, emit=lambda *event: events.append(event))
    async with asyncio.timeout(2):
        with pytest.raises(ValueError, match="未经本机确认"):
            await public_pool._participate(
                channel, None, peer.device_key(), local, 80, 1, False, job,
                negotiated=True, roster=True,
            )
    assert job.session is None
    assert all(e[0] != "pool_plan" for e in events)
