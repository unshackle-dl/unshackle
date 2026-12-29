"""A plugin DRM with a clear cipher: the plugin licenses it through the service, core decrypts it as a ClearKeyCTR,
and a remote client or an import gets that ClearKeyCTR with no plugin."""

from __future__ import annotations

import dataclasses
import json
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from Cryptodome.Cipher import AES

from tests.core.key_resolver import install_batch, key_table, resolver
from tests.core.test_export import import_ctx, make_title, make_writer, written
from tests.remote.sessions import session_entry, stub_validated_session
from unshackle.core import plugins
from unshackle.core.api import handlers, server_keys
from unshackle.core.api.errors import APIError, APIErrorCode
from unshackle.core.drm import ClearKeyCTR, CustomDRM, key_resolution
from unshackle.core.import_service import ImportService
from unshackle.core.plugins import DrmPlugin
from unshackle.core.remote_protocol import LicensingMode, Licensor, coded
from unshackle.core.tracks import Audio, Tracks
from unshackle.core.wire import drm_to_dict, reconstruct_drm, serialize_drm

KEY = bytes.fromhex("00112233445566778899aabbccddeeff")
IV = bytes.fromhex("72e067fbddcbcf77ebe8bc643f630d93")
MAGIC = b"OggS"


def licence(drm: CustomDRM, carry: Any) -> None:
    """The service answers the challenge with the content key, which the plugin keeps in its own data."""
    drm.data["key"] = carry(b"challenge")


def clear_cipher(drm: CustomDRM) -> ClearKeyCTR:
    return ClearKeyCTR(None, drm.data["iv"], MAGIC, key=drm.data.get("key"))


CLEAR = DrmPlugin(
    id="example",
    label="EXAMPLE",
    licensing="service",
    media="own",
    mode="track",
    licence=licence,
    clear_cipher=clear_cipher,
    wire_data=("iv",),
)


class Service(SimpleNamespace):
    """A service whose plugin callback records each challenge and returns the content key."""

    def __init__(self) -> None:
        super().__init__(asked=[], session=None, fairplay_bridge=lambda: None)

    def get_example_license(self, challenge: bytes, title: Any, track: Any) -> str:
        self.asked.append(challenge)
        return KEY.hex()


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(plugins, "PLUGINS", {CLEAR.id: CLEAR})
    yield


def clear_drm() -> CustomDRM:
    return CustomDRM(CLEAR.id, data={"iv": IV.hex()})


def audio(drm: Any) -> Audio:
    return Audio(id_="a1", url="https://example.test/a1.ogg", language="en", codec=Audio.Codec.OGG, drm=[drm])


