"""A segment under an fMP4 init segment that is not fMP4, such as an HTML error page with status 200, stops the track.

A reader takes the first bytes of the page as the size of a box and loses every frame after it, with no error.
"""

from __future__ import annotations

import contextlib
import struct
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import click
import pytest
import requests

from tests.core import test_engine_merge as engine_merge
from tests.core.test_clearkey import encrypt as aes_cbc
from tests.core.test_engine_merge import KID
from tests.core.test_hls_keys import clean_run  # noqa: F401
from tests.core.test_hls_keys import lead_media  # noqa: F401
from tests.core.test_hls_keys import (
    DISCONTINUITY,
    FIRST_MAP,
    K1,
    KEYS,
    SEQUENCE,
    decoded,
    key_tag,
)
from tests.core.test_hls_keys import playlist as media_playlist
from tests.core.test_hls_keys import (
    video_download,
)
from tests.core.test_kid_windows import box
from tests.core.test_resume_hls_integration import server as server  # noqa: F401
from tests.drm_plugins import EXAMPLE, xor
from unshackle.core import plugins
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper
from unshackle.core.drm import CustomDRM
from unshackle.core.drm.custom import PEER_KEYS
from unshackle.core.manifests import DASH, ISM, dash, hls, ism
from unshackle.core.manifests.segment_pipeline import check_boxes
from unshackle.core.plugins import DrmPlugin
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.tracks import Subtitle, Video
from unshackle.core.tracks.track import Track

HTML = b"<!DOCTYPE html>\n<html><body>Service Unavailable</body></html>" * 4
MOOV = box(b"ftyp", b"iso6") + box(b"moov", bytes(40))
MEDIA = box(b"moof", bytes(24)) + box(b"mdat", b"\x65" * 90)
PATHS = [
    pytest.param("shaka", "", id="after-the-download"),
    pytest.param("shaka", "rolling", id="rolling"),
    pytest.param("shaka", "engine", id="engine"),
    pytest.param("boltcutter", "engine", id="engine-decrypts"),
    pytest.param("mp4decrypt", "engine", id="segment-decrypt"),
]
Media = tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]]


def stopped(error: pytest.ExceptionInfo[click.ClickException], start: str = "<!DOCTYPE html>") -> None:
    message = error.value.message
    assert start in message and "\n" not in message
    assert getattr(error.value, "error_code", None) is APIErrorCode.DOWNLOAD_ERROR


def merge_with(monkeypatch: pytest.MonkeyPatch, decryption: str, merge: str) -> bool:
    """Set the merge and decrypt path of a PATHS entry, and return the value of merge_segments."""
    if merge == "rolling":
        for module in (dash, hls, ism):
            monkeypatch.setattr(module, "engine_merges", lambda track: False)
    for name, value in (("decryption", decryption), ("merge_segments", bool(merge)), ("decrypt_segments", bool(merge))):
        monkeypatch.setattr(config, name, value)
    return bool(merge)


def routes_of(lead_media: Media, kind: str) -> tuple[dict[str, bytes], list[str]]:  # noqa: F811
    """The init and segments of the 12 s clip as a server gives them, and the tags before the first segment."""
    _, clear, _, cenc = lead_media
    if kind == "cenc":
        return dict(cenc), [FIRST_MAP, key_tag(KID)]
    if kind == "aes":
        ivs = [(SEQUENCE + i).to_bytes(16, "big") for i in range(6)]
        encrypted = {f"/s{i}.m4s": aes_cbc(clear[f"/s{i}.m4s"], KEYS["k1"], iv) for i, iv in enumerate(ivs)}
        return clear | encrypted, [FIRST_MAP, K1]
    return dict(clear), [FIRST_MAP]


@pytest.mark.parametrize("bad", [0, 5], ids=["first", "last"])
@pytest.mark.parametrize("kind", ["clear", "aes", "cenc"])
@pytest.mark.parametrize("decryption, merge", PATHS)
def test_an_html_segment_stops_the_track_in_every_merge_path(
    server: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: Media,  # noqa: F811
    decryption: str,
    merge: str,
    kind: str,
    bad: int,
) -> None:
    routes, tags = routes_of(lead_media, kind)
    server.routes |= routes | {f"/s{bad}.m4s": HTML}

    with pytest.raises(click.ClickException, match="holds data that is not MP4") as error:
        video_download(server, tmp_path, monkeypatch, {0: tags}, decryption, merge_with(monkeypatch, decryption, merge))

    stopped(error)


@pytest.mark.parametrize("bad", [(0, 1), (2, 3), (4, 5), (3,)], ids=["first", "own", "last", "part"])
@pytest.mark.parametrize("merge", [True, False])
def test_an_html_segment_in_a_merge_block_stops_the_track_before_the_ffmpeg_join(
    server: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: Media,  # noqa: F811
    merge: bool,
    bad: tuple[int, ...],
) -> None:
    server.routes |= lead_media[1] | {f"/s{i}.m4s": HTML for i in bad}
    tags = {0: [FIRST_MAP], 2: [DISCONTINUITY], 4: [DISCONTINUITY]}

    with pytest.raises(click.ClickException, match="holds data that is not MP4") as error:
        video_download(server, tmp_path, monkeypatch, tags, "shaka", merge)

    stopped(error)


