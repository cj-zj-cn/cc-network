"""The desktop pilot uses the local Ollama endpoint and disposable test credits."""
import httpx
import pytest


async def test_windows_local_discovery(monkeypatch):
    from mycellm.cc_windows import discover
    observed = []

    async def reply(self, request, **kwargs):
        observed.append(str(request.url))
        return httpx.Response(200, request=request, json={"models": [
            {"name": "qwen2.5:3b"}, {"name": "remote", "remote_host": "elsewhere"},
            {"name": "big:cloud"}, {"name": "large:80b-cloud"}, {"name": "proxy", "remote_model": "hosted"},
            {"name": "qwen2.5:3b"}]})

    monkeypatch.setenv("OLLAMA_HOST", "https://remote.example")
    monkeypatch.setattr(httpx.AsyncClient, "send", reply)
    assert await discover() == ["qwen2.5:3b"]
    assert observed == ["http://127.0.0.1:11434/api/tags"]


async def test_windows_not_running(monkeypatch):
    from mycellm.cc_windows import discover

    async def refused(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.AsyncClient, "send", refused)
    with pytest.raises(RuntimeError, match="Ollama"):
        await discover()


def test_clean_and_repeated_desktop_check(tmp_path, monkeypatch):
    from mycellm.cc_windows import check_ledger
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert check_ledger() == check_ledger() == (6_000_000_000, 4_000_000_000, 2_000_000_000)
    assert list(tmp_path.iterdir()) == []


async def test_unlisted_model_not_sent(monkeypatch):
    from mycellm import cc_windows

    async def only_local():
        return ["qwen2.5:3b"]

    monkeypatch.setattr(cc_windows, "discover", only_local)
    with pytest.raises(ValueError, match="模型"):
        await cc_windows.ask("other", "hello", lambda chunk: None)
