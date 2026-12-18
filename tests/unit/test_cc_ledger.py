from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3

import pytest


def setup_ledger(tmp_path):
    from mycellm.accounting.cc_ledger import CCLedger, Quote, UNIT, SUPPLY
    ledger = CCLedger(tmp_path / "测试 CC.sqlite")
    ledger.initialize({"buyer": UNIT, "reserve": SUPPLY - UNIT})
    return ledger, Quote("buyer", "provider", "weights:test", 1000, 500, 2, 8, 200)


def test_cc_quote_and_reopen(tmp_path):
    ledger, quote = setup_ledger(tmp_path)
    from mycellm.accounting.cc_ledger import CCLedger, UNIT, SUPPLY
    assert SUPPLY == 10**20
    hold = ledger.reserve("o1", quote, now=10)
    assert hold.held == 6_000_000_000 and ledger.balance("buyer") == UNIT - hold.held
    assert ledger.reserve("o1", quote, now=11) == hold
    assert ledger.total() == SUPPLY
    with pytest.raises(ValueError):
        ledger.reserve("o1", replace(quote, output_rate=10), now=11)
    with pytest.raises(ValueError):
        ledger.settle("o1", 501, now=12)
    result = ledger.settle("o1", 250, now=15)
    assert result.paid == 4_000_000_000 and result.refund == 2_000_000_000
    reopened = CCLedger(ledger.path)
    assert reopened.settle("o1", 250, now=999) == result
    assert reopened.balance("buyer") == UNIT - result.paid
    assert reopened.balance("provider") == result.paid
    assert reopened.total() == SUPPLY
    with pytest.raises(ValueError):
        reopened.settle("o1", 251, now=16)
    with pytest.raises(ValueError):
        reopened.initialize({"buyer": SUPPLY})


def test_cc_expiry_and_bad_usage(tmp_path):
    ledger, quote = setup_ledger(tmp_path)
    from mycellm.accounting.cc_ledger import UNIT, SUPPLY
    for q in (replace(quote, output_rate=-1), replace(quote, input_tokens=True),
              replace(quote, output_limit=1.5), replace(quote, provider="buyer"),
              replace(quote, input_rate=10**12)):
        with pytest.raises(ValueError):
            ledger.reserve("bad", q, now=1)
    ledger.reserve("one", quote, now=1)
    ledger.reserve("two", quote, now=1)
    assert ledger.expire(now=199) == 0
    assert ledger.settle("one", 50, now=200).state == "expired"
    assert ledger.expire(now=201) == 1
    assert ledger.expire(now=202) == 0
    assert ledger.settle("two", 1, now=300).paid == 0
    assert ledger.balance("buyer") == UNIT and ledger.total() == SUPPLY


