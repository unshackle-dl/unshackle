"""A FairPlay-type plugin track in an export: a keys-only entry that an import without the plugin decrypts."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import KEY, KID
from tests.core.test_export import entry, make_title, make_writer, written
from tests.core.test_import_track_keys import import_service
from tests.remote.key_source import MemoryKeySource
from tests.remote.unit.test_remote_claimed_keys import SHOWN
from unshackle.core import plugins
from unshackle.core.drm import CustomDRM
from unshackle.core.drm.custom import PEER_KEYS


def licence_and_export(
    tmp_path: Path, drm: CustomDRM, source: MemoryKeySource | None = None
) -> tuple[Path, MemoryVault]:
    """License `drm` on the video track of a title with an export writer, and return the export and the vault."""
    title = make_title()
    track = title.tracks.videos[0]
    track.drm = [drm]
    writer = make_writer(tmp_path)
    vault = MemoryVault()
    keys = resolver(vaults_of(vault), export=writer.record, source=source)
    keys.service.get_claimed_license = lambda **kw: bytes.fromhex(KEY)
    keys.licence_for(track, title, key_table())(drm, track_kid=KID)
    keys.wait_vault_writes()
    assert drm.content_keys == {KID: KEY}
    return written(writer), vault


@pytest.mark.parametrize("remote", [False, True], ids=["plugin-licence", "server-keys"])
def test_an_import_without_the_plugin_rebuilds_a_keys_only_drm_with_the_exported_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remote: bool
) -> None:
    if not remote:
        monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: SHOWN})
    drm = (
        CustomDRM(PEER_KEYS.id, kids=[KID], drm_type="FairPlay")
        if remote
        else CustomDRM(SHOWN.id, kids=[KID], data={"uri": "claimed://asset-1"})
    )
    export, _ = licence_and_export(tmp_path, drm, MemoryKeySource({KID: KEY}) if remote else None)
    exported = entry(export)

    monkeypatch.setattr(plugins, "PLUGINS", {})
    (rebuilt,) = import_service(export).rebuild_drm({"id": "v1", "type": "Video"}, "movie-1") or []

    assert exported["x-unshackle"]["drm"] == [
        {"system": "FairPlay", "kids": [KID.hex], "label": "FairPlay", "drm_type": "FairPlay"}
    ]
    assert exported["keys"] == {KID.hex: KEY}
    assert isinstance(rebuilt, CustomDRM) and rebuilt.plugin is PEER_KEYS and rebuilt.drm_type == "FairPlay"
    assert rebuilt.content_keys == {KID: KEY}


@pytest.mark.parametrize("vaulted", [True, False], ids=["init-kid", "stand-in"])
def test_only_a_key_id_of_the_media_reaches_the_key_pool_and_the_vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, vaulted: bool
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: SHOWN})
    drm = CustomDRM(SHOWN.id, kids=[KID], data={"uri": "claimed://asset-1"}, vaulted=vaulted)

    export, vault = licence_and_export(tmp_path, drm)
    exported = entry(export)

    assert exported.get("keys", {}) == ({KID.hex: KEY} if vaulted else {})
    assert ("stand_in_keys" in exported["x-unshackle"]) is not vaulted
    assert all(KID.hex not in row.get("kids", []) for row in exported["tracks"]) is not vaulted
    assert vault.added == ({KID: KEY} if vaulted else {})
