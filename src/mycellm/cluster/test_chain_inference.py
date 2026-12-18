"""Explicitly opted-in hall requests billed on the isolated test chain."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from mycellm.accounting.test_chain import TestChain

from .paired import CONTEXT, MAX_OUTPUT, _prompt

_INPUT_RATE = 3
_OUTPUT_RATE = 6
_MAX_HOLD = ((CONTEXT - 1) * _INPUT_RATE + MAX_OUTPUT * _OUTPUT_RATE) * 1_000_000
_REJOIN_SECONDS = 120


async def _chain(method, *args, **kwargs):
    # An already broadcast transaction must be reconciled before cancellation
    # is allowed to issue a competing refund.
    call = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        await asyncio.gather(call, return_exceptions=True)
        raise


async def _replacement(job, old, model):
    async with asyncio.timeout(_REJOIN_SECONDS):
        while True:
            route = job.session
            if route and route.ready and route.path_id != old and route.model.digest == model.digest:
                return route
            await asyncio.sleep(0.2)


async def run_order(job, prompt, config):
    session = job.session
    if not session or not session.ready or not hasattr(session, "metered_layers"):
        raise ValueError("测试 CC 只能用于就绪的公共分层路径")
    prompt = _prompt(prompt)
    model = session.model
    chain = await _chain(TestChain, config)
    order = uuid4().hex
    quote = {
        "model": model.digest, "layers": model.layers, "input_limit": CONTEXT - 1,
        "output_limit": MAX_OUTPUT, "input_rate": _INPUT_RATE, "output_rate": _OUTPUT_RATE,
        "expires_at": await _chain(chain.height) + 600,
    }

    async def assignments(route):
        layers = await route.metered_layers()
        try:
            return {chain.wallets[pin]: count for pin, count in layers.items()}
        except KeyError:
            raise ValueError("有分层节点未配置本机测试钱包") from None

    layers = await assignments(session)
    previous = None
    try:
        reserved = await _chain(chain.execute, "reserve", {"order": order, "quote": quote}, amount=_MAX_HOLD)
        job.emit("test_cc", {"order": order, "state": "held", "tx": reserved})
        for trial in range(2):
            path = session.path_id
            await _chain(chain.execute, "begin", {
                "order": order, "attempt": path, "previous": previous, "model": model.digest, "layers": layers,
            })
            active = await _chain(chain.order, order)
            if active["state"] != "held" or active["active"]["id"] != path:
                raise ValueError("测试订单没有有效的链上预留")
            if previous:
                job.emit("test_cc", {"order": order, "state": "rerouted", "path": path})
            try:
                answer = await session.ask_metered(prompt)
            except (ConnectionError, TimeoutError, PermissionError) as error:
                if trial or isinstance(error, PermissionError) and session.ready:
                    raise
                job.emit("test_cc", {"order": order, "state": "rejoining", "path": path})
                previous = path
                session = await _replacement(job, previous, model)
                layers = await assignments(session)
                continue
            receipt = {"order": order, "attempt": path, "input": answer.input_tokens, "output": answer.output_tokens}
            try:
                tx = await _chain(chain.execute, "settle", receipt)
            except (OSError, ValueError):
                # A lost acknowledgement does not turn a committed payment
                # into a failure, and does not warrant a second transfer.
                tx = None
            final = await _chain(chain.order, order)
            if (final["state"] != "settled" or final["active"]["id"] != path
                    or final["usage"] != {"input": answer.input_tokens, "output": answer.output_tokens}):
                raise ValueError("测试订单已关闭，未发生分账")
            job.emit("test_cc", {"order": order, "state": "settled", "tx": tx, "receipt": receipt})
            return answer.text
    except BaseException:
        try:
            current = await _chain(chain.order, order)
            if current["state"] == "held":
                active = current["active"]
                tx = await _chain(chain.execute, "refund", {
                    "order": order, "attempt": active["id"] if active else None,
                })
                final = await _chain(chain.order, order)
                job.emit("test_cc", {"order": order, "state": final["state"], "tx": tx})
        except (OSError, RuntimeError, ValueError, KeyError):
            job.emit("test_cc", {"order": order, "state": "check_order"})
        raise
