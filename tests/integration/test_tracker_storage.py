"""Exercise settlement against real SQLite commits, including a failed write."""
import asyncio
import time

import pytest
from sqlalchemy import text

from mycellm.accounting.receipts import ReceiptValidator, build_receipt_data, sign_receipt
from mycellm.accounting.tracker import settle_cosigned_receipt
from mycellm.identity.keys import generate_device_key
from mycellm.identity.peer_id import peer_id_from_bytes
from mycellm.storage.engine import close_database, get_engine, init_database
from mycellm.storage.repositories import NetworkLedgerRepository


@pytest.fixture
async def parties(tmp_path):
    path = str(tmp_path / "tracker.db")
    await init_database(db_path=path)
    payer, worker = generate_device_key(), generate_device_key()
    a, b = [peer_id_from_bytes(k.public_bytes) for k in (payer, worker)]
    repo = NetworkLedgerRepository()
    for name in (a, b):
        await repo.ensure_account(name, 100, "local")

    def signed(order="r1", cost=1.0, network="local"):
        ts = time.time()
        data = build_receipt_data(a, b, "test", 200, cost, order, ts, network)
        return dict(consumer=a, seeder=b, request_id=order, model="test", tokens=200,
                    ts=ts, cost=cost, network_id=network, seeder_pubkey=worker.public_bytes.hex(),
                    consumer_pubkey=payer.public_bytes.hex(), seeder_signature=sign_receipt(worker, data),
                    consumer_signature=sign_receipt(payer, data))

    async def balance():
        return await repo.balance(a, "local"), await repo.balance(b, "local")

    try:
        yield repo, signed, balance, path
    finally:
        await close_database()


async def test_restart_and_network_scope(parties):
    repo, signed, balance, path = parties
    receipt = signed()
    assert (await settle_cosigned_receipt(repo, ReceiptValidator(), receipt))["ok"]
    await close_database()
    await init_database(db_path=path)
    validation = ReceiptValidator()
    result = await settle_cosigned_receipt(repo, validation, receipt)
    assert result == {"ok": True, "reason": "replay", "consumer_balance": 99, "seeder_balance": 101}
    assert (await settle_cosigned_receipt(repo, validation, signed(cost=2.0)))["reason"] == "conflict"
    assert (await settle_cosigned_receipt(repo, validation, signed(network="other")))["ok"]
    assert await balance() == (99, 101)


async def test_rollback_includes_receipt_and_both_accounts(parties):
    repo, signed, balance, _ = parties
    receipt, validator = signed(), ReceiptValidator()
    async with get_engine().begin() as conn:
        await conn.execute(text("""CREATE TRIGGER refuse_credit BEFORE INSERT ON transactions
            WHEN NEW.direction = 'credit' BEGIN SELECT RAISE(ABORT, 'write interrupted'); END"""))
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError, match="write interrupted"):
        await settle_cosigned_receipt(repo, validator, receipt)
    assert await balance() == (100, 100)
    async with get_engine().begin() as conn:
        await conn.execute(text("DROP TRIGGER refuse_credit"))
    assert (await settle_cosigned_receipt(repo, validator, receipt))["ok"]
    assert await balance() == (99, 101)


async def test_concurrent_receipts_no_overdraft(parties):
    repo, signed, balance, _ = parties
    receipt = signed(cost=75.0)
    results = await asyncio.gather(*[
        settle_cosigned_receipt(repo, ReceiptValidator(), r)
        for r in (receipt, receipt, signed("r2", 75.0))
    ])
    assert sum(r["reason"] == "settled" for r in results) == 1
    assert sum(r["reason"] == "insufficient_consumer_balance" for r in results) >= 1
    assert await balance() == (25, 175)


async def test_duplicate_returns_original_result_without_consuming_rate_limit(parties):
    from unittest.mock import AsyncMock, MagicMock
    from mycellm.api.gateway import submit_receipts

    _, signed, balance, _ = parties
    first = signed()
    request = MagicMock()
    request.app.state.node.tracker_validator = ReceiptValidator(max_receipts_per_minute=2)
    request.json = AsyncMock(return_value={"receipts": [
        first, first, signed("r2"), first, signed("r3"),
    ]})
    response = await submit_receipts(request)
    assert response["settled"] == 2
    rows = response["results"]
    assert [r["reason"] for r in rows] == ["settled", "replay", "settled", "replay", "rate_limited"]
    assert rows[3] == rows[1] == dict(rows[0], reason="replay")
    assert await balance() == (98, 102)


async def test_no_empty_order_id(parties):
    repo, signed, balance, _ = parties
    assert (await settle_cosigned_receipt(repo, ReceiptValidator(), signed("")))["reason"] == "malformed"
    assert await balance() == (100, 100)