@pytest.mark.parametrize(
    "parser, make", [(DASH, engine_merge.dash_track), (ISM, engine_merge.ism_track)], ids=["dash", "ism"]
)
@pytest.mark.parametrize("decryption, merge", PATHS)
def test_an_html_segment_of_another_manifest_stops_the_track(
    server: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: Media,  # noqa: F811
    parser: Any,
    make: Callable[..., Any],
    decryption: str,
    merge: str,
) -> None:
    merge_with(monkeypatch, decryption, merge)
    monkeypatch.setattr(config, "continue_downloads", False)
    cenc = lead_media[3]
    track = make(server, (cenc["/first.mp4"], [cenc[f"/s{i}.m4s"] for i in range(6)]))
    server.routes[engine_merge.segment_paths(parser)[3]] = HTML
    ctx = engine_merge.make_ctx(tmp_path, "track.mp4")

    with pytest.raises(click.ClickException, match="holds data that is not MP4") as error:
        parser.download_track(track, ctx)

    stopped(error)


@pytest.mark.parametrize("html", [True, False])
@pytest.mark.parametrize("plugin", [PEER_KEYS, EXAMPLE], ids=["cenc-whole-file", "own-cipher-segments"])
@pytest.mark.parametrize("merge", [True, False])
def test_an_html_segment_of_a_plugin_track_stops_the_track(
    server: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: Media,  # noqa: F811
    merge: bool,
    plugin: DrmPlugin,
    html: bool,
) -> None:
    """A plugin that decrypts CENC leaves the box headers readable; its own cipher hides them until the decrypt."""
    monkeypatch.setattr(plugins, "PLUGINS", {EXAMPLE.id: EXAMPLE})
    for name, value in (("decryption", "shaka"), ("merge_segments", merge), ("continue_downloads", False)):
        monkeypatch.setattr(config, name, value)
    _, clear, _, cenc = lead_media
    key = bytes.fromhex(engine_merge.KEY)
    segments = [cenc[f"/s{i}.m4s"] if plugin is PEER_KEYS else xor(clear[f"/s{i}.m4s"], key) for i in range(6)]
    init = cenc["/first.mp4"] if plugin is PEER_KEYS else clear["/first.mp4"]
    track = engine_merge.dash_track(server, (init, segments))
    track.drm = [CustomDRM(plugin.id, kids=[KID])]
    track.drm[0].content_keys[KID] = engine_merge.KEY
    if html:
        server.routes["/seg3.m4s"] = HTML

    ctx = engine_merge.make_ctx(tmp_path, "track.mp4")
    with pytest.raises(click.ClickException, match="holds data that is not MP4") if html else contextlib.nullcontext():
        DASH.download_track(track, ctx)

    assert html or decoded(ctx.save_path) == lead_media[0]


@pytest.mark.parametrize("kind", ["clear", "aes", "cenc"])
@pytest.mark.parametrize("decryption, merge", PATHS)
def test_the_run_after_an_html_segment_downloads_it_again(
    server: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: Media,  # noqa: F811
    decryption: str,
    merge: str,
    kind: str,
) -> None:
    bad = (3, 4, 5)
    if decryption == "boltcutter" and not helper.locate():
        pytest.skip("requires boltcutter")
    routes, tags = routes_of(lead_media, kind)
    merge_with(monkeypatch, decryption, merge)
    monkeypatch.setattr(config, "decryption_map", {})
    monkeypatch.setattr(config, "sample", None)
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    server.routes |= routes | {"/k1": KEYS["k1"], "/media.m3u8": media_playlist({0: tags}, "m4s").encode()}

    def licence(drm: Any, **_: Any) -> None:
        drm.content_keys[KID] = engine_merge.KEY

    def download() -> Path | None:
        DOWNLOAD_CANCELLED.clear()
        track = Video(
            url=f"http://127.0.0.1:{server.server_address[1]}/media.m3u8",
            language="en",
            descriptor=Track.Descriptor.HLS,
            codec=Video.Codec.AVC,
            id_="example",
        )
        track.download(requests.Session(), partial(licence), progress=partial(lambda **_: None))
        return track.path

    server.routes |= {f"/s{i}.m4s": HTML for i in bad}
    with pytest.raises(click.ClickException, match="holds data that is not MP4") as error:
        download()
    stopped(error)
    assert not (tmp_path / "Video_example.mp4").exists()

    server.routes |= routes
    server.requests.clear()
    path = download()

    assert path and decoded(path) == lead_media[0]
    assert {f"/s{i}.m4s" for i in bad} <= set(server.requests)


def with_mdat(segment: bytes, change: Callable[[bytes], bytes]) -> bytes:
    """`segment` with its last box, an mdat, as `change` gives it."""
    at = segment.index(b"mdat") - 4
    return segment[:at] + change(segment[at:])


