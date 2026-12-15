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
