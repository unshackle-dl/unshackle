"""A track of a locally licensed plugin DRM whose content key does not decode stops after the merge."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import click
import pytest

from tests.core.key_resolver import MemoryVault, resolver, vaults_of
from tests.core.test_rolling_merge_hls_ism import _Handler, base, make_ctx
from tests.drm_plugins import EXAMPLE, xor
from unshackle.core import binaries, plugins
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import CustomDRM, key_resolution, verify
from unshackle.core.manifests import HLS
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.tracks import Audio, Video

KID = UUID(hex="11111111111111111111111111111111")
KEY, WRONG = "a5" * 16, "5a" * 16
PLAIN = [b"EXAMPLE clear segment %d. " % i * 8 for i in range(3)]


@pytest.fixture(params=[False, True], ids=["post-merge", "rolling"])
def server(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, example_plugins: None
) -> Iterator[ThreadingHTTPServer]:
    """An HLS playlist of EXAMPLE segments, merged after or during the download; ffmpeg "decodes" only the plaintext."""
    monkeypatch.setattr(config, "merge_segments", request.param)
    monkeypatch.setattr(binaries, "FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(verify, "kid_windows", lambda path: None)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == b"".join(PLAIN))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
    srv.routes = {}  # type: ignore[attr-defined]
    for i, segment in enumerate(PLAIN):
        srv.routes[f"/{i}.ts"] = xor(segment, bytes.fromhex(KEY))  # type: ignore[attr-defined]
        lines += ["#EXTINF:2.0,", f"{i}.ts"]
    srv.routes["/v.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)
    DOWNLOAD_CANCELLED.clear()


def download(
    server: ThreadingHTTPServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    memory: MemoryVault,
    vault: bool,
    kind: type[Video] | type[Audio] = Video,
) -> Video | Audio:
    """Download the track with the hook of dl; with ``vault``, ``memory`` is the key's source."""
    keys = resolver(vaults_of(memory, MemoryVault(name="other")))
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    drm = CustomDRM("example", kids=[KID])
    drm.content_keys[KID] = key
    if vault:
        keys.vaults.supplied(KID, key, memory)
    track = kind(url=f"{base(server)}v.m3u8", language="en", descriptor=kind.Descriptor.HLS)
    track.drm = [drm]
    ctx = make_ctx(tmp_path, "plugin.ts")
    ctx.license_widevine = lambda *a, **kw: None
    try:
        HLS.download_track(track, ctx)
    finally:
        keys.wait_vault_writes()
    return track


@pytest.mark.parametrize("vault", [False, True], ids=["licence", "vault"])
def test_a_wrong_plugin_key_stops_the_track_and_leaves_no_output(server, tmp_path, monkeypatch, vault: bool) -> None:
    memory = MemoryVault({KID: WRONG} if vault else {})
    with pytest.raises(
        click.ClickException, match=f"^The EXAMPLE content key of KID {KID.hex} does not decrypt track "
    ) as e:
        download(server, tmp_path, monkeypatch, WRONG, memory, vault)

    assert getattr(e.value, "error_code", None) == APIErrorCode.DRM_ERROR
    assert not (tmp_path / "plugin.ts").exists()
    assert memory.told == [(KID, WRONG)] and not memory.added


def test_the_right_plugin_key_keeps_a_track_that_decodes(server, tmp_path, monkeypatch) -> None:
    track = download(server, tmp_path, monkeypatch, KEY, MemoryVault(), vault=False)

    assert track.path.read_bytes() == b"".join(PLAIN)


def test_a_track_the_plugin_finish_leaves_unjudged_judges_and_copies_no_vault_key(
    server, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        plugins, "PLUGINS", {"example": dataclasses.replace(EXAMPLE, finish=lambda drm, path, track: False)}
    )
    memory = MemoryVault({KID: WRONG})

    download(server, tmp_path, monkeypatch, WRONG, memory, vault=True, kind=Audio)

    assert (tmp_path / "plugin.ts").exists() and not memory.told
