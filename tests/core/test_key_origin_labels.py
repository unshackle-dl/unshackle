"""Each content key line of the key tree names where the key came from."""

from __future__ import annotations

import io
from typing import Any, cast
from uuid import UUID

import pytest
from pywidevine.pssh import PSSH
from rich.console import Console
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED
from tests.core.test_segment_pipeline import make_ctx
from tests.remote.key_source import MemoryKeySource, one_title
from unshackle.core import plugins
from unshackle.core.drm import ClearKeyCENC, CustomDRM, Widevine
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.manifests.segment_pipeline import license_drm
from unshackle.core.remote_service import ServerVault
from unshackle.core.title_source import HeldKeys, KeyArrival, KeyBatch
from unshackle.core.tracks import Track, Video

pytestmark = pytest.mark.unit

KID = UUID("d7b6" + "0" * 28)
KEY = "98" * 16
SERVER_KEY = "30" * 16


def widevine() -> Widevine:
    return Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))


def video(drm: Any) -> Video:
    return Video(
        id_="vid", url="https://example.test/v.mpd", language="en", descriptor=Track.Descriptor.DASH, drm=[drm]
    )


def key_lines(table: Table) -> list[str]:
    """The plain text of each content key line the key trees of ``table`` show."""
    return [
        Text.from_markup(str(line.label)).plain
        for tree in table.columns[0].cells
        if isinstance(tree, Tree)
        for line in tree.children
    ]


def prepare(keys: ContentKeyResolver, track: Video) -> list[str]:
    table = key_table()
    keys.licence_for(track, one_title(track), table)(track.drm[0], track_kid=KID)
    keys.wait_vault_writes()
    return key_lines(table)


