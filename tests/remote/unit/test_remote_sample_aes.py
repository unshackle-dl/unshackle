"""A claimed SAMPLE-AES tag over MPEG-TS or packed audio, over --remote: the server licenses it, a client without the
plugin decrypts it with the content key and the IV of the licence."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import m3u8
import pytest

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED_KEY, carried
from tests.core.test_rolling_merge_hls_ism import make_ctx
from tests.core.test_sample_aes_download import (
    KEY,
    clear,
    needs_ffmpeg,
    needs_ssadecrypt,
    pcm,
    segments,
    serve,
    server,
)
from tests.remote.key_source import remote_keys
from tests.remote.sessions import session_entry
from tests.remote.unit.test_remote_claimed_keys import SHOWN, plugin_folder, server_post, service_of
from unshackle.core import plugins
from unshackle.core.api import handlers
from unshackle.core.drm import CustomDRM, verify
from unshackle.core.manifests import HLS
from unshackle.core.manifests.hls_key_plan import uri_kid
from unshackle.core.tracks import Tracks

pytestmark = pytest.mark.unit

__all__ = ("clear", "server")

LICENCE_IV = bytes(range(16, 32))


def stand_in(track: Any) -> UUID:
    """The stand-in Key ID of the claimed tag of the playlist of ``track``."""
    return uri_kid(m3u8.loads(f"#EXTM3U\n{CLAIMED_KEY}\n", uri=track.url).keys[0])


def licence_with_iv(drm: CustomDRM, carry: Any) -> None:
    """The CLAIMED licence, which also gives the IV of the content key, as a FairPlay CKC does."""
    carried(drm, carry)
    drm.data["iv"] = LICENCE_IV.hex()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("licence", "iv"), [(licence_with_iv, LICENCE_IV), (carried, None)], ids=["licence-iv", "media-sequence-iv"]
)
@pytest.mark.parametrize("client_has_plugin", [False, True], ids=["no-plugin", "plugin"])
@pytest.mark.parametrize("ext", [".aac", pytest.param(".ts", marks=needs_ssadecrypt)], ids=["packed-audio", "mpeg-ts"])
def test_a_client_decrypts_a_claimed_sample_aes_track_with_the_key_and_iv_of_the_server(
    server: Any,
    clear: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    licence: Any,
    iv: bytes | None,
    client_has_plugin: bool,
    ext: str,
) -> None:
    """The tag has no IV and the media sequence starts at 5, so the segments decrypt only with the IV of the licence,
    else with the media-sequence IV when the licence gives none.

    The stand-in Key ID reaches no vault and no run cache on either side, and a plugin on the client never licenses it.
    """
    plugin = dataclasses.replace(SHOWN, mode="segment", licence=licence)
    parts = segments(clear["adts"]) if ext == ".aac" else [clear["mpegts"]]
    calls: list = []
    entry = session_entry(
        service_instance=service_of(calls, KEY), tracks={"aud": serve(server, CLAIMED_KEY, parts, iv, ext=ext)}
    )
    server_vault = MemoryVault()
    monkeypatch.setattr(handlers.server_keys, "load_server_vaults", lambda name: vaults_of(server_vault))
    posts: list = []
    remote = remote_keys(server_cdm_type="widevine", local_cdm=object())
    remote.client = SimpleNamespace(post=server_post(entry, posts, plugin))
    remote.session_call = lambda call: call("sess")
    remote.server_track_id = str
    remote.log = logging.getLogger("test")
    monkeypatch.setattr(plugins, "PLUGINS", {plugin.id: plugin} if client_has_plugin else {})
    track = serve(server, CLAIMED_KEY, parts, iv, ext=ext)
    title = SimpleNamespace(tracks=Tracks(track))
    vault = MemoryVault()
    keys = resolver(vaults_of(vault))
    keys.source = remote
    keys.take_server_keys(title)  # type: ignore[arg-type]
    [held] = track.drm
    assert isinstance(held, CustomDRM) and not held.vaulted and held.kids == [stand_in(track)]
    assert held.data == ({"iv": iv.hex()} if iv else {})
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    ctx = make_ctx(tmp_path, f"a{ext}")
    ctx.license_widevine = keys.licence_for(track, title, key_table())

    HLS.download_track(track, ctx)
    keys.wait_vault_writes()

    (tmp_path / f"clear{ext}").write_bytes(b"".join(parts))
    assert pcm(track.path) == pcm(tmp_path / f"clear{ext}")
    assert [post["mode"] for post in posts] == ["server_cdm"]
    assert [call["challenge"] for call in calls] == [b"challenge claimed://asset-1"]
    assert vault.asked == [] and vault.added == {} and stand_in(track) not in keys.LICENSE_KEY_CACHE
    assert server_vault.asked == [] and server_vault.added == {} and entry.served_keys == {}


def test_the_server_stores_no_pushed_key_of_a_stand_in_key_id(
    server: Any, clear: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A licence that gives no IV still names the stand-in Key ID in ``key_ivs``, and a client that posts its content key
    back to the server reaches no server vault."""
    track = serve(server, CLAIMED_KEY, segments(clear["adts"]), None)
    entry = session_entry(service_instance=service_of([], KEY), tracks={"aud": track})
    vault = MemoryVault()
    monkeypatch.setattr(handlers.server_keys, "load_server_vaults", lambda name: vaults_of(vault))

    async def validated(session_id: str, request: Any) -> Any:
        return entry

    async def push(stand_in: str) -> None:
        await handlers.session_keys_handler({"track_id": "aud", "keys": {stand_in: KEY.hex()}}, "sess")
        await asyncio.get_running_loop().shutdown_default_executor()

    monkeypatch.setattr(handlers, "get_validated_session", validated)
    monkeypatch.setattr(handlers, "require_authenticated", lambda session: None)
    with plugin_folder({SHOWN.id: SHOWN}):
        reply = json.loads(
            handlers.license_response({"track_ids": ["aud"], "mode": "server_cdm"}, entry, "sess", None).text
        )
        asyncio.run(push(stand_in(track).hex))

    assert reply["key_ivs"] == {"aud": {stand_in(track).hex: None}} and vault.added == {}
