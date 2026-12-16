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
