"""The dvvC box of a DV-composite track from its init segment to the mux: a DASH and an HLS download with each decrypter,
and each track that keeps the demux of the DV fixup."""

from __future__ import annotations

import importlib
import subprocess
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import requests
from pywidevine.pssh import PSSH

from tests.core.test_dash_period_keys import A, B, protection
from tests.core.test_engine_merge import Handler, base, engine, make_ctx, server
from tests.core.test_hls_keys import decoded
from tests.core.test_hls_merge_segments import FRAGMENTED
from tests.core.test_hls_merge_segments import dovi_clips as dovi_clips  # noqa: F401
from tests.core.test_hls_merge_segments import dv_records, ffmpeg, mkv
from tests.core.test_rpu_inject import HEAD, fragment, frames
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders.helper import MergeRefused
from unshackle.core.drm import Widevine
from unshackle.core.drm.verify import FIRST_MOOF_LIMIT, children, offsets_not_moof_relative
from unshackle.core.events import events
from unshackle.core.manifests import DASH, HLS, dash, hls, hls_block_times
from unshackle.core.tracks import Audio, Video, dv_fixup
from unshackle.core.tracks.dv_fixup import apply_dv_fixup, signal_dv
from unshackle.core.tracks.dv_signal import DVSignal, add_dvvc, read_dv

__all__ = ["engine", "server"]

pytestmark = pytest.mark.unit

Media = tuple[bytes, list[bytes]]
Period = tuple[Media, tuple[UUID, str] | None]
CLIPS = {"dv": "dv-a", "hdr": "hdr-a"}


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory, dovi_clips: dict[str, Path]) -> dict[tuple[str, str], Media]:  # noqa: F811
    """The init and the segments of a clip with a profile 8.1 RPU and of a plain one, with no DV box in the sample entry,
    clear and encrypted with the key A or B."""
    if not (binaries.ShakaPackager and binaries.Mp4decrypt):
        pytest.skip("requires the packagers")
    tmp = tmp_path_factory.mktemp("composite")
    packed = {}
    for name, clip in CLIPS.items():
        source = tmp / f"{name}.mp4"
        ffmpeg("-i", dovi_clips[clip], "-c", "copy", "-tag:v", "hvc1", *FRAGMENTED, source)
        for scheme, key in (("clear", None), ("cenc", A), ("cbcs", A), ("other", B)):
            out = tmp / f"{name}-{scheme}"
            out.mkdir()
            encrypt = (
                ["--enable_raw_key_encryption", "--protection_scheme", "cbcs" if scheme == "cbcs" else "cenc"]
                + ["--keys", f"label=:key_id={key[0].hex}:key={key[1]}", "--clear_lead", "0"]
                + ["--iv", "0123456789abcdef" * (2 if scheme == "cbcs" else 1)]
                if key
                else []
            )
            subprocess.run(  # nosec B603
                [str(binaries.ShakaPackager)]
                + [f"in={source},stream=video,init_segment={out / 'init.mp4'},segment_template={out / 's$Number$.m4s'}"]
                + [*encrypt, "--segment_duration", "1", "--fragment_duration", "1"],
                check=True,
                capture_output=True,
            )
            segments = [(out / f"s{i}.m4s").read_bytes() for i in (1, 2)]
            packed[name, scheme] = (out / "init.mp4").read_bytes(), segments
    return packed