def check(path: Path, track: Any = None, drm: CustomDRM | None = None) -> None:
    check_boxes(track, engine_merge.make_ctx(path.parent, path.name), path, drm)


@pytest.mark.parametrize(
    "data",
    [
        *(
            pytest.param(MOOV + lead + MEDIA + lead + MEDIA, id=f"lead-{name}")
            for name, lead in {
                "styp-sidx": box(b"styp", b"msdh") + box(b"sidx", bytes(24)),
                "emsg-prft": box(b"emsg", bytes(30)) + box(b"prft", bytes(16)),
                "free-unknown": box(b"free", bytes(5)) + box(b"EXMP", bytes(9)),
                "own-moov": MOOV,
            }.items()
        ),
        *(
            pytest.param(MOOV + box(b"EXMP", bytes(9)) + MEDIA + last, id=f"last-{name}")
            for name, last in {
                "size-0": with_mdat(MEDIA, lambda b: bytes(4) + b[4:]),
                "size-64": with_mdat(MEDIA, lambda b: struct.pack(">I4sQ", 1, b"mdat", len(b) + 8) + b[8:]),
                "cut-mdat": MEDIA[:-40],
                "unknown": MEDIA + box(b"EXMP", bytes(9)),
                "zero-padding": MEDIA + bytes(5),
                "long-zero-padding": MEDIA + bytes(64),
                "mfra": MEDIA + box(b"mfra", bytes(8)),
                "cut-mfra": MEDIA + box(b"mfra", bytes(30))[:-9],
            }.items()
        ),
        pytest.param(b"\x47\x40\x00\x10" + bytes(184) + HTML, id="mpeg-ts"),
        pytest.param(b"ID3\x04" + bytes(6) + b"\xff\xf1" * 50, id="packed-audio"),
        pytest.param(b"WEBVTT\n\n00:00.000 --> 00:01.000\nline\n", id="text"),
        pytest.param(HTML, id="no-init-segment"),
        pytest.param(b"", id="empty"),
    ],
)
def test_a_good_file_and_a_file_that_is_not_fmp4_pass(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "track.mp4"
    path.write_bytes(data)

    check(path)


@pytest.mark.parametrize(
    "body",
    [HTML, b'{"error": "expired"}', b"Not Found", b"Nope", b"\x00\x00\x00\x05"],
    ids=["html", "json", "text", "short", "bad-size"],
)
@pytest.mark.parametrize("after", [b"", MEDIA * 3], ids=["last", "middle"])
def test_data_that_is_not_a_box_names_its_place(tmp_path: Path, body: bytes, after: bytes) -> None:
    path = tmp_path / "track.mp4"
    path.write_bytes(MOOV + MEDIA + body + after)

    with pytest.raises(click.ClickException) as error:
        check(path)

    stopped(error, f"at byte {len(MOOV + MEDIA)}")


@pytest.mark.parametrize(
    "media",
    [MEDIA, box(b"moof", box(b"mfhd", bytes(8)) + box(b"traf", bytes(2272))) + box(b"mdat", b"\x65" * 90)],
    ids=["short-moof", "moof-2304"],
)
@pytest.mark.parametrize("pad", range(1, 8))
def test_zero_padding_before_more_fragments_names_its_place(tmp_path: Path, pad: int, media: bytes) -> None:
    """Zero padding reads as a box header of size 0, or of a size that lands the walk inside the next moof."""
    path = tmp_path / "track.mp4"
    path.write_bytes(MOOV + media + bytes(pad) + media * 2)

    with pytest.raises(click.ClickException) as error:
        check(path)

    stopped(error, f"at byte {len(MOOV + media)}")


def test_the_place_is_right_when_the_page_claims_less_than_the_file_holds(tmp_path: Path) -> None:
    """The first bytes of a page read as a box of about 1 GB, so in a larger file the walk ends far past the page."""
    path = tmp_path / "track.mp4"
    path.write_bytes(MOOV + MEDIA + struct.pack(">I4s", 200, b"l><h") + b"\x65" * 600)

    with pytest.raises(click.ClickException) as error:
        check(path)

    stopped(error, f"at byte {len(MOOV + MEDIA)}")


@pytest.mark.parametrize(
    "codec, passes",
    [(Subtitle.Codec.WebVTT, True), (Subtitle.Codec.fVTT, False), (Subtitle.Codec.fTTML, False)],
)
def test_a_text_subtitle_behind_an_init_segment_passes(tmp_path: Path, codec: Subtitle.Codec, passes: bool) -> None:
    path = tmp_path / "subtitle"
    path.write_bytes(MOOV + b"WEBVTT\n\n00:00.000 --> 00:01.000\nline\n")

    with contextlib.nullcontext() if passes else pytest.raises(click.ClickException, match="WEBVTT"):
        check(path, Subtitle(url="https://example.com", language="en", codec=codec))


def test_a_file_that_the_own_cipher_of_a_plugin_still_hides_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {EXAMPLE.id: EXAMPLE})
    path = tmp_path / "track.mp4"
    path.write_bytes(MOOV + b"\x9e" * 400)

    check(path, drm=CustomDRM(EXAMPLE.id))
