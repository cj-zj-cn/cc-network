"""Framing, socket lifetimes and the opaque binary copy loop for private rooms."""

import asyncio
import hashlib
import ipaddress
import json
import math
import re
import secrets
import ssl
from contextlib import suppress

HOST = "127.0.0.1"
LIMIT = 512 * 1024
TIMEOUT = 10
PRIVATE = tuple(ipaddress.ip_network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
NETWORK_ERRORS = (OSError, EOFError, ValueError, KeyError, TypeError, RecursionError)


def address(ip, port):
    if not isinstance(ip, str) or not (
        ip == HOST or any(ipaddress.IPv4Address(ip) in network for network in PRIVATE)
    ):
        raise ValueError("请使用指定的内网 IPv4 地址")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("无效的端口")


def name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise ValueError("无效的指令或标识")
    return value


def obj(value):
    if not isinstance(value, dict):
        raise ValueError("无效的消息")
    return value


def send(writer, kind, **body):
    data = json.dumps({"kind": kind, **body}, allow_nan=False, ensure_ascii=False).encode()
    if len(data) > LIMIT:
        raise ValueError("消息过长")
    if writer.is_closing() or writer.transport.get_write_buffer_size() > LIMIT * 2:
        writer.close()
        raise ConnectionError("连接已断开或繁忙")
    writer.write(len(data).to_bytes(4) + data)


def _finite(raw):
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("无效数字")
    return number


async def receive(reader):
    size = int.from_bytes(await reader.readexactly(4))
    if not 1 <= size <= LIMIT:
        raise ValueError("无效的消息长度")
    data = (await reader.readexactly(size)).decode()
    return obj(json.loads(data, parse_constant=_finite, parse_float=_finite))


async def close(writer):
    writer.close()
    with suppress(OSError, TimeoutError):
        async with asyncio.timeout(2):
            await writer.wait_closed()


class Endpoint:
    """Pin the actual TLS peer certificate before sending any credentials."""

    def __init__(self, ip, port, pin):
        address(ip, port)
        if not re.fullmatch(r"[a-f0-9]{64}", pin):
            raise ValueError("无效的证书指纹")
        self.ip, self.port, self.pin = ip, port, pin
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    async def open(self):
        async with asyncio.timeout(TIMEOUT):
            reader, writer = await asyncio.open_connection(
                self.ip, self.port, ssl=self.ctx, server_hostname="", ssl_shutdown_timeout=1
            )
            cert = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            if not secrets.compare_digest(hashlib.sha256(cert).hexdigest(), self.pin):
                await close(writer)
                raise PermissionError("证书指纹不符")
            return reader, writer


class Tasks:
    """Own spawned operations, including sockets accepted just before cancellation."""

    def __init__(self):
        self.active = set()
        self.closed = False

    def spawn(self, coro, writer=None):
        if self.closed:
            coro.close()
            if writer:
                writer.close()
            return
        task = asyncio.create_task(coro)
        self.active.add(task)

        def finished(task):
            self.active.discard(task)
            if writer:
                writer.close()
            if not task.cancelled():
                with suppress(*NETWORK_ERRORS):
                    task.result()

        task.add_done_callback(finished)

    def cancel(self):
        self.closed = True
        for task in self.active:
            if task is not asyncio.current_task():
                task.cancel()

    async def wait(self):
        await asyncio.gather(
            *(t for t in self.active if t is not asyncio.current_task()), return_exceptions=True
        )


async def bridge(left, right):
    """One side closing invalidates both. Never retry or frame model traffic."""

    async def copy(reader, writer):
        while data := await reader.read(128 * 1024):
            writer.write(data)
            await writer.drain()

    tasks = [
        asyncio.create_task(copy(left[0], right[1])),
        asyncio.create_task(copy(right[0], left[1])),
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        left[1].close()
        right[1].close()
        await asyncio.gather(*tasks, return_exceptions=True)
