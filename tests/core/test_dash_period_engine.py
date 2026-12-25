"""boltcutter merges and decrypts a multi-period DASH track, and the decode times move in place in the finished file.

Each test compares the output with the merge of unshackle, which moves the decode times as it appends the segments.
"""

from __future__ import annotations

import gzip
import shutil
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pywidevine.pssh import PSSH

from tests.core.key_resolver import key_table
from tests.core.test_dash_period_rebase import tfdts
from tests.core.test_early_key_check import Cdm, Run, Vault
from tests.core.test_engine_merge import (
    KEY,
    KID,
    SEGMENTS,
    WRONG_KEY,
    base,
    download,
    engine,
    make_ctx,
    media,
    server,
    splice,
)
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm import Widevine
from unshackle.core.drm.verify import walk
from unshackle.core.manifests import DASH
from unshackle.core.manifests import dash as dash_mod
from unshackle.core.manifests.dash import PeriodRebase, mdhd_timescale
from unshackle.core.manifests.segment_pipeline import Engine

__all__ = ("engine", "media", "server")

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager), reason="requires ffmpeg and Shaka Packager"
)

Media = tuple[bytes, list[bytes]]
Period = tuple[float, float, list[bytes]]
"""The manifest duration and the presentationTimeOffset in seconds, and the segments."""


@pytest.fixture(scope="module")
def audio(tmp_path_factory: pytest.TempPathFactory) -> Media:
    """The init segment and the media segments of a 12 s AAC clip, CENC-encrypted with KID and KEY."""
    tmp = tmp_path_factory.mktemp("cenc-audio")
    subprocess.run(
        [
            str(binaries.FFMPEG),
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=12:sample_rate=48000",
        ]
        + ["-c:a", "aac", str(tmp / "src.mp4")],
        check=True,
    )
    subprocess.run(
        [str(binaries.ShakaPackager)]
        + [f"in={tmp / 'src.mp4'},stream=audio,init_segment={tmp / 'init.mp4'},segment_template={tmp / '$Number$.m4s'}"]
        + ["--enable_raw_key_encryption", "--keys", f"label=:key_id={KID.hex}:key={KEY}", "--iv", "0123456789abcdef"]
        + ["--clear_lead", "0", "--segment_duration", "2", "--fragment_duration", "2"],
        check=True,
        capture_output=True,
    )
    return (tmp / "init.mp4").read_bytes(), [(tmp / f"{i}.m4s").read_bytes() for i in range(1, SEGMENTS + 1)]


def moved(segment: bytes, ticks: int, wide: bool = False) -> bytes:
    """The segment of one moof with its tfdt moved by ticks, in a 64-bit field when wide."""
    at, _, value = next(
        (b, e, int.from_bytes(segment[b + 4 : b + 8], "big")) for k, b, e in walk(segment) if k == b"tfdt"
    )
    end = next(e for k, _, e in walk(segment) if k == b"moof")
    field = struct.pack(">BxxxQ" if wide else ">BxxxI", wide, value + ticks)
    moof = splice(segment[:end], at, at + 8, field)
    saio = next(b for k, b, _ in walk(moof) if k == b"saio") + 8
    offset = struct.unpack_from(">I", moof, saio)[0] + len(field) - 8
    return moof[:saio] + struct.pack(">I", offset) + moof[saio + 4 :] + segment[end:]


def at_zero(segments: list[bytes], at: int = 0, wide: bool = False) -> list[bytes]:
    """The segments as a period packaged on its own, whose first tfdt is at."""
    first = tfdts(segments[0])[0]
    return [moved(s, at - first, wide) for s in segments]


