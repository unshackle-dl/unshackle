from __future__ import annotations

import io
import itertools
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langcodes import Language

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm.verify import decrypter_for
from unshackle.core.manifests import DASH, HLS
from unshackle.core.mux_step import hybrid_plan
from unshackle.core.titles.movie import Movie
from unshackle.core.tracks import Audio, Chapter, Chapters, Track, Tracks, Video
from unshackle.core.tracks import tracks as tracks_module
from unshackle.core.tracks.tracks import pick_video
from unshackle.core.wire import track_from_dict, track_to_dict

VIDEO_IDS = itertools.count()

MASTER = """#EXTM3U
#EXT-X-VERSION:12
#EXT-X-STREAM-INF:BANDWIDTH=6786883,CODECS="dvh1.20.02",RESOLUTION=960x540,VIDEO-RANGE=PQ,REQ-VIDEO-LAYOUT="CH-MONO,CH-STEREO"
stereo.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,CODECS="hvc1.2.4.L150.90",RESOLUTION=1920x1080,REQ-VIDEO-LAYOUT="CH-STEREO"
mvhevc.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4000000,CODECS="dvh1.08.06",RESOLUTION=1920x1080,VIDEO-RANGE=PQ
flat.m3u8
"""


@pytest.mark.parametrize(
    ("codecs", "layout", "expected"),
    [
        ("dvh1.20.06,ec-3", None, True),
        ("dvhe.20.09", None, True),
        ("hvc1.2.4.L150.90", '"CH-MONO,CH-STEREO"', True),
        ("dvh1.08.06", '"CH-MONO"', False),
        ("dvh1.05.06", None, False),
        ("dvh1.200.06", None, False),
        (None, None, False),
    ],
)
def test_is_stereo(codecs: str | None, layout: str | None, expected: bool) -> None:
    assert Video.is_stereo(codecs, video_layout=layout) is expected


def test_hls_marks_stereo_tracks_from_the_layout_or_the_codec() -> None:
    tracks = HLS.from_text(MASTER, url="https://cdn.example/master.m3u8").to_tracks(Language.get("en"))
    stereo = {str(v.url).rsplit("/", 1)[-1]: v.stereo for v in tracks.videos}
    assert stereo == {"stereo.m3u8": True, "mvhevc.m3u8": True, "flat.m3u8": False}


def test_a_stereo_track_lists_as_3d_and_keeps_the_flag_through_to_dict() -> None:
    video = Video(url="https://x/v.mp4", language="en", codec=Video.Codec.HEVC, range_=Video.Range.DV, stereo=True)
    assert str(video).startswith("VID | [H.265, DV, 3D] |")
    assert track_from_dict(track_to_dict(video)).stereo


def stereo_video(tmp_path: Path, stereo: bool = True, **kwargs: Any) -> Video:
    n = next(VIDEO_IDS)
    path = tmp_path / f"v{n}.mp4"
    path.write_bytes(b"\x00" * 16)
    video = Video(url=f"https://x/v{n}.mp4", language="en", codec=Video.Codec.HEVC, stereo=stereo, **kwargs)
    video.path = path
    return video


def test_dash_marks_a_dv_profile_20_representation_stereo() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT10S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate media="$RepresentationID$/$Number$.m4s" initialization="$RepresentationID$/init.mp4" duration="2" />
      <Representation id="v3d" codecs="dvh1.20.06" bandwidth="9000000" width="1920" height="1080" />
      <Representation id="v2d" codecs="dvh1.08.06" bandwidth="5000000" width="1920" height="1080" />
    </AdaptationSet>
  </Period>
