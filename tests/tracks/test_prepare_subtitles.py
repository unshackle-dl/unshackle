"""Tests for the parallel subtitle conversion of dl.prepare_subtitles."""

from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

import pytest

from unshackle.commands import dl
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.tracks import Tracks, Video, subtitle_convert
from unshackle.core.tracks.subtitle import Subtitle
from unshackle.core.tracks.subtitle_convert import PYTHON_BACKEND_LOCK, Pysubs2Backend, SubtitleEditBackend
from unshackle.core.utils.subprocess import ToolFailed

Codec = Subtitle.Codec
WAIT = 20

VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<i>Hello</i> {n}\n\n00:00:03.000 --> 00:00:04.000\n[door]\n"
TTML = (
    '<?xml version="1.0"?><tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body><div>'
    '<p begin="00:00:01.000" end="00:00:02.000">Hello {n}</p><p begin="00:00:03.000" end="00:00:04.000">World</p>'
    "</div></body></tt>"
)
ASS = (
    "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n\n[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    "Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,World\n"
    "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello {n}\n"
)
SCC = (
    "Scenarist_SCC V1.0\n\n"
    "00:00:01:00\t94ae 94ae 9420 9420 9470 9470 c8e5 ecec ef80 942c 942c 942f 942f\n\n00:00:04:00\t942c 942c\n"
)
SOURCES = {
    Codec.WebVTT: VTT,
    Codec.TimedTextMarkupLang: TTML,
    Codec.SCC: SCC,
    Codec.SubStationAlphav4: ASS,
}


@pytest.fixture(autouse=True)
def python_backends_on_eight_threads(monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    monkeypatch.setattr(config, "subtitle", {})


def make_tracks(folder: Path, codecs: list[Codec]) -> Tracks:
    folder.mkdir()
    tracks = Tracks()
    for n, codec in enumerate(codecs):
        subtitle = Subtitle(url="https://example.invalid/s", language="en", codec=codec, id_=f"s{n}")
        subtitle.path = folder / f"s{n}.{codec.value.lower()}"
        subtitle.path.write_text(SOURCES[codec].replace("{n}", str(n)), "utf8")
        tracks.subtitles.append(subtitle)
    return tracks


def prepare(tracks: Tracks, sub_format=None, sample=None, to_strip=(), originals=None) -> list[Path]:
    return dl.prepare_subtitles(
        tracks,
        sub_format=sub_format,
        sample=sample,
        to_strip=list(to_strip),
        ass_style=None,
        originals=originals,
        log=logging.getLogger("test"),
    )


def patch_convert(monkeypatch, before=lambda subtitle: None, after=lambda subtitle: None) -> None:
    convert = Subtitle.convert

    def patched(self, codec, *, forced=False):
        before(self)
        try:
            return convert(self, codec, forced=forced)
        finally:
            after(self)

    monkeypatch.setattr(Subtitle, "convert", patched)


@pytest.mark.parametrize("sub_format", [Codec.SubRip, Codec.WebVTT, Codec.TimedTextMarkupLang, None, "original"])
def test_a_parallel_run_gives_the_files_order_and_counts_of_a_serial_run(tmp_path, monkeypatch, sub_format):
    codecs = [*SOURCES] * 5
    serial = make_tracks(tmp_path / "serial", codecs)
    counts: dict[tuple[str, str], int] = {}
    for subtitle in serial.subtitles:
        for conversion in dl.convert_to_format(subtitle, sub_format):
            counts[conversion] = counts.get(conversion, 0) + 1

    tracks = make_tracks(tmp_path / "parallel", codecs)
    converting = [s for s in tracks.subtitles if s.codec == Codec.SCC or sub_format not in ("original", s.codec)]
    if sub_format is None:
        converting = [s for s in tracks.subtitles if s.codec in (Codec.SCC, Codec.TimedTextMarkupLang)]
    first, others = converting[0], {s.id for s in converting[1:]}
    ended: set[str] = set()
    lock, others_ended, waited = Lock(), Event(), []

    def before(subtitle: Subtitle) -> None:
        if subtitle is first and not waited:
            waited.append(others_ended.wait(WAIT))

    def after(subtitle: Subtitle) -> None:
        with lock:
            ended.add(subtitle.id)
            if ended >= others:
                others_ended.set()

    patch_convert(monkeypatch, before, after)
    logged = []
    monkeypatch.setattr(dl, "log_event", lambda name, **kwargs: logged.append(kwargs["context"]))
    paths = prepare(tracks, sub_format)

    assert waited == [True]
    assert [p.name for p in paths] == [s.path.name for s in serial.subtitles]
    assert [s.codec for s in tracks.subtitles] == [s.codec for s in serial.subtitles]
    assert [p.read_bytes() for p in paths] == [s.path.read_bytes() for s in serial.subtitles]
    assert logged == [{"from": src, "to": dst, "count": n} for (src, dst), n in counts.items()]


def test_the_failure_of_the_first_track_is_raised_after_the_running_conversions_end(tmp_path, monkeypatch):
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT] * 4)
    third_failed, slow_started, raised = Event(), Event(), Event()
    slow_ended = []

    def before(subtitle: Subtitle) -> None:
        if subtitle.id == "s1":
            assert third_failed.wait(WAIT) and slow_started.wait(WAIT)
            raise ValueError("s1")
        if subtitle.id == "s2":
            slow_started.set()
            slow_ended.append(not raised.wait(0.3))
        if subtitle.id == "s3":
            third_failed.set()
            raise ValueError("s3")

    patch_convert(monkeypatch, before)
    with pytest.raises(ValueError, match="s1"):
        prepare(tracks, Codec.SubRip)
    raised.set()
    assert slow_ended == [True]


