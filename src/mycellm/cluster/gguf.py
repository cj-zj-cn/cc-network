"""Bounded inspection of single-file GGUF v3 text transformers."""

from __future__ import annotations

import hashlib
import math
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# GGUF metadata scalar encodings and GGML tensor (elements, bytes) per block.
_SCALARS = {
    0: "B",
    1: "b",
    2: "H",
    3: "h",
    4: "I",
    5: "i",
    6: "f",
    7: "?",
    10: "Q",
    11: "q",
    12: "d",
}
_BLOCKS = {
    0: (1, 4),
    1: (1, 2),
    2: (32, 18),
    3: (32, 20),
    6: (32, 22),
    7: (32, 24),
    8: (32, 34),
    10: (256, 84),
    11: (256, 110),
    12: (256, 144),
    13: (256, 176),
    14: (256, 210),
    20: (32, 18),  # IQ4_NL, also used in mixed Q2_K files
    30: (1, 2),
}
_QUANT = {
    0: "F32",
    1: "F16",
    2: "Q4_0",
    3: "Q4_1",
    7: "Q8_0",
    8: "Q5_0",
    9: "Q5_1",
    10: "Q2_K",
    11: "Q3_K_S",
    12: "Q3_K_M",
    13: "Q3_K_L",
    14: "Q4_K_S",
    15: "Q4_K_M",
    16: "Q5_K_S",
    17: "Q5_K_M",
    18: "Q6_K",
    32: "BF16",
}


