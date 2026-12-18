"""Directory browsing over loopback QUIC. No public network or persistent identity."""

import asyncio
from contextlib import asynccontextmanager
import json
import struct
from time import time

import pytest

from mycellm.cluster import peer, pool_bootstrap, pool_discovery, public_pool

DIGEST = "a" * 64
ZERO = (0, 0, 0, 0)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    async def no_download():
        pytest.fail("a working directory should not need GitHub")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(pool_bootstrap, "_download", no_download)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [])
    monkeypatch.setattr(pool_discovery, "local_seed", lambda seed: seed[0][0] == "127.0.0.1")
    monkeypatch.setattr(peer, "device_key", lambda: pytest.fail("read-only query used device key"))


@pytest.fixture
async def helper():
    node = await peer.assist("127.0.0.1", allow_match=True)
    try:
        yield node
    finally:
        await node.close()


@pytest.mark.parametrize("own", [True, False])
async def test_known_directory_returns_zero_nodes_without_fetching_or_joining(
    helper, monkeypatch, own
):
    if not own:
        monkeypatch.setattr(pool_discovery, "seeds", lambda: [helper.seed])
    seed = helper.seed if own else None
    assert await public_pool.browse([DIGEST], seed) == {DIGEST: ZERO}
    assert not helper.directory.devices


async def test_browse_limits_queries_to_first_64_distinct_models(helper):
    models = [f"{i:064x}" for i in range(65)]
    result = await public_pool.browse([models[0], *models], helper.seed)
    assert result == dict.fromkeys(models[:64], ZERO)


async def empty_manifest():
    return []


async def test_empty_request_and_empty_or_unreadable_manifest(monkeypatch):
    async def unavailable():
        raise TimeoutError

    assert await public_pool.browse_report([]) == ({}, "")
    monkeypatch.setattr(pool_bootstrap, "_download", empty_manifest)
    assert await public_pool.browse_report([DIGEST]) == ({}, "节点清单为空")
    monkeypatch.setattr(pool_bootstrap, "_download", unavailable)
    assert await public_pool.browse_report([DIGEST]) == ({}, "节点清单读取失败")
    assert await public_pool.browse([DIGEST]) == {}


async def test_pinned_helper_without_directory_protocol(monkeypatch):
    monkeypatch.setattr(pool_bootstrap, "_download", empty_manifest)
    old = await peer.assist("127.0.0.1", allow_match=False)
    try:
        assert await public_pool.browse_report([DIGEST], old.seed) == ({}, "目录版本不兼容")
    finally:
        await old.close()


@pytest.mark.parametrize(
    "ip,age,wrong_pin,reason",
    [
        ("1.1.1.1", 60, False, ""),
        ("1.1.1.1", 60, True, "目录未响应"),
        ("1.1.1.1", 8 * 86400, False, "节点清单为空"),
        ("192.168.0.3", 60, False, "节点清单为空"),
    ],
)
async def test_cache_requires_public_fresh_and_authenticated_seed(
    helper, monkeypatch, tmp_path, ip, age, wrong_pin, reason
):
    pin = bytes(32) if wrong_pin else helper.seed[1]
    row = {"ip": ip, "port": 47681, "sha256": pin.hex(), "seen": int(time()) - age}
    cache = tmp_path / "CC Network" / "pool" / "peers-v1.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps([row]), encoding="ascii")
    original = peer.pool_endpoint

    def loopback(seed, allow_lan, relay):
        assert seed == (("1.1.1.1", 47681), pin) and not allow_lan
        return original((helper.seed[0], seed[1]), True, relay)

    monkeypatch.setattr(peer, "pool_endpoint", loopback)
    if reason:
        monkeypatch.setattr(pool_bootstrap, "_download", empty_manifest)
    assert await public_pool.browse_report([DIGEST]) == ({} if reason else {DIGEST: ZERO}, reason)


async def test_stalled_seed_cannot_block_a_working_neighbor(helper, monkeypatch):
    stalled = (("127.0.0.1", 47681), bytes(32))
    connect = public_pool._connect
    closed = asyncio.Event()

    @asynccontextmanager
    async def slow_first(seed, relay):
        if seed == stalled:
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        async with connect(seed, relay) as result:
            yield result

    monkeypatch.setattr(public_pool, "_connect", slow_first)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [stalled, helper.seed])
    async with asyncio.timeout(2):
        assert await public_pool.browse([DIGEST]) == {DIGEST: ZERO}
    assert closed.is_set()


@pytest.mark.parametrize("downloaded", [False, True])
async def test_refresh_reaches_tail_behind_stalled_directories(helper, monkeypatch, downloaded):
    stalled = [(("127.0.0.1", 41000 + i), bytes([i]) * 32) for i in range(9)]
    nodes = [*stalled, helper.seed]
    active, attempts = set(), []
    connect = public_pool._connect

    async def manifest():
        return nodes

    @asynccontextmanager
    async def dial(seed, relay):
        attempts.append(seed)
        active.add(seed)
        try:
            assert len(active) <= 4
            if seed in stalled:
                await asyncio.Event().wait()
            async with connect(seed, relay) as result:
                yield result
        finally:
            active.remove(seed)

    monkeypatch.setattr(public_pool, "_connect", dial)
    monkeypatch.setattr(public_pool, "_BROWSE_PHASE", 0.6)
    monkeypatch.setattr(public_pool, "_BROWSE_STAGGER", 0.01)
    monkeypatch.setattr(public_pool, "_browse_offsets", {})
    monkeypatch.setattr(pool_bootstrap, "_download", manifest)
    if not downloaded:
        monkeypatch.setattr(pool_discovery, "seeds", lambda: nodes)
    own = None if downloaded else stalled[1]
    for _ in range(3):
        attempts.clear()
        result = await public_pool.browse([DIGEST], own)
        assert not active
        if own:
            assert attempts[:2] == stalled[:2]
        if result:
            break
    assert result == {DIGEST: ZERO}


async def test_public_directory_gets_priority_over_isolated_local_helper(helper, monkeypatch):
    monkeypatch.setattr(public_pool, "_BROWSE_STAGGER", 3)
    node = await peer.assist("127.0.0.1", allow_match=True)
    try:
        active = (1, 0, 7, 48)
        monkeypatch.setattr(node.directory, "status", lambda digest: struct.pack("!HHHH", *active))
        monkeypatch.setattr(pool_discovery, "seeds", lambda: [node.seed])
        opened = []
        original = peer.pool_endpoint

        def observe(seed, *args):
            opened.append(seed)
            return original(seed, *args)

        monkeypatch.setattr(peer, "pool_endpoint", observe)
        assert await public_pool.browse_report([DIGEST], helper.seed) == ({DIGEST: active}, "")
        assert opened == [node.seed]
    finally:
        await node.close()


async def test_download_can_recover_after_known_seed_fails(helper, monkeypatch):
    async def published():
        return [helper.seed]

    monkeypatch.setattr(pool_bootstrap, "_download", published)
    old = await peer.assist("127.0.0.1")
    try:
        assert await public_pool.browse_report([DIGEST], old.seed) == ({DIGEST: ZERO}, "")
    finally:
        await old.close()