</MPD>"""
    videos = DASH.from_text(mpd, url="https://cdn.example/manifest.mpd").to_tracks(language="en").videos
    assert {v.data["dash"]["representation"].get("id"): v.stereo for v in videos} == {"v3d": True, "v2d": False}


def box(kind: bytes, payload: bytes = b"") -> bytes:
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def test_a_track_with_a_second_video_layer_decrypts_with_mp4decrypt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (layered := tmp_path / "3d.mp4").write_bytes(box(b"moov", box(b"lhvC")))
    (flat := tmp_path / "2d.mp4").write_bytes(box(b"moov", box(b"hvcC")))
    monkeypatch.setattr(config, "decryption", "Shaka")
    assert decrypter_for(layered) == "mp4decrypt"
    assert decrypter_for(flat) == "shaka"
    monkeypatch.setattr(config, "decryption", "MP4DECRYPT")
    assert decrypter_for(flat) == "mp4decrypt"


@pytest.fixture
def mp4box_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    commands: list[list[str]] = []

    class FakePopen:
        def __init__(self, command: list[str], **kwargs: Any) -> None:
            commands.append([str(c) for c in command])
            Path(command[-1]).write_bytes(b"mp4")
            self.stdout = io.StringIO("")

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(binaries, "MP4Box", Path("/bin/MP4Box"), raising=False)
    monkeypatch.setattr(tracks_module.subprocess, "Popen", FakePopen)

    def run_step(command: list[Any], output: Path, **kwargs: Any) -> None:
        commands.append([str(c) for c in command])
        output.write_bytes(b"cut")

    monkeypatch.setattr(tracks_module, "run_step", run_step)
    monkeypatch.setattr(config, "sample", None)
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    return commands


def test_a_3d_mp4_mux_keeps_the_sample_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mp4box_commands: list[list[str]]
) -> None:
    monkeypatch.setattr(config, "sample", (120.0, 180.0))
    Tracks(stereo_video(tmp_path))._mux_mp4(title="Film", output_path=tmp_path / "out.mkv")
    assert len(mp4box_commands) == 1
    assert "-splitx" not in mp4box_commands[0]
    assert "-for-test" in mp4box_commands[0]


def test_a_3d_mp4_mux_writes_quicktime_chapters(tmp_path: Path, mp4box_commands: list[list[str]]) -> None:
    for stereo, flag in ((True, "-chapqt"), (False, "-chap")):
        tracks = Tracks(stereo_video(tmp_path, stereo=stereo))
        tracks.chapters = Chapters([Chapter(0.0, "Story")])
        tracks._mux_mp4(title="Film", output_path=tmp_path / f"out{stereo}.mkv")
        assert flag in mp4box_commands[-1] and ({"-chap", "-chapqt"} - {flag}).isdisjoint(mp4box_commands[-1])


@pytest.mark.parametrize(
    ("line", "is_error"),
    [
        ("Saving {output}: 0.500 secs Interleaving", False),
        ("IsoMedia import {source.name} - track ID 1 - Video (size 64 x 64)", False),
        ('[Importer] No valid track to import in input file "{source}"', False),
        ("Error importing {source}:lang=en: Requested URL is not valid", True),
        ("Failure while importing {source}: Feature Not Supported", True),
        ("Saving {output}: Error: I/O Error", True),
        ('Cannot create directory "/home/user/.gpac": last error 13', False),
    ],
)
def test_an_mp4_mux_ignores_its_own_paths_when_it_looks_for_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mp4box_commands: list[list[str]], line: str, is_error: bool
) -> None:
    (folder := tmp_path / "terror [x").mkdir()
    video = stereo_video(folder, stereo=False)
    video.path = source = video.path.rename(folder / "error not supported.mp4")
    line = line.format(source=source, output=folder / "out.mp4")
    process = SimpleNamespace(stdout=io.StringIO(f"{line}\n"), wait=lambda: 0)
    monkeypatch.setattr(tracks_module.subprocess, "Popen", lambda *args, **kwargs: process)
    _, returncode, errors = Tracks(video)._mux_mp4(title="Film", output_path=folder / "out.mkv")
    assert (returncode, errors) == (0, [line] if is_error else [])


def test_an_mp4_mux_gives_mp4box_no_percent_sign_in_an_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mp4box_commands: list[list[str]]
) -> None:
    (temp := tmp_path / "temp 100%").mkdir()
    monkeypatch.setattr(config.directories, "temp", temp)
    video = stereo_video(temp, stereo=False)
    assert video.path is not None
    video.path = video.path.rename(temp / "v%20x.mp4")
    (kept := temp / "kept.mp4").write_bytes(b"kept")
    os.link(kept, temp / f"mp4mux_in0_{os.getpid()}_{threading.get_ident()}.mp4")
    calls: list[dict[str, Any]] = []
    fake_popen = tracks_module.subprocess.Popen

    def popen(command: list[str], **kwargs: Any) -> Any:
        calls.append(kwargs)
        return fake_popen(command)

    monkeypatch.setattr(tracks_module.subprocess, "Popen", popen)

    Tracks(video)._mux_mp4(title="Film", output_path=tmp_path / "out.mkv")

    command = mp4box_commands[0]
    assert calls[0]["cwd"] == temp and "%" not in command[command.index("-add") + 1]
    assert kept.read_bytes() == b"kept"
    assert sorted(p.name for p in temp.iterdir()) == ["kept.mp4"]


@pytest.mark.skipif(not (binaries.MP4Box and binaries.FFMPEG and binaries.FFProbe), reason="needs MP4Box and FFmpeg")
def test_an_mp4_mux_reads_a_percent_sign_in_the_folder_and_the_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (temp := tmp_path / "temp 100%").mkdir()
    monkeypatch.setattr(config.directories, "temp", temp)
    monkeypatch.setattr(config, "sample", None)
    source = temp / "v%20x%.mp4"
    subprocess.run(
        [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=24", "-t", "1"]
        + ["-c:v", "libx264", "-pix_fmt", "yuv420p", source],
        check=True,
    )  # nosec B603
    video = Video(url="https://x.example/v.mp4", language="en", codec=Video.Codec.AVC, id_="v")
    video.path = source

    output, returncode, errors = Tracks(video)._mux_mp4(title="Film", output_path=tmp_path / "out%" / "Film 50%.mkv")

    assert (returncode, errors) == (0, [])
    probe = subprocess.run(
        [str(binaries.FFProbe), "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", output],
        capture_output=True,
        check=True,
    )  # nosec B603
    assert probe.stdout.split() == [b"h264"]


def test_2d_ranks_over_3d_at_one_resolution_and_the_signatures_differ(tmp_path: Path) -> None:
    flat = stereo_video(tmp_path, stereo=False, height=1080, bitrate=5_000_000)
    layered = stereo_video(tmp_path, stereo=True, height=1080, bitrate=9_000_000)
    uhd = stereo_video(tmp_path, stereo=True, height=2160, bitrate=40_000_000, width=3840)
    tracks = Tracks(layered, flat, uhd)
    tracks.sort_videos()
    assert tracks.videos == [uhd, flat, layered]
    assert Tracks.signature(flat) != Tracks.signature(
        stereo_video(tmp_path, stereo=True, height=1080, bitrate=5_000_000)
    )


def test_a_3d_track_gets_no_ffmpeg_vui_rewrite_or_repack(tmp_path: Path) -> None:
    track = stereo_video(tmp_path, range_=Video.Range.HDR10)
    assert track.vui_bsf() is None
    assert track.repackage() is False
    assert track.path.exists()


def test_the_filename_context_marks_a_3d_title(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "tag_rules", [])
    monkeypatch.setattr(config, "language_tags", {})

    class Svc:
        pass

    def context(stereo: bool) -> str:
        movie = Movie(id_="movie-0001", service=Svc, name="The Film", year=2024, language="en")
        movie.tracks = Tracks(Video(url="https://x/v.mp4", language="en", codec=Video.Codec.HEVC, stereo=stereo))
        video = SimpleNamespace(
            width=3840,
            height=2160,
            format="HEVC",
            scan_type="Progressive",
            hdr_format_commercial="",
            hdr_format="",
            hdr_format_profile="",
            transfer_characteristics="PQ",
            transfer_characteristics_original=None,
            frame_rate="47.952",
        )
        return str(movie.build_base_template_context(SimpleNamespace(video_tracks=[video], audio_tracks=[]))["3d"])

    assert (context(True), context(False)) == ("3D", "")


def test_worst_ranks_unknown_bitrates_and_sizes_highest(tmp_path: Path) -> None:
    def ranked(*specs: tuple[bool, int, Any]) -> list[Video]:
        tracks = Tracks([stereo_video(tmp_path, stereo=s, width=h * 16 // 9, height=h, bitrate=b) for s, h, b in specs])
        tracks.sort_videos()
        return tracks.videos

    tie = ranked((False, 720, 500_000), (False, 480, 500_000))
    assert pick_video(tie, worst=True) is tie[1]

    unknown = ranked((False, 1080, 900_000), (False, 1080, 0), (False, 1080, None))
    assert pick_video(unknown, worst=True) is unknown[0]
    none_known = ranked((False, 1080, 0), (False, 1080, None))
    assert pick_video(none_known, worst=True) is none_known[-1]

    sizeless = stereo_video(tmp_path, stereo=False, bitrate=50_000)
    sized = ranked((False, 720, 900_000))[0]
    assert pick_video([sized, sizeless], worst=True) is sized

    with_3d = ranked((False, 1080, 5_000_000), (True, 1080, 1_000_000))
    assert pick_video(with_3d, worst=True) is with_3d[0]


def test_worst_ignores_the_language_order() -> None:
    def rendition(language: str, bitrate: int) -> Video:
        return Video(
            url=f"https://x/{language}.mp4",
            language=language,
            codec=Video.Codec.HEVC,
            width=1920,
            height=1080,
            bitrate=bitrate,
        )

    lower, higher = rendition("en-AU", 3_000_000), rendition("en-GB", 6_000_000)
    tracks = Tracks([lower, higher])
    tracks.sort_videos(by_language=["en"])
    candidates = Tracks.by_language(tracks.videos, ["en"])
    assert candidates == [lower, higher]
    assert pick_video(candidates, worst=True) is lower


def test_hybrid_never_pairs_a_3d_dv_track(tmp_path: Path) -> None:
    base = stereo_video(tmp_path, stereo=False, range_=Video.Range.HDR10, height=2160)
    layered = stereo_video(tmp_path, stereo=True, range_=Video.Range.DV, height=2160)
    assert hybrid_plan([base, layered], generate_dv=False) == ([], None)


def test_an_mp4_mux_adds_only_the_own_stream_of_each_file(tmp_path: Path, mp4box_commands: list[list[str]]) -> None:
    video = stereo_video(tmp_path, stereo=False)
    video.data["own_stream_only"] = True
    video.path.write_bytes(box(b"moov", box(b"trak") + box(b"trak")))
    audio = Audio(url="https://x/a.mp4", language="en", codec=Audio.Codec.EC3, name="English")
    audio.path = tmp_path / "a.mp4"
    audio.path.write_bytes(b"\x00" * 16)
    audio.data["own_stream_only"] = True
    source = video.path
    Tracks([video, audio])._mux_mp4(title="Film", output_path=tmp_path / "out.mkv")
    command = mp4box_commands[0]
    adds = [command[i + 1] for i, arg in enumerate(command) if arg == "-add"]
    assert adds[0].startswith(f"{source}#video:")
    assert "#audio:" in adds[1]
    assert command[command.index("-name") + 1] == "2=English"


def test_a_downloaded_file_with_a_second_view_marks_the_video_3d(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = stereo_video(tmp_path, stereo=False)
    monkeypatch.setattr(Track, "download", lambda self, *a, **k: self.path.write_bytes(box(b"moov", box(b"lhvC"))))
    video.download(None, None)
    assert video.stereo


def test_dash_reads_dv_profile_20_from_supplemental_codecs() -> None:
    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT10M">
  <Period id="1"><AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
    <Representation id="v" codecs="hvc1.2.4.L153" supplementalCodecs="dvh1.20.09" bandwidth="1" width="3840" height="2160">
      <BaseURL>v.mp4</BaseURL><SegmentBase indexRange="0-1"/>
    </Representation>
  </AdaptationSet></Period>
</MPD>"""
    assert DASH.from_text(mpd, url="https://cdn.example/m.mpd").to_tracks(language="en").videos[0].stereo


def test_hls_reads_each_variant_layout_even_when_two_share_a_playlist() -> None:
    master = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="hvc1.2.4.L150.90",RESOLUTION=1920x1080,REQ-VIDEO-LAYOUT="CH-STEREO"
shared.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="hvc1.2.4.L150.90",RESOLUTION=1920x1080,AUDIO="a"
shared.m3u8
"""
    tracks = HLS.from_text(master, url="https://cdn.example/master.m3u8").to_tracks(Language.get("en"))
    assert any(v.stereo for v in tracks.videos)
