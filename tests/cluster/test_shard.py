"""Exercise the worker pipe contract without requiring a multi-GB model in CI."""

import asyncio
import struct
import sys
from pathlib import Path

import pytest

from mycellm.cluster.shard import Shard


def worker(tmp_path: Path, output: bytes, side="head", cut=2):
    script = tmp_path / "worker.py"
    script.write_text(
        f"import sys, time\nsys.stdout.buffer.write({output!r})\n"
        "sys.stdout.buffer.flush()\ntime.sleep(20)\n",
        encoding="ascii",
    )
    return Shard(Path(sys.executable), script, cut, side, False)


def ready(first=0, loaded=2, gpu=0):
    return b"1" + struct.pack("<7IQ", 32, 4, 8, 100, first, loaded, gpu, 512)


@pytest.mark.parametrize("cut", [0, -1, 512, 1.5, True])
def test_refuse_empty_or_invalid_split(tmp_path, cut):
    with pytest.raises(ValueError):
        worker(tmp_path, b"", cut=cut)


def test_no_reference_side_in_client(tmp_path):
    with pytest.raises(ValueError):
        worker(tmp_path, b"", side="reference")


@pytest.mark.parametrize(
    "response",
    [b"1\xff\xff\xff\xff", b"?\0\0\0\0", ready(2), ready(0, 1), ready(gpu=1)],
)
async def test_reject_corrupt_or_misplaced_worker(tmp_path, response):
    shard = worker(tmp_path, response)
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(shard.start(), timeout=5)
    with pytest.raises(RuntimeError):
        await shard.reset()


async def test_wait_closed_detects_unexpected_idle_exit_and_normal_shutdown(tmp_path):
    for unexpected in (True, False):
        shard = worker(tmp_path, ready())
        try:
            await shard.start()
            pending = asyncio.create_task(shard.wait_closed())
            await asyncio.sleep(0)
            assert not pending.done()
            if unexpected:
                shard._proc.kill()
            else:
                await shard.close()
            await asyncio.wait_for(pending, 5)
        finally:
            await shard.close()


async def test_close_stops_child_and_interrupts_decode(tmp_path):
    shard = worker(tmp_path, ready())
    await shard.start()
    proc = shard._proc
    pending = asyncio.create_task(shard.head([1]))
    await asyncio.sleep(0)
    await asyncio.wait_for(shard.close(), timeout=3)
    assert proc.returncode is not None
    with pytest.raises(RuntimeError):
        await pending
    await shard.close()


async def test_cancelled_read_discards_worker(tmp_path):
    shard = worker(tmp_path, ready())
    await shard.start()
    proc = shard._proc
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(shard.reset(), timeout=0.1)
    assert proc.returncode is not None


async def test_bad_activation_reply_cannot_reuse_kv(tmp_path):
    shard = worker(tmp_path, ready() + b"H\x01\0\0\0X")
    await shard.start()
    with pytest.raises(RuntimeError):
        await shard.head([99])
    with pytest.raises(RuntimeError):
        await shard.reset()


async def test_validate_tail_shapes_and_token_ids(tmp_path):
    shard = worker(tmp_path, ready(2) + b"T\x04\0\0\0\x64\0\0\0", side="tail")
    await shard.start()
    try:
        for invalid in (b"", bytes(15), bytes(2049 * 16)):
            with pytest.raises(ValueError):
                await shard.tail(invalid)
        with pytest.raises(ValueError):
            await shard.head([0])
        with pytest.raises(RuntimeError):
            await shard.tail(bytes(16))
    finally:
        await shard.close()


async def test_context_limit_and_reset(tmp_path):
    one = b"T\x04\0\0\0\x01\0\0\0"
    shard = worker(tmp_path, ready(2) + one + b"R\0\0\0\0" + one, side="tail")
    await shard.start()
    try:
        assert await shard.tail(bytes(2048 * 16)) == 1
        with pytest.raises(ValueError):
            await shard.tail(bytes(16))
        await shard.reset()
        assert await shard.tail(bytes(16)) == 1
    finally:
        await shard.close()