def dash_track(srv: Any, *periods: Period) -> Video:
    xml = ""
    for n, ((init, segments), key) in enumerate(periods):
        srv.routes[f"/p{n}/init.mp4"] = init
        for i, segment in enumerate(segments):
            srv.routes[f"/p{n}/s{i}.m4s"] = segment
        urls = "".join(f'<SegmentURL media="p{n}/s{i}.m4s"/>' for i in range(len(segments)))
        xml += f"""<Period id="{n}" duration="PT2S"><AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
<EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:ColourPrimaries" value="9"/>
<EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="16"/>
<EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:MatrixCoefficients" value="9"/>{protection(key[0] if key else None)}
<Representation id="v" codecs="hvc1.2.4.L63.90" supplementalCodecs="dvh1.08.01" bandwidth="1000000" width="640"
 height="360" frameRate="24"><SegmentList timescale="1" duration="1"><Initialization sourceURL="p{n}/init.mp4"/>{urls}
</SegmentList></Representation></AdaptationSet></Period>"""
    mpd = f"""<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="static"
 profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><BaseURL>{base(srv)}</BaseURL>{xml}</MPD>"""
    return DASH.from_text(mpd, url=f"{base(srv)}manifest.mpd").to_tracks(language="en").videos[0]


def hls_track(srv: Any, *periods: Period) -> Video:
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:1"]
    for n, ((init, segments), _) in enumerate(periods):
        srv.routes[f"/p{n}/init.mp4"] = init
        lines.append(f'#EXT-X-MAP:URI="p{n}/init.mp4"')
        for i, segment in enumerate(segments):
            srv.routes[f"/p{n}/s{i}.m4s"] = segment
            lines += ["#EXTINF:1.0,", f"p{n}/s{i}.m4s"]
    srv.routes["/media.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()
    master = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360,VIDEO-RANGE=PQ,FRAME-RATE=24.000,"
        'CODECS="hvc1.2.4.L63.90",SUPPLEMENTAL-CODECS="dvh1.08.01/db1p"\nmedia.m3u8\n'
    )
    track = HLS.from_text(master, url=f"{base(srv)}master.m3u8").to_tracks(language="en").videos[0]
    if key := periods[0][1]:
        track.drm = [Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[key[0]]))]
    return track


def license_all(drm: Any, **_: Any) -> None:
    drm.content_keys.update(dict([A, B]))


def fetch(tmp_path: Path, track: Video, name: str) -> Path:
    ctx = make_ctx(tmp_path, name)
    ctx.license_widevine = license_all
    (DASH if track.descriptor is Video.Descriptor.DASH else HLS).download_track(track, ctx)
    assert track.path == ctx.save_path
    return ctx.save_path


def media_data(path: Path) -> bytes:
    data = path.read_bytes()
    return b"".join(data[body:end] for kind, body, end in children(data) if kind == b"mdat")


def no_box(monkeypatch: pytest.MonkeyPatch) -> None:
    """Download as a build with no signal_dv does."""
    for module in (dash, hls):
        monkeypatch.setattr(module, "signal_dv", lambda track, init, *_: init)


MODES = {
    "engine": ("boltcutter", True),
    "pool": ("mp4decrypt", True),
    "whole-boltcutter": ("boltcutter", False),
    "whole-mp4decrypt": ("mp4decrypt", False),
    "whole-shaka": ("shaka", False),
}


@pytest.mark.parametrize("make", [dash_track, hls_track], ids=["dash", "hls"])
@pytest.mark.parametrize("scheme", ["cenc", "cbcs"])
@pytest.mark.parametrize("mode", MODES)
def test_an_encrypted_composite_track_reaches_the_mux_with_its_box(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make: Any,
    scheme: str,
    mode: str,
) -> None:
    decryption, merge = MODES[mode]
    monkeypatch.setattr(config, "decryption", decryption)
    monkeypatch.setattr(config, "merge_segments", merge)
    monkeypatch.setattr(config, "decrypt_segments", merge)
    track = make(server, (media["dv", scheme], A))

    path = fetch(tmp_path, track, "signalled.mp4")

    assert read_dv(path) == DVSignal(box=True, rpu=True) and path.read_bytes().count(b"dvvC") == 1
    assert apply_dv_fixup(track, keep_source=True) is None and track.path == path
    assert dv_records(mkv(path)) == ["8.1"]

    no_box(monkeypatch)
    plain = fetch(tmp_path, make(server, (media["dv", scheme], A)), "plain.mp4")
    assert b"dvvC" not in plain.read_bytes()
    assert media_data(path) == media_data(plain) and decoded(path) == decoded(plain)