def period_track(srv: Any, init: bytes, periods: list[Period], kind: str = "video", key: str | None = KEY) -> Any:
    """A DASH track of the periods, each with its own copy of the init; it holds the content key unless key is None."""
    attributes = {
        "video": 'codecs="avc1.640028" bandwidth="1000000" width="320" height="180"',
        "audio": 'codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="48000"',
    }[kind]
    body = ""
    for p, (duration, pto, segments) in enumerate(periods):
        srv.routes[f"/p{p}/init.mp4"] = init
        for i, segment in enumerate(segments):
            srv.routes[f"/p{p}/{i}.m4s"] = segment
        urls = "".join(f'<SegmentURL media="p{p}/{i}.m4s"/>' for i in range(len(segments)))
        body += f"""<Period id="{p}" duration="PT{duration}S">
  <AdaptationSet contentType="{kind}" mimeType="{kind}/mp4" lang="en"><Representation id="r" {attributes}>
    <SegmentList timescale="1000" duration="2000" presentationTimeOffset="{round(pto * 1000)}">
      <Initialization sourceURL="p{p}/init.mp4"/>{urls}</SegmentList>
  </Representation></AdaptationSet></Period>"""
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
  <BaseURL>{base(srv)}</BaseURL>{body}</MPD>"""
    tracks = DASH.from_text(mpd, url=f"{base(srv)}manifest.mpd").to_tracks(language="en")
    track = (tracks.videos if kind == "video" else tracks.audio)[0]
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
    if key:
        drm.content_keys[KID] = key
    track.drm = [drm]
    return track


# two segments of the audio clip hold a little more than 4 s, so a period of 4.1 s has nothing to trim
def restart(s: list[bytes], _: int) -> list[Period]:
    return [(4.1, 0, at_zero(s[i : i + 2])) for i in (0, 2, 4)]


def carry_on(s: list[bytes], _: int) -> list[Period]:
    return [(4, 0, s[i : i + 2]) for i in (0, 2, 4)]


def offset(s: list[bytes], scale: int) -> list[Period]:
    """The second period starts half a second before its presentationTimeOffset, and the third has a wide tfdt."""
    late = at_zero(s[2:4], scale)
    return [(4.6, 0, at_zero(s[:2])), (4.1, 1.5, late), (4.1, 1, at_zero(s[4:], scale, wide=True))]


def moofs(s: list[bytes], _: int) -> list[Period]:
    """Segments of two moofs, in periods of one, one and two segments."""
    pair = [b"".join(at_zero(s[:2])), b"".join(s[2:4])]
    return [(4.1, 0, pair[:1]), (4.1, 0, [b"".join(at_zero(s[2:4], wide=True))]), (8.2, 0, pair)]


def seconds(output: bytes, scale: int) -> list[float]:
    return [round(t / scale, 1) for t in tfdts(output)]


@pytest.mark.parametrize("kind", ["video", "audio"])
@pytest.mark.parametrize(
    "periods, times",
    [
        (restart, [0, 2, 4.1, 6.1, 8.2, 10.2]),
        (carry_on, [0, 2, 4, 6, 8, 10]),
        (offset, [0, 2, 4.1, 6.1, 8.7, 10.7]),
        (moofs, [0, 2, 4.1, 6.1, 8.2, 10.2, 12.2, 14.2]),
    ],
)
def test_the_engine_writes_the_bytes_of_the_merge_of_unshackle(
    server: Any, media: Media, audio: Media, tmp_path: Path, periods: Callable, times: list[float], kind: str
) -> None:
    init, segments = media if kind == "video" else audio
    scale = mdhd_timescale(init) or 0
    parts = periods(segments, scale)
    make = lambda: period_track(server, init, parts, kind)  # noqa: E731
    whole = download(DASH, make, tmp_path, "whole.mp4", merge=False)
    ctx = download(DASH, make, tmp_path, "engine.mp4")

    output = ctx.save_path.read_bytes()
    assert output == whole.save_path.read_bytes()
    assert seconds(output, scale) == pytest.approx(times, abs=0.1)
    assert "Merging" in whole.statuses and "Decrypting" in whole.statuses
    assert "Merging" not in ctx.statuses and "Decrypting" not in ctx.statuses
    assert [server.hits[path] for path in server.routes if path.endswith(".m4s")] == [2] * sum(len(p[2]) for p in parts)


def packets(path: Path) -> list[str]:
    """The time, duration, size and MD5 of each packet."""
    out = subprocess.run(
        [str(binaries.FFMPEG), "-v", "error", "-i", str(path), "-c", "copy", "-f", "framemd5", "-"],
        check=True,
        capture_output=True,
    ).stdout.decode()
    return [line for line in out.splitlines() if not line.startswith("#")]


def test_the_trim_cuts_the_audio_that_boltcutter_decrypted(server: Any, audio: Media, tmp_path: Path) -> None:
    # each period holds 4 s of audio and lasts 3.5 s, so the last half second goes at both joins
    init, segments = audio
    periods = [(3.5, 0, at_zero(segments[i : i + 2])) for i in (0, 2, 4)]
    whole = download(DASH, lambda: period_track(server, init, periods, "audio"), tmp_path, "whole.mp4", merge=False)
    ctx = download(DASH, lambda: period_track(server, init, periods, "audio"), tmp_path, "engine.mp4")

    kept = packets(ctx.save_path)
    assert kept == packets(whole.save_path)
    assert "Decrypting" in whole.statuses and "Decrypting" not in ctx.statuses
    config.decrypt_segments = False
    late = download(DASH, lambda: period_track(server, init, periods, "audio"), tmp_path, "late.mp4")
    assert late.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Merging" not in late.statuses and "Decrypting" in late.statuses
    clear = download(DASH, lambda: period_track(server, init, [(12, 0, segments)], "audio"), tmp_path, "one.mp4")
    assert len(packets(clear.save_path)) - len(kept) == pytest.approx(2 * 0.5 * 48000 / 1024, abs=4)


def test_a_body_that_boltcutter_inflates_sends_the_track_to_the_merge_of_unshackle(
    server: Any, media: Media, tmp_path: Path
) -> None:
    # the server gives a gzip body with no Content-Encoding, so its size is not the size in the output
    init, segments = media
    periods = restart(segments, 0)
    whole = download(DASH, lambda: period_track(server, init, periods), tmp_path, "whole.mp4", merge=False)
    periods[1][2][0] = gzip.compress(periods[1][2][0], mtime=0)
    ctx = download(DASH, lambda: period_track(server, init, periods), tmp_path, "engine.mp4")
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Decrypting" in ctx.statuses


@pytest.mark.parametrize(
    "sizes",
    [
        pytest.param({0: 24, 1: 16}, id="not-at-a-box"),
        pytest.param({0: 16, 1: 16}, id="too-few-bytes"),
        pytest.param({0: 40}, id="a-segment-with-no-size"),
    ],
)
def test_offsets_refuses_sizes_that_do_not_match_the_output(tmp_path: Path, sizes: dict[int, int]) -> None:
    from unshackle.core.downloaders.helper import MergeRefused

    path = tmp_path / "output.mp4"
    init, *segments = (struct.pack(">I", n) + b"free" + bytes(n - 8) for n in (8, 16, 24))
    path.write_bytes(init + b"".join(segments))
    assert Engine(init, sizes={0: 16, 1: 24}).offsets(path, 2) == [8, 24, 48]
    with pytest.raises(MergeRefused):
        Engine(init, sizes=sizes).offsets(path, 2)


def test_a_time_that_does_not_fit_its_field_changes_nothing(tmp_path: Path, media: Media) -> None:
    first, second = at_zero(media[1][:2])
    late = moved(second, (1 << 32) - 1 - tfdts(second)[0])
    path = tmp_path / "output.mp4"
    path.write_bytes(first + first + late)
    bounds = [0, len(first), 2 * len(first), 2 * len(first) + len(late)]
    with pytest.raises(ValueError, match="does not fit"):
        PeriodRebase({0: (0, 10, 0), 1: (10, 10, 0)}, 1000).retime(path, bounds)
    assert path.read_bytes() == first + first + late


def test_a_run_killed_while_the_times_move_starts_over(
    server: Any, media: Media, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "continue_downloads", True)
    init, segments = media
    make = lambda: period_track(server, init, restart(segments, 0))  # noqa: E731
    whole = download(DASH, make, tmp_path, "whole.mp4", merge=False)
    server.hits.clear()
    retime = PeriodRebase.retime

    def killed(self: PeriodRebase, path: Path, offsets: list[int]) -> None:
        # what a kill leaves on the disk: the last time moved, and no cleanup
        shutil.copytree(path.parent, tmp_path / "killed")
        with open(tmp_path / "killed" / path.name, "r+b") as f:
            f.seek(path.read_bytes().rindex(b"tfdt") + 8)
            f.write(b"\xff" * 4)
        retime(self, path, offsets)

    (tmp_path / "run").mkdir()
    monkeypatch.setattr(PeriodRebase, "retime", killed)
    download(DASH, make, tmp_path / "run", "track.mp4")
    monkeypatch.setattr(PeriodRebase, "retime", retime)
    assert not list((tmp_path / "killed").glob("*.json"))
    server.hits.clear()
    again = download(DASH, make, tmp_path / "killed", "track.mp4")
    assert again.save_path.read_bytes() == whole.save_path.read_bytes()
    assert {server.hits[path] for path in server.routes if path.endswith(".m4s")} == {1}


def test_a_mux_during_the_download_never_reads_times_that_still_move(server: Any, media: Media, tmp_path: Path) -> None:
    heard: list[bool | None] = []
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.on_merge = lambda track, path, done: heard.append(done)
    DASH.download_track(period_track(server, media[0], restart(media[1], 0)), ctx)
    assert heard[0] is False and None not in heard


@pytest.mark.parametrize("vault_key", [KEY, WRONG_KEY], ids=["right", "wrong"])
def test_a_vault_key_is_proved_on_segments_that_cross_a_period_join(
    server: Any, media: Media, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault_key: str
) -> None:
    # the 4 s that the key test decodes run over two joins, and each period starts at 0
    init, segments = media
    periods = [(2, 0, at_zero([s])) for s in segments]
    whole = download(DASH, lambda: period_track(server, init, periods), tmp_path, "whole.mp4", merge=False)
    server.hits.clear()
    monkeypatch.setattr(config, "merge_segments", True)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: vault_key}), cdm=Cdm({KID: KEY}))
    track = period_track(server, init, periods, key=None)
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = run.keys.licence_for(track, None, key_table())
    DASH.download_track(track, ctx)
    assert run.early and run.cdm.calls == ([KID] if vault_key == WRONG_KEY else [])
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert {server.hits[path] for path in server.routes if path.endswith(".m4s")} == {1}


@pytest.mark.parametrize(
    "duration, count, engine_decrypts",
    [
        pytest.param(40, 1, False, id="one-whole-file"),
        pytest.param(80, 2, False, id="two-long-segments"),
        pytest.param(40, 2, True, id="two-short-segments"),
    ],
)
def test_long_encrypted_segments_stay_out_of_the_memory_of_boltcutter(
    server: Any, media: Media, tmp_path: Path, duration: int, count: int, engine_decrypts: bool
) -> None:
    init, segments = media
    periods = []
    for i in (0, 2, 4):
        pair = at_zero(segments[i : i + 2])
        periods.append((duration, 0, pair if count == 2 else [b"".join(pair)]))
    whole = download(DASH, lambda: period_track(server, init, periods), tmp_path, "whole.mp4", merge=False)
    ctx = download(DASH, lambda: period_track(server, init, periods), tmp_path, "track.mp4")
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Merging" not in ctx.statuses and ("Decrypting" not in ctx.statuses) is engine_decrypts


def test_a_fragment_that_the_trim_drops_whole_takes_its_kids_with_it(
    server: Any, audio: Media, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # each period lasts 2 s and holds two fragments of 2 s, so the second one goes at both joins
    init, segments = audio
    seen: list[Any] = []
    complete = dash_mod.complete_track

    def completed(*args: Any, **kwargs: Any) -> None:
        seen.append(kwargs["kids"].segments)
        complete(*args, **kwargs)

    monkeypatch.setattr(dash_mod, "complete_track", completed)
    periods = [(2, 0, at_zero(segments[i : i + 2])) for i in (0, 2, 4)]
    ctx = download(DASH, lambda: period_track(server, init, periods, "audio"), tmp_path, "engine.mp4")

    assert "Decrypting" not in ctx.statuses
    assert [[len(traf) for traf in seen[0][i]] for i in range(6)] == [[1], [], [1], [], [1], [1]]
    assert len(tfdts(ctx.save_path.read_bytes())) == 4
