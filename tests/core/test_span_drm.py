"""A track whose content key changes: each licence, also a later one in the merge, asks for the DRM of its own span.

Each fake licence gives only the content keys of the DRM that was asked, so a licence for the wrong span gives no key.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from tests.core.key_resolver import key_table, resolver, vaults_of
from tests.core.test_all_drm import playready, playready_object, widevine
from tests.core.test_dash_period_keys import A, B, clips, reference, samples, track_of
from tests.core.test_early_key_check import Vault
from tests.core.test_engine_merge import KEY, KID, WRONG_KEY, base, engine, make_ctx
from tests.core.test_hls_keys import FIRST_MAP, KEY2, KID2, LATER_MAP, cenc_media, decoded, key_tag, playlist
from tests.core.test_hls_keys import server as server
from tests.core.test_hls_kid_from_init import KEY_LINE, NO_KID_PSSH
from tests.remote.key_source import MemoryKeySource, remote_session
from unshackle.core import binaries
from unshackle.core.cdm.detect import cdm_system, cdm_type_stub
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_ALL_DRM, DOWNLOAD_LICENCE_ONLY
from unshackle.core.drm import PlayReady, Widevine, verify
from unshackle.core.manifests import DASH, HLS
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import DownloadContext, Track
from unshackle.core.wire import pssh_drm

__all__ = ["cenc_media", "clips", "engine"]

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt), reason="requires ffmpeg and the packagers"
)

SAME_WIDEVINE = KEY_LINE.format(pssh=NO_KID_PSSH)
WV, PR = "Widevine", "PlayReady"


def playready_tag(kid: UUID) -> str:
    return (
        '#EXT-X-KEY:METHOD=SAMPLE-AES,KEYFORMAT="com.microsoft.playready",'
        f'URI="data:text/plain;charset=UTF-16;base64,{playready_object(kid)}"'
    )


class Case:
    """A track of `kind` with one content key, then another, both offered as Widevine and as PlayReady."""

    def __init__(self, kind: str, server: Any, request: pytest.FixtureRequest, tmp_path: Path) -> None:
        self.kind, self.server, self.tmp_path = kind, server, tmp_path
        self.parser: Any = {"dash": DASH, "hls": HLS}[kind]
        self.track: Any
        if kind == "dash":
            self.keys = dict([A, B])
            self.kids = list(self.keys)
            self.clips = request.getfixturevalue("clips")
            self.track = track_of(server, self.clips, "video", [(kid, kid) for kid in self.kids], "span", "both")
            return
        self.keys = {KID: KEY, KID2: KEY2}
        self.kids = list(self.keys)
        self.source, routes = request.getfixturevalue("cenc_media")
        tags = {
            0: [FIRST_MAP, key_tag(KID), playready_tag(KID)],
            3: [LATER_MAP, key_tag(KID2), playready_tag(KID2)],
        }
        server.routes |= routes | {"/media.m3u8": playlist(tags, "m4s").encode()}
        self.track = Video(
            f"{base(server)}media.m3u8", "en", descriptor=Track.Descriptor.HLS, codec=Video.Codec.AVC, id_="vid"
        )

    def run(self, keys: Any, table: Any = None, all_drm: bool = False) -> Path:
        """Download the track with the licence callback and the Widevine stub that dl gives it; the output path."""
        ctx = make_ctx(self.tmp_path, "out.mp4")
        ctx.cdm = cdm_type_stub("widevine")
        ctx.license_widevine = keys.licence_for(self.track, None, table or key_table(), all_drm=all_drm)
        self.parser.download_track(self.track, ctx)
        return ctx.save_path

    def decrypted(self, path: Path) -> bool:
        """Whether the output holds the clear media of both spans."""
        if self.kind == "hls":
            return decoded(path) == self.source
        return samples(path.read_bytes()) == reference(self.server, self.clips, self.tmp_path, "video", 2)


@pytest.fixture(params=["dash", "hls"])
def case(request: pytest.FixtureRequest, server: Any, tmp_path: Path) -> Case:
    return Case(request.param, server, request, tmp_path)


@pytest.fixture
def licence_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DOWNLOAD_LICENCE_ONLY, "is_set", lambda: True)


@pytest.fixture
def asked(case: Case, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[UUID]]]:
    """The system and the KIDs of each DRM that a device licenses, which gives only the content keys of those KIDs."""
    asked: list[tuple[str, list[UUID]]] = []

    def get_content_keys(drm: Any, cdm: Any, licence: Any, certificate: Any = None) -> None:
        system = type(drm).__name__
        assert cdm_system(cdm) == system.lower()
        assert any(drm is held for held in licence.keywords["track"].drm), "the service reads the DRM of another span"
        asked.append((system, list(drm.kids)))
        drm.content_keys.update({kid: case.keys[kid] for kid in drm.kids})

    for system in (Widevine, PlayReady):
        monkeypatch.setattr(system, "get_content_keys", get_content_keys)
    return asked


def device(client: str | None) -> dict[str, Any]:
    """The resolver arguments of a run on this machine's Widevine CDM, or on a `client` device that a server hands each track to."""
    return {"source": MemoryKeySource(licence=None, local_cdm=cdm_type_stub(client))} if client else {}