@pytest.mark.parametrize("make", [dash_track, hls_track], ids=["dash", "hls"])
@pytest.mark.parametrize("merger", ["engine", "python", "after"])
def test_a_clear_composite_track_gets_its_box_from_each_merge(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make: Any,
    merger: str,
) -> None:
    monkeypatch.setattr(config, "merge_segments", merger != "after")

    def listener(**_: Any) -> None:
        """A subscriber of this event keeps the merge out of boltcutter."""

    if merger == "python":
        events.subscribe(events.Types.SEGMENT_DOWNLOADED, listener)
    try:
        path = fetch(tmp_path, make(server, (media["dv", "clear"], None)), "clear.mp4")
    finally:
        if merger == "python":
            events.unsubscribe(events.Types.SEGMENT_DOWNLOADED, listener)

    init, segments = media["dv", "clear"]
    assert read_dv(path) == DVSignal(box=True, rpu=True)
    assert path.read_bytes().endswith(b"".join(segments)) and path.stat().st_size == len(init) + 32 + sum(
        map(len, segments)
    )


def test_a_box_of_the_server_stays_and_takes_no_demux(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
) -> None:
    init, segments = media["dv", "cenc"]
    signalled = add_dvvc(init, 120)
    assert signalled != add_dvvc(init, 24)
    track = hls_track(server, ((signalled, segments), A))

    path = fetch(tmp_path, track, "server.mp4")

    at = signalled.index(b"dvvC")
    assert signalled[at : at + 28] in path.read_bytes() and path.read_bytes().count(b"dvvC") == 1
    assert apply_dv_fixup(track) is None and track.path == path


def test_periods_with_their_own_keys_share_the_box_of_the_first(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
) -> None:
    path = fetch(tmp_path, dash_track(server, (media["dv", "cenc"], A), (media["dv", "other"], B)), "periods.mp4")

    assert read_dv(path) == DVSignal(box=True, rpu=True) and path.read_bytes().count(b"dvvC") == 1
    assert dv_records(mkv(path)) == ["8.1"] and len(decoded(path)) == 96


