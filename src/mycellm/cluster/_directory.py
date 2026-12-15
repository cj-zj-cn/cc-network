"""Trusted, single-loop directory. Only authenticated command senders identify devices."""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from secrets import token_hex
from time import monotonic

from ._wire import Tasks, name
from .pool import Key, Metrics, Offer, Pool, Region, TrialLedger
from .pool import Path as Route
from .transport import Room

TTL = 3600
CHAT_TIMEOUT = 180
OUTPUT_LIMIT = 64 * 1024


def region(value) -> Region:
    if value is None:
        return None
    lat, lon = value
    if not all(type(n) in (int, float) for n in (lat, lon)) or not (
        -90 <= lat <= 90 and -180 <= lon <= 180
    ):
        raise ValueError("无效的粗略位置")
    return round(lat), round(lon)


@dataclass(frozen=True)
class Listing:
    key: Key
    name: str
    size_bytes: int
    overhead_bytes: int
    layer_bytes: int

    def __post_init__(self):
        if not (
            re.fullmatch("[0-9a-f]{64}", self.key.digest)
            and re.fullmatch("[A-Za-z0-9_]{1,32}", self.key.quantization)
            and 256 <= self.key.context <= 2048
            and 1 <= len(self.name) <= 256
            and self.name.isprintable()
            and all(
                type(n) is int and 1 <= n <= 1 << 40
                for n in (self.size_bytes, self.layer_bytes, self.overhead_bytes)
            )
        ):
            raise ValueError("无效的模型")

    def estimate(self, free: int) -> int:
        return min(self.key.layers, max(0, free - self.overhead_bytes) // self.layer_bytes)


@dataclass
class Order:
    customer: str
    handle: Route
    nonce: str
    number: str
    start: float
    first: float = 0
    size: int = 0


class Directory:
    """All lease changes are synchronous. Slow operations use revocable, correlated calls."""

    def __init__(self, profile: Path):
        self.room = Room(profile, self.command, self.lost)
        self.pool = Pool()
        self.trial = TrialLedger()
        self.listings: dict[Key, Listing] = {}
        self.offers: dict[str, Offer] = {}
        self.paths: dict[str, Route] = {}
        self.deadlines = {}
        self.orders: dict[str, Order] = {}
        self.pending = {}
        self.stopping = {}
        self.measured = {}
        self.challenges = {}
        self.tasks = Tasks()

    async def stop(self):
        self.tasks.cancel()
        await self.room.stop()
        await self.tasks.wait()

    async def _call(self, device, op, job, timeout=10, **data):
        # An authenticated response from a different member never fulfils this call.
        key = token_hex(16)
        future = asyncio.get_running_loop().create_future()
        self.pending[device, key] = (job, future)
        try:
            async with asyncio.timeout(timeout):
                await self.room.push(device, op, dict(call=key, job=job, **data))
                return await future
        finally:
            self.pending.pop((device, key), None)

    def _cancel(self, job):
        for pending, future in self.pending.values():
            if pending == job and not future.done():
                future.set_exception(ConnectionError())

    def lost(self, device):
        self._withdraw(device)
        self.stopping.pop(device, None)
        self.challenges.pop(device, None)
        for (peer, _), (_, future) in self.pending.items():
            if peer == device and not future.done():
                future.set_exception(ConnectionError())
        for job, order in list(self.orders.items()):
            if order.customer == device:
                self._retire(job)

    def _withdraw(self, device):
        self.offers.pop(device, None)
        self.challenges.pop(device, None)
        path = self.pool.withdraw(device)
        if path:
            self._retire(str(path.lease))
        self.listings = {o.key: self.listings[o.key] for o in self.offers.values() if o.host}

    def _retire(self, job, failed=None):
        path = self.paths.pop(job, None)
        if path is None:
            return
        self.measured.pop(path.host, None)
        self.room.cancel(job)
        self.deadlines.pop(job).cancel()
        self._cancel(job)
        if order := self.orders.pop(job, None):
            self.pool.finish(order.handle)
            self.tasks.spawn(self._end(order, complete=False))
        self.pool.release(path)
        # Keep the whole retiring group out of planning until teardown settles.
        retiring = []
        for device in path.devices:
            self.pool.withdraw(device)
            if device == failed:
                self._withdraw(device)
            if device in self.room.roster:
                self.stopping[device] = job
                retiring.append(device)
        self.tasks.spawn(self._release(retiring, job, failed))

    async def _release(self, devices, job, failed):
        async def stop(device):
            if self.stopping.get(device) == job:
                await self._call(device, "release", job, 30, failed=device == failed)

        results = await asyncio.gather(*(stop(d) for d in devices), return_exceptions=True)
        for device, result in zip(devices, results):
            if self.stopping.get(device) != job:
                continue
            del self.stopping[device]
            if isinstance(result, BaseException):
                self._withdraw(device)
            elif device in self.offers:
                self.pool.offer(self.offers[device])
        self._schedule()

    def _schedule(self):
        if self.tasks.closed:
            return
        for key in self.listings:
            for proposal in self.pool.plan(key).paths:
                path = self.pool.reserve(proposal)
                if not path:
                    continue
                job = str(path.lease)
                self.paths[job] = path
                loop = asyncio.get_running_loop()
                self.deadlines[job] = loop.call_later(TTL, self._retire, job)
                for device in path.devices[1:]:
                    self.room.authorize(job, path.host, device, TTL)
                self.tasks.spawn(self._load(job, path))

    async def _load(self, job, path):
        if job not in self.paths:
            return
        device = path.host
        try:
            for device in path.devices[1:]:
                await self._call(device, "worker", job, 60, path=asdict(path))
            device = path.host
            data = await self._call(device, "load", job, 330, path=asdict(path))
            layers = data["layers"]
            if type(layers) is not list:
                raise ValueError
            await self._confirm(job, path)
            self.pool.verify(path, dict(enumerate(layers)))
        except Exception:
            # Bound retries. The failed participant must opt in again.
            self._retire(job, device)

    async def _confirm(self, job, path):
        await asyncio.gather(*(self._call(d, "alive", job) for d in path.devices))
        if not self._live(job):
            raise ConnectionError

    def _live(self, job):
        return (
            self.room.has_job(job)
            and job in self.paths
            and self.deadlines[job].when() > asyncio.get_running_loop().time()
        )

    def _catalogue(self, device):
        earned = sum(dict(r.shares).get(device, 0) for r in self.trial.orders.values())
        credit = self.trial.availability(self._window(), 100).get(device, 0)
        models = []
        for key, listing in self.listings.items():
            plan = self.pool.plan(key)
            hosts = [o for o in self.pool.offers(key) if o.host]
            models.append(
                dict(
                    **asdict(listing),
                    missing=plan.missing,
                    availability=plan.availability,
                    hosts=len(hosts),
                    candidates=len(self.pool.offers(key)),
                    loading=[asdict(p) for p in plan.loading],
                    ready=[asdict(p) for p in plan.ready],
                    busy=[asdict(p) for p in plan.busy],
                    earned=earned,
                    credit=credit,
                )
            )
        return dict(models=models, earned=earned, credit=credit)

    def _offer(self, device, p):
        if device in self.offers or device in self.stopping:
            raise ValueError
        key = Key(**p["key"])
        listing = self.listings.get(key)
        host = "model" in p
        if host:
            candidate = Listing(key, **p["model"])
            if listing and replace(candidate, name=listing.name) != listing:
                raise ValueError
            listing = listing or candidate
        if not listing:
            raise ValueError
        offer = Offer(
            device,
            key,
            p["capacity"],
            host,
            region(p["region"]),
            metrics=Metrics(rtt_ms=self.room.roster[device] or 0),
        )
        self.pool.offer(offer)
        self.offers[device] = offer
        self.listings[key] = listing
        self._schedule()

    def _ask(self, device, p):
        key = Key(**p["key"])
        prompt, tokens, nonce = p["prompt"], p["tokens"], name(p["nonce"])
        if not (
            type(prompt) is str
            and prompt.strip()
            and len(prompt.encode()) <= 8192
            and type(tokens) is int
            and 1 <= tokens <= 512
        ):
            raise ValueError
        if any(o.customer == device for o in self.orders.values()):
            raise ValueError
        roster = self.room.roster
        metrics = {
            d: replace(self.measured.get(d, Metrics()), rtt_ms=(rtt or 0) + (roster[device] or 0))
            for d, rtt in roster.items()
        }
        selected = self.pool.select_with_reason(
            key, region=region(p["region"]), metrics=metrics, tokens=tokens
        )
        if not selected:
            return {"error": "暂无空闲的完整路径"}
        handle, reason, seconds = selected
        job = str(handle.lease)
        order = self.orders[job] = Order(device, handle, nonce, token_hex(16), monotonic())
        self.tasks.spawn(self._generate(job, order, prompt, tokens))
        return dict(
            order=order.number,
            path=asdict(handle),
            estimate=asdict(metrics[handle.host]),
            reason=reason,
            seconds=seconds,
        )

    async def _generate(self, job, order, prompt, tokens):
        if self.orders.get(job) is not order:
            return
        path = order.handle
        try:
            async with asyncio.timeout(CHAT_TIMEOUT):
                result = await self._call(
                    path.host,
                    "generate",
                    job,
                    CHAT_TIMEOUT,
                    prompt=prompt,
                    tokens=tokens,
                    order=order.number,
                )
                elapsed = monotonic() - order.start
                # The requester must still be waiting and have received the whole output.
                await self._call(
                    order.customer, "received", job, nonce=order.nonce, size=order.size
                )
                await self._confirm(job, path)
                if self.orders.get(job) is not order or not self.pool.finish(path):
                    raise ConnectionError
                del self.orders[job]
        except Exception:
            self._retire(job)
            return
        inputs, outputs = result.get("inputs"), result.get("outputs")
        valid = (
            result.get("finish") == "stop"
            and order.size > 0
            and (
                type(inputs) is int
                and 1 <= inputs <= path.key.context
                and type(outputs) is int
                and 1 <= outputs <= tokens
            )
        )
        if not valid:
            await self._end(order, complete=False)
            return
        shares = self.trial.record(
            order.number,
            dict(zip(path.devices, path.counts)),
            100,
            completed=True,
            prompt_tokens=inputs,
            completion_tokens=outputs,
        )
        rate = outputs / max(elapsed, 0.001)
        self.measured[path.host] = Metrics(rate=rate, ttft_s=order.first)
        await self._end(
            order,
            complete=True,
            prompt_tokens=inputs,
            completion_tokens=outputs,
            shares=shares,
            ttft_s=order.first,
            rate=rate,
        )

    async def _end(self, order, **data):
        try:
            async with asyncio.timeout(5):
                await self.room.push(
                    order.customer, "end", dict(nonce=order.nonce, order=order.number, **data)
                )
        except OSError:
            pass

    @staticmethod
    def _window():
        return str(int(monotonic() // 300))

    async def command(self, device, op, p):
        if op in ("ask", "lobby"):
            for job in list(self.paths):
                if not self._live(job):
                    self._retire(job)
        if op == "reply":
            _, future = self.pending[device, p["call"]]
            if not future.done():
                if type(p.get("result")) is dict:
                    future.set_result(p["result"])
                else:
                    future.set_exception(ConnectionError())
        elif op == "leave":
            await self.room.revoke(device)
        elif op == "lobby":
            return self._catalogue(device)
        elif op == "offer":
            self._offer(device, p)
        elif op == "withdraw":
            self._withdraw(device)
        elif op == "failed":
            if device in self.paths[p["job"]].devices:
                self._retire(p["job"], device)
        elif op == "lend":
            job = p["job"]
            path = self.paths[job]
            if (
                device not in path.devices
                or job in self.orders
                or path not in self.pool.plan(path.key).ready
            ):
                raise ValueError
            self._retire(job)
        elif op == "ask":
            return self._ask(device, p)
        elif op == "abort":
            for job, o in list(self.orders.items()):
                if o.customer == device and o.nonce == p["nonce"]:
                    self._retire(job)
        elif op == "text":
            order = self.orders[p["job"]]
            text = p["text"]
            if (
                device != order.handle.host
                or p["order"] != order.number
                or type(text) is not str
                or not text
                or len(text) > 4096
            ):
                raise ValueError
            order.size += len(text.encode())
            if order.size > OUTPUT_LIMIT:
                self._retire(p["job"])
                raise ValueError
            if not order.first:
                order.first = monotonic() - order.start
            async with asyncio.timeout(5):
                await self.room.push(
                    order.customer, "text", dict(nonce=order.nonce, order=order.number, text=text)
                )
        elif op in ("challenge", "proof"):
            offer = self.offers[device]
            if any(device in path.devices for path in self.paths.values()):
                raise ValueError
            window = self._window()
            if op == "challenge":
                nonce = token_hex(16)
                self.challenges[device] = (nonce, window, monotonic() + 30)
                return dict(nonce=nonce)
            nonce, original, until = self.challenges.pop(device)
            free = p["free"]
            valid = (
                nonce == p["nonce"]
                and window == original
                and monotonic() < until
                and type(free) is int
                and self.listings[offer.key].estimate(free) >= offer.capacity
            )
            self.trial.challenge(window, device, passed=valid)
            return dict(passed=valid)
        else:
            raise ValueError
        return {}
