"""Offline checks using miniature shards, mock HTTPS and a fake merger."""

import hashlib
import stat
import subprocess
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from mycellm.cluster import hall_download as hd


def test_manifest_matches_packaged_guide():
    guide = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    assert hd.MODEL_NAME in guide and hd.MODEL_SHA256 in guide
    assert f"{hd.MODEL_BYTES:,}" in guide
    for filename, size, digest in hd._PARTS:
        assert filename in guide and f"{size:,}" in guide and digest in guide
    assert len(hd._PARTS) == 3


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setattr(hd, "windows_geoid", lambda: None)
    parts = {name: f"data-{n}".encode() for n, (name, _, _) in enumerate(hd._PARTS)}
    merged = b"merged data"
    request = Mock(
        side_effect=lambda req: httpx.Response(200, content=parts[req.url.path.split("/")[-1]])
    )
    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(request), **kw)
    )
    monkeypatch.setattr(
        hd,
        "_PARTS",
        tuple((name, len(data), hashlib.sha256(data).hexdigest()) for name, data in parts.items()),
    )
    monkeypatch.setattr(hd, "MODEL_BYTES", len(merged))
    monkeypatch.setattr(hd, "MODEL_SHA256", hashlib.sha256(merged).hexdigest())
    stage = Mock(return_value=tmp_path / "verified")
    monkeypatch.setattr(hd.runtime, "_stage_runtime", stage)

    def merge(args, *, cwd, **kwargs):
        exe, flag, first, output = args
        assert exe == stage.return_value / "llama-gguf-split.exe"
        assert flag == "--merge"
        assert Path(first).name == next(iter(parts))
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for name, data in parts.items():
            assert (cwd / first).with_name(name).read_bytes() == data
        (cwd / output).write_bytes(merged)
        return Mock(poll=lambda: 0, returncode=0)

    process = Mock(side_effect=merge)
    monkeypatch.setattr(subprocess, "Popen", process)
    directory = tmp_path / "本地模型"
    cancel = Event()
    progress = Mock()
    return SimpleNamespace(
        start=lambda source=None: hd.download(directory, source, progress, cancel),
        directory=directory,
        target=directory / hd.MODEL_NAME,
        parts=parts,
        merged=merged,
        request=request,
        process=process,
        stage=stage,
        progress=progress,
        cancel=cancel,
    )


@pytest.fixture
def timed_response(monkeypatch):
    now = 100.0
    monkeypatch.setattr(hd, "monotonic", lambda: now)

    def response(*chunks):
        def stream():
            nonlocal now
            for elapsed, data in chunks:
                now += elapsed
                if isinstance(data, Exception):
                    raise data
                yield data

        return httpx.Response(200, content=stream())

    return response


def _transfer_events(job):
    return [call.args[1:] for call in job.progress.call_args_list if len(call.args) != 3]


def test_slow_progress_counts_cached_bytes_only_toward_completion(job, timed_response):
    cache = job.directory / hd._CACHE
    cache.mkdir(parents=True)
    (name, first), (_, second), (_, third) = job.parts.items()
    (cache / name).write_bytes(first)
    job.request.side_effect = [
        timed_response((0.5, second[:3]), (1.0, second[3:])),
        timed_response((0.0, third)),
    ]

    assert job.start().read_bytes() == job.merged
    assert _transfer_events(job) == [
        (6, 18, 0.0),
        (9, 18, 6.0),
        (12, 18, 3.0),
        (12, 18, 0.0),
        (18, 18, 0.0),
    ]


def test_fast_progress_throttles_updates_and_preserves_rate_for_short_tail(
    tmp_path, timed_response
):
    block = b"x" * (512 << 10)
    reply = timed_response(*[(1 / 64, block)] * 32, (0.00001, b"!"))
    total = (16 << 20) + 1
    events = []
    with httpx.Client(transport=httpx.MockTransport(lambda req: reply)) as client:
        hd._fetch(
            client,
            "ModelScope",
            tmp_path / "part",
            total,
            0,
            total,
            lambda *args: events.append(args[1:]),
            Event(),
        )

    assert events[0] == (0, total, 0.0)
    assert 1 <= len(events[1:-1]) <= 2
    assert all(rate == 32 << 20 for _, _, rate in events[1:-1])
    assert events[-1] == (total, total, 32 << 20)


