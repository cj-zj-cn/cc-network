"""CC test ledger for a single trusted settlement authority.

This SQLite file is independent of the upstream credit tracker. The caller
authenticates the agreed quote and supplies the authoritative time in seconds.
One write transaction serializes reservations, retries, refunds and payments.
Amounts stay as decimal text on disk and arbitrary precision integers in Python.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3
import time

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
        return (self.input_tokens * self.input_rate + output * self.output_rate) * (UNIT // 10**6)


@dataclass(frozen=True)
class Bill:
    state: str
    held: int
    paid: int = 0
    refund: int = 0


def _bill(row):
    return Bill(row["state"], int(row["held"]), int(row["paid"]), int(row["refund"]))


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

    def reserve(self, order: str, quote: Quote, *, now=None) -> Bill:
        _identifier(order)
        held = quote.fee(quote.output_limit)
        encoded = json.dumps(asdict(quote), sort_keys=True, separators=(",", ":"))
        with self._transaction() as db:
            row = db.execute("SELECT * FROM cc_orders WHERE id=?", (order,)).fetchone()
            if row:
                if row["quote"] != encoded:
                    raise ValueError("order already has another quote")
                if row["state"] == "held" and row["expires"] <= _now(now):
                    return self._finish(db, row, None)
                return _bill(row)
            if quote.expires <= _now(now) or held == 0:
                raise ValueError("expired or empty reservation")
            _change(db, quote.buyer, -held)
            db.execute("""INSERT INTO cc_orders(id,quote,expires,state,held)
                          VALUES (?,?,?,'held',?)""", (order, encoded, quote.expires, str(held)))
            return Bill("held", held)

    @staticmethod
    def _finish(db, row, output):
        quote = Quote(**json.loads(row["quote"]))
        held = int(row["held"])
        paid = 0 if output is None else quote.fee(output)
        refund = held - paid
        state = "expired" if output is None else "settled"
        if paid:
            _change(db, quote.provider, paid)
        _change(db, quote.buyer, refund)
        db.execute("UPDATE cc_orders SET state=?, paid=?, refund=?, output=? WHERE id=?",
                   (state, str(paid), str(refund), output, row["id"]))
        return Bill(state, held, paid, refund)

    def settle(self, order: str, output: int, *, now=None) -> Bill:
        _identifier(order)
        _count(output)
        with self._transaction() as db:
            row = db.execute("SELECT * FROM cc_orders WHERE id=?", (order,)).fetchone()
            if not row:
                raise ValueError("unknown order")
            if row["state"] == "settled" and row["output"] != output:
                raise ValueError("conflicting receipt")
            if row["state"] != "held":
                return _bill(row)
            return self._finish(db, row, None if row["expires"] <= _now(now) else output)

    def expire(self, *, now=None) -> int:
        with self._transaction() as db:
            rows = db.execute("SELECT * FROM cc_orders WHERE state='held' AND expires<=?",
                              (_now(now),)).fetchall()
            for row in rows:
                self._finish(db, row, None)
            return len(rows)
