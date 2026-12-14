"""A stand-in Key ID key in an export: the export holds it with its IV and key URI, and an import decrypts with it."""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import mediaexport
import pytest

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED_KEY, carried
from tests.core.test_export import entry, make_title, make_writer, written
from tests.core.test_import_track_keys import import_service
from tests.core.test_rolling_merge_hls_ism import make_ctx
from tests.core.test_sample_aes_download import KEY, clear, needs_ffmpeg, pcm, serve, server
from tests.remote.key_source import remote_keys
from tests.remote.sessions import session_entry
from tests.remote.unit.test_remote_claimed_keys import SHOWN, server_post, service_of
from tests.remote.unit.test_remote_sample_aes import LICENCE_IV, licence_with_iv, stand_in
from unshackle.core import import_service as import_service_module
from unshackle.core import plugins
from unshackle.core.api import handlers
from unshackle.core.drm import CustomDRM, verify
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.manifests import HLS
from unshackle.core.tracks import Tracks

pytestmark = pytest.mark.unit

__all__ = ("clear", "server")


def download(track: Any, title: Any, keys: ContentKeyResolver, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    ctx = make_ctx(tmp_path, "a.ts")
    ctx.license_widevine = keys.licence_for(track, title, key_table())
    HLS.download_track(track, ctx)
    keys.wait_vault_writes()


@needs_ffmpeg
@pytest.mark.parametrize("iv", [LICENCE_IV, None], ids=["licence-iv", "media-sequence-iv"])
@pytest.mark.parametrize("remote", [False, True], ids=["plugin-licence", "server-keys"])
def test_an_import_decrypts_a_stand_in_key_track_with_the_exported_key_and_iv(
    server: Any,
    clear: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    iv: bytes | None,
    remote: bool,
) -> None:
    """The licence run exports the stand-in key with its IV and key URI under x-unshackle, outside the shared key pool.

    The import gives install_keys the key and the IV for the stand-in Key ID of the tag of the playlist it reads
    again, and the track decrypts with no licence, no vault and no plugin.
    """
    plugin = dataclasses.replace(SHOWN, mode="segment", licence=licence_with_iv if iv else carried)
    parts = [clear["mpegts"]]
    track = serve(server, CLAIMED_KEY, parts, iv, ext=".ts")
    title = make_title()
    title.tracks = Tracks(track)
    writer = make_writer(tmp_path)
    vault = MemoryVault()
    keys = resolver(vaults_of(vault), export=writer.record)
    if remote:
        entry_ = session_entry(
            service_instance=service_of([], KEY), tracks={"aud": serve(server, CLAIMED_KEY, parts, iv, ext=".ts")}
        )
        monkeypatch.setattr(handlers.server_keys, "load_server_vaults", lambda name: vaults_of(MemoryVault()))
        source = remote_keys(server_cdm_type="widevine", local_cdm=object())
        source.client = SimpleNamespace(post=server_post(entry_, None, plugin))
        source.session_call = lambda call: call("sess")
        source.server_track_id = str
        source.log = logging.getLogger("test")
        monkeypatch.setattr(plugins, "PLUGINS", {})
        keys.source = source
        keys.take_server_keys(title)
    else:
        monkeypatch.setattr(plugins, "PLUGINS", {plugin.id: plugin})
        keys.service.get_claimed_license = lambda **kw: KEY
    download(track, title, keys, tmp_path / "licence", monkeypatch)

    exported = entry(written(writer))
    kid = stand_in(track)
    assert exported["x-unshackle"]["stand_in_keys"] == {
        kid.hex: {"key": KEY.hex(), "iv": iv.hex() if iv else None, "uri": "claimed://asset-1", "system": "FairPlay"}
    }
    assert not exported.get("keys") and vault.added == {}

    monkeypatch.setattr(plugins, "PLUGINS", {})
    again = serve(server, CLAIMED_KEY, parts, iv, ext=".ts")
    imported = make_title()
    imported.tracks = Tracks(again)
    vault = MemoryVault()
    keys = resolver(vaults_of(vault))
    keys.source = import_service(written(writer))
    keys.service.get_claimed_license = lambda **kw: pytest.fail("the import sent a licence request")
    installed: list = []
    install_keys = keys.install_keys
    monkeypatch.setattr(
        keys, "install_keys", lambda batch, title: installed.append(batch) or install_keys(batch, title)
    )
    keys.take_server_keys(imported)
    download(again, imported, keys, tmp_path / "import", monkeypatch)

    [batch] = installed
    held = batch.tracks["aud"]
    assert held.keys == {kid: KEY.hex()} and held.ivs == {kid: iv.hex() if iv else None}
    (tmp_path / "clear.ts").write_bytes(b"".join(parts))
    assert pcm(again.path) == pcm(tmp_path / "clear.ts")
    assert vault.asked == [] and vault.added == {} and kid not in keys.LICENSE_KEY_CACHE


def test_an_import_uses_no_stand_in_key_that_no_tag_of_the_playlist_gives(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: SHOWN})
    track = serve(server, CLAIMED_KEY, [b""], None, ext=".ts")
    title = make_title()
    title.tracks = Tracks(track)
    writer = make_writer(tmp_path)
    other = CustomDRM(SHOWN.id, kids=[uuid4()], data={"uri": "claimed://asset-2"}, vaulted=False)
    other.content_keys[other.kids[0]] = KEY.hex()
    writer.record(title, track, other)

    with caplog.at_level(logging.DEBUG):
        batch = import_service(written(writer)).batch_keys(title)

    assert batch.tracks == {}
    assert f"No key tag of movie-1 names the stand-in Key ID {other.kids[0].hex}" in caplog.text


def test_an_import_with_no_stand_in_key_reads_no_media_playlist_for_key_tags(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: SHOWN})
    track = serve(server, CLAIMED_KEY, [b""], None, ext=".ts")
    title = make_title()
    title.tracks = Tracks(track)
    writer = make_writer(tmp_path)
    real = CustomDRM(SHOWN.id, kids=[uuid4()], data={"uri": "claimed://asset-1"})
    real.content_keys[real.kids[0]] = KEY.hex()
    writer.record(title, track, real)
    monkeypatch.setattr(import_service_module, "hls_tag_kids", lambda *a: pytest.fail("read the key tags"))

    batch = import_service(written(writer)).batch_keys(title)

    assert batch.tracks["aud"].keys == {real.kids[0]: KEY.hex()} and batch.tracks["aud"].ivs == {}


@pytest.mark.parametrize(
    ("kid", "item"),
    [
        ("zz", {"key": KEY.hex()}),
        (uuid4().hex, {"key": "abcd"}),
        (uuid4().hex, {"key": KEY.hex(), "iv": "abcd"}),
        (uuid4().hex, {"iv": None}),
    ],
    ids=["kid", "short-key", "short-iv", "no-key"],
)
def test_an_import_skips_a_malformed_stand_in_key_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, kid: str, item: dict
) -> None:
    writer = make_writer(tmp_path)
    title = make_title()
    writer.record(title, title.tracks.videos[0])
    export = written(writer)
    doc = mediaexport.read(export)
    doc.titles[0].ext("unshackle")["stand_in_keys"] = {kid: item}
    mediaexport.write(export, doc)

    with caplog.at_level(logging.WARNING):
        assert import_service(export).stand_in_keys("movie-1") == {}

    assert f"Skipping the exported stand-in key {kid!r} of movie-1" in caplog.text
