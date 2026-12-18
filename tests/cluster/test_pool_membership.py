"""Pool client membership, including compatibility with status-only directories."""

import asyncio
import hashlib
from contextlib import suppress
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import peer, pool_discovery, public_directory, public_pool
from mycellm.cluster.gguf import Model


@pytest.fixture
async def helper(monkeypatch):
    monkeypatch.setattr(pool_discovery, "local_seed", lambda seed: True)
    directory = await peer.assist("127.0.0.1", allow_match=True)
    try:
        yield directory
    finally:
        await directory.close()


@pytest.fixture
def model(tmp_path):
    return Model(
        tmp_path / "test.gguf", "a" * 64, "Qwen2", "Q4_K_M", 2048, 1024, (128, 128, 128), 32
    )


@pytest.fixture
def job(monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(peer, "device_key", lambda: key)
    pin = hashlib.sha256(key.public_key().public_bytes_raw()).digest()
    events = asyncio.Queue()

    def emit(kind, value):
        if kind in ("pool_seed", "pool_nodes", "pool_status"):
            events.put_nowait((kind, value))

    return SimpleNamespace(emit=emit, events=events, pin=pin)


async def test_members_refresh_on_one_registration_and_clear_on_cancel(helper, model, job):
    discovery = SimpleNamespace(snapshot=lambda: ())
    task = asyncio.create_task(
        public_pool.contribute(job, model, 80, False, discovery, helper.seed, 1, ("GPU A", 4 << 30))
    )
    try:
        async with asyncio.timeout(8):
            assert await job.events.get() == ("pool_seed", helper.seed)
            assert await job.events.get() == ("pool_status", (model.digest, (1, 0, 1, 3)))
            kind, (pin, nodes) = await job.events.get()
            assert (kind, pin) == ("pool_nodes", job.pin)
            (own,) = nodes
            assert (own.pin, own.ip, own.capacity, own.layers) == (job.pin, "127.0.0.1", 1, 3)
            assert (own.gpu, own.budget_bytes) == ("GPU A", 4 << 30)

            key = Ed25519PrivateKey.generate()
            async with public_pool._connect(helper.seed, False) as (channel, directory_pin):
                assert await public_pool._enroll(
                    channel, directory_pin, key, model, False, 1, gpu_info=("GPU B", 6 << 30)
                )
                assert await job.events.get() == ("pool_status", (model.digest, (2, 0, 2, 3)))
                kind, (pin, nodes) = await job.events.get()
                assert (kind, pin) == ("pool_nodes", job.pin)
                assert own in nodes
                assert {n.gpu for n in nodes} == {"GPU A", "GPU B"}

            assert await job.events.get() == ("pool_status", (model.digest, (1, 0, 1, 3)))
            assert await job.events.get() == ("pool_nodes", (job.pin, (own,)))
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert job.events.get_nowait() == ("pool_status", (model.digest, None))


async def test_legacy_directory_gets_only_status_requests(helper, model, job):
    requests = asyncio.Queue()

    async def legacy_join(channel, relay, *, federated):
        await channel.read(public_directory.JOIN.size)
        channel.write(bytes(32))
        await channel.read(64)
        channel.write(b"+")
        requests.put_nowait(await channel.read(1))
        channel.write(b"S" + public_directory.STATUS.pack(1, 0, 1, 3))
        await channel.ended.wait()

    helper.directory.join = legacy_join
    discovery = SimpleNamespace(snapshot=lambda: ())
    task = asyncio.create_task(
        public_pool.contribute(
            job, model, 80, False, discovery, helper.seed, 1, gpu_info=("GPU A", 4 << 30)
        )
    )
    try:
        async with asyncio.timeout(4):
            assert await requests.get() == b"S"
            assert await job.events.get() == ("pool_seed", helper.seed)
            assert await job.events.get() == ("pool_nodes", (job.pin, None))
            assert await job.events.get() == ("pool_status", (model.digest, (1, 0, 1, 3)))
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def test_seed_handoff_clears_status_without_a_disconnect_error(helper, model, job):
    key = peer.device_key()
    async with public_pool._connect(helper.seed, False) as (channel, pin):
        await public_pool._enroll(channel, pin, key, model, False, 1)
        async with asyncio.timeout(4):
            await public_pool._participate(
                channel, helper.seed, key, model, 80, 1, False, job, preferred=lambda: None
            )
    events = [job.events.get_nowait() for _ in range(job.events.qsize())]
    statuses = [value for kind, value in events if kind == "pool_status"]
    assert statuses == [(model.digest, (1, 0, 1, 3)), (model.digest, None)]


@pytest.mark.parametrize(
    "roster, packet",
    [
        (False, b"S\x00"),
        (True, b"L" + public_directory.STATUS.pack(1, 0, 1, 3) + (64).to_bytes(4) + b"partial"),
    ],
)
async def test_incomplete_heartbeat_expires_without_publishing(
    monkeypatch, model, job, roster, packet
):
    monkeypatch.setattr(peer, "CONNECT_TIMEOUT", 0.1)
    reader = asyncio.StreamReader()
    reader.feed_data(packet)
    channel = SimpleNamespace(read=reader.readexactly, write=lambda data: None)
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await public_pool._participate(
                channel, None, peer.device_key(), model, 80, 1, False, job, roster=roster
            )
    events = [job.events.get_nowait() for _ in range(job.events.qsize())]
    assert [value for kind, value in events if kind == "pool_status"] == [(model.digest, None)]