@dataclass(frozen=True)
class Model:
    path: Path
    digest: str
    name: str
    quantization: str
    context: int
    size_bytes: int
    layer_bytes: tuple[int, ...]  # weights and f16 KV cache per transformer block
    overhead_bytes: int
    cpu_embedding_bytes: int = 0  # input weights kept off Vulkan by the split worker
    architecture: str = ""

    @property
    def layers(self) -> int:
        return len(self.layer_bytes)

    def capacity(self, free_bytes: int) -> int:
        """Conservative estimate for arbitrary placement, never a hard limit."""
        usable = max(0, free_bytes - self.overhead_bytes)
        return min(self.layers, usable // max(self.layer_bytes))


class _Reader:
    def __init__(self, file: BinaryIO):
        self.file = file
        self.remaining_items = 4_000_000

    def read(self, n: int) -> bytes:
        if self.file.tell() + n > 128 << 20:
            raise ValueError("GGUF 元数据超出上限")
        data = self.file.read(n)
        if len(data) != n:
            raise ValueError("GGUF 文件不完整")
        return data

    def unpack(self, fmt: str):
        return struct.unpack("<" + fmt, self.read(struct.calcsize("<" + fmt)))

    def string(self, limit: int = 1 << 20) -> str:
        (length,) = self.unpack("Q")
        if length > limit:
            raise ValueError("GGUF 字符串过长")
        return self.read(length).decode("utf-8")

    def value(self):
        (kind,) = self.unpack("I")
        if kind in _SCALARS:
            return self.unpack(_SCALARS[kind])[0]
        if kind == 8:
            return self.string()
        if kind != 9:
            raise ValueError("不支持的 GGUF 字段")
        element, count = self.unpack("IQ")
        self.remaining_items -= count
        if self.remaining_items < 0:
            raise ValueError("GGUF 数组过长")
        if element == 8:
            for _ in range(count):
                self.string()
        elif element in _SCALARS:
            self.read(count * struct.calcsize("<" + _SCALARS[element]))
        else:
            raise ValueError("不支持的 GGUF 数组")

    def tensors(self, count: int, layers: int, align: int, size: int) -> tuple[list[int], int, int]:
        blocks = [0] * layers
        shared = embedding = 0
        names, spans = set(), []
        for _ in range(count):
            name = self.string(64)
            (ndims,) = self.unpack("I")
            if not re.fullmatch(r"[\w.]+", name) or name in names or not 1 <= ndims <= 4:
                raise ValueError("GGUF 张量名称或维度无效")
            names.add(name)
            dims = self.unpack("Q" * ndims)
            kind, offset = self.unpack("IQ")
            if kind not in _BLOCKS:
                raise ValueError("不支持的 GGUF 张量类型")
            block, width = _BLOCKS[kind]
            if not min(dims) or dims[0] % block or offset % align:
                raise ValueError("GGUF 张量未对齐")
            length = math.prod(dims) // block * width
            spans.append((offset, offset + length))
            if name.startswith("blk."):
                match = re.fullmatch(r"blk\.([0-9]+)\..+", name)
                if not match or (i := int(match[1])) >= layers:
                    raise ValueError("GGUF 层号无效")
                blocks[i] += length
            else:
                shared += length
                if name == "token_embd.weight":
                    embedding = length
        start = (self.file.tell() + align - 1) // align * align
        end = 0
        for offset, next_end in sorted(spans):
            if offset < end or start + next_end > size:
                raise ValueError("GGUF 张量重叠或越界")
            end = next_end
        if not all(blocks) or "token_embd.weight" not in names:
            raise ValueError("GGUF 模型缺层或缺少词嵌入")
        # Without a separate output the tail reuses the embedding on the GPU.
        return blocks, shared, embedding if "output.weight" in names else 0


def inspect_model(path: str | Path, *, cancel=None) -> Model:
    """Read, validate and hash a local model. Run off the event loop for large files."""
    path = Path(path).resolve(strict=True)
    size = path.stat().st_size
    if not path.is_file() or not 24 <= size <= 1 << 40:
        raise ValueError("GGUF 文件大小无效")
    with path.open("rb") as file:
        reader = _Reader(file)
        magic, version, tensors, fields = reader.unpack("4sIQQ")
        if magic != b"GGUF" or version != 3 or not 1 <= tensors <= 100_000 or fields > 10_000:
            raise ValueError("仅支持单文件 GGUF v3")
        meta = {}
        for _ in range(fields):
            key = reader.string(256)
            if key in meta or not re.fullmatch(r"[\w.-]+", key):
                raise ValueError("GGUF 元数据键无效")
            meta[key] = reader.value()

        def number(key, default=None, minimum=1, maximum=1 << 24):
            n = meta.get(key, default)
            if type(n) is not int or not minimum <= n <= maximum:
                raise ValueError(f"GGUF 字段无效 {key}")
            return n

        arch = meta.get("general.architecture")
        name = meta.get("general.name", path.stem)
        quant = _QUANT.get(number("general.file_type", minimum=0))
        align = number("general.alignment", 32, maximum=4096)
        # llama-gguf-split --merge leaves the index and total, but resets the count.
        merged = number("split.count", 1, minimum=0, maximum=1) == 0
        if (
            not isinstance(arch, str)
            or not re.fullmatch("[a-z0-9_]{1,64}", arch)
            or not isinstance(name, str)
            or not name.isprintable()
            or not 1 <= len(name) <= 256
            or not quant
            or align & (align - 1)
            or number("split.no", None if merged else 0, minimum=0) != 0
            or number("split.tensors.count", None if merged else tensors) != tensors
        ):
            raise ValueError("不支持的 GGUF 模型")
        layers = number(f"{arch}.block_count", minimum=2, maximum=512)
        context = min(2048, number(f"{arch}.context_length", minimum=256))
        heads = number(f"{arch}.attention.head_count")
        kv = number(f"{arch}.attention.head_count_kv", heads, maximum=heads)
        embedding = number(f"{arch}.embedding_length")
        if embedding % heads or heads % kv:
            raise ValueError("GGUF 注意力维度无效")
        key = number(f"{arch}.attention.key_length", embedding // heads)
        value = number(f"{arch}.attention.value_length", embedding // heads)
        cache = 2 * context * kv * (key + value)
        weights, shared, untied_embedding = reader.tensors(tensors, layers, align, size)
        file.seek(0)
        if cancel is None:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        else:
            hasher = hashlib.sha256()
            while not cancel.is_set():
                chunk = file.read(4 << 20)
                if not chunk:
                    break
                hasher.update(chunk)
            else:
                raise InterruptedError
            digest = hasher.hexdigest()
    return Model(
        path,
        digest,
        name,
        quant,
        context,
        size,
        tuple(weight + cache for weight in weights),
        shared + (512 << 20),
        untied_embedding if arch in ("qwen2", "glm4", "deepseek2") else 0,
        architecture=arch,
    )
