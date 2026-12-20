"""HLS.download_track fixes the text of each subtitle segment on its plaintext, and leaves boxed segments alone."""

from __future__ import annotations

import gzip
import zlib
from pathlib import Path
from typing import Any

import pytest
import requests

from tests.core.test_clearkey import encrypt as aes_cbc
from tests.core.test_hls_keys import K1, K2, KEYS, MAP, NONE, SEQUENCE, WV_A, WV_B
from tests.core.test_hls_keys import clean_run as clean_run  # noqa: F401
from tests.core.test_hls_keys import playlist
from tests.core.test_resume_hls_integration import server as server  # noqa: F401
from unshackle.core.manifests import hls as hls_module
from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks import Subtitle
from unshackle.core.tracks.track import DownloadContext, Track

DISCONTINUITY = "#EXT-X-DISCONTINUITY"
INIT = b"\x00\x00\x00\x10moov\xff\xfe\x80\x00\xe9\x00\x00\x01"
BOXED = [b"\x00\x00\x00\x1cmdat&lrm;" + bytes([0xFF, 0xC3, 0x28, 0x80 + i]) + "caf\xe9".encode() for i in range(6)]


def cue(i: int, start: int | None = None) -> str:
    second = i if start is None else start
    return (
        f"WEBVTT\n\n00:00:{second:02d}.000 --> 00:00:{second:02d}.900\nligne {i} caf\xe9 \u201cNo\xebl\u201d &lrm;!\n\n"
    )


def fixed(*cues: str) -> bytes:
    """The fixed text of `cues`, joined with the blank line that append_segment writes before a WEBVTT header."""
    return "\n\n".join(cues).replace("&lrm;", "\u200e").encode()


TEXT = [cue(i).encode("cp1252" if i % 2 else "utf8") for i in range(6)]
"""Every second segment is CP-1252, so no fixup of the merged file can read them all."""
FIXED = fixed(*(cue(i) for i in range(6)))


def download(
    server: Any,
    tmp_path: Path,
    tags: dict[int, list[str]],
    segments: list[bytes],
    codec: Subtitle.Codec,
) -> bytes:
    """Run HLS.download_track on subtitle `segments`, encrypted under the AES-128 tag in force, and return the output."""
    server.routes |= {"/init.mp4": INIT, "/media.m3u8": playlist(tags).encode()}
    server.routes |= {f"/{name}": key for name, key in KEYS.items()}
    key = None
    for i, body in enumerate(segments):
        for tag in tags.get(i, []):
            key = {K1: KEYS["k1"], K2: KEYS["k2"], NONE: None}.get(tag, key)
        server.routes[f"/s{i}.ts"] = aes_cbc(body, key, (SEQUENCE + i).to_bytes(16, "big")) if key else body
    track = Subtitle(
        url=f"http://127.0.0.1:{server.server_address[1]}/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=codec,
    )
    ctx = DownloadContext(
        save_path=tmp_path / "subtitle",
        save_dir=tmp_path / "subtitle_segments",
        progress=lambda **_: None,
        session=requests.Session(),
        license_widevine=lambda drm, track_kid=None: None,
        max_workers=2,
    )
    HLS.download_track(track, ctx)
    return ctx.save_path.read_bytes()


@pytest.mark.parametrize("compress", [bytes, gzip.compress, zlib.compress], ids=["plain", "gzip", "zlib"])
@pytest.mark.parametrize(
    "tags, expected",
    [
        pytest.param({}, FIXED, id="clear"),
        pytest.param({0: [K1]}, FIXED, id="aes-128"),
        pytest.param({2: [K1]}, FIXED, id="clear-lead"),
        pytest.param({0: [K1], 3: [K2]}, FIXED, id="two-keys"),
        pytest.param({0: [K1], 2: [NONE], 4: [K1]}, FIXED, id="key-none-key"),
        pytest.param({0: [MAP, K1]}, INIT + b"\n\n" + FIXED, id="init-segment"),
        pytest.param(
            {0: [K1], 3: [DISCONTINUITY]},
            fixed(*(cue(i, i if i < 3 else i + 18) for i in range(6))),
            id="restarting-block",
        ),
    ],
)
def test_each_text_segment_is_fixed_on_its_plaintext(
    server: Any,
    tmp_path: Path,
    tags: dict[int, list[str]],
    expected: bytes,
    compress: Any,
) -> None:
    segments = [compress(text) for text in TEXT]

    assert download(server, tmp_path, tags, segments, Subtitle.Codec.WebVTT) == expected


@pytest.mark.parametrize("first", [[], [K1]], ids=["clear", "aes-128"])
def test_a_block_of_one_segment_is_fixed(server: Any, tmp_path: Path, first: list[str]) -> None:
    tags = {0: first, **{i: [DISCONTINUITY] for i in range(1, 6)}}

    assert download(server, tmp_path, tags, TEXT, Subtitle.Codec.TimedTextMarkupLang) == FIXED


@pytest.mark.parametrize("codec", [Subtitle.Codec.fVTT, Subtitle.Codec.fTTML])
@pytest.mark.parametrize(
    "tags",
    [
        pytest.param({0: [MAP]}, id="clear"),
        pytest.param({0: [MAP, K1]}, id="aes-128"),
        pytest.param({0: [MAP], 3: [K1]}, id="clear-lead"),
    ],
)
def test_a_boxed_segment_keeps_its_bytes(
    server: Any, tmp_path: Path, tags: dict[int, list[str]], codec: Subtitle.Codec
) -> None:
    assert download(server, tmp_path, tags, BOXED, codec) == INIT + b"".join(BOXED)


@pytest.mark.parametrize("tags", [{0: [WV_A]}, {0: [WV_A], 3: [WV_B]}], ids=["one-key", "two-keys"])
@pytest.mark.parametrize("codec", [Subtitle.Codec.fVTT, Subtitle.Codec.WebVTT])
def test_a_whole_span_decrypter_reads_the_ciphertext_as_the_server_sent_it(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codec: Subtitle.Codec, tags: dict[int, list[str]]
) -> None:
    ciphertext = [aes_cbc(body) for body in BOXED]
    read: list[bytes] = []

    def decrypt(drm: Any, path: Path, *args: Any, **kwargs: Any) -> None:
        read.append(path.read_bytes())
        path.write_bytes(cue(len(read)).encode("cp1252"))

    monkeypatch.setattr(hls_module, "decrypt_track", decrypt)

    output = download(server, tmp_path, tags, ciphertext, codec)

    assert b"".join(read) == b"".join(ciphertext)
    plaintext = [cue(i) for i in range(1, len(tags) + 1)]
    assert output == ("\n\n".join(plaintext).encode("cp1252") if codec == Subtitle.Codec.fVTT else fixed(*plaintext))
