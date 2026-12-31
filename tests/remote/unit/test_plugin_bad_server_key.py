"""A server-vault content key of a plugin DRM that does not decode: the client reports it, asks again and decrypts again."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.drm_plugins import ExampleDevice, xor
from tests.remote.key_source import MemoryKeySource, OneTrack, one_title
from unshackle.core.drm import cenc, decrypters, key_resolution
from unshackle.core.drm.custom import PEER_KEYS, CustomDRM
from unshackle.core.remote_service import ServerVault
from unshackle.core.title_source import HeldKeys, KeyBatch
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import Track
from unshackle.vaults.SQLite import SQLite

pytestmark = pytest.mark.unit

KID = UUID(hex="0123456789abcdef0123456789abcdef")
BAD = "aa" * 16
GOOD = "bb" * 16
PLAIN = b"plain media " * 8


class PoisonedServer(MemoryKeySource):
    """A server whose vaults serve the keys of ``vault`` for KID in turn, each until the client reports it; then its
    licence gives ``fresh``.

    With ``batch`` the first vault key comes in the key batch of each track of ``ids``, else in the first key request.
    The batch is that of a plugin DRM, or with ``bridged`` that of a bridged FairPlay-only track.
    """

    def __init__(
        self,
        vault: tuple[str, ...] = (BAD,),
        fresh: str | None = GOOD,
        bridged: bool = False,
        batch: bool = True,
        ids: tuple[str, ...] = ("vid",),
    ) -> None:
        drm: dict[str, Any] = {"kids": (KID,), "bridged": True} if bridged else {"system": "EXAMPLE"}
        entry = HeldKeys({KID: vault[0]}, frozenset({KID}), **drm)
        super().__init__(batch=KeyBatch(dict.fromkeys(ids, entry) if batch else {}))
        self.vault = vault
        self.fresh = fresh
        self.bridged = bridged
        self.ids = ids
        self.server_vault = ServerVault(self)  # type: ignore[arg-type]
        self.reported: list[tuple[UUID, str]] = []

    def report_bad_key(self, kid: UUID, key: str) -> None:
        self.reported.append((kid, key))

    def license_track(self, track: Any, drm: Any, kid: UUID | None = None) -> HeldKeys | None:
        self.asked.append((track.id, kid))
        if served := [key for key in self.vault if (KID, key) not in self.reported]:
            return HeldKeys({KID: served[0]}, frozenset({KID}))
        if self.fresh is None:
            raise click.ClickException(f"The server sent no content key for track {track.id}")
        return HeldKeys({KID: self.fresh})


@pytest.fixture
def decodes(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The decode check passes only on PLAIN; each CENC decrypt XORs with the content key it is given."""
    used: list[bytes] = []

    def decrypt_cenc(drm: Any, path: Path, drm_type: str, own: Any = None) -> None:
        key = bytes.fromhex(drm.content_keys[KID])
        used.append(key)
        out = path.with_name(path.name + ".out")
        out.write_bytes(xor(path.read_bytes(), key))
        out.replace(path)

    monkeypatch.setattr(key_resolution.binaries, "FFMPEG", "ffmpeg")
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **_: path.read_bytes() == PLAIN)
    monkeypatch.setattr(decrypters, "decrypt_cenc", decrypt_cenc)
    monkeypatch.setattr(cenc, "decrypt_cenc", decrypt_cenc)
    return used


def client_track(track_id: str, bridged: bool) -> Video:
    """A track as a remote client gets it: the keys-only DRM of a plugin DRM that only the server licenses, or with
    ``bridged`` no DRM, as the key batch brings the bridge stub."""
    drm = [] if bridged else [CustomDRM(PEER_KEYS.id, kids=[KID], label="EXAMPLE")]
    return Video(
        id_=track_id, url="https://example.test/v.m3u8", language="en", descriptor=Track.Descriptor.HLS, drm=drm
    )


def run(tmp_path: Path, server: PoisonedServer, cdm_only: bool, local: MemoryVault | None = None) -> list[Path]:
    """Take the server's key batch, then decrypt a download of each track through ``decrypt_verified`` in turn.

    A track whose decrypt stops leaves its ClickException in place of its path.
    """
    tracks = [client_track(track_id, server.bridged) for track_id in server.ids]
    title = SimpleNamespace(tracks=OneTrack(tracks))
    keys = resolver(vaults_of(*([local] if local else [])), source=server, cdm_only=cdm_only)
    keys.take_server_keys(title)
    done: list[Any] = []
    try:
        for track in tracks:
            licence = keys.licence_for(track, title, key_table())
            if not server.batch.tracks:
                licence(track.drm[0], track_kid=KID)
            path = tmp_path / f"{track.id}.mp4"
            path.write_bytes(xor(PLAIN, bytes.fromhex(GOOD)))
            try:
                keys.decrypt_verified(track.drm[0], path, licence, KID, track=track)
                done.append(path)
            except click.ClickException as e:
                done.append(e)
    finally:
        keys.wait_vault_writes()
    return done


def wrong_key(track_id: str, bridged: bool = False) -> str:
    return f"The {'licence' if bridged else 'EXAMPLE'} content key of KID {KID.hex} does not decrypt track {track_id}"