def test_a_local_run_licenses_through_the_service_once_and_decrypts_with_core(
    loaded: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(key_resolution.binaries, "FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(key_resolution.verify, "kid_windows", lambda path: pytest.fail("mapped the KIDs of a CTR file"))
    drm, service, exported = clear_drm(), Service(), []
    track = audio(drm)
    keys = resolver(export=lambda title, track, drm: exported.append(drm_to_dict(drm)))
    keys.service = service
    plain = MAGIC + os.urandom(5000)
    path = tmp_path / "a1.ogg"
    path.write_bytes(AES.new(KEY, AES.MODE_CTR, nonce=b"", initial_value=int.from_bytes(IV, "big")).encrypt(plain))

    for _ in range(2):
        keys._prepare_drm(drm, track, SimpleNamespace(), key_table())
    keys.decrypt_verified(drm, path, track=track)

    assert service.asked == [b"challenge"] and path.read_bytes() == plain
    assert drm.kids == [] and keys.LICENSE_KEY_CACHE == {}
    assert exported[0] == {"system": "ClearKeyCTR", "iv": IV.hex(), "magic": MAGIC.hex(), "skip": 0, "key": KEY.hex()}


def test_a_licence_that_leaves_no_key_stops_the_track(loaded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(CLEAR, licence=lambda drm, carry: None)})
    drm = clear_drm()
    keys = resolver()
    keys.service = Service()

    with pytest.raises(
        CustomDRM.Exceptions.EmptyLicense, match="^The EXAMPLE licence gave no content key for track a1$"
    ):
        keys._prepare_drm(drm, audio(drm), SimpleNamespace(), key_table())


def test_the_peer_form_is_a_keyless_cipher_that_a_client_without_the_plugin_rebuilds(
    loaded: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    drm = clear_drm()
    drm.data["key"] = KEY.hex()

    sent = serialize_drm([drm])
    monkeypatch.setattr(plugins, "PLUGINS", {})
    (rebuilt,) = reconstruct_drm(json.loads(json.dumps(sent)))

    assert sent == [{"type": "clearkeyctr", "iv": IV.hex(), "magic": MAGIC.hex(), "skip": 0}]
    assert isinstance(rebuilt, ClearKeyCTR) and rebuilt.key is None and rebuilt.iv == IV


@pytest.mark.parametrize(
    "plugin", [CLEAR, dataclasses.replace(CLEAR, decrypt=print, clear_cipher=None)], ids=["clear", "own"]
)
def test_only_a_plugin_with_a_clear_cipher_crosses_to_a_client_without_it(loaded: None, plugin: DrmPlugin) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plugins, "PLUGINS", {plugin.id: plugin})
        drm = CustomDRM(plugin.id, data={"iv": IV.hex()})
    tracks = Tracks()
    tracks.add(audio(drm))
    session = SimpleNamespace(client_plugins=[])

    if plugin.clear_cipher:
        handlers.refuse_missing_plugins(session, tracks)
        assert drm.served_only
    else:
        with pytest.raises(APIError, match="needs the DRM plugin 'example'"):
            handlers.refuse_missing_plugins(session, tracks)
        assert not drm.served_only and drm.keys_only() is drm


def test_an_import_without_the_plugin_decrypts_with_the_exported_key(
    loaded: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    writer = make_writer(tmp_path)
    title = make_title()
    drm = clear_drm()
    drm.data["key"] = KEY.hex()
    track = title.tracks.audio[0]
    track.drm = [drm]
    writer.record(title, title.tracks.videos[0])
    writer.record(title, track, drm)
    monkeypatch.setattr(plugins, "PLUGINS", {})

    svc = ImportService(import_ctx(), "EXAMPLE", "movie-1", str(written(writer)))
    (movie,) = svc.get_titles()
    movie.tracks = svc.get_tracks(movie)
    install_batch(svc, movie)

    (cipher,) = movie.tracks.audio[0].drm
    assert isinstance(cipher, ClearKeyCTR) and cipher.key == KEY and cipher.iv == IV
    assert not movie.tracks.videos[0].drm


def test_an_export_of_a_cipher_a_remote_client_keyed_holds_its_content_key(
    loaded: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    writer = make_writer(tmp_path)
    title = make_title()
    track = title.tracks.audio[0]
    track.drm = [ClearKeyCTR(None, IV, MAGIC)]
    source = SimpleNamespace(license_file=lambda track: KEY.hex())
    resolver(source=source, export=writer.record)._prepare_drm(track.drm[0], track, title, key_table())
    writer.record(title, title.tracks.videos[0])
    writer.record(title, track)
    caplog.set_level("INFO")
    writer.log_summary()
    monkeypatch.setattr(plugins, "PLUGINS", {})

    svc = ImportService(import_ctx(), "EXAMPLE", "movie-1", str(written(writer)))
    (movie,) = svc.get_titles()
    movie.tracks = svc.get_tracks(movie)

    (cipher,) = movie.tracks.audio[0].drm
    assert isinstance(cipher, ClearKeyCTR) and cipher.key == KEY
    assert "1 key" in caplog.text and "keep it private" in caplog.text


async def licence_answer(
    monkeypatch: pytest.MonkeyPatch, service: Service, track: Any, request: dict, licensing: LicensingMode | None = None
) -> dict:
    session = session_entry(
        service_tag="EXAMPLE",
        service_instance=service,
        tracks={"a1": track},
        licensing=licensing or LicensingMode(Licensor.SERVER_CDM),
    )
    stub_validated_session(monkeypatch, session)
    monkeypatch.setattr(server_keys, "find_title_for_track", lambda tid, session: SimpleNamespace())
    monkeypatch.setattr(handlers, "ensure_track_drm", lambda *a, **k: None)
    resp = await handlers.session_license_handler(request, "sess", None)
    return json.loads(resp.body)


BATCH = {"mode": "server_cdm", "track_ids": ["a1"], "drm_type": "widevine"}
ONE = {"mode": "server_cdm", "track_id": "a1", "drm_type": "clearkeyctr"}


async def test_the_server_licenses_through_the_service_once_and_answers_a_file_key(
    loaded: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, track = Service(), audio(clear_drm())

    batch = await licence_answer(monkeypatch, service, track, BATCH)
    one = await licence_answer(monkeypatch, service, track, ONE)

    assert batch == {"keys": {}, "file_keys": {"a1": KEY.hex()}} and one == {"file_keys": {"a1": KEY.hex()}}
    assert service.asked == [b"challenge"]


async def test_a_failed_service_licence_fails_the_track_in_the_batch_without_a_second_request(
    loaded: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, track = Service(), audio(clear_drm())

    def refuse(challenge: bytes, title: Any, track: Any) -> str:
        service.asked.append(challenge)
        raise ValueError("no entitlement")

    service.get_example_license = refuse

    batch = await licence_answer(monkeypatch, service, track, BATCH)

    assert batch == {"keys": {}, "failed_tracks": {"a1": "Failed to license track audio en (a1): no entitlement"}}
    assert service.asked == [b"challenge"]


def raised_from(cause: Exception) -> Exception:
    error = RuntimeError("The licence request failed")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (CustomDRM.Exceptions.EmptyLicense("The EXAMPLE licence holds no content key"), APIErrorCode.DRM_ERROR),
        (coded(RuntimeError("The licence server answered 429"), APIErrorCode.RATE_LIMITED), APIErrorCode.RATE_LIMITED),
        (raised_from(CustomDRM.Exceptions.EmptyLicense("no key")), APIErrorCode.DRM_ERROR),
        (ValueError("no entitlement"), APIErrorCode.SERVICE_ERROR),
        (RuntimeError("The licence server answered 429"), APIErrorCode.SERVICE_ERROR),
    ],
    ids=["coded_class", "coded_instance", "coded_cause", "uncoded", "uncoded_429"],
)
async def test_a_failed_file_key_licence_keeps_the_code_its_error_names(
    loaded: None, monkeypatch: pytest.MonkeyPatch, error: Exception, code: APIErrorCode
) -> None:
    service, track = Service(), audio(clear_drm())

    def refuse(challenge: bytes, title: Any, track: Any) -> str:
        raise error

    service.get_example_license = refuse

    with pytest.raises(APIError) as refused:
        await licence_answer(monkeypatch, service, track, ONE)

    assert refused.value.error_code == code and refused.value.message == str(error)
    assert refused.value.retryable is (code == APIErrorCode.RATE_LIMITED) and refused.value.__cause__ is None


async def test_the_licence_cap_refuses_a_clear_cipher_above_it(loaded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from unshackle.core.tracks import Video

    service = Service()
    track = Video(id_="a1", url="https://example.test/v.mp4", language="en", height=1080, width=1920)
    track.drm = [clear_drm()]
    capped = LicensingMode(Licensor.SERVER_CDM, max_height=720)

    batch = await licence_answer(monkeypatch, service, track, BATCH, capped)
    with pytest.raises(APIError) as refused:
        await licence_answer(monkeypatch, service, track, ONE, capped)

    assert batch == {"keys": {}} and service.asked == [] and refused.value.error_code == "SERVER_CDM_CAPPED"


@pytest.mark.parametrize(
    "licensing",
    [LicensingMode(Licensor.CLIENT_DEVICE, server_vault=True), LicensingMode(Licensor.LENT_DEVICE, server_vault=True)],
    ids=["vault_only", "server_device"],
)
async def test_a_session_without_live_licences_licenses_no_clear_cipher(
    loaded: None, monkeypatch: pytest.MonkeyPatch, licensing: LicensingMode
) -> None:
    service, track = Service(), audio(clear_drm())

    batch = await licence_answer(monkeypatch, service, track, BATCH, licensing)
    with pytest.raises(APIError) as refused:
        await licence_answer(monkeypatch, service, track, ONE, licensing)

    assert batch == {"keys": {}} and service.asked == []
    assert refused.value.error_code in ("FORBIDDEN", "SERVER_CDM_CAPPED")


@pytest.mark.parametrize(
    "changes",
    [
        {"licensing": "local"},
        {"media": "cenc"},
        {"mode": "segment"},
        {"decrypt": print},
        {"clear_cipher": None},
    ],
    ids=["local", "cenc", "segment", "both", "neither"],
)
def test_a_plugin_refuses_a_clear_cipher_it_cannot_use(changes: dict) -> None:
    with pytest.raises(ValueError, match="^DRM plugin 'example' "):
        dataclasses.replace(CLEAR, **changes)