def test_a_failure_cancels_the_conversions_that_still_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 1)
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT] * 4)
    cancelled, started = Event(), []
    shutdown = ThreadPoolExecutor.shutdown

    def ordered(self, wait=True, *, cancel_futures=False):
        shutdown(self, wait=False, cancel_futures=cancel_futures)
        cancelled.set()
        shutdown(self, wait=wait)

    def before(subtitle: Subtitle) -> None:
        started.append(subtitle.id)
        if subtitle.id == "s0":
            raise ValueError("s0")
        assert cancelled.wait(WAIT)

    monkeypatch.setattr(ThreadPoolExecutor, "shutdown", ordered)
    patch_convert(monkeypatch, before)
    with pytest.raises(ValueError, match="s0"):
        prepare(tracks, Codec.SubRip)
    assert started in (["s0"], ["s0", "s1"])


def test_tracks_that_write_the_same_file_convert_one_after_the_other(tmp_path, monkeypatch):
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT, Codec.TimedTextMarkupLang])
    first, second = tracks.subtitles
    second.path = second.path.rename(first.path.with_suffix(".ttml"))
    second_started, overlapped = Event(), []

    def before(subtitle: Subtitle) -> None:
        if subtitle is first:
            overlapped.append(second_started.wait(0.3))
        else:
            second_started.set()

    patch_convert(monkeypatch, before)
    paths = prepare(tracks, Codec.SubRip)
    assert overlapped == [False]
    assert paths[0] == paths[1] and "World" in paths[1].read_text("utf8")


def test_the_sample_cut_and_the_sdh_strip_run_on_the_converted_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp")
    tracks = make_tracks(tmp_path / "s", [Codec.TimedTextMarkupLang, Codec.WebVTT])
    downloaded = {s.id: s.path.read_bytes() for s in tracks.subtitles}
    steps = []
    trim, strip = Subtitle.trim, Subtitle.strip_hearing_impaired
    monkeypatch.setattr(Subtitle, "trim", lambda s, *a: (steps.append(("trim", s.id, s.codec)), trim(s, *a))[1])
    monkeypatch.setattr(
        Subtitle, "strip_hearing_impaired", lambda s: (steps.append(("strip", s.id, s.codec)), strip(s))[1]
    )
    originals: dict[str, Path] = {}
    paths = prepare(tracks, Codec.SubRip, sample=(1, 3), to_strip=tracks.subtitles[1:], originals=originals)

    assert steps == [("trim", "s0", Codec.SubRip), ("trim", "s1", Codec.SubRip), ("strip", "s1", Codec.SubRip)]
    assert {track_id: path.read_bytes() for track_id, path in originals.items()} == downloaded
    assert "Hello 0" in paths[0].read_text("utf8") and "World" not in paths[0].read_text("utf8")


def fake_seconv(monkeypatch, fails=()) -> list[list[str]]:
    """A seconv that writes the name of its target and the source text; the names in each run are in the list."""
    runs: list[list[str]] = []

    def run_tool(tool, args, label, **kwargs):
        options = dict(arg.split(":", 1) for arg in map(str, args) if arg.startswith("--") and ":" in arg)
        pattern, suffix = Path(args[1]), {"subrip": "srt", "advancedsubstationalpha": "ass"}[args[2]]
        folder = Path(options.get("--input-folder", pattern.parent))
        files = sorted(p for p in folder.glob(pattern.name) if p.is_file())
        texts = {p: p.read_text("utf8") for p in files}
        runs.append(list(texts.values()))
        for path, text in texts.items():
            if len(files) == 1 or not any(fail in text for fail in fails):
                body = f"Dialogue: 5,{text}" if suffix == "ass" else f"{suffix} {text}"
                Path(options["--output-folder"], f"{path.stem}.{suffix}").write_text(body, "utf8")
        if len(files) > 1 and fails:
            raise ToolFailed(tool, 1, args)

    monkeypatch.setattr(binaries, "SubtitleEdit", "seconv")
    monkeypatch.setattr(subtitle_convert, "run_tool", run_tool)
    return runs


