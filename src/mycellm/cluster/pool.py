"""Room-local planning. Only the trusted directory publishes offers and engine evidence."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from threading import Lock

from .trial import TrialLedger, trial_shares

__all__ = ["Key", "Offer", "Metrics", "Path", "Plan", "Pool", "TrialLedger", "trial_shares"]

Region = tuple[float, float] | None


@dataclass(frozen=True)
class Key:
    digest: str
    quantization: str
    context: int
    layers: int

    def __post_init__(self):
        if (
            not self.digest
            or not self.quantization
            or type(self.context) is not int
            or self.context < 1
        ):
            raise ValueError("无效的模型标识")
        if type(self.layers) is not int or not 2 <= self.layers <= 512:
            raise ValueError("无效的模型层数")


@dataclass(frozen=True)
class Metrics:
    """Latest measurement, or initial probe estimates before generation."""

    rtt_ms: float = 0
    rate: float = 10
    ttft_s: float = 0
    queue_s: float = 0

    def __post_init__(self):
        for n in (self.rtt_ms, self.rate, self.ttft_s, self.queue_s):
            if not math.isfinite(n) or n < 0:
                raise ValueError("无效的性能数据")
        if not self.rate:
            raise ValueError("生成速度必须为正数")

    def seconds(self, tokens: int) -> float:
        return self.rtt_ms / 1000 + self.queue_s + self.ttft_s + tokens / self.rate


@dataclass(frozen=True)
class Offer:
    """One consenting device. Capacity in layers, eligible interval [start, stop)."""

    device: str
    key: Key
    capacity: int
    host: bool = False
    region: Region = None
    start: int = 0
    stop: int | None = None
    metrics: Metrics = Metrics()

    def __post_init__(self):
        if self.stop is None:
            object.__setattr__(self, "stop", self.key.layers)
        if (
            not isinstance(self.device, str)
            or not self.device
            or type(self.host) is not bool
            or any(type(n) is not int for n in (self.capacity, self.start, self.stop))
            or not 1 <= self.capacity <= self.key.layers
            or not 0 <= self.start < self.stop <= self.key.layers
            or (self.host and self.start)
        ):
            raise ValueError("无效的设备或分层范围")
        if self.region is not None:
            lat, lon = self.region
            if type(self.region) is not tuple or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("无效的区域")


@dataclass(frozen=True)
class Path:
    key: Key
    devices: tuple[str, ...]
    counts: tuple[int, ...]
    lease: int = 0

    @property
    def host(self) -> str:
        return self.devices[0]


@dataclass(frozen=True)
class Plan:
    paths: tuple[Path, ...]  # disjoint, still to be reserved
    missing: tuple[int, ...]  # next incomplete path, zero based
    availability: tuple[int, ...]  # distinct free options, not additive
    loading: tuple[Path, ...]
    ready: tuple[Path, ...]
    busy: tuple[Path, ...]


def _distance(a: Region, b: Region) -> float:
    """Great-circle distance in km. No latency inferred from geography."""
    if a is None or b is None:
        return 0
    x, y = math.radians(a[0]), math.radians(b[0])
    lon = math.radians(a[1] - b[1])
    h = math.sin((x - y) / 2) ** 2 + math.cos(x) * math.cos(y) * math.sin(lon / 2) ** 2
    return 12742 * math.asin(min(1.0, math.sqrt(h)))


def _availability(key, offers):
    diff = [0] * (key.layers + 1)
    for o in offers:
        start = 0 if o.host else max(o.start, 1)
        stop = min(o.stop, o.capacity, key.layers - 1) if o.host else o.stop
        diff[start] += 1
        diff[stop] -= 1
    for i in range(1, key.layers):
        diff[i] += diff[i - 1]
    return tuple(diff[:-1])


def _assemble(host, workers, availability, last_used, conserve):
    """Bounded beam over contiguous segments. Equivalent offers need one branch.

    Extend a segment as far as possible. Any covered prefix of the following
    worker's interval can be dropped without changing the remaining suffix.
    Keep alternatives for scarce suffixes where a flexible GPU is irreplaceable.
    """
    total = host.key.layers
    end = min(host.capacity, host.stop, total - 1)
    initial = Path(host.key, (host.device,), (end,))
    # Scarcity cost of consuming a GPU also usable on another path.
    rarity = [0.0]
    for count in availability:
        rarity.append(rarity[-1] + 1 / max(1, count))
    # If a peer in an interchangeable set has no location, compare that
    # set by measured performance alone. Otherwise prefer a nearby region
    # within a quarter-second service band, then measurements over distance.
    unlocated = {(o.start, o.stop, o.capacity) for o in workers if o.region is None}

    def preference(o):
        eta = o.metrics.seconds(1)
        band = 0
        if (o.start, o.stop, o.capacity) not in unlocated:
            band = int(_distance(host.region, o.region) / 200)
        return (eta // 0.25, band, eta, last_used.get(o.device, 0), o.device)

    ranked = sorted(workers, key=preference)
    states = [(end, (), 0.0, initial)]
    best = (tuple(range(end, total)), initial)
    for _ in range(15):
        choices = []
        for pos, gaps, cost, path in states:
            seen = set()
            for rank, o in enumerate(ranked):
                shape = (o.start, o.stop, o.capacity)
                if shape in seen or o.stop <= pos or o.device in path.devices:
                    continue
                seen.add(shape)
                start = max(o.start, pos)
                stop = min(o.stop, start + o.capacity)
                holes = gaps + tuple(range(pos, start))
                penalty = rarity[o.stop] - rarity[stop] + rarity[start] - rarity[o.start]
                if conserve:
                    unused = min(o.capacity, o.stop - o.start) - (stop - start)
                    penalty += unused / 1000
                score = cost + penalty + rank / (1000 * len(ranked))
                new = Path(host.key, path.devices + (o.device,), path.counts + (stop - start,))
                choices.append((stop, holes, score, new))
        if not choices:
            break
        choices.sort(key=lambda s: (len(s[1]), -s[0], s[2]))
        if choices[0][0] == total and not choices[0][1]:
            return (), choices[0][3]
        states = []
        for stop, holes, score, new in choices:
            if total - stop + len(holes) < len(best[0]):
                best = (holes + tuple(range(stop, total)), new)
            if stop < total and len(states) < 16:
                states.append((stop, holes, score, new))
    return best


def _pack(key, hosts, workers, used, *, conserve, fair=True):
    paths = []
    missing = tuple(range(key.layers))
    while hosts:
        supply = _availability(key, hosts + workers)
        candidates = {}
        for host in hosts:
            shape = (min(host.capacity, host.stop), host.region)
            if shape not in candidates:
                candidates[shape] = _assemble(host, workers, supply, used, conserve)
        missing, path = min(
            candidates.values(),
            key=lambda x: (len(x[0]), used.get(x[1].host, 0) if fair else 0, len(x[1].devices)),
        )
        if missing:
            break
        paths.append(path)
        hosts = [o for o in hosts if o.device != path.host]
        workers = [o for o in workers if o.device not in path.devices]
        missing = tuple(range(key.layers))
    return paths, missing


class Pool:
    """One instance per trusted directory across all models. Call withdraw on loss."""

    def __init__(self):
        self._lock = Lock()
        self._offers: dict[tuple[Key, str], Offer] = {}
        self._leased: dict[str, Path] = {}
        self._verified: set[int] = set()
        self._busy: dict[int, Path] = {}
        self._last_used: dict[str, int] = {}
        self._last_request: dict[int, int] = {}
        self._serial = 0

    def offer(self, offer: Offer):
        with self._lock:
            lease = self._leased.get(offer.device)
            if lease and lease.key == offer.key:
                raise ValueError("使用中的分层不可变更")
            self._offers[offer.key, offer.device] = offer

    def offers(self, key: Key | None = None) -> tuple[Offer, ...]:
        with self._lock:
            return tuple(o for o in self._offers.values() if key is None or o.key == key)

    def plan(self, key: Key) -> Plan:
        """Read-only snapshot. Reserve each candidate before starting its engine."""
        with self._lock:
            free = [
                o for o in self._offers.values() if o.key == key and o.device not in self._leased
            ]
            active = [p for d, p in self._leased.items() if p.key == key and d == p.host]
            loading = tuple(p for p in active if p.lease not in self._verified)
            ready = tuple(p for p in active if p.lease in self._verified)
            busy = tuple(p for p in ready if p.lease in self._busy)
            used = self._last_used.copy()

        hosts = sorted(
            (o for o in free if o.host),
            key=lambda o: (used.get(o.device, 0), o.metrics.seconds(1), o.device),
        )
        workers = [o for o in free if not o.host]
        availability = _availability(key, free)
        paths, missing = _pack(key, hosts, workers, used, conserve=False)
        # Only give up rotation or a faster worker to complete more groups.
        # Equal host histories make the width-first passes redundant.
        alternatives = [(True, True)]
        if len({used.get(o.device, 0) for o in hosts}) > 1:
            alternatives.extend([(False, False), (False, True)])
        for fair, conserve in alternatives:
            if not paths or len(paths) == len(hosts):
                break
            alternative, gaps = _pack(key, hosts, workers, used, conserve=conserve, fair=fair)
            if len(alternative) > len(paths):
                paths, missing = alternative, gaps
        return Plan(tuple(paths), missing, availability, loading, ready, busy)

    def reserve(self, path: Path) -> Path | None:
        """Revalidate the entire proposal under one lock. No partial holds."""
        with self._lock:
            if (
                path.lease
                or type(path.devices) is not tuple
                or type(path.counts) is not tuple
                or not 2 <= len(path.devices) == len(path.counts) <= 16
                or len(set(path.devices)) != len(path.devices)
            ):
                return None
            pos = 0
            for d, n in zip(path.devices, path.counts):
                o = self._offers.get((path.key, d))
                if (
                    not o
                    or d in self._leased
                    or o.host != (pos == 0)
                    or type(n) is not int
                    or not 1 <= n <= o.capacity
                    or not o.start <= pos < pos + n <= o.stop
                ):
                    return None
                pos += n
            if pos != path.key.layers:
                return None
            self._serial += 1
            lease = replace(path, lease=self._serial)
            for d in lease.devices:
                self._leased[d] = lease
                self._last_used[d] = lease.lease
            return lease

    def verify(self, path: Path, layers: Mapping[int, int]):
        """Accept only a trusted engine's post-probe layer-to-device-index map."""
        with self._lock:
            if self._leased.get(path.host) is not path:
                raise ValueError("路径已失效")
            if not isinstance(layers, Mapping):
                raise ValueError("无效的分层回执")
            actual = dict(layers)
            expected = dict(enumerate(i for i, n in enumerate(path.counts) for _ in range(n)))
            if actual != expected or any(
                type(k) is not int or type(v) is not int for k, v in actual.items()
            ):
                raise ValueError("分层验证失败")
            self._verified.add(path.lease)

    def select(
        self,
        key: Key,
        *,
        region: Region = None,
        metrics: Mapping[str, Metrics] | None = None,
        tokens: int = 128,
    ) -> Path | None:
        """Claim one idle path. Pass the returned request handle to finish."""
        selected = self.select_with_reason(key, region=region, metrics=metrics, tokens=tokens)
        return selected[0] if selected else None

    def select_with_reason(
        self,
        key: Key,
        *,
        region: Region = None,
        metrics: Mapping[str, Metrics] | None = None,
        tokens: int = 128,
    ) -> tuple[Path, str, float] | None:
        """Claim an idle path and explain the deciding step using the same snapshot."""
        with self._lock:
            options = []
            for d, path in self._leased.items():
                if (
                    d != path.host
                    or path.key != key
                    or path.lease not in self._verified
                    or path.lease in self._busy
                ):
                    continue
                host = self._offers[key, d]
                estimate = (metrics or {}).get(d, host.metrics).seconds(tokens)
                options.append((estimate, int(_distance(region, host.region) / 200), path))
            if not options:
                return None
            # Expand beyond local candidates if queues or measured service
            # make them materially slower. Rotate comparable paths in a region.
            fastest = min(t for t, _, _ in options)
            near = [x for x in options if x[0] <= fastest + 0.25]
            band = min(b for _, b, _ in near)
            peers = [x for x in near if x[1] == band]
            seconds, _, path = min(peers, key=lambda x: self._last_request.get(x[2].lease, 0))
            if len(options) == 1:
                reason = "only"
            elif len(near) == 1:
                reason = "speed"
            elif len(peers) == 1:
                reason = "proximity" if self._offers[key, path.host].region else "unlocated"
            else:
                reason = "rotation"
            self._serial += 1
            self._last_request[path.lease] = self._serial
            handle = replace(path)
            self._busy[path.lease] = handle
            return handle, reason, seconds

    def finish(self, handle: Path) -> bool:
        with self._lock:
            if self._busy.get(handle.lease) is not handle:
                return False
            del self._busy[handle.lease]
            return True

    def _drop(self, path):
        for d in path.devices:
            del self._leased[d]
        self._verified.discard(path.lease)
        self._busy.pop(path.lease, None)
        self._last_request.pop(path.lease, None)

    def release(self, path: Path) -> bool:
        """Release an idle/loading lease after stopping its engine."""
        with self._lock:
            if self._leased.get(path.host) is not path or path.lease in self._busy:
                return False
            self._drop(path)
            return True

    def withdraw(self, device: str) -> Path | None:
        """On revocation/disconnect, invalidate immediately, including an active request."""
        with self._lock:
            for k in [k for k in self._offers if k[1] == device]:
                del self._offers[k]
            path = self._leased.get(device)
            if path:
                self._drop(path)
            return path
