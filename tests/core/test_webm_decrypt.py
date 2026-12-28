"""An encrypted WebM track decrypts with shaka-packager when ``decryption`` is mp4decrypt, which reads only MP4.

The media is VP9 from an FFmpeg lavfi source, encrypted and described in an MPD by Shaka Packager.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, resolver, vaults_of
from tests.core.test_dash_collapse_integration import server
from tests.core.test_engine_merge import KEY, KID, WRONG_KEY, base, engine, make_ctx
from tests.core.test_hls_discontinuity_engine import hls_track
from tests.core.test_hls_keys import decoded
from tests.core.test_hls_merge_segments import ffmpeg
from tests.core.test_kid_windows import encv, movie
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm import Widevine, decrypters, key_resolution, verify
from unshackle.core.drm.segment_decrypt import can_use
from unshackle.core.drm.verify import decrypter_for
from unshackle.core.manifests import DASH, HLS

__all__ = ["engine", "server"]

WEBM = bytes.fromhex("1a45dfa3") + bytes(60)
SWAPPED = "{} is WebM: decrypting it with shaka-packager, not mp4decrypt"


@pytest.fixture(autouse=True)
def no_swap_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decrypters, "WEBM_SHOWN", set())


def widevine(key: str = KEY) -> Widevine:
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
    drm.content_keys[KID] = key
    return drm


def test_a_webm_file_or_init_segment_never_goes_to_mp4decrypt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binaries, "Mp4decrypt", tmp_path / "mp4decrypt")
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    for data, tool, segments in ((WEBM, "shaka", False), (movie(encv(KID)), "mp4decrypt", True)):
        (path := tmp_path / "track.mp4").write_bytes(data)
        assert decrypter_for(path) == tool
        assert can_use(widevine(), "mp4decrypt", data) is segments


@pytest.mark.parametrize(
    "decryption, data, own_decrypter, lines",
    [
        pytest.param("mp4decrypt", WEBM, False, 1, id="webm"),
        pytest.param("mp4decrypt", WEBM, True, 0, id="webm-decrypter-of-the-service"),
        pytest.param("mp4decrypt", movie(encv(KID)), False, 0, id="mp4"),
        pytest.param("shaka", WEBM, False, 0, id="webm-shaka"),
        pytest.param("boltcutter", WEBM, False, 0, id="webm-boltcutter"),
    ],
)
def test_each_file_shows_the_swap_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    decryption: str,
    data: bytes,
    own_decrypter: bool,
    lines: int,
) -> None:
    """Two tracks that share a DRM show a line each, and a second decrypt of a file shows none."""
    drm = widevine()
    monkeypatch.setattr(config, "decryption", decryption)
    monkeypatch.setattr(decrypters, "boltcutter", lambda *args: "container: WebM")
    monkeypatch.setattr(Widevine, "decrypt_with_mp4decrypt", lambda self, path: None)
    monkeypatch.setattr(Widevine, "decrypt_with_shaka_packager", lambda self, path: None)
    if own_decrypter:
        monkeypatch.setattr(drm, "decrypt", lambda path: None)
    names = ("video.mp4", "audio.mp4")
    with caplog.at_level(logging.INFO):
        for name in names:
            (path := tmp_path / name).write_bytes(data)
            for _ in range(2):
                verify.decrypt_track(drm, path)
    assert swaps(caplog) == [SWAPPED.format(name) for name in names] * lines


def swaps(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [message for message in caplog.messages if "is WebM" in message]


@pytest.fixture(scope="module")
def media(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder with clear.webm, and with the same clip encrypted as one file (whole.mpd) and in segments (parts.mpd)."""
    if not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt):
        pytest.skip("requires ffmpeg and the packagers")
    encoders = subprocess.run([str(binaries.FFMPEG), "-v", "error", "-encoders"], capture_output=True).stdout
    if b"libvpx-vp9" not in encoders:
        pytest.skip("requires an ffmpeg with libvpx-vp9")
    tmp = tmp_path_factory.mktemp("webm")
    source = "testsrc2=size=320x180:rate=24:duration=6"
    vp9 = ["-c:v", "libvpx-vp9", "-g", "48", "-keyint_min", "48", "-deadline", "realtime", "-cpu-used", "8"]
    ffmpeg("-f", "lavfi", "-i", source, *vp9, tmp / "clear.webm")
    for name, output in (
        ("whole", f"output={tmp / 'whole.webm'}"),
        ("parts", f"init_segment={tmp / 'init.webm'},segment_template={tmp / 'seg_$Number$.webm'}"),
    ):
        subprocess.run(
            [str(binaries.ShakaPackager), f"in={tmp / 'clear.webm'},stream=video,{output}", "--segment_duration", "2"]
            + ["--enable_raw_key_encryption", "--keys", f"label=:key_id={KID.hex}:key={KEY}", "--clear_lead", "0"]
            + ["--generate_static_live_mpd", "--mpd_output", str(tmp / f"{name}.mpd")],
            check=True,
            capture_output=True,
        )
    return tmp


