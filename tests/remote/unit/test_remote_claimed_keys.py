"""A key tag that a DRM plugin licenses through the service, over --remote: only the server licenses it.

The server licenses the claimed tag with the callback of its service, after its vaults and under the Licence cap. The
client gets the content keys and Key IDs only, on a keys-only DRM that needs no plugin, and decrypts with the shared
decrypter. The DRM type of the plugin shows in each reply, the key tree and the export.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import click
import pytest
import requests

from tests.core.key_resolver import BrokenVault, MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import (  # noqa: F401
    CHALLENGES,
    CLAIMED,
    CLAIMED_KEY,
    DECRYPTED,
    INITS,
    KEY,
    NONE_WITH_FORMAT,
    PLAIN,
    STAND_INS,
    WRONG,
    ZERO_INIT,
    certified,
    claimed,
    no_ffprobe,
    playlist,
    serve_two_tags,
    server,
    zero_ffprobe,
)
from tests.core.test_hls_service_drm_keys import CLEAR_INIT, KID, OTHER_KID, ZERO_KID
from tests.core.test_rolling_merge_hls_ism import base, make_ctx
from tests.drm_plugins import xor
from tests.remote.key_source import MemoryKeySource, one_title, remote_keys
from tests.remote.sessions import session_entry, stub_validated_session
from unshackle.core import plugins
from unshackle.core.api import handlers, server_keys
from unshackle.core.api.errors import APIError
from unshackle.core.drm import CustomDRM, decrypters, key_resolution, verify
from unshackle.core.drm.custom import PEER_KEYS
from unshackle.core.manifests import HLS
from unshackle.core.remote_protocol import APIErrorCode, LicenseReply, LicensingMode, Licensor
from unshackle.core.remote_service import key_batch
from unshackle.core.title_source import KeyArrival
from unshackle.core.tracks import Tracks, Video
from unshackle.core.tracks.track import Track
from unshackle.core.wire import build_tracks, drm_from_dict, reconstruct_drm, serialize_drm, serialize_video_track
from unshackle.vaults.SQLite import SQLite

pytestmark = pytest.mark.unit

SHOWN = dataclasses.replace(CLAIMED, drm_type="FairPlay")
BATCH = {"mode": "server_cdm", "drm_type": "widevine", "track_ids": ["vid"]}


@pytest.fixture
def shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: SHOWN})


@pytest.fixture
def shared_decrypter(monkeypatch: pytest.MonkeyPatch) -> list:
    """The shared CENC decrypter, which XORs the whole file with the one content key it gets; the list holds its calls."""
    calls: list = []

    def decrypt_cenc(drm: Any, path: Path, drm_type: str) -> None:
        calls.append((dict(drm.content_keys), drm_type))
        [key] = drm.content_keys.values()
        path.write_bytes(xor(path.read_bytes(), bytes.fromhex(key)))

    monkeypatch.setattr(decrypters, "decrypt_cenc", decrypt_cenc)
    return calls


def service_of(calls: list, answer: bytes = bytes.fromhex(KEY)) -> Any:
    """The service on the server: it carries the CLAIMED challenge and answers with the content key."""
    return SimpleNamespace(
        fairplay_bridge=lambda: None,
        session=requests.Session(),
        ctx=SimpleNamespace(obj=SimpleNamespace(cdm_for=None)),
        get_claimed_license=lambda **kw: calls.append(kw) or answer,
    )


def hls_video(srv: Any) -> Video:
    return Video(id_="vid", url=f"{base(srv)}v.m3u8", language="en", descriptor=Track.Descriptor.HLS, height=2160)


@contextmanager
def plugin_folder(loaded: dict) -> Iterator[None]:
    """Run a block with the plugins of ``loaded``: the server holds the plugin, the client may not."""
    before = plugins.PLUGINS
    plugins.PLUGINS = loaded
    try:
        yield
    finally:
        plugins.PLUGINS = before


def download(track: Video, keys: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> bytes:
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = keys.licence_for(track, one_title(track), key_table())
    try:
        HLS.download_track(track, ctx)
    finally:
        keys.wait_vault_writes()
    return track.path.read_bytes()


@pytest.mark.parametrize("init", [INITS["a.mp4"], ZERO_INIT], ids=["tenc", "pssh"])
def test_the_server_licenses_a_claimed_track_and_a_client_without_the_plugin_decrypts_it(
    server: Any,  # noqa: F811
    shown: None,
    shared_decrypter: list,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    init: bytes,
) -> None:
    """The tenc Key ID of the init segment is real, or all zeros with the Key ID in the pssh boxes."""
    server.routes["/a.mp4"] = init
    decrypted = xor(init, bytes.fromhex(KEY)) + b"".join(PLAIN)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == decrypted)
    calls: list = []
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)})

    reply = cast(LicenseReply, json.loads(handlers.license_response(BATCH, entry, "sess", None).text))

    assert reply["keys"] == {"vid": {KID.hex: KEY}} and reply["drm_types"] == {"vid": "FairPlay"}
    assert "drm_type" not in reply
    assert [call["challenge"] for call in calls] == [b"challenge claimed://asset-1"]

    monkeypatch.setattr(plugins, "PLUGINS", {})
    track = hls_video(server)
    title = one_title(track)
    vault = MemoryVault()
    keys = resolver(vaults_of(vault))
    keys.source = source = MemoryKeySource(batch=key_batch(reply, title.tracks, str, "widevine"))
    keys.take_server_keys(title)  # type: ignore[arg-type]

    [drm] = track.drm
    assert isinstance(drm, CustomDRM) and drm.label == "FairPlay" and drm.content_keys == {KID: KEY}
    assert download(track, keys, tmp_path, monkeypatch) == decrypted
    assert shared_decrypter == [({KID: KEY}, "FairPlay")] and source.asked == []
    assert vault.added == {KID: KEY}


def test_a_client_without_the_plugin_whose_run_drops_the_first_init_segment_downloads_with_the_keys_of_the_server(
    server: Any,  # noqa: F811
    shown: None,
    shared_decrypter: list,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    zero_ffprobe: None,  # noqa: F811
) -> None:
    """A lead under its own init segment names another Key ID, and the service drops it on the server and on the
    client."""

    def dropped(segment: Any) -> bool:
        return segment.uri == "0.m4s"

    server.routes.update({"/a.mp4": INITS["b.mp4"], "/b.mp4": ZERO_INIT})
    server.routes["/v.m3u8"] = playlist(("a.mp4", CLAIMED_KEY), ("b.mp4", CLAIMED_KEY)).encode()
    server_track = hls_video(server)
    server_track.OnSegmentFilter = dropped
    calls: list = []
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": server_track})

    reply = cast(LicenseReply, json.loads(handlers.license_response(BATCH, entry, "sess", None).text))

    assert reply["keys"] == {"vid": {KID.hex: KEY}} and reply["drm_types"] == {"vid": "FairPlay"}

    monkeypatch.setattr(plugins, "PLUGINS", {})
    track = hls_video(server)
    track.OnSegmentFilter = dropped
    title = one_title(track)
    keys = resolver(vaults_of(MemoryVault()))
    keys.source = source = MemoryKeySource(batch=key_batch(reply, title.tracks, str, "widevine"))
    keys.take_server_keys(title)  # type: ignore[arg-type]
    decrypted = xor(ZERO_INIT, bytes.fromhex(KEY)) + PLAIN[1]

    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == decrypted)
    assert download(track, keys, tmp_path, monkeypatch) == decrypted
    assert shared_decrypter == [({KID: KEY}, "FairPlay")] and source.asked == []


def test_a_claimed_track_whose_init_names_no_key_id_anywhere_is_a_failed_track_on_the_server(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    server.routes.update({"/v.m3u8": playlist(("zero.mp4", CLAIMED_KEY)).encode(), "/zero.mp4": INITS["zero.mp4"]})
    entry = session_entry(service_instance=service_of([]), tracks={"vid": hls_video(server)})

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {}
    assert reply["failed_tracks"] == {"vid": "The init segment of track vid names no Key ID for its CLAIMED key tag"}


def test_a_method_none_tag_with_the_key_format_of_the_plugin_licenses_no_clear_span_on_the_server(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    server.routes.update(
        {
            "/v.m3u8": playlist(("pssh.mp4", CLAIMED_KEY), ("clear.mp4", NONE_WITH_FORMAT)).encode(),
            "/pssh.mp4": INITS["pssh.mp4"],
            "/clear.mp4": CLEAR_INIT,
        }
    )
    entry = session_entry(service_instance=service_of([]), tracks={"vid": hls_video(server)})

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {"vid": {KID.hex: KEY}}


def test_a_service_licensed_plugin_track_crosses_as_a_keys_only_entry_and_licenses_on_the_server(
    server: Any,  # noqa: F811
    shown: None,
    shared_decrypter: list,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    calls: list = []
    server_track = hls_video(server)
    server_track.drm = [CustomDRM(SHOWN.id, kids=[KID], data={"uri": "claimed://asset-1"})]
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": server_track})
    listed = serialize_video_track(server_track, include_url=True)
    handlers.refuse_missing_plugins(entry, SimpleNamespace(videos=[server_track], audio=[]))
    entry.client_plugins = {}

    assert listed["drm"] == [{"type": "cenckeys", "kids": [KID.hex], "label": "FairPlay", "drm_type": "FairPlay"}]

    remote = remote_keys(server_cdm_type="widevine")
    posts: list = []
    remote.client = SimpleNamespace(post=server_post(entry, posts))
    remote.session_id = "sess"
    remote.track_call = lambda call: call("sess")
    remote.server_track_id = str
    monkeypatch.setattr(plugins, "PLUGINS", {})
    [track] = build_tracks({"video": [listed]}).videos
    keys = resolver()
    keys.source = remote

    assert download(track, keys, tmp_path, monkeypatch) == DECRYPTED
    assert posts == [{"drm_type": "cenckeys", "mode": "server_cdm", "kid": KID.hex, "track_id": "vid"}]
    assert remote.server_cdm_type == "widevine" and len(calls) == 1


def server_post(entry: Any, posts: list | None = None, plugin: Any = SHOWN) -> Any:
    """A client ``post`` that answers each licence request with the server's licence route over ``entry``, where
    ``plugin`` is loaded."""

    def post(endpoint: str, payload: dict, expect: Any = ()) -> dict:
        if posts is not None:
            posts.append(payload)
        with plugin_folder({plugin.id: plugin}):
            return json.loads(handlers.license_response(payload, entry, "sess", None).text)

    return post


def client_batch(entry: Any, track: Video) -> None:
    """Run the batch licence of a client without the plugin against ``entry`` on the server."""
    remote = remote_keys(server_cdm_type="widevine", local_cdm=object())
    remote.client = SimpleNamespace(post=server_post(entry))
    remote.session_call = lambda call: call("sess")
    remote.server_track_id = str
    remote.log = logging.getLogger("test")
    with plugin_folder({}):
        remote.batch_keys(one_title(track))


def test_a_claimed_track_above_the_cap_stops_on_the_client_with_one_line_and_no_service_call(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    calls: list = []
    entry = session_entry(
        service_instance=service_of(calls),
        tracks={"vid": hls_video(server)},
        licensing=LicensingMode(Licensor.SERVER_CDM, max_height=1080),
    )

    with pytest.raises(click.ClickException, match="only the server licenses the FairPlay DRM of") as e:
        client_batch(entry, hls_video(server))

    assert getattr(e.value, "error_code", None) is APIErrorCode.DRM_ERROR and calls == []


def test_a_claimed_track_with_no_real_init_key_id_stops_on_the_client_with_one_coded_line(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    calls: list = []
    server.routes.update({"/v.m3u8": playlist(("zero.mp4", CLAIMED_KEY)).encode(), "/zero.mp4": INITS["zero.mp4"]})
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)})

    with pytest.raises(
        click.ClickException, match="^The init segment of track vid names no Key ID for its CLAIMED key tag$"
    ) as e:
        client_batch(entry, hls_video(server))

    assert getattr(e.value, "error_code", None) is APIErrorCode.DRM_ERROR and calls == []


def two_tag_service(server: Any, second_init: str) -> tuple[Any, list]:  # noqa: F811
    """A playlist of two claimed tags, the second over ``second_init``, and a service that gives each tag its own key."""
    other_tag = CLAIMED_KEY.replace("asset-1", "asset-2")
    server.routes.update(
        {
            "/v.m3u8": playlist(("a.mp4", CLAIMED_KEY), (second_init, other_tag), ("a.mp4", CLAIMED_KEY)).encode(),
            "/b.mp4": INITS["b.mp4"],
        }
    )
    answers = {b"challenge claimed://asset-1": KEY, b"challenge claimed://asset-2": WRONG}
    calls: list = []
    service = service_of(calls)
    service.get_claimed_license = lambda **kw: calls.append(kw["challenge"]) or bytes.fromhex(answers[kw["challenge"]])
    return session_entry(service_instance=service, tracks={"vid": hls_video(server)}), calls


def test_the_server_licenses_each_pair_of_claimed_tag_and_init_key_id_and_the_client_gets_each_key(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    entry, calls = two_tag_service(server, "b.mp4")

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {"vid": {KID.hex: KEY, OTHER_KID.hex: WRONG}}
    assert calls == [b"challenge claimed://asset-1", b"challenge claimed://asset-2"]
    track = hls_video(server)
    title = one_title(track)
    with plugin_folder({}):
        resolver().install_keys(key_batch(reply, title.tracks, str, "widevine"), title)  # type: ignore[arg-type]
    [drm] = track.drm
    assert isinstance(drm, CustomDRM) and drm.content_keys == {KID: KEY, OTHER_KID: WRONG}


def test_two_claimed_tags_that_give_one_init_key_id_two_keys_stop_the_track_with_one_line(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    entry, _ = two_tag_service(server, "a.mp4")

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    [failure] = reply["failed_tracks"].values()
    assert reply["keys"] == {} and failure.endswith(f"(vid): The FairPlay key tags give two keys for KID {KID.hex}")


@pytest.mark.parametrize("wire", [False, True], ids=["no-drm", "drm-of-the-track-list"])
def test_the_server_licenses_each_tag_over_a_placeholder_init_and_the_client_gets_two_keys_only_stand_ins(
    server: Any,  # noqa: F811
    shown: None,
    shared_decrypter: list,
    server_vaults: tuple[SQLite, MemoryVault],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    wire: bool,
) -> None:
    """One init segment with a placeholder Key ID and two claimed tags: each content key crosses under the stand-in Key ID
    of its tag, and the client without the plugin decrypts each span with the key of its own tag, also when its track
    holds the DRM that the track list sent."""
    served = (KEY, WRONG)
    calls: list = []
    answers = dict(zip(CHALLENGES, served, strict=True))
    service = service_of(calls)
    service.get_claimed_license = lambda **kw: calls.append(kw["challenge"]) or bytes.fromhex(answers[kw["challenge"]])
    serve_two_tags(server, served)
    entry = session_entry(service_instance=service, tracks={"vid": hls_video(server)})

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    stand_ins = STAND_INS
    assert reply["keys"] == {"vid": dict(zip((kid.hex for kid in stand_ins), served, strict=True))}
    assert reply["key_ivs"] == {"vid": dict.fromkeys((kid.hex for kid in stand_ins), None)}
    assert calls == [b"challenge claimed://asset-1", b"challenge claimed://asset-2"]

    monkeypatch.setattr(plugins, "PLUGINS", {})
    track = hls_video(server)
    if wire:
        track.drm = reconstruct_drm(serialize_drm(entry.tracks["vid"].drm))
    title = one_title(track)
    keys = resolver(vaults_of(vault := MemoryVault()))
    keys.source = source = MemoryKeySource(batch=key_batch(reply, title.tracks, str, "widevine"))
    keys.take_server_keys(title)  # type: ignore[arg-type]

    assert [(held.kids[0].hex, held.key, held.vaulted, held.plugin) for held in track.drm[-2:]] == [
        (stand_in.hex, key, False, PEER_KEYS) for stand_in, key in zip(stand_ins, served, strict=True)
    ]
    assert [held.key for held in track.drm] == [None] * wire + list(served)
    plain = [xor(INITS["zero.mp4"], bytes.fromhex(key)) + PLAIN[i] for i, key in enumerate(served)]
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() in plain)

    assert download(track, keys, tmp_path, monkeypatch) == b"".join(plain)
    assert shared_decrypter == [({stand_in: key}, "FairPlay") for stand_in, key in zip(stand_ins, served, strict=True)]
    assert source.asked == [] and entry.served_keys == {} and server_vaults[1].pushes == []
    assert vault.asked == [] and vault.added == {} and vault.told == []
    assert not set(stand_ins) & set(keys.LICENSE_KEY_CACHE)


def test_a_server_vault_answers_a_claimed_track_before_the_service(
    server: Any,  # noqa: F811
    shown: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list = []
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)})
    vault = MemoryVault({KID: KEY})
    monkeypatch.setattr(handlers.server_keys, "load_server_vaults", lambda name: vaults_of(vault))

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {"vid": {KID.hex: KEY}} and reply["vault_keys"] == [KID.hex] and calls == []
    assert vault.pushes == []


SINGLE = {"mode": "server_cdm", "drm_type": "cenckeys", "track_id": "vid"}


def licensed_session(server: Any, calls: list, request: dict = BATCH) -> tuple[Any, dict]:  # noqa: F811
    """A new remote session and its reply to one licence ``request``; ``calls`` counts the licences of the service."""
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)})
    return entry, json.loads(handlers.license_response(request, entry, "sess", None).text)


@pytest.mark.parametrize(
    ("request_body", "keys"), [(BATCH, {"vid": {KID.hex: KEY}}), (SINGLE, {KID.hex: KEY})], ids=["batch", "single"]
)
def test_a_second_session_takes_the_content_key_of_the_first_licence_from_the_server_vault(
    server: Any,  # noqa: F811
    shown: None,
    server_vaults: tuple[SQLite, MemoryVault],
    request_body: dict,
    keys: dict,
) -> None:
    local, remote = server_vaults
    calls: list = []

    first, licensed = licensed_session(server, calls, request_body)

    assert licensed["keys"] == keys and not licensed.get("vault_keys") and len(calls) == 1
    assert first.served_keys == {KID.hex: (KEY, "cdm")}
    assert local.get_key(KID, "SimpleNamespace") == KEY and remote.pushes == [{KID: KEY}]

    _, held = licensed_session(server, calls, request_body)

    assert held["keys"] == keys and held["vault_keys"] == [KID.hex] and len(calls) == 1


async def test_a_plugin_key_that_a_client_proved_wrong_stays_flagged_and_goes_to_no_vault_again(
    server: Any,  # noqa: F811
    shown: None,
    server_vaults: tuple[SQLite, MemoryVault],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plugin returns the flagged pair in each later licence. Only a CDM licence of that pair removes the flag."""
    local, remote = server_vaults
    calls: list = []
    licensed_session(server, calls)
    second, _ = licensed_session(server, calls)
    stub_validated_session(monkeypatch, second)
    resp = await handlers.session_bad_key_handler({"kid": KID.hex, "key": KEY}, "sess")
    assert json.loads(resp.text) == {"flagged": True} and len(calls) == 1

    for licences in (2, 3):
        _, reply = licensed_session(server, calls)
        assert reply["keys"] == {"vid": {KID.hex: KEY}} and not reply.get("vault_keys") and len(calls) == licences
        assert local.is_bad_key(KID, KEY) and local.get_key(KID, "SimpleNamespace") is None
        assert remote.pushes == [{KID: KEY}]

    server_keys.cache_to_vaults({KID.hex: KEY}, "SimpleNamespace")
    assert local.get_key(KID, "SimpleNamespace") == KEY and not local.is_bad_key(KID, KEY)


