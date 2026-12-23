"""The licence route gives the service callback the DRM of the key it licenses, on a track with more than one content key.

Each test calls ``license_response`` with a track from a real playlist or manifest whose content key changes from A to B,
both offered as Widevine and as PlayReady. The callback records the DRM objects it reads on the track.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import requests

from tests.core.key_resolver import StandInCdm
from tests.core.test_all_drm import playready, playready_object, widevine
from tests.core.test_claimed_key_tag import CLAIMED, OTHER_KID
from tests.core.test_claimed_key_tag import claimed as claimed
from tests.core.test_dash_period_keys import A, B, track_of
from tests.core.test_hls_keys import playlist
from tests.core.test_hls_licence_only_key_rotation import key_tag
from tests.core.test_span_drm import playready_tag
from tests.remote.sessions import session_entry
from unshackle.core.api import handlers, server_keys
from unshackle.core.config import config
from unshackle.core.drm import CustomDRM, PlayReady, Widevine
from unshackle.core.manifests import HLS
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import Track

pytestmark = pytest.mark.unit

KID_A, KID_B = A[0], B[0]
WV, PR = "widevine", "playready"
OTHER = {WV: PR, PR: WV}
PSSH = {WV: lambda kid: widevine(kid).pssh.dumps(), PR: playready_object}


class Device(StandInCdm):
    """A CDM whose licence holds the content key of each KID of the header that the challenge is for."""

    def __init__(self, system: str) -> None:
        self.is_playready = system == PR

    def get_license_challenge(self, session_id: bytes, header: Any) -> Any:
        self.kids = PlayReady.header_kids(header) if self.is_playready else header.key_ids
        return "<Challenge/>" if self.is_playready else b"challenge"

    def parse_license(self, session_id: bytes, licence: Any) -> None:
        if licence in (b"injected", "injected"):
            raise ValueError("not a licence")

    def get_keys(self, session_id: bytes, type_: Any = None) -> list[Any]:
        return [SimpleNamespace(kid=kid, key_id=kid, key=kid.bytes) for kid in self.kids]


class EXAMPLE:
    """A service whose licence callbacks record the system and the KIDs of each DRM on the track."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.seen: list[list[tuple[str, list[UUID]]]] = []
        self.answer: Any = None

    def fairplay_bridge(self) -> Any:
        return getattr(self, "get_fairplay_bridge_license", None)

    def get_widevine_service_certificate(self, **_: Any) -> None:
        return None

    def licence(self, track: Any) -> bytes:
        self.seen.append([(type(drm).__name__.lower(), list(drm.kids)) for drm in track.drm])
        return self.answer(track) if self.answer else b"<License/>"

    def get_widevine_license(self, *, challenge: Any, title: Any, track: Any) -> bytes:
        return self.licence(track)

    def get_playready_license(self, *, challenge: Any, title: Any, track: Any) -> bytes:
        return self.licence(track)


def hls_track(tmp_path: Path, *tags: list[str]) -> Video:
    """An HLS track with each list of ``tags`` from its own segment on."""
    track = Video("https://cdn.example/v.m3u8", "en", descriptor=Track.Descriptor.HLS, codec=Video.Codec.AVC, id_="vid")
    track.from_file = tmp_path / "v.m3u8"
    track.from_file.write_text(playlist({3 * n: span for n, span in enumerate(tags)}, "m4s"), encoding="utf-8")
    return track


def dash_track(*periods: UUID) -> Any:
    """A DASH track with a period for each KID, in a manifest only: no test fetches its media."""
    server: Any = SimpleNamespace(server_address=("127.0.0.1", 9), routes={})
    clips = {("video", kid): (b"", [b""]) for kid in periods}
    return track_of(server, clips, "video", [(kid, kid) for kid in periods], "span", "both")


def two_keys(kind: str, tmp_path: Path) -> Any:
    """A track of ``kind`` whose content key changes from A to B."""
    if kind == "dash":
        return dash_track(KID_A, KID_B)
    return hls_track(tmp_path, *([key_tag(kid), playready_tag(kid)] for kid in (KID_A, KID_B)))