def test_china_auto_falls_back_to_hf_mirror(job, monkeypatch):
    monkeypatch.setattr(hd, "windows_geoid", lambda: 45)
    job.request.side_effect = [httpx.Response(503)] + [
        httpx.Response(200, content=body) for body in job.parts.values()
    ]
    assert job.start() == job.target
    hosts = [call.args[0].url.host for call in job.request.call_args_list]
    assert hosts == ["modelscope.cn", "hf-mirror.com", "hf-mirror.com", "hf-mirror.com"]
    original = "https://huggingface.co/example/model"
    modelscope = "https://modelscope.cn/models/example/model"
    assert hd.source_page(original, modelscope, 45) == modelscope
    assert hd.source_page(original, "", 45) == "https://hf-mirror.com/example/model"
    assert hd.source_page(original, modelscope, 244) == original


def test_fallback_then_reuse_existing_file_without_network_or_runtime(job):
    first, *rest = job.parts.values()
    job.request.side_effect = [httpx.Response(200, content=b"badsha")] + [
        httpx.Response(200, content=body) for body in (first, *rest)
    ]
    assert job.start() == job.target and job.target.read_bytes() == job.merged
    assert [call.args[0].url.host for call in job.request.call_args_list] == [
        "modelscope.cn",
        "huggingface.co",
        "huggingface.co",
        "huggingface.co",
    ]
    assert list(job.directory.iterdir()) == [job.target]
    assert hd.required_bytes(job.directory) == 0
    assert job.start() == job.target
    job.process.assert_called_once()
    job.stage.assert_called_once()
    assert job.request.call_count == 4
    assert all(0 <= call.args[1] <= call.args[2] for call in job.progress.call_args_list)


@pytest.mark.parametrize("body", [b"short", b"badsha", b"too long"])
def test_bad_shard_never_merged_and_explicit_source_does_not_switch(job, body):
    job.request.side_effect = lambda req: httpx.Response(200, content=body)
    with pytest.raises(ValueError):
        job.start("Hugging Face")
    job.request.assert_called_once()
    assert job.request.call_args.args[0].url.host == "huggingface.co"
    job.process.assert_not_called()
    assert not job.target.exists()


def test_rejects_unknown_source_and_unsafe_redirect_before_contact(job):
    with pytest.raises(ValueError):
        job.start("https://example.com/custom")
    job.request.assert_not_called()
    job.request.side_effect = lambda req: httpx.Response(
        302, headers={"Location": "http://127.0.0.1"}
    )
    with pytest.raises(ValueError):
        job.start("ModelScope")
    job.request.assert_called_once()


def test_cancellation_keeps_complete_shards_only_and_retry_checks_them(job):
    total = sum(map(len, job.parts.values())) + len(job.merged)
    assert hd.required_bytes(job.directory) == total
    first, second, third = job.parts.values()

    def cancel_during_second(req):
        if job.request.call_count == 2:
            job.cancel.set()
        return httpx.Response(200, content=first)

    job.request.side_effect = cancel_during_second
    with pytest.raises(InterruptedError):
        job.start()
    assert hd.required_bytes(job.directory) == total - len(first)
    assert [p.read_bytes() for p in (job.directory / hd._CACHE).iterdir()] == [first]
    assert not job.target.exists()
    job.process.assert_not_called()
    job.cancel.clear()
    job.request.side_effect = [httpx.Response(200, content=body) for body in (second, third)]
    assert job.start().read_bytes() == job.merged
    assert job.request.call_count == 4


