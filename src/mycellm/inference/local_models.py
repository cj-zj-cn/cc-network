"""Common endpoint and Ollama model checks for the desktop and relay."""

from urllib.parse import urlsplit


def is_loopback(url: str) -> bool:
    return urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


def is_cloud_model(name: str, row: dict) -> bool:
    return bool(row.get("remote_host") or row.get("remote_model")
                or name.lower().endswith((":cloud", "-cloud")))