@pytest.fixture(autouse=True)
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A server with a device named after each DRM system and no vault; the dict is its config.cdm entry."""
    cdm: dict[str, str] = {}
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": cdm})
    monkeypatch.setattr(config, "serve", {"users": {}})
    monkeypatch.setattr(server_keys, "device_system", lambda name, app_config: name)
    monkeypatch.setattr(server_keys, "check_vaults", lambda *a, **k: None)
    monkeypatch.setattr(server_keys, "cache_to_vaults", lambda *a, **k: None)
    monkeypatch.setattr("unshackle.core.cdm.load_cdm", lambda name, **_: Device(name))
    return cdm


def ask(track: Any, service: EXAMPLE, **request: Any) -> dict[str, Any]:
    """The answer of the licence route for one request of ``track``."""
    entry = session_entry(service_instance=service, tracks={"vid": track}, title_map={"t": SimpleNamespace()})
    data: Any = {"track_id": "vid", "challenge": base64.b64encode(b"challenge").decode(), **request}
    return json.loads(handlers.license_response(data, entry, "sess", None).text or "")


def inject(track: Any, kid: UUID | None = None) -> bytes:
    """A licence callback that writes the content key itself, by default for the first KID of the header."""
    track.drm[0].content_keys[kid or track.drm[0].kid] = "ab" * 16
    return b"injected"


def refuse(track: Any) -> bytes:
    raise PermissionError("EXAMPLE licence refused")


@pytest.mark.parametrize("kid", [KID_A, KID_B], ids=["first-key", "later-key"])
@pytest.mark.parametrize("system", [WV, PR])
@pytest.mark.parametrize("mode", ["proxy", "server_cdm"])
@pytest.mark.parametrize("kind", ["hls", "dash"])
def test_the_callback_reads_the_drm_of_the_key_it_licenses(
    server: dict[str, str], tmp_path: Path, kind: str, mode: str, system: str, kid: UUID
) -> None:
    server[system] = system
    track, service = two_keys(kind, tmp_path), EXAMPLE()

    reply = ask(track, service, mode=mode, drm_type=system, pssh=PSSH[system](kid), kid=kid.hex)

    # the licence of the server's PlayReady device covers each header of the track, the asked one first
    headers = [kid, KID_A] if (system, mode, kid) == (PR, "server_cdm", KID_B) else [kid]
    headers += [KID_B] if (system, mode, kid, kind) == (PR, "server_cdm", KID_A, "hls") else []
    assert service.seen == [[(system, [k]), (OTHER[system], [k])] for k in headers]
    held = [KID_A] if kind == "dash" else [KID_A, KID_B]
    assert [drm.kids for drm in track.drm] == [[k] for k in held for _ in (WV, PR)]
    if mode == "server_cdm":
        assert reply["keys"][kid.hex] == kid.hex


def test_a_batch_gives_each_header_its_own_drm(server: dict[str, str], tmp_path: Path) -> None:
    server[PR] = PR
    service = EXAMPLE()

    reply = ask(two_keys("hls", tmp_path), service, mode="server_cdm", drm_type=PR, track_ids=["vid"])

    assert service.seen == [[(PR, [kid]), (WV, [kid])] for kid in (KID_A, KID_B)]
    assert reply["keys"] == {"vid": {kid.hex: kid.hex for kid in (KID_A, KID_B)}}


@pytest.mark.parametrize("kind", ["hls", "dash"])
@pytest.mark.parametrize("system", [WV, PR])
def test_a_content_key_that_the_callback_writes_on_the_drm_arrives(
    server: dict[str, str], tmp_path: Path, kind: str, system: str
) -> None:
    server[system] = system
    service = EXAMPLE()
    service.answer = inject

    reply = ask(
        two_keys(kind, tmp_path), service, mode="server_cdm", drm_type=system, pssh=PSSH[system](KID_B), kid=KID_B.hex
    )

    assert reply["keys"][KID_B.hex] == "ab" * 16


@pytest.mark.parametrize(
    ("kind", "named"), [("hls", "pssh"), ("hls", "kid"), ("dash", "pssh"), ("dash", "kid"), ("one-header", "kid")]
)
def test_a_refused_licence_is_reported_when_the_track_holds_another_content_key(
    server: dict[str, str], tmp_path: Path, kind: str, named: str
) -> None:
    server[WV] = WV
    service = EXAMPLE()
    if kind == "one-header":
        track = Video("https://cdn.example/v.mp4", "en", id_="vid")
        track.drm = [Widevine(widevine(KID_A).pssh, kid=KID_B)]
    else:
        track = two_keys(kind, tmp_path)
    first, second = ({"kid": k.hex} if named == "kid" else {"pssh": PSSH[WV](k)} for k in (KID_A, KID_B))
    service.answer = inject
    assert ask(track, service, mode="server_cdm", drm_type=WV, **first)["keys"] == {KID_A.hex: "ab" * 16}
    service.answer = refuse

    reply = ask(track, service, mode="server_cdm", drm_type=WV, **second)

    assert "keys" not in reply and "EXAMPLE licence refused" in reply["message"]


@pytest.mark.parametrize("header_kid", [KID_A, KID_B, UUID(int=0)], ids=["own", "other", "placeholder"])
@pytest.mark.parametrize("held_from", ["get_tracks", "earlier-request"])
def test_a_refused_licence_gives_the_content_key_that_the_track_holds(
    server: dict[str, str], held_from: str, header_kid: UUID
) -> None:
    """The service can write the content key for a KID that the header does not name."""
    server[WV] = WV
    track, service = Video("https://cdn.example/v.mp4", "en", id_="vid"), EXAMPLE()
    track.drm = [widevine(header_kid)]
    request = {"mode": "server_cdm", "drm_type": WV, "kid": header_kid.hex}
    if held_from == "get_tracks":
        inject(track, KID_A)
    else:
        service.answer = lambda track: inject(track, KID_A)
        ask(track, service, **request)
    service.answer = refuse

    assert ask(track, service, **request)["keys"] == {KID_A.hex: "ab" * 16}


def test_a_refused_licence_gives_the_track_its_own_drm_again(tmp_path: Path) -> None:
    track, service = two_keys("hls", tmp_path), EXAMPLE()
    track.load_drm_from_playlist()
    own = track.drm
    service.answer = refuse

    with pytest.raises(handlers.APIError, match="EXAMPLE licence refused"):
        ask(track, service, drm_type=WV, pssh=PSSH[WV](KID_B))

    assert service.seen == [[(WV, [KID_B]), (PR, [KID_B])]] and track.drm is own


@pytest.mark.parametrize("pssh", [None, PSSH[WV](UUID(int=9))], ids=["no-pssh", "refused-pssh"])
def test_a_relay_without_a_usable_pssh_keeps_the_drm_of_the_track(tmp_path: Path, pssh: str | None) -> None:
    track, service = two_keys("hls", tmp_path), EXAMPLE()
    track.load_drm_from_playlist()

    ask(track, service, drm_type=WV, **({"pssh": pssh} if pssh else {}))

    assert service.seen == [[(system, [kid]) for kid in (KID_A, KID_B) for system in (WV, PR)]]


def test_a_callback_that_refuses_the_pssh_argument_reads_the_drm_of_its_key(tmp_path: Path) -> None:
    """A compiled callback has no signature to read, so it gets each argument and refuses the ones it does not know."""
    track, service = two_keys("hls", tmp_path), EXAMPLE()

    def compiled(**kwargs: Any) -> bytes:
        if "pssh" in kwargs:
            raise TypeError("licence() got an unexpected keyword argument 'pssh'")
        return service.licence(kwargs["track"])

    service.get_widevine_license = compiled  # type: ignore[method-assign]

    ask(track, service, drm_type=WV, pssh=PSSH[WV](KID_B))

    assert service.seen == [[(WV, [KID_B]), (PR, [KID_B])]]


@pytest.mark.parametrize("named", ["pssh", "kid"])
@pytest.mark.parametrize("asked", [WV, PR])
@pytest.mark.parametrize("kind", ["hls", "dash"])
def test_a_server_of_the_other_system_licenses_the_key_that_was_asked(
    server: dict[str, str], tmp_path: Path, kind: str, asked: str, named: str
) -> None:
    server[OTHER[asked]] = OTHER[asked]
    service = EXAMPLE()
    request = {"pssh": PSSH[asked](KID_B)} if named == "pssh" else {"kid": KID_B.hex}

    reply = ask(two_keys(kind, tmp_path), service, mode="server_cdm", drm_type=asked, **request)

    assert reply["drm_type"] == OTHER[asked]
    assert service.seen[0][0] == (OTHER[asked], [KID_B])
    assert reply["keys"][KID_B.hex] == KID_B.hex


@pytest.mark.parametrize("system", [WV, PR])
def test_the_bridge_hook_gets_the_stub_that_a_local_run_gives_it(system: str) -> None:
    kids = [KID_A, KID_B]
    service: Any = EXAMPLE()
    service.get_fairplay_bridge_license = lambda *, challenge, title, track, drm_system: service.licence(track)
    stubs = [HLS.bridge_stub(name, kids) for name in (WV, PR)]
    track = SimpleNamespace(id="vid", data={}, descriptor=Track.Descriptor.HLS, drm=stubs)
    stub = HLS.bridge_stub(system, kids)
    headers = [stub.pssh.dumps()] if isinstance(stub, Widevine) else map(stub.pro_b64_for, stub.distinct_headers())

    for pssh in headers:
        ask(track, service, drm_type=system, pssh=pssh)

    assert service.seen == [[(system, kids)]] * (1 if system == WV else 2)


def test_a_plugin_callback_reads_only_the_drm_it_licenses(claimed: None) -> None:
    seen: list[list[Any]] = []
    service: Any = EXAMPLE()
    service.get_claimed_license = lambda *, challenge, title, track: seen.append(track.drm) or bytes(range(16))
    drms = [CustomDRM(CLAIMED.id, kids=[kid], data={"uri": f"claimed://{kid.hex}"}) for kid in (KID_A, OTHER_KID)]
    track = SimpleNamespace(id="vid", data={}, drm=drms, height=None)

    ask(track, service, mode="server_cdm", drm_type=WV)

    assert seen == [[drm] for drm in drms] and track.drm is drms


@pytest.mark.parametrize("kind", ["dash", "url"])
def test_a_track_whose_key_cannot_change_keeps_its_drm(kind: str) -> None:
    """A local run swaps the DRM for a key span only, so a track with one span shows the callback each header."""
    track = dash_track(KID_A) if kind == "dash" else Video("https://cdn.example/v.mp4", "en", id_="vid")
    track.drm = [widevine(KID_A), widevine(KID_B)]
    service = EXAMPLE()

    ask(track, service, drm_type=WV, pssh=PSSH[WV](KID_B))

    assert service.seen == [[(WV, [KID_A]), (WV, [KID_B])]]


def test_the_header_with_the_fewest_kids_goes_before_one_that_names_more() -> None:
    """The client's header can differ from the one on the session track: the KIDs find the DRM, not the bytes."""
    both = PlayReady.from_pssh_b64(playready_object(KID_A), kid=KID_B)
    track = SimpleNamespace(drm=[both, playready(KID_B), widevine(KID_A)])
    other_bytes = PlayReady.from_pssh_b64(playready_object(KID_B)).pro_b64_for(playready(KID_B).distinct_headers()[0])

    assert server_keys.header_drms(track, WV, PSSH[WV](KID_A)) == [track.drm[2], both]
    assert server_keys.header_drms(track, PR, PSSH[PR](KID_A)) == [both, track.drm[2]]
    assert server_keys.header_drms(track, PR, other_bytes) == [track.drm[1]]


@pytest.mark.parametrize("kid", [KID_A, KID_B], ids=["first-period", "later-period"])
def test_the_asked_key_picks_the_header_and_never_the_drm_system(kid: UUID) -> None:
    """The first system with a header on the track stays, though the manifest has the PlayReady header the server prefers."""
    track = dash_track(KID_A, KID_B)
    track.drm = [widevine(KID_A)]

    assert server_keys.pick_server_pssh(track, [PR, WV], {kid}) == (WV, PSSH[WV](kid))
    assert server_keys.pick_server_pssh(
        SimpleNamespace(drm=[playready(KID_A), widevine(KID_B)]), [PR, WV], {KID_B}
    ) == (
        PR,
        PSSH[PR](KID_A),
    )
