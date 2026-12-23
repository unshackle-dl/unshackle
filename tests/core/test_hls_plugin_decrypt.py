"""An HLS track of a plugin DRM that decrypts the whole file is checked for fragments that stay encrypted."""

from __future__ import annotations

import contextlib
import struct
from pathlib import Path
from typing import Any

import pytest

from tests.core.test_early_key_check import package
from tests.core.test_engine_merge import KEY, KID
from tests.core.test_engine_merge import engine as engine
from tests.core.test_engine_merge import hls_cenc_track, make_ctx
from tests.core.test_engine_merge import server as server
from tests.core.test_hls_keys import decoded
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm import CustomDRM
from unshackle.core.drm.custom import PEER_KEYS
from unshackle.core.drm.verify import walk
from unshackle.core.manifests import HLS

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt), reason="requires ffmpeg and the packagers"
)


def without_sample_entry(segment: bytes) -> bytes:
    """`segment` with a tfhd that names a sample entry the init segment does not hold, which mp4decrypt skips."""
    at = next(body for kind, body, _ in walk(segment) if kind == b"tfhd") + 8
    return segment[:at] + struct.pack(">I", 9) + segment[at + 4 :]


@pytest.mark.parametrize("damaged", [False, True])
def test_a_plugin_track_with_a_fragment_that_stays_encrypted_stops(
    server: Any,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damaged: bool,
) -> None:
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    init, segments = package(tmp_path, KID, KEY)
    if damaged:
        segments[3] = without_sample_entry(segments[3])
    track = hls_cenc_track(server, (init, segments))
    track.drm = [CustomDRM(PEER_KEYS.id, kids=[KID])]
    track.drm[0].content_keys[KID] = KEY
    ctx = make_ctx(tmp_path, "track.mp4")

    with pytest.raises(ValueError, match="1/6 .* still encrypted") if damaged else contextlib.nullcontext():
        HLS.download_track(track, ctx)

    assert damaged or decoded(ctx.save_path) == decoded(tmp_path / "src.mp4")