def test_cc_exactly_once_and_write_failure(tmp_path):
    ledger, quote = setup_ledger(tmp_path)
    from mycellm.accounting.cc_ledger import SUPPLY
    ledger.reserve("order", quote, now=1)
    db = sqlite3.connect(ledger.path, isolation_level=None)
    db.execute("""CREATE TRIGGER stop_order BEFORE UPDATE ON cc_orders
                  BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.settle("order", 250, now=5)
    assert ledger.total() == SUPPLY and ledger.balance("provider") == 0
    db.execute("DROP TRIGGER stop_order")
    db.close()
    with ThreadPoolExecutor(4) as threads:
        bills = list(threads.map(lambda _: ledger.settle("order", 250, now=10), range(8)))
    assert len(set(bills)) == 1 and ledger.balance("provider") == 4_000_000_000
    assert ledger.total() == SUPPLY


def test_pool_refund_and_expiry_release_the_full_hold(tmp_path):
    from mycellm.accounting.cc_ledger import PoolQuote, SUPPLY, UNIT

    ledger, _ = setup_ledger(tmp_path)
    quote = PoolQuote("buyer", "model", 4, 100, 50, 2, 8, 20)
    held = ledger.reserve("failed", quote, now=1)
    assert held.held == 600_000_000
    ledger.begin_attempt("failed", "route-1", "model", {"a": 1, "b": 3}, now=2)
    refund = ledger.refund_pool("failed", "route-1")
    assert (refund.state, refund.paid, refund.refund) == ("refunded", 0, held.held)
    assert ledger.refund_pool("failed", "route-1") == refund
    assert ledger.settle_pool("failed", "route-1", 90, 10, now=4) == refund
    assert ledger.payouts("failed") == {}
    assert ledger.reserve("failed", quote, now=5) == refund
    ledger.reserve("expired", quote, now=5)
    assert ledger.expire(now=20) == 1
    assert ledger.expire(now=20) == 0
    assert ledger.reserve("expired", quote, now=20).state == "expired"
    assert ledger.balance("buyer") == UNIT and ledger.total() == SUPPLY
    with pytest.raises(ValueError, match="insufficient"):
        ledger.reserve("unfunded", replace(quote, output_limit=10**8), now=1)
    assert ledger.balance("buyer") == UNIT


def test_pool_concurrent_receipts_atomic_payouts_and_self_share(tmp_path):
    from mycellm.accounting.cc_ledger import CCLedger, PoolQuote, SUPPLY, UNIT

    ledger, _ = setup_ledger(tmp_path)
    quote = PoolQuote("buyer", "model", 6, 100, 50, 2, 8, 50)
    counts = {"a": 1, "buyer": 2, "b": 3}
    held = ledger.reserve("order", quote, now=1)
    with pytest.raises(ValueError, match="cover"):
        ledger.begin_attempt("order", "first", "wrong-model", counts, now=2)
    ledger.begin_attempt("order", "first", "model", counts, now=2)
    ledger.begin_attempt("order", "second", "model", counts, previous="first", now=3)
    with pytest.raises(ValueError, match="already used"):
        ledger.begin_attempt("order", "first", "model", counts, previous="second", now=4)
    with pytest.raises(ValueError, match="superseded"):
        ledger.begin_attempt("order", "third", "model", counts, previous="first", now=4)
    with pytest.raises(ValueError, match="beyond quote"):
        ledger.settle_pool("order", "second", 100, 51, now=5)

    with sqlite3.connect(ledger.path, isolation_level=None) as db:
        db.execute("""CREATE TRIGGER stop_pool_order BEFORE UPDATE ON cc_orders
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            ledger.settle_pool("order", "second", 100, 50, now=6)
        db.execute("DROP TRIGGER stop_pool_order")
    assert ledger.payouts("order") == {}
    assert ledger.balance("a") == ledger.balance("b") == 0
    assert ledger.balance("buyer") == UNIT - held.held and ledger.total() == SUPPLY
    coordinators = (ledger, CCLedger(ledger.path)) * 4
    with ThreadPoolExecutor(4) as threads:
        bills = list(threads.map(lambda db: db.settle_pool("order", "second", 100, 50, now=7), coordinators))
    bill = bills[0]
    assert all(other == bill for other in bills)
    assert (bill.paid, bill.refund) == (400_000_000, 200_000_000)
    assert ledger.payouts("order") == {"a": 100_000_000, "b": 300_000_000}
    assert ledger.balance("a") == 100_000_000 and ledger.balance("b") == 300_000_000
    assert ledger.balance("buyer") == UNIT - bill.paid and ledger.total() == SUPPLY
    # The payment may already have committed when a coordinator loses its ack.
    recovered = CCLedger(ledger.path)
    assert recovered.begin_attempt("order", "recovered-after-ack-loss", "model",
                                   counts, previous="second", now=8) == bill
    with pytest.raises(ValueError, match="superseded"):
        recovered.settle_pool("order", "recovered-after-ack-loss", 100, 50, now=9)
    with pytest.raises(ValueError, match="conflicting"):
        ledger.settle_pool("order", "second", 99, 50, now=10)
