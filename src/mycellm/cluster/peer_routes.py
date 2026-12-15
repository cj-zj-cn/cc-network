"""Bounded selection among CC helpers explicitly supplied by the host."""

from __future__ import annotations

import asyncio

from .peer import Host, host
from .peer_helper import parse_helper
from .peer_wire import bind_address


async def choose_host(bind: str, helpers: str = "", *, allow_relay: bool = True) -> Host:
    """Keep only the first authenticated, available room. No third-party discovery."""
    if len(helpers) > 1024:
        raise ValueError("助连码列表过长")
    if not helpers.strip():
        return await host(bind, allow_relay=allow_relay)
    codes = list(dict.fromkeys(helpers.replace(",", " ").replace("，", " ").split()))
    if not 1 <= len(codes) <= 4:
        raise ValueError("请输入 1 至 4 个 CC 助连码，用空格分隔")
    for code in codes:
        parse_helper(code)
    _, port = bind_address(bind, wildcard=True)
    if port:
        # Fixed-port hosts cannot race multiple listeners on one UDP endpoint.
        for code in codes:
            try:
                return await host(bind, code, allow_relay=allow_relay)
            except OSError:
                continue
        raise ConnectionError("助连节点不可用，请核对助连码和绑定地址")

    tasks = [asyncio.create_task(host(bind, code, allow_relay=allow_relay)) for code in codes]
    winner = None

    async def release_unused():
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if not isinstance(result, BaseException) and result is not winner:
                await result.close()

    try:
        for reply in asyncio.as_completed(tasks):
            try:
                winner = await reply
                break
            except OSError:
                continue
        if winner is None:
            raise ConnectionError("助连节点不可用，请核对助连码和网络")
    finally:
        cleanup = asyncio.create_task(release_unused())
        try:
            await asyncio.shield(cleanup)
        except BaseException:
            if winner is not None:
                await winner.close()
            await cleanup
            raise
    return winner
