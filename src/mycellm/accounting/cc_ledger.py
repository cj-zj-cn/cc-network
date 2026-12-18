"""CC test ledger for a single trusted settlement authority.

This SQLite file is independent of the upstream credit tracker. The caller
authenticates the agreed quote and supplies the authoritative time in seconds.
One write transaction serializes reservations, retries, refunds and payments.
Amounts stay as decimal text on disk and arbitrary precision integers in Python.
"""
from contextlib import closing, contextmanager
from collections.abc import Mapping
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3
import time

from mycellm.cluster.trial import trial_shares

UNIT = 10**12
SUPPLY = 100_000_000 * UNIT


def _identifier(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("invalid identity or order")


def _count(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("expected a non-negative integer")
    return value


def _now(value):
    return int(time.time()) if value is None else _count(value)


def _token_fee(input_tokens, output, input_rate, output_rate):
    return (input_tokens * input_rate + output * output_rate) * (UNIT // 10**6)


@dataclass(frozen=True)
class Quote:
    buyer: str
    provider: str
    model_digest: str
    input_tokens: int
    output_limit: int
    input_rate: int  # whole CC per million tokens
    output_rate: int
    expires: int

    def fee(self, output: int) -> int:
        for value in (self.buyer, self.provider, self.model_digest):
            _identifier(value)
        for value in (self.input_tokens, self.output_limit, self.input_rate,
                      self.output_rate, self.expires, output):
            _count(value)
        if self.buyer == self.provider or output > self.output_limit:
            raise ValueError("invalid parties or output limit")
        return _token_fee(self.input_tokens, output, self.input_rate, self.output_rate)


@dataclass(frozen=True)
class PoolQuote:
    buyer: str
    model_digest: str
    layers: int
    input_limit: int
    output_limit: int
    input_rate: int
    output_rate: int
    expires: int

    def fee(self, input_tokens: int, output: int) -> int:
        for value in (self.buyer, self.model_digest):
            _identifier(value)
        for value in (self.layers, self.input_limit, self.output_limit,
                      self.input_rate, self.output_rate, self.expires, input_tokens, output):
            _count(value)
        if not 2 <= self.layers <= 512 or not 0 < input_tokens <= self.input_limit or output > self.output_limit:
            raise ValueError("invalid layer count or usage beyond quote")
        return _token_fee(input_tokens, output, self.input_rate, self.output_rate)


@dataclass(frozen=True)
class Bill:
    state: str
    held: int
    paid: int = 0
    refund: int = 0


def _bill(row):
    state = "refunded" if row["failed"] else row["state"]
    return Bill(state, int(row["held"]), int(row["paid"]), int(row["refund"]))


def _order(db, order):
    return db.execute("""SELECT o.*, a.order_id AS pool_order, a.attempt, a.input_tokens, a.failed
                         FROM cc_orders o LEFT JOIN cc_pool_active a ON o.id = a.order_id
                         WHERE o.id=?""", (order,)).fetchone()


def _pool_order(db, order):
    row = _order(db, order)
    if not row or row["pool_order"] is None:
        raise ValueError("unknown pool order")
    return row


def _balance(db, peer):
    row = db.execute("SELECT amount FROM cc_accounts WHERE peer=?", (peer,)).fetchone()
    return int(row[0]) if row else 0


def _change(db, peer, delta):
    amount = _balance(db, peer) + delta
    if amount < 0:
        raise ValueError("insufficient funds")
    db.execute("""INSERT INTO cc_accounts VALUES (?, ?)
                  ON CONFLICT(peer) DO UPDATE SET amount=excluded.amount""", (peer, str(amount)))


class CCLedger:
    def __init__(self, path: Path):
        self.path = Path(path)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cc_accounts(peer TEXT PRIMARY KEY, amount TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cc_orders(
                    id TEXT PRIMARY KEY, quote TEXT NOT NULL, expires INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('held','settled','expired')),
                    held TEXT NOT NULL, paid TEXT NOT NULL DEFAULT '0',
                    refund TEXT NOT NULL DEFAULT '0', output INTEGER
                );
                CREATE INDEX IF NOT EXISTS cc_expiry ON cc_orders(state, expires);
                CREATE TABLE IF NOT EXISTS cc_pool_active(
                    order_id TEXT PRIMARY KEY, attempt TEXT, input_tokens INTEGER,
                    failed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS cc_pool_attempts(
                    order_id TEXT NOT NULL, attempt TEXT NOT NULL, layers TEXT NOT NULL,
                    PRIMARY KEY(order_id, attempt)
                );
                CREATE TABLE IF NOT EXISTS cc_pool_payouts(
                    order_id TEXT NOT NULL, device TEXT NOT NULL, amount TEXT NOT NULL,
                    PRIMARY KEY(order_id, device)
                );
            """)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self, balances: dict[str, int]):
        for peer, amount in balances.items():
            _identifier(peer)
            if type(amount) is not int or amount < 0:
                raise ValueError("invalid allocation")
        if sum(balances.values()) != SUPPLY:
            raise ValueError("allocations must equal fixed supply")
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM cc_accounts LIMIT 1").fetchone():
                raise ValueError("already initialized")
            db.executemany("INSERT INTO cc_accounts VALUES (?,?)",
                           [(key, str(value)) for key, value in balances.items()])

    def balance(self, peer: str) -> int:
        with closing(sqlite3.connect(self.path)) as db:
            return _balance(db, peer)

    def total(self) -> int:
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT amount FROM cc_accounts UNION ALL
                                 SELECT held FROM cc_orders WHERE state='held'""")
            return sum(int(row[0]) for row in rows)

    def reserve(self, order: str, quote: Quote | PoolQuote, *, now=None) -> Bill:
        _identifier(order)
        pool = isinstance(quote, PoolQuote)
        held = quote.fee(quote.input_limit, quote.output_limit) if pool else quote.fee(quote.output_limit)
        encoded = json.dumps(asdict(quote), sort_keys=True, separators=(",", ":"))
        with self._transaction() as db:
            row = _order(db, order)
            if row:
                if row["quote"] != encoded:
                    raise ValueError("order already has another quote")
                if row["state"] == "held" and row["expires"] <= _now(now):
                    return self._refund(db, row)
                return _bill(row)
            if quote.expires <= _now(now) or held == 0:
                raise ValueError("expired or empty reservation")
            _change(db, quote.buyer, -held)
            db.execute("""INSERT INTO cc_orders(id,quote,expires,state,held)
                          VALUES (?,?,?,'held',?)""", (order, encoded, quote.expires, str(held)))
            if pool:
                db.execute("INSERT INTO cc_pool_active(order_id) VALUES (?)", (order,))
            return Bill("held", held)

    @staticmethod
    def _finish(db, row, buyer, payouts, output):
        held = int(row["held"])
        paid = sum(payouts.values())
        refund = held - paid
        state = "expired" if output is None else "settled"
        for device, amount in payouts.items():
            if amount:
                _change(db, device, amount)
        _change(db, buyer, refund)
        db.execute("UPDATE cc_orders SET state=?, paid=?, refund=?, output=? WHERE id=?",
                   (state, str(paid), str(refund), output, row["id"]))
        return Bill(state, held, paid, refund)

    @classmethod
    def _refund(cls, db, row):
        return cls._finish(db, row, json.loads(row["quote"])["buyer"], {}, None)

    def settle(self, order: str, output: int, *, now=None) -> Bill:
        _identifier(order)
        _count(output)
        with self._transaction() as db:
            row = _order(db, order)
            if not row or row["pool_order"] is not None:
                raise ValueError("unknown single-provider order")
            if row["state"] == "settled" and row["output"] != output:
                raise ValueError("conflicting receipt")
            if row["state"] != "held":
                return _bill(row)
            if row["expires"] <= _now(now):
                return self._refund(db, row)
            quote = Quote(**json.loads(row["quote"]))
            return self._finish(db, row, quote.buyer, {quote.provider: quote.fee(output)}, output)

    def begin_attempt(self, order: str, attempt: str, model_digest: str,
                      layers: Mapping[str, int], *, previous=None, now=None) -> Bill:
        """Install the route's verified layer map. Only its current owner can be replaced."""
        for value in (order, attempt, model_digest):
            _identifier(value)
        if previous is not None:
            _identifier(previous)
        counts = dict(layers)
        for device, count in counts.items():
            _identifier(device)
            if type(count) is not int or count < 1:
                raise ValueError("invalid contribution")
        encoded = json.dumps(counts, sort_keys=True, separators=(",", ":"))
        with self._transaction() as db:
            row = _pool_order(db, order)
            quote = PoolQuote(**json.loads(row["quote"]))
            if model_digest != quote.model_digest or not 2 <= len(counts) or sum(counts.values()) != quote.layers:
                raise ValueError("route does not cover the quoted model")
            if row["state"] != "held":
                return _bill(row)
            if row["expires"] <= _now(now):
                return self._refund(db, row)
            used = db.execute("SELECT layers FROM cc_pool_attempts WHERE order_id=? AND attempt=?",
                              (order, attempt)).fetchone()
            if used:
                if row["attempt"] != attempt or used["layers"] != encoded:
                    raise ValueError("attempt was already used")
                return _bill(row)
            if row["attempt"] != previous:
                raise ValueError("attempt has been superseded")
            db.execute("INSERT INTO cc_pool_attempts VALUES (?,?,?)", (order, attempt, encoded))
            db.execute("UPDATE cc_pool_active SET attempt=? WHERE order_id=?", (attempt, order))
            return _bill(row)

    def settle_pool(self, order: str, attempt: str, input_tokens: int, output: int, *, now=None) -> Bill:
        """Pay only the current attempt's completed receipt, once per order."""
        _identifier(order)
        _identifier(attempt)
        _count(input_tokens)
        _count(output)
        with self._transaction() as db:
            row = _pool_order(db, order)
            if row["attempt"] != attempt:
                raise ValueError("attempt has been superseded")
            if row["state"] == "settled" and (row["input_tokens"], row["output"]) != (input_tokens, output):
                raise ValueError("conflicting receipt")
            if row["state"] != "held":
                return _bill(row)
            if row["expires"] <= _now(now):
                return self._refund(db, row)
            quote = PoolQuote(**json.loads(row["quote"]))
            counts = db.execute("SELECT layers FROM cc_pool_attempts WHERE order_id=? AND attempt=?",
                                (order, attempt)).fetchone()
            payouts = trial_shares(order, json.loads(counts["layers"]), quote.fee(input_tokens, output))
            payouts.pop(quote.buyer, None)  # Self-computation reduces the bill.
            db.executemany("INSERT INTO cc_pool_payouts VALUES (?,?,?)",
                           [(order, device, str(amount)) for device, amount in payouts.items()])
            db.execute("UPDATE cc_pool_active SET input_tokens=? WHERE order_id=?", (input_tokens, order))
            return self._finish(db, row, quote.buyer, payouts, output)

    def refund_pool(self, order: str, attempt: str | None = None) -> Bill:
        """Release a failed order's full hold. A stale controller cannot cancel its replacement."""
        _identifier(order)
        if attempt is not None:
            _identifier(attempt)
        with self._transaction() as db:
            row = _pool_order(db, order)
            if row["attempt"] != attempt:
                raise ValueError("attempt has been superseded")
            if row["state"] == "held":
                self._refund(db, row)
                db.execute("UPDATE cc_pool_active SET failed=1 WHERE order_id=?", (order,))
                row = _order(db, order)
            return _bill(row)

    def payouts(self, order: str) -> dict[str, int]:
        _identifier(order)
        with closing(sqlite3.connect(self.path)) as db:
            return {device: int(amount) for device, amount in db.execute(
                "SELECT device, amount FROM cc_pool_payouts WHERE order_id=?", (order,)
            )}

    def expire(self, *, now=None) -> int:
        with self._transaction() as db:
            rows = db.execute("SELECT * FROM cc_orders WHERE state='held' AND expires<=?",
                              (_now(now),)).fetchall()
            for row in rows:
                self._refund(db, row)
            return len(rows)