def test_checks_disk_before_network(job, monkeypatch):
    monkeypatch.setattr(hd.shutil, "disk_usage", lambda directory: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="空间"):
        job.start()
    job.request.assert_not_called()


def test_invalid_runtime_blocks_download_and_merge(job):
    job.stage.side_effect = ValueError("运行库不匹配")
    with pytest.raises(ValueError, match="运行库"):
        job.start()
    job.request.assert_not_called()
    job.process.assert_not_called()


def test_corrupt_cache_rechecked_before_merge(job):
    cache = job.directory / hd._CACHE
    cache.mkdir(parents=True)
    for name, body in job.parts.items():
        (cache / name).write_bytes(body)
    bad = next(iter(job.parts))
    (cache / bad).write_bytes(b"badsha")
    assert hd.required_bytes(job.directory) == hd.MODEL_BYTES
    assert job.start().read_bytes() == job.merged
    job.request.assert_called_once()
    assert job.request.call_args.args[0].url.path.endswith("/" + bad)


def test_midstream_interruption_retries_entire_shard_and_resets_rate(job, timed_response):
    job.request.side_effect = [
        timed_response((0.5, b"part"), (5, httpx.ReadTimeout("lost connection"))),
        *(timed_response((2, body)) for body in job.parts.values()),
    ]
    assert job.start().read_bytes() == job.merged
    first, retry = [call.args[0].url for call in job.request.call_args_list[:2]]
    assert first.host != retry.host
    assert first.path.split("/")[-1] == retry.path.split("/")[-1]
    assert _transfer_events(job)[:4] == [(0, 18, 0.0), (4, 18, 8.0), (0, 18, 0.0), (6, 18, 3.0)]


def test_bad_merge_or_competing_file_never_overwritten(job, monkeypatch):
    monkeypatch.setattr(hd, "MODEL_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        job.start()
    assert not job.target.exists()
    job.target.write_bytes(b"x" * hd.MODEL_BYTES)
    with pytest.raises(ValueError):
        job.start()
    assert job.target.read_bytes() == b"x" * hd.MODEL_BYTES
    job.process.assert_called_once()


def test_rejects_relative_directory_before_any_io(job, monkeypatch):
    monkeypatch.setattr(Path, "lstat", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError):
        hd.download(Path("relative"), None, job.progress, job.cancel)
    job.request.assert_not_called()


@pytest.mark.parametrize("flag", [stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.FILE_ATTRIBUTE_OFFLINE])
@pytest.mark.parametrize("location", ["directory", "target"])
def test_rejects_links_and_offline_placeholders_before_opening(job, monkeypatch, flag, location):
    job.directory.mkdir()
    job.target.write_bytes(job.merged)
    lstat = Path.lstat

    def marked(path):
        info = lstat(path)
        if path == getattr(job, location):
            return SimpleNamespace(
                st_mode=info.st_mode, st_size=info.st_size, st_file_attributes=flag
            )
        return info

    monkeypatch.setattr(Path, "lstat", marked)
    monkeypatch.setattr(hd.runtime, "read_lock", Mock(side_effect=AssertionError))
    with pytest.raises(ValueError, match="占位文件"):
        hd.required_bytes(job.directory)
    with pytest.raises(ValueError, match="占位文件"):
        job.start()
    job.request.assert_not_called()


def test_abort_merge_reaps_process_without_publishing(job):
    process = Mock(returncode=None)

    def running():
        job.cancel.set()
        return None

    process.poll.side_effect = running
    job.process.side_effect = None
    job.process.return_value = process
    with pytest.raises(InterruptedError):
        job.start()
    process.kill.assert_called_once()
    process.wait.assert_called_once()
    assert not job.target.exists()


def test_no_replace_even_if_model_appears_during_merge(job):
    original = job.process.side_effect

    def race(*args, **kwargs):
        job.target.write_bytes(b"other")
        return original(*args, **kwargs)

    job.process.side_effect = race
    with pytest.raises((ValueError, FileExistsError)):
        job.start()
    assert job.target.read_bytes() == b"other"
