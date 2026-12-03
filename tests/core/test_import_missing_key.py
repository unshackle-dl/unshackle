"""An import stops with a clear error when neither the export nor a vault has a content key.

An import never licenses through a CDM. When dl asks it for a licence, it names the KIDs it
has no content key for, and dl shows that message without a traceback, also when the retry
after a failed vault key asks for the licence.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest
from pywidevine.pssh import PSSH

from tests.core.key_resolver import key_table, resolver, vaults_of
from unshackle.commands.dl import dl
from unshackle.core import temp
from unshackle.core.drm import Widevine, key_resolution
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.import_service import ImportService
from unshackle.core.title_source import HeldKeys
from unshackle.core.vaults import Vaults
from unshackle.vaults.SQLite import SQLite

KID = UUID("11111111-2222-3333-4444-555555555555")
OTHER = UUID("66666666-7777-8888-9999-000000000000")
BAD = "aa" * 16
OTHER_KEY = "cc" * 16


class Remote(SQLite):
    """A second SQLite file standing in for a remote vault."""

    local = False


class FakeDRM:
    """A track DRM with two KIDs; decrypting records the content keys it had."""

    def __init__(self, keys: dict[UUID, str]) -> None:
        self.kids = [KID, OTHER]
        self.content_keys = dict(keys)
        self.decrypted_with: list[dict[UUID, str]] = []

    def decrypt(self, path: Path) -> None:
        self.decrypted_with.append(dict(self.content_keys))
        out = path.with_stem(path.stem + "_decrypted")
        out.write_bytes(b"plain:" + self.content_keys.get(KID, "none").encode())
        path.unlink()
        out.rename(path)


def make_resolver(monkeypatch: pytest.MonkeyPatch, vaults: Any, track: Any, calls: list[str]) -> ContentKeyResolver:
    """Content-key resolution in server-CDM mode, the mode an import runs in, with a decoder that fails every file."""
    monkeypatch.setattr(key_resolution.binaries, "FFMPEG", "ffmpeg")
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, start=None, seconds=3, video=None: False)
    return resolver(vaults, source=CountedImport(calls), tag="EXAMPLE")


class CountedImport(ImportService):
    """An import that records each licence dl asks it for."""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.server_cdm_type = "widevine"

    def license_track(self, track: Any, drm: Any, kid: UUID | None = None) -> HeldKeys | None:
        self.calls.append("licence")
        return super().license_track(track, drm, kid)


def test_the_error_names_the_kids_without_a_content_key() -> None:
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID, OTHER]))
    drm.content_keys[OTHER] = OTHER_KEY

    error = ImportService.missing_key(SimpleNamespace(drm=[drm]))

    assert isinstance(error, click.ClickException)
    assert KID.hex in error.message and OTHER.hex not in error.message
    assert "no vault has it" in error.message


def test_the_server_cdm_branch_lets_the_import_error_through(monkeypatch: pytest.MonkeyPatch) -> None:
    drm = FakeDRM({})
    track = SimpleNamespace(id="vid", drm=[drm])
    keys = make_resolver(monkeypatch, vaults_of(), track, [])

    with pytest.raises(click.ClickException, match=KID.hex):
        keys.licence_for(track, None, key_table())(drm, track_kid=None)


def test_the_retry_after_a_bad_vault_key_ends_in_the_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The track still holds another content key and has no track KID, so only the request for
    the dropped KID reaches the licence. It must stop there, once, not decrypt without the key."""
    poisoned = Remote("poisoned", tmp_path / "poisoned.db")
    poisoned.add_key("SVC", KID, BAD)
    vaults = Vaults("SVC")
    vaults.vaults = [SQLite("local", tmp_path / "local.db"), poisoned]
    assert vaults.get_key(KID) == (BAD, poisoned)
    drm = FakeDRM({KID: BAD, OTHER: OTHER_KEY})
    track = SimpleNamespace(id="vid", drm=[drm])
    calls: list[str] = []
    keys = make_resolver(monkeypatch, vaults, track, calls)
    path = tmp_path / "video.mp4"
    path.write_bytes(b"cipher")

    with pytest.raises(click.ClickException, match=KID.hex):
        keys.decrypt_verified(drm, path, keys.licence_for(track, None, key_table()), None)
    keys.wait_vault_writes()

    assert calls == ["licence"]
    assert drm.decrypted_with == [{KID: BAD, OTHER: OTHER_KEY}]
    assert not (tmp_path / "video.mp4.enc").exists()


def test_a_download_stopped_by_a_click_exception_reports_only_its_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(temp, "LOW_FREE_SPACE", 0)
    error = ImportService.missing_key(SimpleNamespace(drm=[FakeDRM({})]))

    lines = dl.failure_lines(error)

    assert lines == [":x: Download Failed...", f"   {error.format_message()}"]
    assert dl.failure_lines(ValueError("boom")) == [":x: Download Failed...", "   ValueError: boom"]