def test_two_content_keys_for_one_key_id_reach_no_vault_so_the_next_session_stops_too(
    server: Any,  # noqa: F811
    shown: None,
    server_vaults: tuple[SQLite, MemoryVault],
) -> None:
    for _ in range(2):
        entry, calls = two_tag_service(server, "a.mp4")
        reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)
        assert list(reply["failed_tracks"]) == ["vid"] and len(calls) == 2
    assert server_vaults[1].pushes == []


THIRD_KID = UUID(int=3)


@pytest.mark.parametrize(
    ("licences", "stop", "stored"),
    [
        pytest.param(
            [{KID: KEY, OTHER_KID: KEY, THIRD_KID: KEY}, {KID: WRONG, OTHER_KID: WRONG}],
            APIError,
            {THIRD_KID: KEY},
            id="two-keys-for-each-of-two-kids",
        ),
        pytest.param([{KID: KEY}, {OTHER_KID: ""}], APIError, {KID: KEY}, id="a-later-licence-has-no-key"),
        pytest.param([{KID: KEY}, {OTHER_KID: None}], SystemExit, {KID: KEY}, id="a-later-licence-exits"),
        pytest.param([{KID: KEY}, {KID: None}], SystemExit, {}, id="a-later-licence-of-the-same-kid-exits"),
        pytest.param([{KID: KEY, ZERO_KID: KEY, OTHER_KID: "00" * 16}], None, {KID: KEY}, id="placeholder-and-null"),
    ],
)
def test_the_server_stores_only_the_usable_content_keys_of_the_licences_of_a_track(
    monkeypatch: pytest.MonkeyPatch,
    server_vaults: tuple[SQLite, MemoryVault],
    licences: list,
    stop: type[BaseException] | None,
    stored: dict,
) -> None:
    """Each item of ``licences`` is the answer for one DRM, which names its first KID; None is a service that exits."""

    def licence(drm: CustomDRM, carry: Any) -> None:
        if None in drm.data["keys"].values():
            raise SystemExit(1)
        drm.content_keys.update(drm.data["keys"])

    monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: dataclasses.replace(SHOWN, licence=licence)})
    drms = [CustomDRM(SHOWN.id, kids=[next(iter(keys))], data={"keys": keys}) for keys in licences]
    entry = session_entry(service_instance=service_of([]))

    with pytest.raises(stop) if stop else nullcontext():
        server_keys.plugin_keys(entry, SimpleNamespace(id="vid", height=2160, drm=drms), {}, title="Title")

    assert server_vaults[1].added == stored
    assert dict(server_vaults[0].get_keys("SimpleNamespace")) == {kid.hex: key for kid, key in stored.items()}


