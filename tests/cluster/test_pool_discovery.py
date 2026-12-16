"""Only read authenticated endpoint metadata from this installation."""

import asyncio
import json
import pytest

from mycellm.cluster import pool_discovery


def write(tmp_path, ip="8.8.8.8", port=47681, sha256="ab" * 32, count=1):
    path = tmp_path / "cc-nodes.json"
    node = {"ip": ip, "port": port, "sha256": sha256}
    path.write_text(json.dumps({"version": 1, "nodes": [node] * count}), encoding="utf8")
    return path


def test_discovery_uses_only_release_seeds(tmp_path):
    assert pool_discovery.seeds(tmp_path / "cc-nodes.json") == []
    assert pool_discovery.seeds(write(tmp_path, count=2)) == [
        (("8.8.8.8", 47681), bytes.fromhex("ab" * 32))
    ]


def test_new_volunteer_first_tries_same_public_nodes_as_existing_clients(monkeypatch):
    old = (("8.8.8.8", 47681), b"a" * 32)
    volunteer = (("192.168.1.4", 47681), b"b" * 32)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [old])
    assert pool_discovery.sources(volunteer) == [old, volunteer]
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [(("1.1.1.1", 47681), b"b" * 32), old])
    assert pool_discovery.sources(volunteer) == [volunteer, old]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ip": "127.0.0.1"},
        {"ip": "192.168.1.2"},
        {"ip": "not-a-host"},
        {"ip": "100.64.1.2"},
        {"port": 53},
        {"sha256": "01"},
        {"count": 17},
    ],
)
def test_refuse_unsafe_seed_before_dial(tmp_path, kwargs):
    with pytest.raises(ValueError):
        pool_discovery.seeds(write(tmp_path, **kwargs))


def test_legacy_export_can_be_read_but_only_fixed_port_is_considered_at_runtime(
    tmp_path, monkeypatch
):
    path = write(tmp_path, port=47682)
    assert pool_discovery.seeds(path) == [(("8.8.8.8", 47682), bytes.fromhex("ab" * 32))]
    monkeypatch.setattr(pool_discovery.sys, "frozen", True, raising=False)
    monkeypatch.setattr(pool_discovery.sys, "executable", str(tmp_path / "CC-Network.exe"))
    assert not pool_discovery.seeds()


async def test_try_next_on_offline_before_registration(monkeypatch):
    from mycellm.cluster import peer

    seen = []
    one = (("8.8.8.8", 47681), b"1" * 32)
    two = (("1.1.1.1", 47681), b"2" * 32)

    async def dial(seed, *args, **kwargs):
        seen.append(seed)
        if seed == one:
            raise TimeoutError
        return ("link", "head")

    monkeypatch.setattr(peer, "match", dial)
    result = await pool_discovery.find([one, two], "0" * 64, 48, 23, True)
    assert result == ("link", "head") and seen == [one, two]


async def test_quiet_first_network_cannot_block_later_shared_seed(monkeypatch):
    from mycellm.cluster import peer

    one = (("8.8.8.8", 47681), b"1" * 32)
    two = (("1.1.1.1", 47681), b"2" * 32)
    retired = asyncio.Event()

    async def dial(seed, *args, **kwargs):
        if seed == one:
            try:
                await asyncio.Event().wait()
            finally:
                retired.set()
        return ("matched", "tail")

    monkeypatch.setattr(peer, "match", dial)
    async with asyncio.timeout(3):
        result = await pool_discovery.find([one, two], "0" * 64, 48, 23, True)
    assert result == ("matched", "tail")
    assert retired.is_set()


FIRST = (("8.8.8.8", 47681), b"a" * 32)
SECOND = (("1.1.1.1", 47681), b"b" * 32)


class View:
    def __init__(self, *nodes):
        self.nodes = list(nodes)

    def snapshot(self):
        return list(self.nodes)


class Link:
    def __init__(self, seed):
        self.seed = seed
        self.closed = False

    async def close(self):
        await asyncio.sleep(0)
        self.closed = True


async def test_waiting_volunteers_discover_each_other_and_meet_on_the_same_node(monkeypatch):
    # Both have their own waiting registration before either sees a remote peer.
    left = (("192.168.0.1", 47681), FIRST[1])
    right = (("192.168.0.2", 47681), SECOND[1])
    views = [View(), View()]
    waiting, calls = {}, []

    async def match(seed, digest, layers, capacity, *, allow_lan, allow_relay, preferred_port):
        assert digest == "a" * 64 and layers == 48 and capacity in (20, 28)
        assert allow_lan == (seed in (left, right)) and allow_relay and preferred_port == 47681
        calls.append(seed)
        pin = seed[1]
        if pin in waiting:
            waiting[pin].set_result((Link(pin), "head"))
            return Link(pin), "tail"
        waiting[pin] = asyncio.get_running_loop().create_future()
        try:
            return await waiting[pin]
        finally:
            del waiting[pin]

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    # The lower pin must get an immediate dial even if both local registrations
    # started less than one stagger interval ago.
    monkeypatch.setattr(pool_discovery, "_STAGGER", 5)
    async with asyncio.timeout(4):
        async with asyncio.TaskGroup() as group:
            first = group.create_task(
                pool_discovery.find_live(views[0], left, "a" * 64, 48, 20, True)
            )
            second = group.create_task(
                pool_discovery.find_live(views[1], right, "a" * 64, 48, 28, True)
            )
            while len(waiting) < 2:
                await asyncio.sleep(0.005)
            views[0].nodes = [SECOND, FIRST]
            views[1].nodes = [FIRST, SECOND]
    assert not waiting and calls == [left, right, FIRST]
    assert first.result()[0].seed == second.result()[0].seed == FIRST[1]
    assert {first.result()[1], second.result()[1]} == {"head", "tail"}


