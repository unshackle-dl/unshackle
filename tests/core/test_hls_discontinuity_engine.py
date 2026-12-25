"""boltcutter merges and decrypts an HLS fMP4 video with discontinuities, and its blocks join in place.

Each test compares the output with the merge after the download, which joins the blocks with FFmpeg concat.
"""

from __future__ import annotations

import gzip
import subprocess
from itertools import accumulate, pairwise
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pywidevine.pssh import PSSH

from tests.core.test_dash_period_engine import Media, at_zero, audio, moved
from tests.core.test_dash_period_rebase import tfdts
from tests.core.test_engine_merge import KEY, KID, SEGMENTS, base, download, engine, make_ctx, media, server
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm import CustomDRM, Widevine
from unshackle.core.drm.verify import children
from unshackle.core.manifests import HLS
from unshackle.core.manifests import hls as hls_mod
from unshackle.core.manifests.dash import mdhd_timescale

__all__ = ("audio", "engine", "media", "server")

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager), reason="requires ffmpeg and Shaka Packager"
)

BLOCKS = (0, 2, 3)
"""The first segment of each merge block of the 6 segments."""


def without_sidx(segment: bytes) -> bytes:
    """`moved` leaves the time of a sidx as it is, and FFmpeg concat reads it."""
    return b"".join(segment[body - 8 : end] for kind, body, end in children(segment) if kind != b"sidx")


def decrypted(srv: Any, media: Media, tmp_path: Path) -> Media:
    """The media with no encryption; a decrypt keeps the size of each segment."""
    init, segments = media
    output = download(HLS, lambda: hls_track(srv, init, segments, blocks=(0,)), tmp_path, "clear.mp4")
    data, bounds = output.save_path.read_bytes(), list(accumulate(map(len, segments), initial=len(init)))
    return data[: len(init)], [data[a:b] for a, b in pairwise(bounds)]


def hls_track(
    srv: Any,
    init: bytes | None,
    segments: list[bytes],
    blocks: tuple[int, ...] = BLOCKS,
    key: str | None = KEY,
    kind: str = "video",
    lines: dict[int, list[str]] | None = None,
    length: float = 2.0,
) -> Any:
    """An HLS track with a discontinuity before each block but the first; `lines` go before the segment they name."""
    media = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{round(length)}"]
    if init is not None:
        srv.routes["/init.mp4"] = init
        media.append('#EXT-X-MAP:URI="init.mp4"')
    for i, segment in enumerate(segments):
        srv.routes[f"/seg{i}.m4s"] = segment
        media += ["#EXT-X-DISCONTINUITY"] * (i > 0 and i in blocks) + (lines or {}).get(i, [])
        media += [f"#EXTINF:{length},", f"seg{i}.m4s"]
    srv.routes["/media.m3u8"] = "\n".join([*media, "#EXT-X-ENDLIST"]).encode()
    codecs = {"video": "avc1.640028", "audio": "mp4a.40.2"}[kind]
    master = f'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="{codecs}"'
    master += (",RESOLUTION=320x180" if kind == "video" else "") + "\nmedia.m3u8\n"
    tracks = HLS.from_text(master, url=f"{base(srv)}master.m3u8").to_tracks(language="en")
    track = (tracks.videos if kind == "video" else tracks.audio)[0]
    if key:
        drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
        drm.content_keys[KID] = key
        track.drm = [drm]
    return track


def restart(segments: list[bytes], blocks: tuple[int, ...] = BLOCKS) -> list[bytes]:
    """Each block on a timeline of its own from 0."""
    segments = [without_sidx(s) for s in segments]
    return [s for a, b in zip(blocks, [*blocks[1:], len(segments)], strict=True) for s in at_zero(segments[a:b])]


def late(segments: list[bytes]) -> list[bytes]:
    """The first block starts at 500 s, the second at 0, and the third goes on from the first."""
    ticks = tfdts(segments[1])[0] * 250
    apart = restart(segments)
    return [moved(s, 0 if i == 2 else ticks) for i, s in enumerate(apart)]


def gap(segments: list[bytes]) -> list[bytes]:
    """Media is missing inside the last block."""
    return [moved(s, 5000 * (i > 4)) for i, s in enumerate(restart(segments))]


def frames(path: Path) -> list[str]:
    """The time, duration, size and MD5 of each decoded frame, from the first one on."""
    out = subprocess.run(
        [str(binaries.FFMPEG), "-v", "error", "-i", str(path), "-fps_mode", "passthrough", "-f", "framemd5", "-"],
        check=True,
        capture_output=True,
    ).stdout.decode()
    return [line for line in out.splitlines() if not line.startswith("#")]


def segment_hits(srv: Any) -> set[int]:
    return {srv.hits[f"/seg{i}.m4s"] for i in range(SEGMENTS)}