def test_more_subtitles_than_threads_go_through_one_seconv_process(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "s")
    runs = fake_seconv(monkeypatch)
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT] * 9)
    texts = [s.path.read_text("utf8") for s in tracks.subtitles]
    paths = prepare(tracks, Codec.SubRip)
    assert [len(run) for run in runs] == [9]
    assert [p.read_text("utf8") for p in paths] == [f"srt {text}" for text in texts]
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == sorted(p.name for p in paths)


def test_two_subtitles_beside_a_video_go_through_one_seconv_process(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "s")
    runs = fake_seconv(monkeypatch)
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT] * 2)
    tracks.videos.append(Video(id_="v", url="https://example.invalid/v", language="en", codec=Video.Codec.AVC))
    prepare(tracks, Codec.SubRip)
    assert [len(run) for run in runs] == [2]


def test_a_subtitle_that_the_batch_lost_or_that_has_no_cue_takes_its_own_process(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "s")
    runs = fake_seconv(monkeypatch, fails=["</i> 3"])
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT] * 10)
    tracks.subtitles[4].path.write_text("WEBVTT\n", "utf8")
    texts = [s.path.read_text("utf8") for s in tracks.subtitles]
    paths = prepare(tracks, Codec.SubRip)
    assert len(runs[0]) == 9 and texts[4] not in runs[0]
    assert sorted(runs[1:]) == sorted([[texts[3]], [texts[4]]])
    assert [p.read_text("utf8") for p in paths] == [f"srt {text}" for text in texts]


@pytest.mark.parametrize("case", ["few", "4.x", "pinned", "crash"])
def test_a_batch_that_does_not_apply_leaves_one_process_for_each_subtitle(tmp_path, monkeypatch, case):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "s")
    runs = fake_seconv(monkeypatch)
    count = 8 if case == "few" else 9
    if case == "4.x":
        monkeypatch.setattr(subtitle_convert, "is_seconv", lambda binary: False)
        monkeypatch.setattr(SubtitleEditBackend, "convert", lambda self, source, src, target, out: runs.append([src]))
        monkeypatch.setattr(subtitle_convert, "decode_entities", lambda out: None)
    if case == "pinned":
        monkeypatch.setattr(config, "subtitle", {"conversion_method": "subby"})
    if case == "crash":
        single = subtitle_convert.run_tool

        def crash(tool, args, label, **kwargs):
            if any(str(arg).startswith("--input-folder") for arg in args):
                raise ToolFailed(tool, -9, args)
            single(tool, args, label, **kwargs)

        monkeypatch.setattr(subtitle_convert, "run_tool", crash)
    prepare(make_tracks(tmp_path / "s", [Codec.WebVTT] * count), Codec.SubRip)
    assert [len(run) for run in runs] == ([] if case == "pinned" else [1] * count)


def test_a_batch_takes_one_of_two_subtitles_with_the_same_file_stem(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "s")
    runs = fake_seconv(monkeypatch)
    tracks = make_tracks(tmp_path / "s", [Codec.WebVTT] * 10)
    first, second = tracks.subtitles[0], tracks.subtitles[9]
    second.path = second.path.rename(first.path.with_suffix(".webvtt"))
    texts = [s.path.read_text("utf8") for s in tracks.subtitles]
    made = []
    second.OnConverted = lambda codec: made.append(second.path.read_text("utf8"))
    prepare(tracks, Codec.SubRip)
    assert [len(run) for run in runs] == [9, 1]
    assert made == [f"srt {texts[9]}"]


def test_a_batch_of_webvtt_to_ass_puts_each_line_on_layer_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path / "s")
    runs = fake_seconv(monkeypatch)
    paths = prepare(make_tracks(tmp_path / "s", [Codec.WebVTT] * 9), Codec.SubStationAlphav4)
    assert [len(run) for run in runs] == [9]
    assert all(p.read_text("utf8").startswith("Dialogue: 0,") for p in paths)


def test_python_backends_take_turns_and_subtitleedit_does_not_wait(tmp_path, monkeypatch):
    python, edit = make_tracks(tmp_path / "s", [Codec.SubStationAlphav4, Codec.WebVTT]).subtitles
    converted = Event()
    monkeypatch.setattr(Pysubs2Backend, "convert", lambda self, source, src, target, out: converted.set())
    monkeypatch.setattr(SubtitleEditBackend, "convert", lambda self, source, src, target, out: out.write_text("x"))
    with ThreadPoolExecutor(2) as pool:
        with PYTHON_BACKEND_LOCK:
            waiting = pool.submit(python.convert, Codec.TimedTextMarkupLang)
            assert not converted.wait(0.3)
            monkeypatch.setattr(binaries, "SubtitleEdit", "seconv")
            assert pool.submit(edit.convert, Codec.SubRip).result(WAIT).read_text() == "x"
        waiting.result(WAIT)
    assert converted.is_set()