async def test_live_waits_out_empty_view_retries_and_keeps_model_checks(monkeypatch):
    view = View()
    calls = []

    async def match(seed, digest, layers, capacity, **kwargs):
        assert digest == "ab" * 32 and layers == 8 and capacity == 6
        assert not kwargs["allow_lan"] and not kwargs["allow_relay"]
        calls.append(seed)
        if len(calls) == 1:
            raise ConnectionError
        return Link(seed), "head"

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    monkeypatch.setattr(pool_discovery, "_RETRY", 0.05)
    async with asyncio.timeout(3):
        pending = asyncio.create_task(pool_discovery.find_live(view, None, "ab" * 32, 8, 6, False))
        await asyncio.sleep(0.05)
        assert not pending.done() and calls == []
        view.nodes = [FIRST]
        link, role = await pending
    assert not link.closed and role == "head" and calls == [FIRST, FIRST]


async def test_live_prefers_stable_pin_order_and_closes_other_matches(monkeypatch):
    calls, links = [], []

    async def match(seed, *args, **kwargs):
        calls.append(seed)
        link = Link(seed)
        links.append(link)
        if seed == FIRST:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass  # Registration finished exactly as the other one won.
        return link, "tail"

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    view = View(SECOND, FIRST, SECOND, (("9.9.9.9", 47681), FIRST[1]))
    async with asyncio.timeout(4):
        link, _ = await pool_discovery.find_live(view, None, "f" * 64, 8, 4, False)
    assert [seed[1] for seed in calls] == [FIRST[1], SECOND[1]]
    assert link is links[1] and not link.closed and links[0].closed


async def test_live_limits_registrations_rotates_and_cleans_up_on_deadline(monkeypatch):
    started, active = [], set()
    nodes = [(("8.8.8." + str(i), 47681), bytes([i]) * 32) for i in range(1, 9)]

    async def match(seed, *args, **kwargs):
        started.append(seed)
        active.add(seed)
        assert len(active) <= 4
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(seed)

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    monkeypatch.setattr(pool_discovery, "_STAGGER", 0.01)
    monkeypatch.setattr(pool_discovery, "_POLL", 0.01)
    monkeypatch.setattr(pool_discovery, "_ROTATE", 0.19)
    monkeypatch.setattr(pool_discovery, "_WAIT", 0.72)
    with pytest.raises(ValueError, match="超时"):
        await pool_discovery.find_live(View(*nodes), None, "f" * 64, 8, 4, False)
    assert set(started) == set(nodes) and not active


async def test_live_reaches_last_pin_before_retrying_quiet_nodes(monkeypatch):
    own = (("192.168.0.1", 47681), bytes(32))
    nodes = [(("8.8.8." + str(i), 47681), bytes([i]) * 32) for i in range(1, 17)]
    started, active = [], set()

    async def match(seed, *args, **kwargs):
        started.append(seed)
        active.add(seed)
        assert own in active and len(active) <= 4
        try:
            if seed == nodes[-1]:
                return Link(seed), "head"
            await asyncio.Event().wait()
        finally:
            active.remove(seed)

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    for name in ("_WAIT", "_POLL", "_STAGGER", "_ROTATE", "_RETRY"):
        monkeypatch.setattr(pool_discovery, name, getattr(pool_discovery, name) / 500)
    link, role = await pool_discovery.find_live(View(*reversed(nodes)), own, "f" * 64, 8, 4, False)
    assert link.seed == nodes[-1] and role == "head"
    assert started == [own, *nodes] and not active


async def test_cancel_during_live_cleanup_also_closes_winning_link(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    winner = Link(SECOND)

    async def match(seed, *args, **kwargs):
        if seed == SECOND:
            return winner, "head"
        try:
            await asyncio.Event().wait()
        finally:
            started.set()
            await release.wait()

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    async with asyncio.timeout(4):
        pending = asyncio.create_task(
            pool_discovery.find_live(View(FIRST, SECOND), None, "f" * 64, 8, 4, False)
        )
        await started.wait()
        pending.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert winner.closed


async def test_new_verified_candidate_opens_a_slot_even_if_all_previous_nodes_wait(
    monkeypatch,
):
    view = View(*[(("8.8.8." + str(i), 47681), bytes([i]) * 32) for i in range(1, 5)])
    active = set()

    async def match(seed, *args, **kwargs):
        active.add(seed)
        assert len(active) <= 4
        try:
            if seed == SECOND:
                return Link(seed), "head"
            await asyncio.Event().wait()
        finally:
            active.remove(seed)

    monkeypatch.setattr(pool_discovery.peer, "match", match)
    monkeypatch.setattr(pool_discovery, "_STAGGER", 0.02)
    monkeypatch.setattr(pool_discovery, "_POLL", 0.01)
    monkeypatch.setattr(pool_discovery, "_WAIT", 1)
    async with asyncio.timeout(2):
        pending = asyncio.create_task(pool_discovery.find_live(view, None, "f" * 64, 8, 4, False))
        while len(active) != 4:
            await asyncio.sleep(0.01)
        view.nodes.append(SECOND)
        link, role = await pending
    assert link.seed == SECOND and role == "head" and not active
