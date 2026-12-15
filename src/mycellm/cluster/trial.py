"""Session-only integer simulations. No balance, storage or payment side effects."""

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock


def trial_shares(order: str, counts: Mapping[str, int], amount: int) -> dict[str, int]:
    """Largest remainders with deterministic per-order tie breaking."""
    if not order or not counts or type(amount) is not int or amount < 0:
        raise ValueError("无效的试算订单")
    if any(not d or type(n) is not int or n <= 0 for d, n in counts.items()):
        raise ValueError("无效的贡献份额")
    total = sum(counts.values())
    result = {}
    ranks = []
    for device, count in counts.items():
        result[device], remainder = divmod(amount * count, total)
        tie = sha256(f"{order}\0{device}".encode()).digest()
        ranks.append((-remainder, tie, device))
    for _, _, device in sorted(ranks)[: amount - sum(result.values())]:
        result[device] += 1
    return result


@dataclass(frozen=True)
class Receipt:
    prompt_tokens: int
    completion_tokens: int
    counts: tuple[tuple[str, int], ...]  # in engine order, defining each contiguous range
    shares: tuple[tuple[str, int], ...]


class TrialLedger:
    def __init__(self):
        self._lock = Lock()
        self._orders: dict[str, Receipt] = {}
        self._passed: dict[str, set[str]] = {}

    @property
    def orders(self):
        with self._lock:
            return self._orders.copy()

    def record(
        self,
        order: str,
        counts: Mapping[str, int],
        amount: int,
        *,
        completed: bool,
        prompt_tokens: int | None,
        completion_tokens: int | None,
    ) -> dict[str, int]:
        """Caller supplies verified device counts and final, uninterrupted usage only."""
        if completed is not True or any(
            type(n) is not int or n < 1 for n in (prompt_tokens, completion_tokens)
        ):
            return {}
        with self._lock:
            if order in self._orders:
                return {}
            counts = dict(counts)
            if not 2 <= len(counts) <= 16:
                raise ValueError("需要分层计算回执")
            shares = trial_shares(order, counts, amount)
            self._orders[order] = Receipt(
                prompt_tokens, completion_tokens, tuple(counts.items()), tuple(shares.items())
            )
            return shares

    def challenge(self, window: str, device: str, *, passed: bool):
        """The verifier reports successful, in-window challenges, never simple presence."""
        if passed is True and window and device:
            with self._lock:
                self._passed.setdefault(window, set()).add(device)

    def availability(self, window: str, budget: int) -> dict[str, int]:
        """Independent read-only projection of a window's budget. No accrual."""
        with self._lock:
            weights = dict.fromkeys(sorted(self._passed.get(window, ())), 1)
        return trial_shares(window, weights, budget) if weights else {}