def test_one_init_at_two_urls_starts_no_new_block(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The box must not make the init that the download already read differ from the next one of the server."""
    monkeypatch.setattr(HLS, "merge_segments", lambda **_: pytest.fail("the track has one block"))
    init, segments = media["dv", "cenc"]
    track = hls_track(server, ((init, segments[:1]), A), ((init, segments[1:]), A))

    assert read_dv(fetch(tmp_path, track, "one.mp4")) == DVSignal(box=True, rpu=True)


@pytest.mark.parametrize("scheme", ["clear", "cenc"])
@pytest.mark.parametrize("joins", [True, False], ids=["in-place", "cut-back"])
def test_blocks_behind_one_init_keep_the_box_in_place_and_through_the_ffmpeg_join(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
    joins: bool,
) -> None:
    def make() -> Video:
        track = hls_track(server, (media["dv", scheme], None if scheme == "clear" else A))
        playlist = server.routes["/media.m3u8"]
        server.routes["/media.m3u8"] = playlist.replace(
            b"#EXTINF:1.0,\np0/s1", b"#EXT-X-DISCONTINUITY\n#EXTINF:1.0,\np0/s1"
        )
        return track

    ffmpeg_joins: list[int] = []
    merge_segments = HLS.merge_segments

    def spy(segments: list[Path], **kwargs: Any) -> bool:
        ffmpeg_joins.append(len(segments))
        return merge_segments(segments=segments, **kwargs)

    def refuse(*_: Any) -> None:
        raise MergeRefused("refused")

    monkeypatch.setattr(HLS, "merge_segments", spy)
    if not joins:
        monkeypatch.setattr(hls_block_times, "join_blocks", refuse)
    track = make()

    path = fetch(tmp_path, track, "blocks.mp4")

    assert ffmpeg_joins == ([] if joins else [2])
    assert read_dv(path) == DVSignal(box=True, rpu=True) and path.read_bytes().count(b"dvvC") == 1
    assert apply_dv_fixup(track) is None and track.path == path and dv_records(mkv(path)) == ["8.1"]

    no_box(monkeypatch)
    assert decoded(path) == decoded(fetch(tmp_path, make(), "plain.mp4"))


def test_a_one_file_track_that_streams_in_ranges_gets_its_box(
    server: Any,  # noqa: F811
    dovi_clips: dict[str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not binaries.ShakaPackager:
        pytest.skip("requires Shaka Packager")
    source, one = tmp_path / "source.mp4", tmp_path / "one.mp4"
    ffmpeg("-i", dovi_clips["dv-a"], "-c", "copy", "-tag:v", "hvc1", *FRAGMENTED, source)
    subprocess.run(  # nosec B603
        [str(binaries.ShakaPackager), f"in={source},stream=video,output={one}", "--enable_raw_key_encryption"]
        + ["--keys", f"label=:key_id={A[0].hex}:key={A[1]}", "--iv", "0123456789abcdef", "--clear_lead", "0"]
        + ["--segment_duration", "1", "--fragment_duration", "1"],
        check=True,
        capture_output=True,
    )
    data = one.read_bytes()
    at, end = next((body - 8, end) for kind, body, end in children(data) if kind == b"sidx")
    downloader = importlib.import_module("unshackle.core.downloaders.requests")
    monkeypatch.setattr(downloader, "RANGE_PARALLEL_MIN_SIZE", 1)
    monkeypatch.setattr(downloader, "RANGE_PARALLEL_PART_SIZE", 1)
    server.RequestHandlerClass = RangeHandler
    dash_xml = DASH.from_text

    def with_index(text: str, url: str) -> DASH:
        head, _, rest = text.partition("<SegmentList")
        index = f'<SegmentBase indexRange="{at}-{end - 1}"><Initialization range="0-{at - 1}"/></SegmentBase>'
        return dash_xml(f"{head}<BaseURL>one.mp4</BaseURL>{index}{rest.partition('</SegmentList>')[2]}", url=url)

    monkeypatch.setattr(DASH, "from_text", with_index)
    server.routes["/one.mp4"] = data
    track = dash_track(server, ((b"", []), A))

    ctx, path = make_ctx(tmp_path, "ranges.mp4"), tmp_path / "ranges.mp4"
    ctx.license_widevine, ctx.max_workers = license_all, 2

    DASH.download_track(track, ctx)

    assert track.data["dash"]["grouped"]
    assert read_dv(path) == DVSignal(box=True, rpu=True) and dv_records(mkv(path)) == ["8.1"]
    assert decoded(path) == decoded(dovi_clips["dv-a"])


@pytest.mark.parametrize("make", [dash_track, hls_track], ids=["dash", "hls"])
def test_a_track_that_the_manifest_calls_dv_with_no_rpu_stays_plain_hdr10(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
    make: Any,
) -> None:
    track = make(server, (media["hdr", "cenc"], A))
    path = fetch(tmp_path, track, "wrong.mp4")
    assert read_dv(path) == DVSignal(box=True, rpu=False)

    assert apply_dv_fixup(track, keep_source=True) == path

    assert track.path is not None and track.path.suffix == ".hevc"
    assert read_dv(path) == DVSignal(box=False, rpu=False)
    assert dv_records(mkv(track.path)) == [] and dv_records(mkv(path)) == []


def test_a_download_that_an_earlier_build_started_ends_with_no_box_and_takes_the_demux(
    server: Any,  # noqa: F811
    media: dict[tuple[str, str], Media],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    init, segments = media["dv", "cenc"]
    period = (init, segments), A
    with monkeypatch.context() as earlier:
        no_box(earlier)
        whole = fetch(tmp_path, dash_track(server, period), "whole.mp4")
        track = dash_track(server, period)
        last, partial = server.routes.pop("/p0/s1.m4s"), tmp_path / "resumed.mp4"

        def merged_before_the_last() -> None:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (
                partial.exists() and partial.stat().st_size >= len(init) + len(segments[0])
            ):
                time.sleep(0.01)

        server.gates["/p0/s1.m4s"] = merged_before_the_last
        with pytest.raises(requests.HTTPError):
            fetch(tmp_path, track, partial.name)
    DOWNLOAD_CANCELLED.clear()
    server.gates.clear()
    track = dash_track(server, period)
    server.routes["/p0/s1.m4s"] = last
    server.hits.clear()

    path = fetch(tmp_path, track, partial.name)

    assert server.hits["/p0/s0.m4s"] == 1, "signal_dv reads the head of the segment, and nothing downloads it again"
    assert server.hits["/p0/s1.m4s"] == 1
    assert path.read_bytes() == whole.read_bytes() and b"dvvC" not in path.read_bytes()
    apply_dv_fixup(track)
    assert track.path is not None and track.path.suffix == ".hevc" and dv_records(mkv(track.path)) == ["8.1"]


def one_file(tmp_path: Path, source: Path, key: tuple[UUID, str] | None, offsets: str) -> Media:
    """The init and the fragments of `source` as FFmpeg writes them in one MP4, with the place of the samples from the
    moof or from the start of the file."""
    encrypt = (
        ["-encryption_scheme", "cenc-aes-ctr", "-encryption_key", key[1], "-encryption_kid", key[0].hex] if key else []
    )
    flags = "frag_keyframe+empty_moov+skip_trailer" + ("+default_base_moof" if offsets == "moof" else "")
    path = tmp_path / "one.mp4"
    ffmpeg("-i", source, "-c", "copy", "-tag:v", "hvc1", "-movflags", flags, *encrypt, path)
    assert offsets_not_moof_relative(path) == (offsets == "file")
    data = path.read_bytes()
    moofs = [body - 8 for kind, body, _ in children(data) if kind == b"moof"]
    return data[: moofs[0]], [data[at:end] for at, end in zip(moofs, [*moofs[1:], len(data)], strict=True)]


@pytest.mark.parametrize("make", [dash_track, hls_track], ids=["dash", "hls"])
@pytest.mark.parametrize("key", [None, A], ids=["clear", "cenc"])
@pytest.mark.parametrize("mode", ["engine", "whole-boltcutter"])
def test_media_with_file_offsets_keeps_the_header_of_the_server_and_every_frame(
    server: Any,  # noqa: F811
    dovi_clips: dict[str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make: Any,
    key: tuple[UUID, str] | None,
    mode: str,
) -> None:
    """A longer header moves the media away from the file offsets in its tfhd boxes, and mkvmerge still exits 0."""
    monkeypatch.setattr(config, "merge_segments", MODES[mode][1])
    monkeypatch.setattr(config, "decrypt_segments", MODES[mode][1])
    track = make(server, (one_file(tmp_path, dovi_clips["dv-a"], key, "file"), key))

    path = fetch(tmp_path, track, "absolute.mp4")

    assert path.read_bytes().count(b"dvvC") == 0
    apply_dv_fixup(track)
    assert track.path is not None and track.path.suffix == ".hevc"
    muxed = mkv(track.path)
    assert decoded(muxed) == decoded(dovi_clips["dv-a"]) and dv_records(muxed) == ["8.1"]


class RangeHandler(Handler):
    def do_GET(self) -> None:
        body, wanted = self.server.routes[self.path], self.headers.get("Range")
        start, _, end = (wanted or "bytes=0-").removeprefix("bytes=").partition("-")
        part = body[int(start) : int(end or len(body)) + 1]
        self.send_response(206 if wanted else 200)
        self.send_header("Content-Length", str(len(part)))
        self.send_header("Content-Range", f"bytes {start}-{int(start) + len(part) - 1}/{len(body)}")
        self.end_headers()
        self.wfile.write(part)


@pytest.mark.parametrize("offsets", ["moof", "file"])
def test_the_byte_ranges_of_one_file_take_the_box_when_the_offsets_start_at_the_moof(
    server: Any,  # noqa: F811
    dovi_clips: dict[str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    offsets: str,
) -> None:
    server.RequestHandlerClass = RangeHandler
    asked: list[str] = []
    ranged_get = dv_fixup.ranged_get
    monkeypatch.setattr(
        dv_fixup, "ranged_get", lambda *args, **kwargs: asked.append(args[2]) or ranged_get(*args, **kwargs)
    )
    init, segments = one_file(tmp_path, dovi_clips["dv-a"], None, offsets)
    track = hls_track(server, ((init, segments), None))
    server.routes["/one.mp4"] = b"".join([init, *segments])
    lines, at = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:2"], len(init)
    lines.append(f'#EXT-X-MAP:URI="one.mp4",BYTERANGE="{at}@0"')
    for segment in segments:
        lines += ["#EXTINF:1.0,", f"#EXT-X-BYTERANGE:{len(segment)}@{at}", "one.mp4"]
        at += len(segment)
    server.routes["/media.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()

    path = fetch(tmp_path, track, "ranges.mp4")

    assert asked == [f"bytes={len(init)}-{len(init) + FIRST_MOOF_LIMIT - 1}"]
    assert path.read_bytes().count(b"dvvC") == (offsets == "moof")
    apply_dv_fixup(track)
    assert track.path is not None and (track.path == path) == (offsets == "moof")
    assert decoded(mkv(track.path)) == decoded(dovi_clips["dv-a"])


def composite(range_: Video.Range = Video.Range.HDR10, **kwargs: Any) -> Video:
    values: dict[str, Any] = {"codec": Video.Codec.HEVC, "fps": "24000/1001", "dv_compatible_bitstream": True}
    return Video("https://example.com/v.mpd", "en", range_=range_, **{**values, **kwargs})


SEGMENT: dict[str, Any] = {"url": "https://example.com/s1.m4s", "headers": {}}


@pytest.fixture
def readable_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dv_fixup, "ranged_get", lambda *_, **__: fragment(0, frames()))


@pytest.mark.parametrize("range_", [Video.Range.HDR10, Video.Range.HDR10P])
def test_an_hdr10_base_gets_the_box(readable_head: None, range_: Video.Range) -> None:
    assert signal_dv(composite(range_), HEAD, SEGMENT, None).count(b"dvvC") == 1


@pytest.mark.parametrize(
    "track",
    [
        composite(Video.Range.HLG),
        composite(Video.Range.SDR),
        composite(Video.Range.VIVID),
        composite(Video.Range.DV),
        composite(dv_compatible_bitstream=False),
        composite(stereo=True),
        composite(fps=None),
        composite(fps=90000),
        Audio("https://example.com/a.mpd", "en", codec=Audio.Codec.AAC),
    ],
    ids=["hlg", "sdr", "vivid", "dv", "not composite", "3d", "no rate", "a timescale as the rate", "audio"],
)
def test_any_other_track_keeps_the_header_of_the_server(readable_head: None, track: Video | Audio) -> None:
    assert signal_dv(track, HEAD, SEGMENT, None) == HEAD


def test_a_header_that_cannot_take_the_box_stays_as_it_is(
    readable_head: None, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("DEBUG", logger="dv-fixup"):
        assert signal_dv(composite(), HEAD[:-9], SEGMENT, None) == HEAD[:-9]
    assert "with no dvvC box" in caplog.text


@pytest.mark.parametrize("head", [None, b"\x47" * 376, fragment(0, frames())[:60]], ids=["no answer", "no mp4", "cut"])
def test_a_first_segment_that_cannot_be_read_leaves_the_header_of_the_server(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, head: bytes | None
) -> None:
    monkeypatch.setattr(dv_fixup, "ranged_get", lambda *_, **__: head)
    with caplog.at_level("DEBUG", logger="dv-fixup"):
        assert signal_dv(composite(), HEAD, SEGMENT, None) == HEAD
    assert "with no dvvC box" in caplog.text
