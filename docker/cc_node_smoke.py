"""Offline image check using two temporary helpers and two in-memory contributors."""

import asyncio
import hashlib
import struct
from contextlib import AsyncExitStack, asynccontextmanager

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mycellm.cluster import directory_sync, model_dht, peer_helper, pool_agreement, pool_roster
from mycellm.cluster import public_directory as protocol
from mycellm.cluster.peer_wire import ASSIST, UDP, client

TAG = directory_sync.model_tag("a" * 64)
SUMMARY = protocol.STATUS.pack(2, 0, 4, 4)


@asynccontextmanager
async def connect(seed):
    address, pin = seed
    channel = client(address, ASSIST)
    transport = UDP(("127.0.0.1", 0), directory_sync._Datagrams(channel))
    try:
        await channel.establish(transport, pin)
        yield channel
    finally:
        channel.close()
        transport.close()
        await asyncio.gather(transport.reader, return_exceptions=True)


async def expect(channel, data):
    if await channel.read(len(data)) != data:
        raise RuntimeError(f"Unexpected response, expected {data!r}")


async def enroll(channel, origin):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    raw = protocol.JOIN.pack(TAG, bytes(32), 4, 2, public)
    channel.write(b"C\x00" + raw)
    challenge = await channel.read(32)
    if not challenge.startswith(pool_agreement.CHALLENGE_PREFIX):
        raise RuntimeError("Missing negotiation challenge")
    channel.write(key.sign(protocol.proof(challenge, raw, origin)))
    await expect(channel, b"+")
    channel.write(b"U" + pool_roster.encode_info("Test GPU", 1 << 30) + b"S")
    await expect(channel, b"S")
    await channel.read(protocol.STATUS.size)  # The announcement has now been processed.
    return hashlib.sha256(public).digest()


async def check():
    async with asyncio.timeout(15), AsyncExitStack() as stack:
        entry = await peer_helper.assist("127.0.0.1", allow_match=True)
        stack.push_async_callback(entry.close)
        host = await peer_helper.assist("127.0.0.1", allow_match=True)
        stack.push_async_callback(host.close)
        entry.federation.configured = (host.seed,)
        members = {}
        for _ in range(2):
            channel = await stack.enter_async_context(connect(host.seed))
            pin = await enroll(channel, host.seed[1])
            members[pin] = channel
        _, providers = await model_dht.lookup([entry.seed], TAG)
        if providers != (host.seed,):
            raise RuntimeError("DHT failed to locate the enrolled model")
        async with connect(host.seed) as browser:
            browser.write(b"V\x01\x01")
            await expect(browser, b"+")
            browser.write(TAG)
            await expect(browser, SUMMARY)

        plans = {}
        for pin, channel in members.items():
            channel.write(b"L")
            await expect(channel, b"L" + SUMMARY)
            roster = await pool_roster.read_nodes(channel)
            if {node.pin for node in roster if node.gpu == "Test GPU"} != members.keys():
                raise RuntimeError("Incorrect contributor roster")
            vote, plan = pool_agreement.vote(await pool_agreement.read_ballot(channel), 4, pin)
            if not vote:
                raise RuntimeError("No layer plan")
            plans[pin] = plan
            channel.write(vote)
        for pin, channel in members.items():
            await expect(channel, b"A")
            path, index, size = protocol.ASSIGNMENT.unpack(
                await channel.read(protocol.ASSIGNMENT.size)
            )
            counts = struct.unpack(f"!{size}H", await channel.read(2 * size))
            edge = await channel.read(protocol.EDGE_SIZE)
            plans[pin].validate((path, index, counts, [(edge[:32], edge[32:])]), pin)


if __name__ == "__main__":
    asyncio.run(check())
    print("PASS pinned QUIC, signed enrollment, DHT, public summary, roster and layer agreement")