@pytest.mark.parametrize("mode", ["cenc", "whole-file-decrypt", "clear"])
@pytest.mark.parametrize("timeline", [restart, late, list], ids=["restart", "late", "continue"])
def test_the_blocks_join_in_place_at_the_times_of_ffmpeg_concat(
    server: Any, media: Media, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeline: Any, mode: str
) -> None:
    monkeypatch.setattr(config, "decrypt_segments", mode != "whole-file-decrypt")
    init, segments = media[0], timeline(media[1])
    if mode == "clear":
        init, segments = decrypted(server, (init, segments), tmp_path)
    make = lambda: hls_track(server, init, segments, key=None if mode == "clear" else KEY)  # noqa: E731
    whole = download(HLS, make, tmp_path, "whole.mp4", merge=False)
    server.hits.clear()
    ctx = download(HLS, make, tmp_path, "engine.mp4")

    assert frames(ctx.save_path) == frames(whole.save_path)
    assert tfdts(ctx.save_path.read_bytes()) == [i * 2 * (mdhd_timescale(init) or 0) for i in range(SEGMENTS)]
    assert "Merging" in whole.statuses and "Merging" not in ctx.statuses
    assert ("Decrypting" in ctx.statuses) == (mode == "whole-file-decrypt")
    assert segment_hits(server) == {1} and not ctx.save_dir.exists()


