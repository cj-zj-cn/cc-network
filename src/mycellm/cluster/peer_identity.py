"""Per-user device signing key for CC pairings, independent of private rooms."""

from __future__ import annotations

import ctypes
import datetime as dt
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Use Windows user-scope DPAPI without prompting the interactive desktop."""
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buffer))
    dst = Blob()
    crypt = ctypes.windll.crypt32
    call = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError("Windows 无法保护或读取当前用户的设备密钥")
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def device_key() -> Ed25519PrivateKey:
    directory = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CC Network" / "peer"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    windows = os.name == "nt"
    path = directory / ("device.dpapi" if windows else "device.key")
    if not path.exists():
        key = Ed25519PrivateKey.generate().private_bytes_raw()
        data = _dpapi(key, True) if windows else key
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
    data = path.read_bytes()
    return Ed25519PrivateKey.from_private_bytes(_dpapi(data, False) if windows else data)


def certificate(key: Ed25519PrivateKey) -> x509.Certificate:
    now = dt.datetime.now(dt.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "CC peer")])
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, None)
    )
