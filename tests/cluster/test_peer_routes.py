"""Choose reachable, pinned helpers without giving a failed relay a live invitation."""

import asyncio

import pytest

from mycellm.cluster import peer_routes
from mycellm.cluster.peer import _Invite, assist, join


async def test_peer_rank_real_candidates_and_release_unused_room(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    a = await assist("127.0.0.1")
    b = await assist("127.0.0.1")
    try:
        owner = await peer_routes.choose_host("127.0.0.1", f"{b.address}, {a.address} {b.address}")
        try:
            guest, local = await asyncio.gather(join(owner.invite, allow_lan=True), owner.accept())
            try:
                assert local.fingerprint == guest.fingerprint
                assert local.route == guest.route == "punch"
                for _ in range(50):
                    if not a.pair_count + b.pair_count:
                        break
                    await asyncio.sleep(0.02)
                assert not a.pair_count + b.pair_count
            finally:
                await guest.close()
                await local.close()
        finally:
            await owner.close()
    finally:
        await a.close()
        await b.close()


async def test_peer_rank_unreachable_helper_does_not_block_or_weaken_pin(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    a = await assist("127.0.0.1")
    try:
        wrong = a.address.rsplit(".", 1)[0] + "." + "11" * 32
        host = await peer_routes.choose_host("127.0.0.1", wrong + " " + a.address)
        try:
            code = _Invite.parse(host.invite)
            assert code.helper_pin.hex() == a.address.rsplit(".", 1)[1]
        finally:
            await host.close()
        with pytest.raises(ConnectionError):
            await peer_routes.choose_host("127.0.0.1", wrong + " " + wrong)
    finally:
        await a.close()


async def test_peer_rank_no_network_on_invalid_list(monkeypatch):
    async def reject(*args, **kwargs):
        raise AssertionError("validation must precede network access")

    monkeypatch.setattr(peer_routes, "host", reject)
    for raw in ["bad-code", "x" * 1025, "a b c d e"]:
        with pytest.raises(ValueError):
            await peer_routes.choose_host("127.0.0.1", raw)


async def test_peer_rank_fixed_port_honors_order_and_relay_opt_out(monkeypatch):
    a = await assist("127.0.0.1")
    b = await assist("127.0.0.1")
    calls = []

    async def select(bind, code, *, allow_relay):
        calls.append((bind, code, allow_relay))
        if code == a.address:
            raise ConnectionError
        return b

    try:
        monkeypatch.setattr(peer_routes, "host", select)
        bind = "127.0.0.1:46571"
        assert (
            await peer_routes.choose_host(bind, a.address + " " + b.address, allow_relay=False) is b
        )
        assert calls == [(bind, a.address, False), (bind, b.address, False)]
    finally:
        await a.close()
        await b.close()


async def test_peer_rank_cancel_during_cleanup_closes_winner(monkeypatch):
    helper = await assist("127.0.0.1")
    other = await assist("127.0.0.1")
    cleaning = asyncio.Event()
    closed = asyncio.Event()

    class Owner:
        async def close(self):
            closed.set()

    async def select(bind, code, *, allow_relay):
        if code == helper.address:
            return Owner()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.sleep(0.025)

    try:
        monkeypatch.setattr(peer_routes, "host", select)
        task = asyncio.create_task(
            peer_routes.choose_host("127.0.0.1", helper.address + " " + other.address)
        )
        await asyncio.wait_for(cleaning.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
    finally:
        await helper.close()
        await other.close()


async def test_peer_rank_cancellation_reclaims_connections(monkeypatch):
    helper = await assist("127.0.0.1")
    ready = asyncio.Event()
    stopped = asyncio.Event()

    async def slow(*args, **kwargs):
        try:
            ready.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    try:
        monkeypatch.setattr(peer_routes, "host", slow)
        task = asyncio.create_task(peer_routes.choose_host("127.0.0.1", helper.address))
        await asyncio.wait_for(ready.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
    finally:
        await helper.close()