@pytest.mark.parametrize("mode", ["cenc", "whole-file-decrypt", "clear"])
def test_a_file_that_cannot_join_in_place_takes_the_merge_after_the_download_with_no_second_download(
    server: Any, media: Media, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    init, segments = media[0], gap(media[1])
    if mode == "clear":
        init, segments = decrypted(server, (init, segments), tmp_path)
    monkeypatch.setattr(config, "decrypt_segments", mode != "whole-file-decrypt")
    make = lambda: hls_track(server, init, segments, key=None if mode == "clear" else KEY)  # noqa: E731
    whole = download(HLS, make, tmp_path, "whole.mp4", merge=False)
    calls: list[tuple[bool, bool]] = []
    decrypt = hls_mod.decrypt_track

    def spy(*args: Any, **kwargs: Any) -> None:
        calls.append((kwargs["decrypt"], kwargs["cipher_map"] is not None))
        decrypt(*args, **kwargs)

    monkeypatch.setattr(hls_mod, "decrypt_track", spy)
    server.hits.clear()
    heard: list[bool | None] = []
    ctx = make_ctx(tmp_path, "engine.mp4")
    ctx.on_merge = lambda track, path, done: heard.append(done)
    config.merge_segments = True
    HLS.download_track(make(), ctx)

    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert calls == {"cenc": [(False, True)] * 3, "whole-file-decrypt": [(True, False)] * 3, "clear": []}[mode]
    assert heard == [False, False]
    assert segment_hits(server) == {1} and not ctx.save_dir.exists()


def test_a_block_with_parameter_sets_of_its_own_takes_the_merge_after_the_download(
    server: Any, media: Media, tmp_path: Path
) -> None:
    """The last block decodes with the SPS and PPS of the init segment, not with those that the block before it brings."""
    blocks = (0, 2, 4)
    init, segments = decrypted(server, (media[0], restart(media[1], blocks)), tmp_path)
    subprocess.run(
        [
            str(binaries.FFMPEG),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x180:rate=24:duration=4",
        ]
        + [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+frag_keyframe+delay_moov+default_base_moof",
        ]
        + ["-x264-params", "keyint=48:min-keyint=48:scenecut=0:cabac=0:repeat-headers=1", str(tmp_path / "other.mp4")],
        check=True,
    )
    other = (tmp_path / "other.mp4").read_bytes()
    cuts = [body - 8 for kind, body, _ in children(other) if kind == b"moof"]
    ends = [end for kind, _, end in children(other) if kind == b"mdat"]
    segments[2:4] = [other[a:b] for a, b in zip(cuts, ends, strict=True)]
    make = lambda: hls_track(server, init, segments, blocks, key=None)  # noqa: E731
    whole = download(HLS, make, tmp_path, "whole.mp4", merge=False)
    server.hits.clear()
    ctx = download(HLS, make, tmp_path, "engine.mp4")
    assert len(frames(ctx.save_path)) == 288
    assert frames(ctx.save_path) == frames(whole.save_path)
    assert segment_hits(server) == {1}


def test_a_first_segment_that_was_not_removed_does_not_replace_a_segment_of_the_cut_file(
    server: Any, media: Media, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows a lock can keep the encrypted first segments of the key test in the folder."""
    init, segments = media[0], gap(media[1])
    whole = download(HLS, lambda: hls_track(server, init, segments), tmp_path, "whole.mp4", merge=False)
    join_or_cut = hls_mod.join_or_cut

    def locked(path: Path, offsets: list[int], starts: list[int], folder: Path) -> bytes | None:
        for i, segment in enumerate(segments):
            (folder / f"{i}.m4s").write_bytes(segment)
        return join_or_cut(path, offsets, starts, folder)

    monkeypatch.setattr(hls_mod, "join_or_cut", locked)
    ctx = download(HLS, lambda: hls_track(server, init, segments), tmp_path, "engine.mp4")
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()


def test_a_body_that_boltcutter_inflates_sends_the_track_to_the_merge_after_the_download(
    server: Any, media: Media, tmp_path: Path
) -> None:
    """The server gives a gzip body with no Content-Encoding, so its size is not the size in the output."""
    init, segments = media[0], restart(media[1])
    whole = download(HLS, lambda: hls_track(server, init, segments), tmp_path, "whole.mp4", merge=False)
    segments[2] = gzip.compress(segments[2], mtime=0)
    ctx = download(HLS, lambda: hls_track(server, init, segments), tmp_path, "engine.mp4")
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Merging" in ctx.statuses


def test_a_mux_during_the_download_never_reads_times_that_still_move(server: Any, media: Media, tmp_path: Path) -> None:
    heard: list[bool | None] = []
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.on_merge = lambda track, path, done: heard.append(done)
    HLS.download_track(hls_track(server, media[0], restart(media[1])), ctx)
    assert heard == [False, True]


def test_a_video_with_no_discontinuity_keeps_its_times_and_its_mux_during_the_download(
    server: Any, media: Media, tmp_path: Path
) -> None:
    segments = [moved(s, 500_000) for s in media[1]]
    heard: list[bool | None] = []
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.on_merge = lambda track, path, done: heard.append(done)
    HLS.download_track(hls_track(server, media[0], segments, blocks=(0,)), ctx)
    assert heard == [None, True]
    assert tfdts(ctx.save_path.read_bytes()) == [tfdts(s)[0] for s in segments]


class Stop(Exception):
    """Stops the download at its first request."""


def widevine_tag(kid: UUID) -> str:
    pssh = PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[kid]).dumps()
    keyformat = 'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"'
    return f'#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,{pssh}",KEYID=0x{kid.hex},{keyformat}'


@pytest.mark.parametrize(
    "case",
    ["joins", "clear-joins", "two-inits", "two-keys", "audio", "mpeg-ts", "two-tracks", "continue_downloads"]
    + ["mp4decrypt", "plugin", "whole-file-segments", "clear-whole-file-segments"],
)
def test_only_a_video_of_one_init_segment_and_one_key_span_joins_in_the_engine(
    server: Any,
    media: Media,
    audio: Media,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    example_plugins: None,
    case: str,
) -> None:
    init, segments = audio if case == "audio" else media
    options: dict[str, Any] = {}
    if case == "two-inits":
        server.routes["/other.mp4"] = init + b"\0\0\0\x08free"
        options["lines"] = {2: ['#EXT-X-MAP:URI="other.mp4"']}
    elif case == "two-keys":
        options["lines"] = {0: [widevine_tag(KID)], 2: [widevine_tag(UUID(int=1))]}
    elif case == "audio":
        options["kind"] = "audio"
    elif case == "mpeg-ts":
        init, options["key"] = None, None
    elif case == "two-tracks":
        at = init.index(b"trak") - 4
        end = at + int.from_bytes(init[at : at + 4], "big")
        other = bytearray(init[at:end])
        other[other.index(b"tkhd") + 19] = 2
        moov = init.index(b"moov") - 4
        size = int.from_bytes(init[moov : moov + 4], "big") + len(other)
        init = init[:moov] + size.to_bytes(4, "big") + init[moov + 4 : end] + other + init[end:]
    elif case.endswith("whole-file-segments"):
        options["length"] = 31.0
    if case.startswith("clear"):
        options["key"] = None
    monkeypatch.setattr(config, "continue_downloads", case == "continue_downloads")
    monkeypatch.setattr(config, "decryption", "mp4decrypt" if case == "mp4decrypt" else "boltcutter")
    asked: dict[str, Any] = {}

    def fetch(*args: Any, **kwargs: Any) -> None:
        asked.update(kwargs)
        raise Stop

    monkeypatch.setattr(hls_mod, "fetch_segments", fetch)
    monkeypatch.setattr(hls_mod, "prove_first", lambda *a, **kw: None)
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = lambda drm, **kw: drm.content_keys.update({KID: KEY})
    track = hls_track(server, init, segments, **options)
    if case == "plugin":
        track.drm = [CustomDRM("example", kids=[KID])]
        track.drm[0].content_keys[KID] = KEY
    with pytest.raises(Stop):
        HLS.download_track(track, ctx)
    if case in ("joins", "clear-joins", "clear-whole-file-segments"):
        assert asked["engine"].retime
    else:
        assert asked["engine"] is None
    assert asked["decrypter"] is None and not asked["rolling"]
