"""Discovery through signed loopback exchanges and simulated offline manifests."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from mycellm.cluster import directory_sync, pool_bootstrap, pool_discovery, pool_exchange
from tests.cluster.test_pool_bootstrap import (
    ENTRY,
    NEIGHBOR,
    THIRD,
    manifest,
    running,
    until,
    volunteer,
)
from tests.cluster.test_pool_exchange import wait_known

pytest_plugins = ["tests.cluster.test_pool_exchange", "tests.cluster.test_pool_bootstrap"]


@pytest.fixture(autouse=True)
def no_directory_sync(monkeypatch):
    # The loopback interface translates PEX datagrams only.
    monkeypatch.setattr(directory_sync.Federation, "start", lambda self: None)


@asynccontextmanager
async def active(service):
    task = asyncio.create_task(service.run())
    try:
        async with asyncio.timeout(3):
            yield
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_signed_replies_rotate_through_verified_volunteers(network):
    hub = await network("1.1.1.1")
    members = [await network(f"8.8.8.{n}") for n in range(1, 14)]
    for member in members:
        await pool_exchange.probe(hub.seed, helper=member)
        await wait_known(hub, member.seed)

    # Two volunteers refreshing at the same interval should each see both
    # halves, even if their requests always arrive in the same order.
    learned = {member: set() for member in members[:2]}
    for _ in range(2):
        for caller, contacts in learned.items():
            reply = await pool_exchange.probe(hub.seed, helper=caller)
            assert len(set(reply)) == len(reply) == 6
            contacts.update(reply)
    for caller, contacts in learned.items():
        assert contacts == {m.seed for m in members if m != caller}
    anonymous = [await pool_exchange.probe(hub.seed) for _ in range(3)]
    assert {s for reply in anonymous for s in reply} == {m.seed for m in members}


async def test_exchange_direct_calls_also_enforce_fixed_public_endpoints(network, monkeypatch):
    hub = await network("1.1.1.1")

    def unexpected(*args):
        pytest.fail("attempted an invalid destination")

    monkeypatch.setattr(hub._transport, "sendto", unexpected)
    for address in [("192.168.1.3", 47681), ("1.1.1.2", 47682)]:
        with pytest.raises(ValueError):
            await hub.exchange.query((address, THIRD[1]))


async def test_failed_recheck_stops_advertising_contact_without_unpinning(network, monkeypatch):
    hub, old = await network("1.1.1.1"), await network("8.8.8.8")
    await pool_exchange.probe(old.seed, helper=hub)
    assert await pool_exchange.probe(hub.seed) == [old.seed]
    with monkeypatch.context() as offline:
        offline.setattr(old._transport, "sendto", lambda *_: None)
        offline.setattr(pool_exchange, "_TIMEOUT", 0.1)
        with pytest.raises(TimeoutError):
            await pool_exchange.probe(old.seed, helper=hub)
    assert await pool_exchange.probe(hub.seed) == []
    copied = hub.exchange.bindings()
    assert copied == dict([hub.seed, old.seed])
    copied.clear()
    await old.close()
    replacement = await network("8.8.8.8")
    await pool_exchange.probe(hub.seed, helper=replacement)
    # The ACK and subsequent request use the same UDP socket.
    await pool_exchange.probe(hub.seed, helper=replacement)
    assert await pool_exchange.probe(hub.seed) == []
    with pytest.raises(ValueError):
        await hub.exchange.query(replacement.seed)
    assert hub.exchange.bindings() == dict([hub.seed, old.seed])
    later = pool_exchange.monotonic() + 3600
    monkeypatch.setattr(pool_exchange, "monotonic", lambda: later)
    assert hub.exchange.bindings() == dict([hub.seed])


async def test_referrals_from_another_thread_are_only_visible_after_recheck(offline, monkeypatch):
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY])
    started, allow = asyncio.Event(), asyncio.Event()

    async def probe(seed):
        offline.probes.append(seed)
        if seed == NEIGHBOR:
            started.set()
            await allow.wait()
        return []

    monkeypatch.setattr(pool_exchange, "probe", probe)
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
        await asyncio.to_thread(
            discovery.introduce,
            [
                None,
                (("127.0.0.1", 47681), THIRD[1]),
                (("192.168.0.1", 47681), THIRD[1]),
                (("example.org", 47681), THIRD[1]),
                (("8.8.4.4", 47682), THIRD[1]),
                (THIRD[0], b"bad"),
                (ENTRY[0], THIRD[1]),
                (THIRD[0], ENTRY[1]),
                NEIGHBOR,
                NEIGHBOR,
            ],
        )
        await started.wait()
        assert discovery.snapshot() == pool_bootstrap.cached_seeds() == [ENTRY]
        allow.set()
        await until(lambda: discovery.snapshot() == [ENTRY, NEIGHBOR])
        assert set(pool_bootstrap.cached_seeds()) == {ENTRY, NEIGHBOR}
    assert offline.probes == [ENTRY, NEIGHBOR]
    assert not offline.requests and not discovery.snapshot()


async def test_bindings_exclude_private_helpers_and_unverified_hints(offline, monkeypatch):
    helper = volunteer()
    helper.seed = helper.local_seed
    assert not pool_bootstrap.Discovery(helper, lambda *_: None).bindings()
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY])
    monkeypatch.setattr(pool_bootstrap, "_REFRESH", 0.1)
    learned = (("8.8.7.2", 47681), b"d" * 32)
    offline.replies = {ENTRY: [NEIGHBOR, learned], learned: []}
    async with running(offline, volunteer()) as discovery:
        await until(lambda: learned in discovery.snapshot())
        protected = dict([ENTRY, THIRD, learned])
        copied = await asyncio.to_thread(discovery.bindings)
        assert copied == protected
        copied.clear()
        del offline.replies[ENTRY]
        await until(lambda: discovery.snapshot() == [learned])
        assert discovery.bindings() == protected


async def test_cached_and_published_bindings_survive_probe_failure_and_eviction(
    offline, monkeypatch
):
    offline.body = manifest(ENTRY)
    offline.replies = {ENTRY: []}
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])

    monkeypatch.setattr(pool_bootstrap, "_CANDIDATES", 2)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [NEIGHBOR])
    offline.body = manifest(THIRD)
    started, resume = asyncio.Event(), asyncio.Event()

    async def probe(seed):
        if seed == THIRD:
            return []
        started.set()
        await resume.wait()
        raise TimeoutError

    monkeypatch.setattr(pool_exchange, "probe", probe)
    async with running(offline) as restarted:
        await started.wait()
        assert not restarted.snapshot()
        assert restarted.bindings() == dict([ENTRY, NEIGHBOR])
        resume.set()
        await until(lambda: restarted.snapshot() == [THIRD])
        assert restarted.bindings() == dict([ENTRY, NEIGHBOR, THIRD])


async def test_referrals_are_bounded_even_before_opt_in(offline, monkeypatch):
    discovery = pool_bootstrap.Discovery(None, lambda *args: None)
    monkeypatch.setattr(pool_bootstrap, "_CANDIDATES", 2)

    def hints():
        yield ENTRY
        yield NEIGHBOR
        pytest.fail("read beyond the candidate limit")

    discovery.introduce(hints())
    discovery.introduce([THIRD])
    assert not discovery.snapshot() and not offline.probes and not offline.requests
    offline.replies = {ENTRY: [], NEIGHBOR: [], THIRD: []}
    async with active(discovery):
        await until(lambda: len(discovery.snapshot()) == 2)
        assert set(discovery.snapshot()) == {ENTRY, NEIGHBOR}
    assert not offline.requests


async def test_new_referral_can_replace_failed_hint_when_table_is_full(offline, monkeypatch):
    monkeypatch.setattr(pool_bootstrap, "_CANDIDATES", 2)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY])
    offline.replies = {ENTRY: [NEIGHBOR], THIRD: []}
    async with running(offline) as discovery:
        await until(lambda: (NEIGHBOR, None) in offline.probes)
        discovery.introduce([THIRD])
        await until(lambda: discovery.snapshot() == [ENTRY, THIRD])
    assert not offline.requests


async def test_manifest_fallback_after_referred_peer_fails(offline):
    offline.body = manifest(NEIGHBOR)
    offline.replies = {NEIGHBOR: []}
    discovery = pool_bootstrap.Discovery(None, lambda *args: None)
    discovery.introduce([ENTRY])
    async with active(discovery):
        await until(lambda: discovery.snapshot() == [NEIGHBOR])
    assert offline.probes == [(ENTRY, None), (NEIGHBOR, None)]
    assert len(offline.requests) == 1


async def test_background_readers_discard_expired_proofs_even_if_owner_is_paused(
    offline, monkeypatch
):
    now = 1000
    monkeypatch.setattr(pool_bootstrap, "monotonic", lambda: now)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY])
    offline.replies = {ENTRY: [], NEIGHBOR: []}
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
        now += 60
        discovery.introduce([NEIGHBOR])
        await until(lambda: discovery.snapshot() == [ENTRY, NEIGHBOR])
        now += 125
        assert discovery.snapshot() == [NEIGHBOR]
    assert not offline.requests


async def test_slow_failed_probes_cannot_postpone_manifest_behind_retries(offline, monkeypatch):
    now = 1000
    monkeypatch.setattr(pool_bootstrap, "monotonic", lambda: now)
    monkeypatch.setattr(pool_bootstrap, "_PROBES", 1)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY, THIRD])
    offline.body = manifest(NEIGHBOR)

    async def slow_probe(seed):
        nonlocal now
        offline.probes.append(seed)
        if seed == NEIGHBOR:
            return []
        now += 12
        raise TimeoutError

    monkeypatch.setattr(pool_exchange, "probe", slow_probe)
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [NEIGHBOR])
    assert offline.probes[:3] == [ENTRY, THIRD, NEIGHBOR]


async def test_cached_contact_finds_new_volunteer_after_first_seed_disappears(
    network, monkeypatch, tmp_path
):
    first, bridge, newcomer = [await network(ip) for ip in ("1.1.1.1", "8.8.8.8", "8.8.4.4")]
    await pool_exchange.probe(first.seed, helper=bridge)
    await wait_known(first, bridge.seed)
    published = [first.seed]

    async def unavailable():
        pytest.fail("a healthy verified contact should suffice")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(pool_discovery, "seeds", lambda: published)
    monkeypatch.setattr(pool_bootstrap, "_download", unavailable)
    monkeypatch.setattr(pool_exchange, "_TIMEOUT", 0.15)
    monkeypatch.setattr(pool_bootstrap, "_TICK", 0.01)
    discovery = pool_bootstrap.Discovery(None, lambda *args: None)
    async with active(discovery):
        await until(lambda: set(discovery.snapshot()) == {first.seed, bridge.seed})
    published.clear()
    await first.close()
    await pool_exchange.probe(bridge.seed, helper=newcomer)
    await wait_known(bridge, newcomer.seed)
    async with active(discovery):
        await until(lambda: set(discovery.snapshot()) == {bridge.seed, newcomer.seed})