@pytest.mark.parametrize("request_body", [BATCH, SINGLE], ids=["batch", "single"])
def test_a_vault_that_is_down_costs_one_failed_lookup_and_not_the_licence_reply(
    server: Any,  # noqa: F811
    shown: None,
    monkeypatch: pytest.MonkeyPatch,
    request_body: dict,
) -> None:
    up, down = MemoryVault(), BrokenVault(ConnectionError("EXAMPLE vault down"), local=False, name="down")
    monkeypatch.setattr(server_keys, "load_server_vaults", lambda name: vaults_of(up, down))

    _, reply = licensed_session(server, [], request_body)

    assert KEY in json.dumps(reply["keys"]) and up.pushes == [{KID: KEY}] and down.pushes == []


def test_a_second_track_of_the_session_that_licensed_a_key_gets_it_as_a_licence_key(
    server: Any,  # noqa: F811
    shown: None,
    server_vaults: tuple[SQLite, MemoryVault],
) -> None:
    """The vault answers the second track, but the key stays a licence key of this session, so no report flags it."""
    calls: list = []
    second = hls_video(server)
    second.id = "vid2"
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server), "vid2": second})

    reply = json.loads(handlers.license_response({**BATCH, "track_ids": ["vid", "vid2"]}, entry, "sess", None).text)

    assert reply["keys"] == {"vid": {KID.hex: KEY}, "vid2": {KID.hex: KEY}} and len(calls) == 1
    assert not reply.get("vault_keys") and entry.served_keys == {KID.hex: (KEY, "cdm")}