@pytest.fixture
def licence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every Widevine and ClearKey licence returns KEY for KID."""

    def get_content_keys(self: Any, **_: Any) -> None:
        self.content_keys[KID] = KEY

    monkeypatch.setattr(Widevine, "get_content_keys", get_content_keys)
    monkeypatch.setattr(ClearKeyCENC, "get_content_keys", get_content_keys)


def test_a_local_vault_key_names_the_vault(licence: None) -> None:
    vault = MemoryVault({KID: KEY}, name="local")

    assert prepare(resolver(vaults_of(vault)), video(widevine())) == [f"{KID.hex}:{KEY}* from {vault}"]


def test_a_run_cache_key_names_the_cache(licence: None) -> None:
    keys = resolver()
    ContentKeyResolver.LICENSE_KEY_CACHE[KID] = KEY

    assert prepare(keys, video(widevine())) == [f"{KID.hex}:{KEY}* from cache"]


@pytest.mark.parametrize(
    ("drm", "origin"),
    [(widevine, "CDM"), (lambda: ClearKeyCENC(kids=[KID]), "licence server")],
    ids=["cdm", "clearkey"],
)
def test_a_licence_key_names_the_cdm_or_the_licence_server(licence: None, drm: Any, origin: str) -> None:
    assert prepare(resolver(), video(drm())) == [f"{KID.hex}:{KEY}* from {origin}"]


def test_a_plugin_licence_key_names_the_plugin(example_plugins: None, tmp_path: Any) -> None:
    from tests.drm_plugins import ExampleDevice

    path = tmp_path / "EXAMPLE_DEVICE.exd"
    path.write_bytes(bytes.fromhex(KEY))
    drm = CustomDRM("example", data={"ticket": KID.hex})
    keys = resolver(cdm_for=lambda system, quality=None: ExampleDevice(path))

    assert prepare(keys, video(drm)) == [f"{KID.hex}:{KEY}* from {drm.label} plugin"]


@pytest.mark.parametrize(
    ("vault_kids", "origin"), [((), "server CDM"), ((KID,), "server vault")], ids=["server-cdm", "server-vault"]
)
def test_a_server_answer_names_the_server_cdm_or_the_server_vault(vault_kids: tuple, origin: str) -> None:
    keys = resolver(source=MemoryKeySource({KID: KEY}, vault_kids=vault_kids))

    assert prepare(keys, video(widevine())) == [f"{KID.hex}:{KEY}* from {origin}"]


def test_a_server_plugin_answer_names_the_server_plugin(example_plugins: None) -> None:
    drm = CustomDRM("example", data={"ticket": KID.hex})
    keys = resolver(source=MemoryKeySource({KID: KEY}))

    assert prepare(keys, video(drm)) == [f"{KID.hex}:{KEY}* from server {drm.label} plugin"]


def test_an_import_key_names_the_import() -> None:
    source = MemoryKeySource({KID: KEY})
    source.key_arrival = KeyArrival.EXPORT

    assert prepare(resolver(source=source), video(widevine())) == [f"{KID.hex}:{KEY}* from import"]


def test_a_local_vault_key_over_the_server_cdm_keeps_the_vault_name() -> None:
    vault = MemoryVault({KID: KEY}, name="local")
    source = MemoryKeySource({KID: SERVER_KEY})

    assert prepare(resolver(vaults_of(vault), source=source), video(widevine())) == [f"{KID.hex}:{KEY}* from {vault}"]
    assert source.asked == []


def test_a_server_vault_offer_never_names_the_server_vault() -> None:
    source = MemoryKeySource({})
    source.server_vault = ServerVault(cast(Any, None))
    keys = resolver(source=source)
    keys.vaults.offer(KID, KEY, source.server_vault)

    assert prepare(keys, video(widevine())) == [f"{KID.hex}:{KEY}* from server vault"]


@pytest.mark.parametrize(
    ("vault_kids", "origin"), [((), "server CDM"), ((KID,), "server vault")], ids=["server-cdm", "server-vault"]
)
def test_a_batch_key_names_the_server_cdm_or_the_server_vault(vault_kids: tuple, origin: str) -> None:
    track = video(widevine())
    batch = KeyBatch({"vid": HeldKeys({KID: KEY}, frozenset(vault_kids), kids=(KID,))})
    keys = resolver(source=MemoryKeySource(batch=batch))
    keys.take_server_keys(cast(Any, one_title(track)))

    assert prepare(keys, track) == [f"{KID.hex}:{KEY}* from {origin}"]


@pytest.mark.parametrize(
    ("server_key", "vault_kids"),
    [(SERVER_KEY, ()), (KEY, ()), (KEY, (KID,))],
    ids=["replaced", "same-key-server-cdm", "same-key-server-vault"],
)
def test_a_batch_key_a_local_vault_holds_names_the_vault(server_key: str, vault_kids: tuple) -> None:
    vault = MemoryVault({KID: KEY}, name="local")
    track = video(widevine())
    batch = KeyBatch({"vid": HeldKeys({KID: server_key}, frozenset(vault_kids), kids=(KID,))})
    keys = resolver(vaults_of(vault), source=MemoryKeySource(batch=batch))
    keys.take_server_keys(cast(Any, one_title(track)))

    assert prepare(keys, track) == [f"{KID.hex}:{KEY}* from {vault}"]


OTHER = UUID("2240" + "0" * 28)


def test_a_server_answer_that_replaces_a_vault_key_shows_only_the_key_in_use() -> None:
    vault = MemoryVault({OTHER: "11" * 16}, name="local")
    source = MemoryKeySource({KID: KEY, OTHER: SERVER_KEY})
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID, OTHER]))

    assert prepare(resolver(vaults_of(vault), source=source), video(drm)) == [
        f"{KID.hex}:{KEY}* from server CDM",
        f"{OTHER.hex}:{SERVER_KEY} from server CDM",
    ]


def test_a_cache_key_keeps_its_origin_when_the_server_hands_the_track_back(licence: None) -> None:
    keys = resolver(source=MemoryKeySource(None))
    ContentKeyResolver.LICENSE_KEY_CACHE[OTHER] = SERVER_KEY
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID, OTHER]))

    assert prepare(keys, video(drm)) == [f"{OTHER.hex}:{SERVER_KEY} from cache", f"{KID.hex}:{KEY}* from CDM"]


def test_an_import_key_already_on_the_drm_names_the_import() -> None:
    source = MemoryKeySource({})
    source.key_arrival = KeyArrival.EXPORT
    drm = widevine()
    drm.content_keys[KID] = KEY
    track = video(drm)
    keys = resolver(source=source)
    keys.take_server_keys(cast(Any, one_title(track)))

    assert prepare(keys, track) == [f"{KID.hex}:{KEY}* from import"]


def test_a_server_drm_label_with_markup_prints_as_text() -> None:
    track = video(widevine())
    batch = KeyBatch({"vid": HeldKeys({KID: KEY}, system="EXAMPLE[/x]", kids=(KID,))})
    keys = resolver(source=MemoryKeySource(batch=batch))
    keys.take_server_keys(cast(Any, one_title(track)))
    table = key_table()
    keys.licence_for(track, one_title(track), table)(track.drm[0], track_kid=KID)
    out = Console(file=io.StringIO(), width=200)

    out.print(table)

    assert f"{KID.hex}:{KEY}* from server EXAMPLE[/x] plugin" in out.file.getvalue()


DESCRIPTORS = pytest.mark.parametrize("descriptor", list(Track.Descriptor), ids=lambda d: d.name.lower())


def license_plugin(keys: ContentKeyResolver, drm: CustomDRM, descriptor: Track.Descriptor, tmp_path: Any) -> list[str]:
    """The key tree lines after the licence step of a track of ``descriptor`` whose DRM is ``drm``."""
    track = video(drm)
    track.descriptor = descriptor
    title = cast(Any, one_title(track))
    if keys.source is not None:
        keys.take_server_keys(title)
    table = key_table()
    license_drm(track, drm, make_ctx(tmp_path, license_widevine=keys.licence_for(track, title, table)), KID)
    keys.wait_vault_writes()
    return key_lines(table)


@DESCRIPTORS
def test_the_licence_step_shows_the_keys_of_a_local_plugin_drm(
    example_plugins: None, tmp_path: Any, descriptor: Track.Descriptor
) -> None:
    from tests.drm_plugins import ExampleDevice

    device = tmp_path / "EXAMPLE_DEVICE.exd"
    device.write_bytes(bytes.fromhex(KEY))
    drm = CustomDRM("example", data={"ticket": KID.hex})
    keys = resolver(cdm_for=lambda system, quality=None: ExampleDevice(device))

    assert license_plugin(keys, drm, descriptor, tmp_path) == [f"{KID.hex}:{KEY}* from {drm.label} plugin"]


@DESCRIPTORS
@pytest.mark.parametrize(
    ("arrival", "origin"),
    [(KeyArrival.SERVER, "server CLAIMED plugin"), (KeyArrival.EXPORT, "import")],
    ids=["server", "import"],
)
def test_the_licence_step_shows_the_batch_keys_of_a_plugin_drm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, descriptor: Track.Descriptor, arrival: KeyArrival, origin: str
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    source = MemoryKeySource(batch=KeyBatch({"vid": HeldKeys({KID: KEY}, kids=(KID,))}))
    source.key_arrival = arrival

    lines = license_plugin(resolver(source=source), CustomDRM(CLAIMED.id, kids=[KID]), descriptor, tmp_path)

    assert lines == [f"{KID.hex}:{KEY}* from {origin}"]
