"""Exercise public registration, real QUIC edges and multiple ready routes."""

import asyncio
from contextlib import AsyncExitStack, nullcontext, suppress
from dataclasses import replace
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.accounting.cc_ledger import CCLedger, PoolQuote, SUPPLY, UNIT
from mycellm.cluster import directory_sync, gpu_lease, peer, pool_bootstrap, pool_discovery
from mycellm.cluster import public_inference, public_pool
from mycellm.cluster.gguf import Model
from mycellm.cluster.public_directory import _choose


class Worker:
    width = 8
    vocab_size = 64
    layers = 3
    loaded_layers = 1

    def __init__(self, slot):
        self.slot = slot
        self.position = 0
        self.closed = asyncio.Event()
        self.pause = None

    async def start(self):
        pass

    async def wait_closed(self):
        await self.closed.wait()

    async def close(self):
        self.closed.set()

    async def tokenize(self, prompt):
        return [3, 4]

    async def reset(self):
        self.position = 0

    async def head(self, tokens):
        assert self.slot == 0
        if self.pause:
            await self.pause.wait()
        return b"\x00\x3c" * (self.width * len(tokens))

    async def middle(self, data):
        assert self.slot == 1 and data.startswith(b"\x00\x3c")
        return b"\x00\x40" * (len(data) // 2)

    async def tail(self, data):
        assert self.slot == 2 and data.startswith(b"\x00\x40")
        self.position += len(data) // (2 * self.width)
        return 42 if self.position <= 2 else -1

    async def piece(self, value):
        return str(value).encode()


def test_route_selection_saves_capacity_for_a_second_route():
    members = [SimpleNamespace(index=i, capacity=count) for i, count in enumerate((8, 8, 2, 2))]
    result = _choose(members, 10)
    assert [member.capacity for member in result] == [8, 2]
    assert [member.capacity for member in _choose([m for m in members if m not in result], 10)] == [8, 2]


def test_gpu_lease_excludes_overlapping_local_assignments(tmp_path):
    path = tmp_path / "gpu.lease"
    with gpu_lease.reserve(path):
        with pytest.raises(PermissionError), gpu_lease.reserve(path):
            pytest.fail("the same device was reserved twice")
    with gpu_lease.reserve(path):
        pass


async def test_two_three_node_routes_and_withdrawal(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    model = Model(tmp_path / "test.gguf", "a" * 64, "Qwen2", "Q4_K_M", 2048, 1024,
                  (128, 128, 128), 32)
    another = replace(model, digest="b" * 64)
    workers = []

    async def open_worker(route, _resources):
        worker = Worker(route.index)
        workers.append(worker)
        return worker

    monkeypatch.setattr(public_inference.Route, "_open_worker", open_worker)
    monkeypatch.setattr(gpu_lease, "reserve", nullcontext)
    monkeypatch.setattr(pool_discovery, "local_seed", lambda seed: True)
    helper = await peer.assist("127.0.0.1", allow_match=True)
    seed = helper.seed

    async def published():
        return [seed]

    monkeypatch.setattr(pool_bootstrap, "_download", published)
    monkeypatch.setattr(pool_discovery, "seeds", lambda: [])
    jobs = []
    tasks = []

    async def join(stack, selected):
        key = Ed25519PrivateKey.generate()
        connection = await stack.enter_async_context(AsyncExitStack())
        channel, pin = await connection.enter_async_context(public_pool._connect(seed, False))
        await public_pool._enroll(channel, pin, key, selected, False, 1)
        job = SimpleNamespace(emit=lambda *args: None, session=None)
        task = asyncio.create_task(
            public_pool._participate(channel, seed, key, selected, 80, 1, False, job)
        )
        tasks.append(task)
        jobs.append(job)
        return connection

    async def wait_status(expected):
        async with asyncio.timeout(10):
            while await public_pool.status(seed, model.digest) != expected:
                await asyncio.sleep(0.05)

    try:
        async with AsyncExitStack() as stack:
            await join(stack, another)
            leave = await join(stack, model)
            await join(stack, model)
            await wait_status((2, 0, 2, 3))
            for _ in range(4):
                await join(stack, model)
            await wait_status((6, 2, 3, 3))
            assert await public_pool.status(seed, another.digest) == (1, 0, 1, 3)
            assert await public_pool.browse((model.digest, another.digest)) == {
                model.digest: (6, 2, 3, 3),
                another.digest: (1, 0, 1, 3),
            }
            assert {worker.slot for worker in workers} == {0, 1, 2}
            tail = next(job.session for job in jobs if job.session and job.session.index == 2)
            async with asyncio.timeout(10):
                assert await tail.ask("17 + 25") == "42"
                head = next(job.session for job in jobs if job.session and job.session.index == 0)
                assert await tail.metered_layers() == head.layer_assignments()
                metered = await tail.ask_metered("17 + 25")
                assert (metered.text, metered.input_tokens, metered.output_tokens) == ("42", 2, 1)
                head.worker.pause = asyncio.Event()
                cancelled = asyncio.create_task(head.ask_metered("cancelled request"))
                while not head.reply:
                    await asyncio.sleep(0.01)
                cancelled.cancel()
                with suppress(asyncio.CancelledError):
                    await cancelled
                with pytest.raises(RuntimeError, match="未完成"):
                    await head.ask_metered("new order")
                head.worker.pause.set()
                while head.reply:
                    await asyncio.sleep(0.01)
                assert (await head.ask_metered("17 + 25")).text == "42"
            tasks[1].cancel()
            with suppress(asyncio.CancelledError):
                await tasks[1]
            await leave.aclose()
            await wait_status((5, 1, 3, 3))
            await stack.aclose()
            await wait_status((0, 0, 0, 0))
            assert all(worker.closed.is_set() for worker in workers)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await helper.close()


async def test_directory_replication_and_coordinator_failover(monkeypatch, tmp_path):
    model = Model(tmp_path / "test.gguf", "c" * 64, "Qwen2", "Q4_K_M", 2048, 1024,
                  (128, 128, 128), 32)

    async def open_worker(route, _resources):
        return Worker(route.index)

    monkeypatch.setattr(public_inference.Route, "_open_worker", open_worker)
    monkeypatch.setattr(gpu_lease, "reserve", nullcontext)
    monkeypatch.setattr(peer, "device_key", Ed25519PrivateKey.generate)
    monkeypatch.setattr(pool_discovery.pool_exchange, "valid_seed", lambda seed: True)
    monkeypatch.setattr(pool_discovery, "local_seed", lambda seed: True)
    monkeypatch.setattr(directory_sync, "INTERVAL", 0.1)
    monkeypatch.setattr(directory_sync, "TTL", 0.6)
    async with AsyncExitStack() as stack:
        helpers = []
        for _ in range(3):
            helper = await peer.assist("127.0.0.1", allow_match=True)
            stack.push_async_callback(helper.close)
            helpers.append(helper)
        seeds = [h.seed for h in helpers]
        for helper in helpers:
            helper.federation.configured = tuple(seed for seed in seeds if seed != helper.seed)

        discovery = SimpleNamespace(snapshot=lambda: seeds)
        primary, successor, observer = public_pool.sources(discovery, None, model.digest)
        original = next(h for h in helpers if h.seed == primary)

        async def wait_status(seed, expected):
            async with asyncio.timeout(10):
                while await public_pool.status(seed, model.digest) != expected:
                    await asyncio.sleep(0.05)

        # Contributions made through different directories appear under one model.
        async with AsyncExitStack() as scattered:
            for seed in (primary, successor):
                channel, pin = await scattered.enter_async_context(public_pool._connect(seed, False))
                await public_pool._enroll(channel, pin, Ed25519PrivateKey.generate(), model, False, 1)
            await wait_status(observer, (2, 0, 2, 3))
        await wait_status(observer, (0, 0, 0, 0))

        jobs = [SimpleNamespace(emit=lambda *args: None, session=None) for _ in range(3)]
        tasks = [asyncio.create_task(public_pool.contribute(job, model, 80, False, discovery, None, 1))
                 for job in jobs]
        try:
            await wait_status(observer, (3, 1, 3, 3))
            await wait_status(successor, (3, 1, 3, 3))
            head = next(job.session for job in jobs if job.session.index == 0)
            previous_workers = [job.session.worker for job in jobs]
            ledger = CCLedger(tmp_path / "test-cc.sqlite")
            ledger.initialize({"test-wallet": UNIT, "reserve": SUPPLY - UNIT})
            quote = PoolQuote("test-wallet", model.digest, model.layers, 10, 10, 3, 6, 90)
            held = ledger.reserve("same-order", quote, now=1)
            assert ledger.balance(quote.buyer) == UNIT - held.held
            ledger.begin_attempt("same-order", head.path_id, model.digest, head.layer_assignments(), now=2)
            head.worker.pause = asyncio.Event()
            interrupted = asyncio.create_task(head.ask_metered("17 + 25"))
            await wait_status(observer, (3, 0, 3, 3))
            await original.close()
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(interrupted, 5)
            await wait_status(successor, (3, 1, 3, 3))
            await wait_status(observer, (3, 1, 3, 3))
            assert all(worker.closed.is_set() for worker in previous_workers)
            replacement = next(job.session for job in jobs if job.session.index == 0)
            ledger = CCLedger(ledger.path)
            layers = replacement.layer_assignments()
            assert replacement.path_id != head.path_id
            assert ledger.reserve("same-order", quote, now=3) == held
            ledger.begin_attempt("same-order", replacement.path_id, model.digest, layers,
                                 previous=head.path_id, now=4)
            with pytest.raises(ValueError, match="superseded"):
                ledger.settle_pool("same-order", head.path_id, 2, 1, now=5)
            with pytest.raises(ValueError, match="superseded"):
                ledger.refund_pool("same-order", head.path_id)
            metered = await asyncio.wait_for(replacement.ask_metered("17 + 25"), 5)
            assert (metered.text, metered.input_tokens, metered.output_tokens) == ("42", 2, 1)
            bill = ledger.settle_pool("same-order", replacement.path_id, metered.input_tokens,
                                      metered.output_tokens, now=6)
            assert CCLedger(ledger.path).settle_pool("same-order", replacement.path_id, 2, 1, now=7) == bill
            assert (bill.held, bill.paid, bill.refund) == (90_000_000, 12_000_000, 78_000_000)
            assert ledger.payouts("same-order") == dict.fromkeys(layers, 4_000_000)
            assert all(ledger.balance(device) == 4_000_000 for device in layers)
            assert ledger.balance(quote.buyer) == UNIT - bill.paid
            assert ledger.total() == SUPPLY
            tail = next(job.session for job in jobs if job.session.index == 2)
            assert await asyncio.wait_for(tail.ask("17 + 25"), 5) == "42"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
