"""Per-user group selection, local-only model sources and optional Windows location."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx

from mycellm.inference.local_models import is_cloud_model

from ._directory import region
from ._wire import address
from .engine import inspect_model


def profile_dir():
    default = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CC Network" / "groups"
    return Path(os.environ.get("CC_PROFILE_DIR", default))


def runtime_dir():
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).resolve().parents[3] / "dist"
    return Path(os.environ.get("CC_RUNTIME_DIR", base / "runtime"))


def saved_groups(directory):
    """User-facing names are derived from validated endpoints, never credentials."""
    groups = {}
    for path in sorted(directory.glob("*/membership.json")):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            ip, port = saved["ip"], saved["port"]
            address(ip, port)
        except (OSError, KeyError, ValueError, TypeError):
            continue
        role = "创建" if (path.parent / "host.json").is_file() else "加入"
        groups[path.parent] = f"{role}  {ip}:{port}  ·  {path.parent.name[:4]}"
    return groups


def local_from(name, row):
    if not isinstance(row, dict) or is_cloud_model(name, row):
        raise ValueError
    paths = re.findall(r"(?im)^FROM[ \t]+([^\r\n]+)", row.get("modelfile", ""))
    if len(paths) != 1:
        raise ValueError
    path = Path(paths[0].strip().strip('"'))
    check_drive(path)
    return path


def check_drive(path):
    # Reject network paths before opening, resolving or stat'ing anything.
    if not path.is_absolute() or str(path).startswith(("//", "\\\\")):
        raise ValueError
    if os.name == "nt":
        import ctypes

        if not re.fullmatch(r"[A-Za-z]:", path.drive) or ":" in str(path)[2:]:
            raise ValueError
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3):
            raise ValueError


def read_model(path, *, cancel=None):
    check_drive(path)
    if os.name == "nt":
        import stat

        for component in (*reversed(path.parents), path):
            if component.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError
    return inspect_model(path) if cancel is None else inspect_model(path, cancel=cancel)


async def inspect_source(session, source):
    """A Path is an explicit selection. A str must be an installed local Ollama tag."""
    if isinstance(source, str):
        from mycellm.cc_windows import OLLAMA, discover

        if source not in await discover():
            raise ValueError
        async with httpx.AsyncClient(trust_env=False, timeout=6) as client:
            response = await client.post(f"{OLLAMA}/api/show", json={"model": source})
            response.raise_for_status()
            source = local_from(source, response.json())
    model = await asyncio.to_thread(read_model, source)
    return model, await session.estimate(model)


# The built-in .NET Windows location provider handles system consent. Precise
# position stays in this short-lived process, only integer degrees go to stdout.
_LOCATION = r"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Device
$w = New-Object System.Device.Location.GeoCoordinateWatcher
try {
    if ($w.TryStart($false, [TimeSpan]::FromSeconds(8))) {
        $p = $w.Position.Location
        if (!$p.IsUnknown -and $w.Permission -eq 'Granted') {
            [Console]::WriteLine(('{0},{1}' -f [Math]::Round($p.Latitude), [Math]::Round($p.Longitude)))
        }
    }
} finally { $w.Dispose() }
"""


def location_result(output):
    if re.fullmatch(rb"-?\d{1,2},-?\d{1,3}", output.strip()):
        try:
            return region(tuple(map(int, output.strip().split(b","))))
        except ValueError:
            pass
    return None


def windows_location():
    if os.name != "nt":
        return None
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", _LOCATION],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=12,
            check=True,
        )
        return location_result(result.stdout)
    except (OSError, subprocess.SubprocessError):
        return None
