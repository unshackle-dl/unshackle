"""The API masks the content key in the error of a failed decrypt tool or a bad vault key, and keeps the rest of the text."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from tests.core.key_resolver import decrypt_with_a_bad_vault_key
from tests.remote.unit.test_download_manager import exited_worker, manager  # noqa: F401
from unshackle.core import binaries
from unshackle.core.api import download_manager
from unshackle.core.api.download_manager import DownloadQueueManager
from unshackle.core.api.errors import APIError, build_error_response, categorize_exception, handle_api_exception
from unshackle.core.api.events import bus
from unshackle.core.api.job_channel import WorkerResult
from unshackle.core.api.stats import RingLogHandler
from unshackle.core.config import config
from unshackle.core.drm import decrypters
from unshackle.core.drm.segment_decrypt import SegmentDecrypter
from unshackle.core.remote_protocol import APIErrorCode

pytestmark = pytest.mark.unit

KID = "fedcba9876543210fedcba9876543210"
KEY = "0123456789abcdef0123456789abcdef"
MP4DECRYPT_KEYS = ["--key", f"{KID}:{KEY}", "--key", f"1:{KEY}"]


def whole_file(path: Path) -> None:
    decrypters.mp4decrypt(path, lambda kids: MP4DECRYPT_KEYS)


def shaka(path: Path) -> None:
    decrypters.shaka_decrypt(path, f"label=0:key_id={KID}:key={KEY},label=1:key_id={KID}:key={KEY.upper()}")


def segment(path: Path) -> None:
    run: Any = SegmentDecrypter.run
    run(SimpleNamespace(key_args=MP4DECRYPT_KEYS), [str(path), str(path.with_suffix(".out"))])


@pytest.fixture(params=[whole_file, shaka, segment])
def failure(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Exception, str]:
    """The error and the traceback of a decrypt whose tool, a Python that refuses the arguments, exits non-zero."""
    monkeypatch.setattr(binaries, "Mp4decrypt", Path(sys.executable))
    monkeypatch.setattr(binaries, "ShakaPackager", Path(sys.executable))
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    path = tmp_path / "track.mp4"
    path.write_bytes(b"encrypted")
    with pytest.raises(Exception, match="failed") as caught:
        request.param(path)
    text = "".join(traceback.format_exception(caught.value))
    assert KEY in text
    return caught.value, text


def assert_masked(text: str) -> None:
    assert KEY not in text.lower()
    assert f"{KID}:***" in text or f"key_id={KID}:key=***" in text


def test_the_error_reply_masks_the_key_and_keeps_its_code(failure: tuple[Exception, str]) -> None:
    error, text = failure
    try:
        raise error
    except Exception as e:
        reply = handle_api_exception(e, {"service": "EXAMPLE"}, debug_mode=True, extra_debug_info={"stderr": text})
    assert isinstance(reply.body, bytes)
    body = json.loads(reply.body)
    assert_masked(reply.body.decode())
    assert KEY not in str(reply["error"]).lower()
    assert_masked(body["debug_info"]["traceback"])
    assert_masked(body["debug_info"]["stderr"])
    assert (reply.status, body["error_code"]) == (422, "DRM_ERROR")
    assert body["message"].startswith("DRM error: ")
    assert body["details"] == {"service": "EXAMPLE", "reason": "drm_failure"}


def test_the_error_reply_masks_the_key_in_its_details() -> None:
    reply = build_error_response(APIError(APIErrorCode.DRM_ERROR, "failed", details={"command": MP4DECRYPT_KEYS}))
    assert isinstance(reply.body, bytes)
    assert json.loads(reply.body)["details"] == {"command": ["--key", f"{KID}:***", "--key", "1:***"]}


async def test_a_job_masks_the_key_in_each_text_it_gives(
    failure: tuple[Exception, str],
    manager: DownloadQueueManager,  # noqa: F811
    exited_worker: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    error, text = failure
    caplog.set_level("DEBUG", logger="download_manager")
    details = categorize_exception(error)
    code = details.error_code.value
    exited_worker(1, WorkerResult("error", [], str(error), details.message, code, text), output=text)
    published: list[Any] = []
    monkeypatch.setattr(bus, "publish", lambda event, data: published.append(data))

    job = manager.create_job("EXAMPLE", "t")
    events = manager.subscribe(job.job_id)
    worker = asyncio.create_task(manager.download_worker("w"))
    sent = []
    while (item := await asyncio.wait_for(events.get(), timeout=10)) is not None:
        sent.append(item)
    worker.cancel()
    await asyncio.wait({worker}, timeout=10)

    fields = job.to_dict(include_full_details=True)
    assert_masked(fields["error_traceback"])
    assert_masked(fields["worker_stderr"])
    assert fields["error_code"] == "DRM_ERROR"
    assert fields["error_message"].startswith("Worker exited with code 1: ")
    history = download_manager.history_path().read_text(encoding="utf-8")
    assert job.job_id in history and len(published) >= 2
    assert KEY not in (history + json.dumps([fields, sent, published]) + caplog.text).lower()


async def test_a_job_and_the_log_ring_mask_a_bad_vault_key(
    manager: DownloadQueueManager,  # noqa: F811
    exited_worker: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="no other source has the key") as caught:
        decrypt_with_a_bad_vault_key(monkeypatch, tmp_path / "video.mp4", UUID(KID), KEY)
    error = caught.value
    ring = RingLogHandler()
    for record in caplog.records:
        ring.emit(record)
    logged = "\n".join(record["msg"] for record in ring.records)
    assert f"{KID}:*** from memory was bad, trying other vaults" in logged

    text = caplog.text + "".join(traceback.format_exception(error))
    assert KEY in text
    exited_worker(1, WorkerResult("error", [], str(error), str(error), "WORKER_ERROR", text), output=text)
    job = manager.create_job("EXAMPLE", "t")
    with pytest.raises(Exception, match="Worker exited"):
        await manager.execute_download(job)
    fields = job.to_dict(include_full_details=True)
    for name in ("error_message", "error_details", "error_traceback", "worker_stderr"):
        assert f"{KID}:*** from memory was bad and no other source has the key" in fields[name]
    assert KEY not in logged + json.dumps(fields)
    assert categorize_exception(error).error_code is APIErrorCode.INVALID_INPUT


def test_a_history_line_from_before_the_mask_gives_no_key() -> None:
    line = json.dumps({"job_id": "j", "error_message": " ".join(MP4DECRYPT_KEYS)})
    download_manager.history_path().write_text(f"{line}\n", encoding="utf-8")
    (entry,) = download_manager.read_job_history()
    assert entry == {"job_id": "j", "error_message": f"--key {KID}:*** --key 1:***"}


def test_a_known_secret_inside_the_kid_leaves_the_key_masked() -> None:
    text = download_manager._redact_text(f"--key {KID}:{KEY}", {"password": KID[4:10]})
    assert text is not None and KEY not in text


async def test_the_stderr_cap_of_a_job_never_cuts_a_key_out_of_its_mask(
    manager: DownloadQueueManager,  # noqa: F811
    exited_worker: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = f"--key {KID}:{KEY} in.mp4"
    monkeypatch.setattr(download_manager, "WORKER_STDERR_LIMIT", len(text) - 10)
    exited_worker(1, output=text)
    job = manager.create_job("EXAMPLE", "t")
    with pytest.raises(Exception, match="Worker exited"):
        await manager.run_download_async(job)
    assert KEY not in str(job.to_dict(include_full_details=True)["worker_stderr"])


def test_the_dashboard_log_ring_masks_the_key(failure: tuple[Exception, str]) -> None:
    ring = RingLogHandler()
    ring.setFormatter(logging.Formatter("%(message)s"))
    error, _ = failure
    ring.emit(logging.LogRecord("api", logging.ERROR, "", 0, "failed", (), (type(error), error, error.__traceback__)))
    assert_masked(ring.records[-1]["msg"])