def system_of(case: Case, device: str | None) -> str:
    """The system a `device` licenses: PlayReady takes the PlayReady DRM of a DASH span; HLS keeps its chosen tag."""
    return PR if device == "playready" and case.kind == "dash" else WV


@pytest.mark.parametrize("client", [None, "widevine", "playready"])
@pytest.mark.usefixtures("licence_only")
def test_each_span_licenses_its_own_drm(case: Case, asked: list, client: str | None) -> None:
    case.run(resolver(**device(client)))

    first, second = case.kids
    system = system_of(case, client)
    assert asked == [(system, [first]), (system, [second])]
    held = [drm for drm in case.track.drm if isinstance(drm, Widevine)]
    assert [drm.content_keys for drm in held] == [{kid: case.keys[kid]} for kid in case.kids[: len(held)]]


@pytest.mark.parametrize("client", [None, "widevine", "playready"])
def test_a_vault_key_that_does_not_decode_licenses_the_drm_of_its_span_again(
    case: Case, asked: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str | None
) -> None:
    monkeypatch.setattr(config, "merge_segments", False)
    first, second = case.kids
    vault = Vault(tmp_path / "v.db", {first: case.keys[first], second: WRONG_KEY})
    keys = resolver(vaults_of(vault), **device(client))
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)

    output = case.run(keys)

    assert asked == [(system_of(case, client), [second])]
    assert case.decrypted(output)


@pytest.mark.usefixtures("licence_only")
def test_all_drm_licenses_each_span_with_both_systems(case: Case, asked: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DOWNLOAD_ALL_DRM, "is_set", lambda: True)

    case.run(resolver(cdm_only=True), all_drm=True)

    assert asked == [(system, [kid]) for kid in case.kids for system in (WV, PR)]


@pytest.mark.parametrize(
    "first_tags, second_tags, systems",
    [
        ([SAME_WIDEVINE, playready_tag(KID)], [SAME_WIDEVINE, playready_tag(KID2)], [PR, PR]),
        ([key_tag(KID)], [key_tag(KID2), playready_tag(KID2)], [WV, PR]),
    ],
    ids=["one-widevine-tag-for-both-keys", "playready-from-the-second-key-on"],
)
@pytest.mark.parametrize("case", ["hls"], indirect=True)
@pytest.mark.usefixtures("licence_only")
def test_the_other_system_of_a_span_comes_from_its_own_key_tags(
    case: Case, asked: list, monkeypatch: pytest.MonkeyPatch, first_tags: list, second_tags: list, systems: list
) -> None:
    """A PlayReady device takes the PlayReady DRM of the span, and the Widevine one of a span that has no other."""
    monkeypatch.setattr(DOWNLOAD_ALL_DRM, "is_set", lambda: True)
    tags = {0: [FIRST_MAP, *first_tags], 3: [LATER_MAP, *second_tags]}
    case.server.routes["/media.m3u8"] = playlist(tags, "m4s").encode()

    case.run(resolver(**device("playready")), all_drm=True)

    assert asked == [(system, [kid]) for system, kid in zip(systems, case.kids, strict=True)]


@pytest.mark.parametrize("server_system", ["widevine", "playready"])
@pytest.mark.usefixtures("licence_only")
def test_the_server_request_and_the_key_tree_name_the_drm_of_the_span(
    case: Case, server_system: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)  # the key tree cuts a PSSH at any other level
    remote = remote_session(None, {})
    remote.server_cdm_type = server_system
    posts: list[tuple[str, list[UUID]]] = []

    def post(endpoint: str, payload: Any, expect: Any = ()) -> dict[str, Any]:
        kids = pssh_drm(payload["drm_type"], payload["pssh"], None).kids
        posts.append((payload["drm_type"], kids))
        return {"keys": {kid.hex: case.keys[kid] for kid in kids}, "drm_type": payload["drm_type"]}

    remote.client = SimpleNamespace(post=post)
    table = key_table()

    case.run(resolver(source=remote), table)

    assert posts == [(system_of(case, server_system).lower(), [kid]) for kid in case.kids]
    trees = [str(cell.label) for cell in table.columns[0].cells if cell]
    assert len(trees) == len(set(trees)) == 2


def test_a_refused_licence_of_a_span_gives_the_track_its_own_drm_again(tmp_path: Path) -> None:
    track = Video("https://cdn.example/v.mp4", "en", drm=[widevine(KID)])
    own, span_drms, seen = track.drm, [widevine(KID2), playready(KID2)], []

    def licence(drm: Any, track_kid: UUID | None = None) -> None:
        seen.append(track.drm)
        raise PermissionError("EXAMPLE licence refused")

    ctx = DownloadContext(tmp_path / "v.mp4", tmp_path, lambda **_: None, license_widevine=licence)  # type: ignore[arg-type]
    callback = ctx.span_licence(track, span_drms)
    assert callback is not None
    with pytest.raises(PermissionError):
        callback(span_drms[0], track_kid=KID2)

    assert seen == [span_drms] and track.drm is own