def dash_track(server: Any, media: Path, name: str, key: str = KEY) -> Any:
    server.routes.update({f"/{path.name}": path.read_bytes() for path in media.glob("*.webm")})
    mpd = (media / f"{name}.mpd").read_text(encoding="utf-8")
    track = DASH.from_text(mpd, url=f"{base(server)}{name}.mpd").to_tracks(language="en").videos[0]
    track.drm = [widevine(key)]
    return track


@pytest.mark.parametrize(
    "name, decryption, merge, decrypt_segments",
    [
        pytest.param("whole", "mp4decrypt", True, True, id="one-file"),
        pytest.param("parts", "mp4decrypt", True, True, id="segments"),
        pytest.param("parts", "mp4decrypt", False, True, id="segments-merged-after"),
        pytest.param("parts", "mp4decrypt", True, False, id="segments-decrypt-off"),
        pytest.param("parts", "boltcutter", True, True, id="segments-boltcutter"),
    ],
)
def test_an_encrypted_webm_track_downloads_to_the_clear_frames(
    server: Any,
    media: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    decryption: str,
    merge: bool,
    decrypt_segments: bool,
) -> None:
    monkeypatch.setattr(config, "decryption", decryption)
    monkeypatch.setattr(config, "merge_segments", merge)
    monkeypatch.setattr(config, "decrypt_segments", decrypt_segments)
    ctx = make_ctx(tmp_path, "track.mp4")
    with caplog.at_level(logging.INFO):
        DASH.download_track(dash_track(server, media, name), ctx)
    assert decoded(ctx.save_path) == decoded(media / "clear.webm") != []
    assert swaps(caplog) == [SWAPPED.format("track.mp4")] * (decryption == "mp4decrypt")


def test_a_second_try_with_another_content_key_shows_no_second_line(
    server: Any, media: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The first try leaves the file as it is, because shaka-packager can refuse the noise of a wrong content key."""
    vaults = vaults_of(MemoryVault({KID: WRONG_KEY}))
    vaults.get_key(KID)
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    monkeypatch.setattr(verify, "DECRYPT_HOOK", resolver(vaults).decrypt_verified)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: False)
    shaka = Widevine.decrypt_with_shaka_packager
    monkeypatch.setattr(
        Widevine, "decrypt_with_shaka_packager", lambda self, path: self.content_keys[KID] == KEY and shaka(self, path)
    )
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = lambda drm, **kw: drm.content_keys.update(
        {KID: KEY if vaults.proved_wrong(KID, WRONG_KEY) else WRONG_KEY}
    )
    track = dash_track(server, media, "parts", WRONG_KEY)
    with caplog.at_level(logging.INFO):
        DASH.download_track(track, ctx)
    assert vaults.proved_wrong(KID, WRONG_KEY)
    assert decoded(ctx.save_path) == decoded(media / "clear.webm")
    assert swaps(caplog) == [SWAPPED.format("track.mp4")]


@pytest.mark.parametrize(
    "split, names", [(False, ["track.mp4"]), (True, ["0-0.m4s", "1-1.m4s"])], ids=["one-block", "two-blocks"]
)
def test_an_encrypted_webm_track_over_hls_shows_a_line_for_each_part(
    server: Any,
    media: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    split: bool,
    names: list[str],
) -> None:
    init, *segments = ((media / name).read_bytes() for name in ("init.webm", "seg_1.webm", "seg_2.webm"))
    track = hls_track(server, init, segments, blocks=(1,) if split else ())
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    ctx = make_ctx(tmp_path, "track.mp4")
    with caplog.at_level(logging.INFO):
        HLS.download_track(track, ctx)
    assert decoded(ctx.save_path) == decoded(media / "clear.webm")[:96]
    assert swaps(caplog) == [SWAPPED.format(name) for name in names]
