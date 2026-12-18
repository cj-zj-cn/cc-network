"""No public traffic. Exercise signed-peer policy above the UDP transport."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from mycellm.cluster import pool_discovery, pool_exchange

ENTRY = (("1.1.1.1", 47681), b"a" * 32)
NEIGHBOR = (("8.8.8.8", 47681), b"b" * 32)
THIRD = (("8.8.4.4", 47681), b"c" * 32)
URL = (
    "https://raw.githubusercontent.com/cj-zj-cn/cc-network/refs/heads/"
    "codex/windows-cc-v01/discovery/seeds-v1.json"
)


def manifest(*seeds):
    nodes = [{"ip": ip, "port": port, "sha256": pin.hex()} for (ip, port), pin in seeds]
    return json.dumps({"version": 1, "nodes": nodes}).encode()


@pytest.fixture
def offline(monkeypatch, tmp_path):
    from mycellm.cluster import pool_bootstrap

    state = SimpleNamespace(
        body=manifest(), headers={}, status=200, requests=[], probes=[], replies={}, events=[]
    )

    def http(request):
        state.requests.append(request)
        return httpx.Response(
            state.status, stream=httpx.ByteStream(state.body), headers=state.headers
        )

    original = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs.get("verify", True) is True
        assert kwargs["timeout"] <= 10
        return original(transport=httpx.MockTransport(http), **kwargs)

    async def probe(seed, *, helper=None):
        state.probes.append((seed, helper))
        reply = state.replies.get(seed, TimeoutError())
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [])
    monkeypatch.setattr(pool_exchange, "probe", probe)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(pool_bootstrap, "_TICK", 0.02)
    return state


@asynccontextmanager
async def running(state, helper=None):
    from mycellm.cluster import pool_bootstrap

    service = pool_bootstrap.Discovery(helper, lambda *args: state.events.append(args))
    assert service.snapshot() == []
    task = asyncio.create_task(service.run())
    try:
        async with asyncio.timeout(3):
            yield service
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def until(condition):
    while not condition():
        await asyncio.sleep(0.005)


def test_public_manifest_roundtrips_without_duplicates_or_unsafe_nodes():
    path = Path(__file__).resolve().parents[2] / "discovery/seeds-v1.json"
    data = path.read_bytes()
    nodes = pool_discovery.parse_manifest(data)
    assert all(pool_exchange.valid_seed(node) for node in nodes)
    assert len({seed[1] for seed in nodes}) == len(nodes)
    assert json.loads(data) == json.loads(manifest(*nodes))


def test_manifest_rejects_multiple_keys_for_one_canonical_endpoint():
    data = manifest(
        (("2606:4700::1", 47681), ENTRY[1]),
        (("2606:4700:0:0:0:0:0:1", 47681), NEIGHBOR[1]),
    )
    with pytest.raises(ValueError):
        pool_discovery.parse_manifest(data)


async def test_cold_start_empty_list_retries_fixed_anonymous_get(offline, monkeypatch):
    from mycellm.cluster import pool_bootstrap

    monkeypatch.setattr(pool_bootstrap, "_GITHUB_RETRY", 0.1)
    async with running(offline) as discovery:
        await until(lambda: any("为空" in text for _, text in offline.events))
        assert not discovery.snapshot() and not offline.probes
        offline.body = manifest(ENTRY)
        offline.replies[ENTRY] = []
        await until(lambda: discovery.snapshot() == [ENTRY])
    assert len(offline.requests) >= 2
    for request in offline.requests:
        assert request.method == "GET" and str(request.url) == URL and not request.content
        assert not {"authorization", "cookie", "referer"} & set(request.headers)
    assert all(event == "discovery" and "1.1.1.1" not in text for event, text in offline.events)
    assert "已验证" in offline.events[-1][1]


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (302, {"location": "https://example.org/redirect"}, manifest(ENTRY)),
        (200, {"content-length": "99999"}, manifest(ENTRY)),
        (200, {}, manifest(ENTRY) + b" " * 8192),
        (200, {"content-encoding": "gzip"}, manifest(ENTRY)),
        (200, {}, manifest((("1.1.1.1", 47682), ENTRY[1]))),
        (200, {}, manifest((("192.168.1.1", 47681), ENTRY[1]))),
        (200, {}, b'{"version":1,"nodes":['),
    ],
)
async def test_redirect_oversize_and_invalid_manifest_never_probed(offline, status, headers, body):
    offline.status, offline.headers, offline.body = status, headers, body
    async with running(offline) as discovery:
        await until(lambda: offline.requests and any("重试" in t for _, t in offline.events))
        assert not discovery.snapshot()
    assert len(offline.requests) == 1 and not offline.probes


async def test_third_node_via_referral_restarts_after_original_seed_goes_offline(offline, tmp_path):
    offline.body = manifest(ENTRY)
    offline.replies = {
        ENTRY: [NEIGHBOR, NEIGHBOR, THIRD, (ENTRY[0], b"x" * 32)],
        NEIGHBOR: [(("192.168.0.1", 47681), ENTRY[1]), (("9.9.9.9", 47682), THIRD[1])],
    }
    async with running(offline) as discovery:
        await until(lambda: set(discovery.snapshot()) == {ENTRY, NEIGHBOR})
        assert discovery.published() == (ENTRY,)
    assert discovery.published() == ()
    assert [s for s, _ in offline.probes] == [ENTRY, NEIGHBOR, THIRD]
    (cache,) = tmp_path.rglob("*.json")
    raw = cache.read_text(encoding="utf-8")
    assert NEIGHBOR[1].hex() in raw and THIRD[1].hex() not in raw
    offline.probes.clear()
    offline.requests.clear()
    offline.replies = {NEIGHBOR: []}
    async with running(offline) as restarted:
        await until(lambda: restarted.snapshot() == [NEIGHBOR])
        assert restarted.published() == ()  # A cached peer is not a manifest entry.
    assert (NEIGHBOR, None) in offline.probes
    assert not offline.requests


@pytest.mark.parametrize("broken", [True, False])
async def test_corrupt_or_expired_cache_cannot_claim_an_online_peer(
    offline, monkeypatch, tmp_path, broken
):
    from mycellm.cluster import pool_bootstrap

    offline.body = manifest(ENTRY)
    offline.replies[ENTRY] = []
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
    (cache,) = tmp_path.rglob("*.json")
    if broken:
        cache.write_bytes(b"{bad cache")
    else:
        now = pool_bootstrap.time()
        monkeypatch.setattr(pool_bootstrap, "time", lambda: now + 365 * 86400)
    offline.body = manifest()
    offline.requests.clear()
    offline.probes.clear()
    async with running(offline) as restarted:
        await until(lambda: offline.requests)
        assert not restarted.snapshot()
    assert not offline.probes


async def test_release_pins_survive_failed_probe_and_conflicting_referral(offline, monkeypatch):
    impostor = (NEIGHBOR[0], b"x" * 32)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY, NEIGHBOR])
    offline.replies = {ENTRY: [impostor], impostor: []}
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
        assert set(discovery.published()) == {ENTRY, NEIGHBOR}
        await asyncio.sleep(0.08)
    assert {s for s, _ in offline.probes} == {ENTRY, NEIGHBOR}
    assert not offline.requests


@pytest.mark.parametrize("hint", [(NEIGHBOR[0], THIRD[1]), (THIRD[0], NEIGHBOR[1])])
async def test_reviewed_entry_supersedes_failed_conflicting_referral(offline, monkeypatch, hint):
    from mycellm.cluster import pool_bootstrap

    monkeypatch.setattr(pool_bootstrap, "_REFRESH", 0.1)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [ENTRY])
    offline.body = manifest(NEIGHBOR)
    offline.replies = {ENTRY: [hint], NEIGHBOR: []}
    async with running(offline) as discovery:
        await until(lambda: (hint, None) in offline.probes)
        del offline.replies[ENTRY]
        await until(lambda: offline.requests and discovery.snapshot())
        assert discovery.snapshot() == [NEIGHBOR]


def volunteer():
    return SimpleNamespace(
        seed=THIRD,
        local_seed=(("192.168.0.1", 47681), THIRD[1]),
        exchange=SimpleNamespace(recent=lambda: []),
        _closed_helper=False,
        _transport=SimpleNamespace(reader=asyncio.current_task()),
    )


async def test_stale_in_flight_hint_cannot_override_reviewed_entry(offline, monkeypatch):
    from mycellm.cluster import pool_bootstrap

    helper = volunteer()
    hint = (ENTRY[0], NEIGHBOR[1])
    downloading, probing = asyncio.Event(), asyncio.Event()
    helper.exchange.recent = lambda: [hint] if downloading.is_set() else []

    async def download():
        downloading.set()
        await probing.wait()
        return [NEIGHBOR]

    async def probe(seed, *, helper=None):
        if seed == hint:
            probing.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass  # The reply arrived as the superseded probe was being closed.
        return []

    monkeypatch.setattr(pool_bootstrap, "_download", download)
    monkeypatch.setattr(pool_exchange, "probe", probe)
    async with running(offline, helper) as discovery:
        await until(discovery.snapshot)
        assert discovery.snapshot() == [NEIGHBOR]


async def test_inbound_neighbor_appearing_late_uses_active_helper_only(offline):
    helper = volunteer()
    offline.body = manifest(THIRD)
    offline.replies = {ENTRY: [THIRD], THIRD: []}
    async with running(offline, helper) as discovery:
        await until(lambda: offline.requests)
        assert not discovery.snapshot()
        helper.exchange.recent = lambda: [ENTRY]
        await until(lambda: discovery.snapshot() == [ENTRY])
    assert offline.probes == [(ENTRY, helper)]


@pytest.mark.parametrize("inactive", ["closed", "other_loop", "no_exchange"])
async def test_anonymous_only_when_helper_unavailable(offline, inactive):
    helper = volunteer()
    if inactive == "closed":
        helper._closed_helper = True
    elif inactive == "other_loop":
        helper._transport.reader = SimpleNamespace(get_loop=lambda: object())
    else:
        helper.exchange = None
    offline.body = manifest(ENTRY)
    offline.replies[ENTRY] = []
    async with running(offline, helper) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
    assert offline.probes == [(ENTRY, None)]


@pytest.mark.parametrize("closure", [False, True])
async def test_mapped_timeout_or_cancelled_helper_probe_falls_back_once(
    offline, monkeypatch, closure
):
    node = volunteer()
    offline.body = manifest(ENTRY)

    async def probe(seed, *, helper=None):
        offline.probes.append((seed, helper))
        if helper is node:
            if closure:
                node._closed_helper = True
                raise asyncio.CancelledError
            raise TimeoutError
        return []

    monkeypatch.setattr(pool_exchange, "probe", probe)
    async with running(offline, node) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
    assert offline.probes == [(ENTRY, node), (ENTRY, None)]


async def test_stop_cancels_all_pending_probes_without_retrying_anonymously(offline, monkeypatch):
    active = set()
    offline.body = manifest(*[(("8.8.8." + str(i), 47681), bytes([i]) * 32) for i in range(1, 12)])

    async def probe(seed, *, helper=None):
        offline.probes.append((seed, helper))
        active.add(seed)
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(seed)

    monkeypatch.setattr(pool_exchange, "probe", probe)
    node = volunteer()
    async with running(offline, node):
        await until(lambda: len(active) >= 4)
        await asyncio.sleep(0.05)
    assert not active and len(offline.probes) == 4
    assert all(h is node for _, h in offline.probes)


async def test_failed_revalidation_removes_live_peer_and_backs_off(offline, monkeypatch):
    from mycellm.cluster import pool_bootstrap

    monkeypatch.setattr(pool_bootstrap, "_REFRESH", 0.1)
    offline.body = manifest(ENTRY)
    offline.replies[ENTRY] = []
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])
        offline.replies.clear()
        await until(lambda: not discovery.snapshot())
        await asyncio.sleep(0.1)
    assert offline.probes == [(ENTRY, None), (ENTRY, None)]
    assert "已验证" not in offline.events[-1][1]


async def test_own_entry_cannot_report_a_remote_or_stay_verifying(offline):
    offline.body = manifest(THIRD)
    async with running(offline, volunteer()) as discovery:
        await until(lambda: offline.requests and len(offline.events) >= 2)
        assert "重试" in offline.events[-1][1] and not discovery.snapshot()
    assert not offline.probes


async def test_offline_cached_key_can_move_without_accepting_replacement_pin(offline, tmp_path):
    offline.body = manifest(ENTRY)
    offline.replies = {ENTRY: []}
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [ENTRY])

    moved = (NEIGHBOR[0], ENTRY[1])
    replacement = (ENTRY[0], b"x" * 32)
    offline.body = manifest(moved)
    offline.probes.clear()
    offline.replies = {moved: [replacement], replacement: []}
    async with running(offline) as restarted:
        await until(lambda: len(offline.requests) >= 2)
        await asyncio.sleep(0.1)
        assert restarted.snapshot() == [moved]
    assert offline.probes == [(ENTRY, None), (moved, None)]
    (cache,) = tmp_path.rglob("*.json")
    rows = json.loads(cache.read_bytes())
    assert [(row["ip"], row["sha256"]) for row in rows] == [("8.8.8.8", ENTRY[1].hex())]


async def test_enormous_cache_timestamp_falls_back_to_manifest(offline, tmp_path):
    cache = tmp_path / "CC Network" / "pool" / "peers-v1.json"
    cache.parent.mkdir(parents=True)
    row = json.loads(manifest(ENTRY))["nodes"][0]
    cache.write_text(json.dumps([{**row, "seen": 10**399}]), encoding="ascii")
    offline.body = manifest(NEIGHBOR)
    offline.replies = {ENTRY: [], NEIGHBOR: []}
    async with running(offline) as discovery:
        await until(lambda: discovery.snapshot() == [NEIGHBOR])
    assert offline.probes == [(NEIGHBOR, None)]


@pytest.mark.parametrize("verified_hints", [False, True])
async def test_full_table_recovers_through_new_manifest_after_all_peers_fail(
    offline, monkeypatch, verified_hints
):
    from mycellm.cluster import pool_bootstrap

    monkeypatch.setattr(pool_bootstrap, "_REFRESH", 0.25)
    monkeypatch.setattr(pool_bootstrap, "_GITHUB_RETRY", 0.1)
    seeds = [(("8.8.7." + str(i), 47681), bytes([i]) * 32) for i in range(1, 65)]
    roots, hints = seeds[:10], seeds[10:]
    offline.body = manifest(*roots)
    offline.replies = {seed: hints[i * 6 : i * 6 + 6] for i, seed in enumerate(roots)}
    if verified_hints:
        offline.replies.update({seed: [] for seed in hints})

    async with running(offline) as discovery:
        await until(lambda: len({s for s, _ in offline.probes}) == 64)
        assert discovery.snapshot()
        replacement = (roots[0][0], b"x" * 32)
        offline.body = manifest(NEIGHBOR, replacement)
        offline.replies = {NEIGHBOR: [replacement], replacement: []}
        await until(lambda: len(offline.requests) >= 2)
        await asyncio.sleep(0.08)
        assert discovery.snapshot() == [NEIGHBOR]
    assert (replacement, None) not in offline.probes
