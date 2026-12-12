"""Tests for the repackaged-copy retry in ``Video.ccextractor``."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from langcodes import Language

from unshackle.core.tracks import Video
from unshackle.core.tracks import video as video_module
from unshackle.core.utils.subprocess import ToolFailed


def no_captions_exit(args: list[Any]) -> subprocess.CompletedProcess:
    """ccextractor exits 2 when the input file is missing and 10 when it finds no captions."""
    return subprocess.CompletedProcess(args, 10 if Path(args[-1]).exists() else 2, b"", b"")


def empty_output(args: list[Any]) -> subprocess.CompletedProcess:
    Path(args[-2]).write_bytes(b"")
    return subprocess.CompletedProcess(args, 0, b"", b"")


def run_with_repackage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ccextractor: Any) -> list[Path]:
    """Run Video.ccextractor with subprocess.run faked by ccextractor; return the inputs it was given."""
    original = tmp_path / "v.mp4"
    original.write_bytes(b"x")
    repacked = tmp_path / "v_repack.mp4"
    track = Video(id_="v", url="https://example.test/v.m3u8", language="en", codec=Video.Codec.AVC)
    track.path = original

    def fake_repackage() -> None:
        original.unlink()
        repacked.write_bytes(b"x")
        track.path = repacked

    inputs: list[Path] = []

    def fake_run(args: list[Any], **_: Any) -> subprocess.CompletedProcess:
        inputs.append(Path(args[-1]))
        return ccextractor(args)

    monkeypatch.setattr(video_module.binaries, "CCExtractor", Path("/usr/bin/ccextractor"))
    monkeypatch.setattr(video_module.subprocess, "run", fake_run)
    monkeypatch.setattr(track, "repackage", fake_repackage)

    assert track.ccextractor("cc", tmp_path / "cc.srt", Language.get("en")) is None
    assert not (tmp_path / "cc.srt").exists()
    return inputs


@pytest.mark.parametrize("ccextractor", [no_captions_exit, empty_output])
def test_no_captions_retries_on_the_repackaged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ccextractor: Any
) -> None:
    assert run_with_repackage(tmp_path, monkeypatch, ccextractor) == [tmp_path / "v.mp4", tmp_path / "v_repack.mp4"]


@pytest.mark.parametrize(
    ("code", "cause"),
    [(1000, "internal error (exit 1000)"), (232, "internal error (exit 232)"), (-11, "crashed (signal 11)")],
)
def test_crash_retries_then_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: int, cause: str
) -> None:
    reason = "Error: In next_bits: Bitstream can not have negative length!"

    def crash(args: list[Any]) -> subprocess.CompletedProcess:
        Path(args[-2]).write_bytes(b"partial")
        return subprocess.CompletedProcess(args, code, b"", reason.encode() + b"\n")

    assert run_with_repackage(tmp_path, monkeypatch, crash) == [tmp_path / "v.mp4", tmp_path / "v_repack.mp4"]
    detail = f": {reason}" if code > 0 else ""
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"ccextractor {cause} on v.mp4{detail}; retrying on a repackaged copy",
        f"ccextractor {cause} on v_repack.mp4{detail}; skipping CC extraction",
    ]


def test_other_exit_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_input(args: list[Any]) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args, 2, b"", b"")

    with pytest.raises(ToolFailed):
        run_with_repackage(tmp_path, monkeypatch, missing_input)