@pytest.mark.parametrize(
    ("bridged", "batch"), [(False, True), (True, True), (False, False)], ids=["plugin", "bridged", "plugin-asked"]
)
@pytest.mark.parametrize("cdm_only", [False, True], ids=["vaults", "cdm-only"])
def test_a_bad_server_vault_key_is_reported_and_the_server_key_that_replaces_it_decrypts(
    tmp_path: Path, decodes: list[bytes], cdm_only: bool, bridged: bool, batch: bool, caplog: pytest.LogCaptureFixture
) -> None:
    server = PoisonedServer(bridged=bridged, batch=batch)
    local = None if cdm_only else MemoryVault()

    [path] = run(tmp_path, server, cdm_only, local)

    assert server.reported == [(KID, BAD)]
    assert server.asked == [("vid", KID)] * (1 if batch else 2)
    assert any("from server vault was bad, trying other vaults" in message for message in caplog.messages)
    assert decodes == [bytes.fromhex(BAD), bytes.fromhex(GOOD)]
    assert path.read_bytes() == PLAIN
    assert local is None or local.told == [(KID, BAD)]


@pytest.mark.parametrize("bridged", [False, True], ids=["plugin", "bridged"])
@pytest.mark.parametrize("cdm_only", [False, True], ids=["vaults", "cdm-only"])
@pytest.mark.parametrize("fresh", [None, "cc" * 16], ids=["no-licence", "bad-licence"])
def test_the_track_stops_with_the_one_line_when_no_source_is_left(
    tmp_path: Path, decodes: list[bytes], cdm_only: bool, fresh: str | None, bridged: bool
) -> None:
    server = PoisonedServer(fresh=fresh, bridged=bridged)

    [stop] = run(tmp_path, server, cdm_only)

    assert isinstance(stop, click.ClickException) and stop.message == wrong_key("vid", bridged)
    assert server.reported == [(KID, BAD)]
    assert not (tmp_path / "vid.mp4").exists()


def test_a_track_that_shares_the_kid_stops_with_the_one_line_when_the_server_cannot_license(
    tmp_path: Path, decodes: list[bytes]
) -> None:
    server = PoisonedServer(fresh=None, ids=("vid", "aud"))

    stops = run(tmp_path, server, cdm_only=True)

    assert [getattr(stop, "message", stop) for stop in stops] == [wrong_key("vid"), wrong_key("aud")]
    assert server.reported == [(KID, BAD)]
    assert not list(tmp_path.glob("*.mp4*"))


@pytest.mark.parametrize("cdm_only", [False, True], ids=["vaults", "cdm-only"])
def test_each_bad_server_vault_key_is_reported_and_the_passes_end_in_the_one_line(
    tmp_path: Path, decodes: list[bytes], cdm_only: bool
) -> None:
    """Without --cdm-only the empty local vault gives one more pass, which decrypts with the licence key."""
    server = PoisonedServer(vault=(BAD, "cc" * 16))

    [result] = run(tmp_path, server, cdm_only, None if cdm_only else MemoryVault())

    assert server.reported == [(KID, BAD), (KID, "cc" * 16)]
    if cdm_only:
        assert isinstance(result, click.ClickException) and result.message == wrong_key("vid")
        assert server.asked == [("vid", KID)] and not list(tmp_path.glob("*.mp4*"))
    else:
        assert result.read_bytes() == PLAIN and decodes[-1] == bytes.fromhex(GOOD)


@pytest.mark.parametrize("device", [True, False], ids=["device", "no-device"])
def test_a_bad_local_vault_key_of_a_plugin_drm_is_flagged_and_the_plugin_licenses_again(
    tmp_path: Path, example_plugins: None, decodes: list[bytes], device: bool
) -> None:
    """A licence that fails locally keeps its own line: only a server key source turns it into the one-line stop."""
    device_file = tmp_path / "EXAMPLE_DEVICE.exd"
    device_file.write_bytes(bytes.fromhex(GOOD))
    local = SQLite("local", tmp_path / "local.db")
    local.add_key("TEST", KID, BAD)
    drm = CustomDRM("example", data={"ticket": KID.hex})
    track = Video(
        id_="vid", url="https://example.test/v.m3u8", language="en", descriptor=Track.Descriptor.HLS, drm=[drm]
    )
    title = one_title(track)
    keys = resolver(
        vaults_of(local), cdm_for=lambda system, quality=None: device and ExampleDevice(device_file) or None
    )
    licence = keys.licence_for(track, title, key_table())
    licence(drm)
    path = tmp_path / "vid.mp4"
    path.write_bytes(xor(PLAIN, bytes.fromhex(GOOD)))

    try:
        if device:
            keys.decrypt_verified(drm, path, licence, KID, track=track)
        else:
            with pytest.raises(click.ClickException, match="^No EXAMPLE device to license track vid$"):
                keys.decrypt_verified(drm, path, licence, KID, track=track)
    finally:
        keys.wait_vault_writes()

    assert local.is_bad_key(KID, BAD)
    if device:
        assert path.read_bytes() == PLAIN and local.get_key(KID, "TEST") == GOOD