def test_the_server_gives_the_plugin_the_service_certificate(
    server: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    got: list = []
    monkeypatch.setattr(plugins, "PLUGINS", {SHOWN.id: certified(SHOWN, got)})
    calls: list = []
    service = service_of(calls)
    service.get_claimed_service_certificate = lambda **kw: calls.append(kw) or b"service certificate"
    entry = session_entry(service_instance=service, tracks={"vid": hls_video(server)})

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {"vid": {KID.hex: KEY}} and got == [b"service certificate"]
    assert [sorted(call) for call in calls] == [["title", "track"], ["challenge", "title", "track"]]


def test_a_service_without_the_callback_leaves_a_claimed_track_clear_on_the_server(
    server: Any,  # noqa: F811
    shown: None,
) -> None:
    service = service_of([])
    del service.get_claimed_license
    entry = session_entry(service_instance=service, tracks={"vid": hls_video(server)})

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {} and reply["clear_tracks"] == ["vid"]


def test_the_export_names_the_drm_type_and_an_import_without_the_plugin_rebuilds_a_keys_only_drm(shown: None) -> None:
    exported = CustomDRM(SHOWN.id, kids=[KID], data={"uri": "claimed://asset-1"}).to_dict()

    assert exported == {"system": "FairPlay", "kids": [KID.hex], "label": "FairPlay", "drm_type": "FairPlay"}
    with plugin_folder({}):
        rebuilt = drm_from_dict({**exported, "content_keys": {KID.hex: KEY}})
    assert isinstance(rebuilt, CustomDRM) and rebuilt.label == "FairPlay" and rebuilt.content_keys == {KID: KEY}
    assert rebuilt.to_dict() == exported


def test_a_licence_reply_that_names_a_drm_type_keeps_the_server_cdm_system() -> None:
    remote = remote_keys(server_cdm_type="playready")
    remote.client = SimpleNamespace(post=lambda *a, **kw: {"keys": {KID.hex: KEY}, "drm_type": "FairPlay"})
    remote.track_call = lambda call: call("sess")
    remote.server_track_id = str
    track = Video(id_="vid", url="https://example.test/v.m3u8", language="en", descriptor=Track.Descriptor.HLS)

    with plugin_folder({}):
        drm = CustomDRM("cenckeys", kids=[KID], drm_type="FairPlay")
    held = remote.license_track(track, drm, KID)

    assert held is not None and held.keys == {KID: KEY} and remote.server_cdm_type == "playready"


@pytest.mark.parametrize(
    ("mode", "carried"),
    [
        (LicensingMode(Licensor.SERVER_CDM), {"com.example.claimed"}),
        (LicensingMode(Licensor.CLIENT_DEVICE), set()),
        (
            LicensingMode(Licensor.CLIENT_DEVICE, None, True, frozenset({"com.example.claimed"})),
            {"com.example.claimed"},
        ),
    ],
    ids=["server-cdm", "client-device", "client-device-served"],
)
def test_the_client_learns_the_carried_keyformats_only_from_a_server_that_licenses(
    monkeypatch: pytest.MonkeyPatch, shown: None, mode: LicensingMode, carried: set
) -> None:
    """A client-device session learns the key formats its server still licenses from the session create reply."""
    from unshackle.core.api import session_store

    monkeypatch.setattr(session_store.bus, "publish", lambda topic, data: None)
    service = service_of([])
    service.get_tracks = lambda title: Tracks()
    service.get_chapters = lambda title: []
    service.LICENSE_FIRST = False

    async def tracks_reply() -> dict:
        store = session_store.get_session_store()
        entry = await store.create(service_tag="EXAMPLE", service_instance=service, session_id="kf", owner_key=None)
        entry.presence.attached()
        entry.title_map = {"t1": "Title"}
        entry.licensing = mode
        try:
            return json.loads((await handlers.session_tracks_handler({"title_id": "t1"}, "kf")).body)
        finally:
            await store.delete("kf")

    reply = asyncio.run(tracks_reply())
    remote = remote_keys()
    remote.licensing = LicensingMode.from_created(mode.created_fields())
    remote.client = SimpleNamespace(post=lambda *a, **kw: reply)
    remote.session_call = lambda call: call("kf")
    remote.server_draining = lambda: False
    remote.session = requests.Session()
    remote._tracks_by_title, remote._chapters_by_title, remote._title_alias = {}, {}, {}
    remote._first_tracks = {}
    remote.get_tracks(SimpleNamespace(id="t1"))

    assert remote.server_keyformats == carried


async def test_the_server_stores_a_pushed_key_of_a_claimed_track(
    server: Any,  # noqa: F811
    shown: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = session_entry(service_tag="EXAMPLE", service_instance=service_of([]), tracks={"vid": hls_video(server)})
    vault = MemoryVault()
    stub_validated_session(monkeypatch, entry)
    monkeypatch.setattr(handlers.server_keys, "load_server_vaults", lambda name: vaults_of(vault))

    resp = await handlers.session_keys_handler({"track_id": "vid", "keys": {KID.hex: KEY}}, "sess")
    await asyncio.get_running_loop().shutdown_default_executor()

    assert resp.status == 200 and vault.added == {KID: KEY}


def test_a_service_licensed_plugin_with_its_own_cipher_still_needs_the_plugin_on_the_client() -> None:
    own = dataclasses.replace(CLAIMED, id="ownsvc", media="own", keyformats=())
    with plugin_folder({own.id: own}):
        drm = CustomDRM(own.id, kids=[KID])

    assert drm.keys_only() is drm and serialize_drm([drm]) == [
        {"type": "ownsvc", "kids": [KID.hex], "label": "CLAIMED"}
    ]


@pytest.mark.parametrize("arrival", [KeyArrival.SERVER, KeyArrival.EXPORT], ids=["remote", "import"])
def test_a_drm_keyed_by_its_key_uri_is_never_licensed_vaulted_or_cached_over_remote_or_an_import(
    shown: None, arrival: KeyArrival
) -> None:
    track = Video(id_="vid", url="https://example.test/a.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    drm = CustomDRM(SHOWN.id, kids=[KID], data={"uri": "claimed://asset-1"}, vaulted=False)
    track.drm = [drm]
    vault = MemoryVault({KID: KEY})
    keys = resolver(vaults_of(vault))
    keys.source = source = MemoryKeySource(licence={KID: KEY})
    source.key_arrival = arrival

    with pytest.raises(
        click.ClickException, match="^Cannot license the FairPlay DRM of track vid over --remote or an import$"
    ):
        keys.licence_for(track, one_title(track), key_table())(drm, track_kid=KID)

    assert source.asked == [] and vault.asked == [] and vault.added == {} and KID not in keys.LICENSE_KEY_CACHE
    assert drm.keys_only().vaulted is False


def test_an_unknown_drm_type_from_the_server_still_stops_the_title() -> None:
    with pytest.raises(click.ClickException, match="^Unknown DRM type 'claimed' from the server$"):
        build_tracks({"video": [{"id": "v", "drm": [{"type": "claimed", "kids": [KID.hex]}]}]})
