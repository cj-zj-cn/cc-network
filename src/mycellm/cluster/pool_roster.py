"""Bounded contributor details for enrolled clients and signed directory snapshots."""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

from .peer_wire import ADDRESS, pack_address, scope, unpack_address

PREFIX = b"CC-list1"
MAX_NODES = 1024
_MAX_GPU = 96
_INFO = struct.Struct("!QB")
_NODE = struct.Struct(f"!32sHH{ADDRESS.size}s")
_HIDDEN = bytes(ADDRESS.size)
MAX_BYTES = 4 + MAX_NODES * (_NODE.size + _INFO.size + _MAX_GPU)


@dataclass(frozen=True)
class Node:
    pin: bytes
    ip: str
    port: int
    capacity: int
    layers: int
    gpu: str
    budget_bytes: int


def observed_address(address, *, allow_loopback=False):
    """Only the directory supplies an address. Never expose mapped local endpoints."""
    ip, port = address
    try:
        network = scope(ip)
    except ValueError:
        return "", 0
    if 1024 <= port <= 65535 and (network == "wan" or allow_loopback and network == "loopback"):
        return ip, port
    return "", 0


def encode_info(gpu: str, budget_bytes: int) -> bytes:
    """The only client-supplied details are a display name and memory budget."""
    if type(budget_bytes) is not int or not 0 <= budget_bytes < 1 << 64:
        raise ValueError("invalid contributor memory budget")
    label = "".join(c if c.isprintable() else " " for c in gpu)
    raw = " ".join(label.split()).encode()[:_MAX_GPU].decode(errors="ignore").encode()
    return _INFO.pack(budget_bytes, len(raw)) + raw


def _label(raw):
    label = raw.decode()
    if len(raw) > _MAX_GPU or not label.isprintable():
        raise ValueError("invalid contributor GPU label")
    return label


async def read_info(channel) -> tuple[str, int]:
    budget, size = _INFO.unpack(await channel.read(_INFO.size))
    if size > _MAX_GPU:
        raise ValueError("contributor GPU label too long")
    return _label(await channel.read(size)), budget


def encode_nodes(nodes) -> bytes:
    body = bytearray()
    for index, node in enumerate(nodes):
        if (
            index >= MAX_NODES
            or len(node.pin) != 32
            or not 2 <= node.layers <= 512
            or not 1 <= node.capacity <= node.layers
        ):
            raise ValueError("invalid contributor row")
        address = (node.ip, node.port)
        if address != observed_address(address, allow_loopback=True):
            raise ValueError("private contributor endpoint")
        packed = pack_address(address) if node.ip else _HIDDEN
        body.extend(_NODE.pack(node.pin, node.capacity, node.layers, packed))
        body.extend(encode_info(node.gpu, node.budget_bytes))
    return len(body).to_bytes(4) + body


def decode_nodes(raw, *, allow_loopback=False) -> tuple[Node, ...]:
    if not 4 <= len(raw) <= MAX_BYTES or int.from_bytes(raw[:4]) != len(raw) - 4:
        raise ValueError("invalid contributor list size")
    nodes = {}
    pos = 4
    while pos < len(raw):
        if len(nodes) >= MAX_NODES or pos + _NODE.size + _INFO.size > len(raw):
            raise ValueError("invalid contributor list framing")
        pin, capacity, layers, packed = _NODE.unpack_from(raw, pos)
        pos += _NODE.size
        budget, size = _INFO.unpack_from(raw, pos)
        pos += _INFO.size
        if (
            pin in nodes
            or not 2 <= layers <= 512
            or not 1 <= capacity <= layers
            or pos + size > len(raw)
        ):
            raise ValueError("invalid contributor row")
        address = unpack_address(packed) if packed != _HIDDEN else ("", 0)
        if address != observed_address(address, allow_loopback=allow_loopback):
            raise ValueError("private contributor endpoint")
        nodes[pin] = Node(pin, *address, capacity, layers, _label(raw[pos : pos + size]), budget)
        pos += size
    return tuple(nodes.values())


async def read_nodes(channel) -> tuple[Node, ...]:
    header = await channel.read(4)
    size = int.from_bytes(header)
    if size > MAX_BYTES - 4:
        raise ValueError("contributor list too large")
    address = getattr(channel, "address", None)
    local = address is not None and ipaddress.ip_address(address[0]).is_loopback
    return decode_nodes(header + await channel.read(size), allow_loopback=local)
