"""The challenge relay gives the client the content keys that a licence callback writes on the DRM of the track.

The server side is the real ``license_response``, the client side a real ``RemoteService``, and a ``ContentKeyResolver``
licenses each track as a download does. Only the HTTP hop between them is a function call with a JSON round trip.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest

from tests.core.key_resolver import key_table, resolver, vaults_of
from tests.core.test_all_drm import playready, widevine
from tests.core.test_hls_licence_only_key_rotation import key_tag
from tests.core.test_segment_pipeline import make_ctx
from tests.core.test_span_drm import playready_tag
from tests.remote.key_source import remote_session
from tests.remote.sessions import session_entry
from tests.remote.unit.test_server_span_drm import (
    EXAMPLE,
    KID_A,
    KID_B,
    OTHER,
    PR,
    PSSH,
    WV,
    Device,
    ask,
    dash_track,
    hls_track,
)
from tests.remote.unit.test_server_span_drm import server as server
from tests.remote.unit.test_server_span_drm import (
    two_keys,
)
from unshackle.core.api import handlers, server_keys
from unshackle.core.drm import CustomDRM, Widevine
from unshackle.core.manifests import HLS
from unshackle.core.remote_protocol import KEYS_ROUTE, APIErrorCode, LicensingMode, Licensor
from unshackle.core.remote_service import RemoteService
from unshackle.core.tracks import Video

pytestmark = pytest.mark.unit

KEY, KEY_2, OLD = "ab" * 16, "cd" * 16, "ef" * 16
DRM = {WV: widevine, PR: playready}
REAL = b"<License/>"


class StrictDevice(Device):
    """A CDM that parses only the stand-in licence of EXAMPLE."""

    def parse_license(self, session_id: bytes, licence: Any) -> None:
        if licence not in (REAL, REAL.decode()):
            raise ValueError("not a licence")


def injector(answer: Any, key: Any = KEY, system: str | None = None) -> Callable[[Any], Any]:
    """A callback that writes ``key`` for the first DRM of ``system`` (by default any) and returns ``answer``."""

    def inject(track: Any) -> Any:
        own = next(drm for drm in track.drm if system in (None, type(drm).__name__.lower()))
        own.content_keys[own.kid] = key
        return answer

    return inject


class Relay:
    """A client-device remote session: ``remote`` is the client, ``theirs`` the track that the server holds."""

    def __init__(self, system: str, theirs: Any, licensor: Licensor = Licensor.CLIENT_DEVICE) -> None:
        self.service = EXAMPLE()
        self.theirs = theirs
        self.replies: list[dict[str, Any]] = []
        self.posted: list[tuple[str, dict[str, str]]] = []
        self.cdm = StrictDevice(system)
        self.entry = session_entry(
            service_instance=self.service,
            tracks={"vid": theirs},
            title_map={"t": SimpleNamespace()},
            licensing=LicensingMode(Licensor.CLIENT_DEVICE),
        )
        self.remote = remote_session(self.cdm, {})
        self.remote.licensing = LicensingMode(licensor)
        self.remote._fairplay_bridge = True
        self.remote.client = SimpleNamespace(post=self.post, send=self.send)  # type: ignore[assignment]
        self.keys = resolver(vaults_of(), cdm=self.cdm, source=self.remote)
        self.keys.service = self.remote

    def post(self, route: str, payload: Any, **_: Any) -> dict[str, Any]:
        response = handlers.license_response(json.loads(json.dumps(payload)), self.entry, "sess", None)
        self.replies.append(json.loads(response.text or ""))
        return self.replies[-1]

    def send(self, method: str, route: str, timeout: float, background: bool, json: dict[str, Any]) -> Any:
        self.posted.append((route, json["keys"]))
        return SimpleNamespace(ok=True)


def license_track(keys: Any, track: Any, drm: Any, kid: UUID | None, span: list[Any] | None = None) -> None:
    """Run the licence callback that a download gives ``drm`` of ``track``, in a key span when ``span`` is given."""
    ctx = make_ctx(Path(), license_widevine=keys.licence_for(track, None, key_table()))
    licence = ctx.span_licence(track, span)
    assert licence
    licence(drm, track_kid=kid)


def one_key(kind: str, tmp_path: Path, system: str) -> Any:
    """A track of ``kind`` with one content key, ``system`` first."""
    if kind == "dash":
        track = dash_track(KID_A)
    elif kind == "url":
        track = Video("https://cdn.example/v.mp4", "en")
        track.drm = [DRM[system](KID_A)]
    else:
        tags = [key_tag(KID_A), playready_tag(KID_A)]
        track = hls_track(tmp_path, tags if system == WV else tags[::-1])
    track.id = "vid"
    return track


@pytest.mark.parametrize("track_kid", [KID_A, None], ids=["track-kid", "no-track-kid"])
@pytest.mark.parametrize("answer", [b"", None, b"injected", "no"], ids=["empty", "none", "bytes", "text"])
@pytest.mark.parametrize("system", [WV, PR])
@pytest.mark.parametrize("kind", ["hls", "dash", "url"])
@pytest.mark.parametrize("over", ["local", "relay"])
def test_a_written_content_key_reaches_the_drm_that_is_licensed(
    tmp_path: Path, over: str, kind: str, system: str, answer: Any, track_kid: UUID | None
) -> None:
    track = one_key(kind, tmp_path, system)
    drm = DRM[system](KID_A)
    track.drm = [drm]
    if over == "relay":
        relay = Relay(system, one_key(kind, tmp_path, system))
        keys, service = relay.keys, relay.service
    else:
        service = EXAMPLE()
        keys = resolver(cdm=StrictDevice(system))
        keys.service = service  # type: ignore[assignment]
    service.answer = injector(answer, system=system)

    license_track(keys, track, drm, track_kid)

    assert drm.content_keys == {KID_A: KEY}
    if over == "relay":
        assert relay.replies[-1]["keys"] == {KID_A.hex: KEY}


@pytest.mark.parametrize("system", [WV, PR])
def test_the_client_posts_a_written_key_to_the_server_vaults_as_any_relayed_licence(
    tmp_path: Path, system: str
) -> None:
    relay = Relay(system, one_key("hls", tmp_path, system))
    relay.service.answer = injector(b"")
    track = one_key("hls", tmp_path, system)
    track.drm = [DRM[system](KID_A)]

    license_track(relay.keys, track, track.drm[0], KID_A)
    relay.keys.wait_vault_writes()

    assert relay.posted == [(KEYS_ROUTE.format(session_id="sess"), {KID_A.hex: KEY})]
    assert relay.entry.served_keys == {}


@pytest.mark.parametrize("system", [WV, PR])
def test_a_real_licence_and_a_written_key_both_count_and_the_licence_wins(system: str) -> None:
    theirs = SimpleNamespace(id="vid", data={}, drm=[DRM[system](KID_A)])
    relay = Relay(system, theirs)

    def inject(track: Any) -> bytes:
        track.drm[0].content_keys.update({KID_A: KEY, KID_B: KEY_2})
        return REAL

    relay.service.answer = inject
    track = SimpleNamespace(id="vid", drm=[DRM[system](KID_A)])

    license_track(relay.keys, track, track.drm[0], KID_A)

    assert track.drm[0].content_keys == {KID_A: KID_A.hex, KID_B: KEY_2}


@pytest.mark.parametrize("kind", ["hls", "dash"])
@pytest.mark.parametrize("system", [WV, PR])
def test_a_written_key_lands_on_the_drm_of_its_key_span(tmp_path: Path, kind: str, system: str) -> None:
    """The client licenses the later span while the DRM of the first one stays on the track."""
    relay = Relay(system, two_keys(kind, tmp_path))
    relay.service.answer = injector(b"", system=system)
    first, later = [[DRM[s](kid) for s in (OTHER[system], system)] for kid in (KID_A, KID_B)]
    track = SimpleNamespace(id="vid", drm=first)

    license_track(relay.keys, track, later[1], KID_B, span=later)

    assert [d.content_keys for d in (*first, *later)] == [{}, {}, {}, {KID_B: KEY}]
    assert relay.replies[-1]["keys"] == {KID_B.hex: KEY}


def test_each_playready_header_gets_its_written_key(tmp_path: Path) -> None:
    relay = Relay(PR, hls_track(tmp_path, *([playready_tag(kid)] for kid in (KID_A, KID_B))))
    relay.service.answer = injector(b"")
    track = one_key("url", tmp_path, PR)
    track.drm = [playready(KID_A), playready(KID_B)]
    drm = track.get_drm_for_cdm(relay.cdm)

    license_track(relay.keys, track, drm, KID_B)

    assert [reply["keys"] for reply in relay.replies] == [{KID_A.hex: KEY}, {KID_B.hex: KEY}]
    assert drm.content_keys == {KID_A: KEY, KID_B: KEY}  # type: ignore[union-attr]


@pytest.mark.parametrize("system", [WV, PR])
def test_a_bridged_stub_gets_the_key_that_the_bridge_hook_writes(system: str) -> None:
    relay = Relay(system, SimpleNamespace(id="vid", data={}, drm=[HLS.bridge_stub(s, [KID_A]) for s in (WV, PR)]))
    relay.service.answer = injector(b"")
    relay.service.get_fairplay_bridge_license = (  # type: ignore[attr-defined]
        lambda *, challenge, title, track, drm_system: relay.service.licence(track)
    )
    track = SimpleNamespace(id="vid", drm=[HLS.bridge_stub(system, [KID_A])])
    track.drm[0].content_keys = {}
    if system == PR:
        relay.theirs.drm.reverse()

    license_track(relay.keys, track, track.drm[0], KID_A)

    assert track.drm[0].content_keys == {KID_A: KEY}


@pytest.mark.parametrize("system", [WV, PR])
def test_a_track_the_server_handed_over_gets_its_written_key(tmp_path: Path, system: str) -> None:
    """The caller decrypts with the DRM of the server's system, and the device of this machine licenses the other one."""
    relay = Relay(system, one_key("url", tmp_path, system), Licensor.SERVER_CDM)
    relay.service.answer = injector(b"")
    relay.remote.client_licensed.add("vid")
    track = one_key("url", tmp_path, system)
    track.drm = [DRM[OTHER[system]](KID_A), DRM[system](KID_A)]

    license_track(relay.keys, track, track.drm[0], KID_A)

    assert [drm.content_keys for drm in track.drm] == [{KID_A: KEY}] * 2


def test_with_no_track_kid_a_key_for_only_some_kids_stops_the_licence() -> None:
    both = Widevine(pssh=widevine(KID_A).pssh, kid=KID_B)
    relay = Relay(WV, SimpleNamespace(id="vid", data={}, drm=[both]))

    def inject(track: Any) -> bytes:
        track.drm[0].content_keys[KID_A] = KEY
        return b""

    relay.service.answer = inject
    drm = Widevine(pssh=widevine(KID_A).pssh, kid=KID_B)

    with pytest.raises(click.ClickException, match="No usable Widevine licence"):
        license_track(relay.keys, SimpleNamespace(id="vid", drm=[drm]), drm, None)


@pytest.mark.parametrize("kind", ["hls", "dash", "url"])
@pytest.mark.parametrize("system", [WV, PR])
def test_a_repeated_request_answers_with_the_key_again(tmp_path: Path, kind: str, system: str) -> None:
    track, service = one_key(kind, tmp_path, system), EXAMPLE()
    service.answer = injector(b"", system=system)
    replies = [ask(track, service, drm_type=system, pssh=PSSH[system](KID_A)) for _ in range(2)]

    assert replies == [{"license": "", "keys": {KID_A.hex: KEY}}] * 2


@pytest.mark.parametrize("answer, licence", [(REAL, "PExpY2Vuc2UvPg=="), (b"", ""), (None, None)])
def test_a_reply_without_a_written_key_stays_as_it_was(tmp_path: Path, answer: Any, licence: str | None) -> None:
    service = EXAMPLE()
    service.answer = lambda track: answer

    assert ask(one_key("hls", tmp_path, WV), service, drm_type=WV, pssh=PSSH[WV](KID_A)) == {"license": licence}


@pytest.mark.parametrize("kind", ["hls", "dash", "url"])
@pytest.mark.parametrize("system", [WV, PR])
def test_a_content_key_that_the_callback_did_not_write_never_leaves(tmp_path: Path, kind: str, system: str) -> None:
    """A key that the DRM of the session track holds before the call stays there, whatever put it there."""
    track, service = one_key(kind, tmp_path, system), EXAMPLE()
    server_keys.ensure_track_drm(track)
    plugin = CustomDRM("cenckeys", kids=[KID_A], data={})
    plugin.content_keys[KID_A] = OLD
    track.drm.append(plugin)
    for drm in track.drm:
        drm.content_keys.update({KID_A: OLD, KID_B: OLD})
    written: dict[UUID, str] = {}

    def inject(track: Any) -> bytes:
        for drm in track.drm:
            drm.content_keys.update(written)
        return REAL

    service.answer = inject

    assert "keys" not in ask(track, service, drm_type=system, pssh=PSSH[system](KID_A))
    written[KID_A] = KEY
    assert ask(track, service, drm_type=system, pssh=PSSH[system](KID_A))["keys"] == {KID_A.hex: KEY}
    assert all(drm.content_keys == {KID_A: KEY, KID_B: OLD} for drm in track.drm)


@pytest.mark.parametrize("source", ["vault", "cdm"])
@pytest.mark.parametrize("system", [WV, PR])
def test_a_relay_after_a_server_cdm_licence_holds_no_server_key(
    server: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, source: str
) -> None:
    server[system] = system
    if source == "vault":
        hit = ({KID_A.hex: OLD}, {KID_A.hex: "memory"})
        monkeypatch.setattr(server_keys, "check_vaults", lambda *a, **k: hit)
    track, service = one_key("hls", tmp_path, system), EXAMPLE()
    request = {"drm_type": system, "pssh": PSSH[system](KID_A)}

    served = ask(track, service, mode="server_cdm", kid=KID_A.hex, **request)
    relayed = ask(track, service, **request)

    assert served["keys"] == {KID_A.hex: OLD if source == "vault" else KID_A.hex}
    assert "keys" not in relayed


@pytest.mark.parametrize("key", ["00" * 16, "", "ab", None, b"\xab" * 16, 5])
def test_the_server_leaves_out_a_value_that_is_no_content_key(tmp_path: Path, key: Any) -> None:
    service = EXAMPLE()
    service.answer = injector(REAL, key)

    reply = ask(one_key("hls", tmp_path, WV), service, drm_type=WV, pssh=PSSH[WV](KID_A))

    assert reply == {"license": "PExpY2Vuc2UvPg=="}


def test_a_certificate_request_never_answers_with_a_key(tmp_path: Path) -> None:
    service = EXAMPLE()
    service.get_widevine_service_certificate = (  # type: ignore[method-assign]
        lambda *, challenge, title, track: injector(b"cert")(track)
    )
    track = one_key("url", tmp_path, WV)

    assert ask(track, service, drm_type=WV, is_certificate=True) == {"license": "Y2VydA=="}


@pytest.mark.parametrize("flag", [{}, {"is_certificate": True}], ids=["licence", "certificate"])
def test_a_playready_request_to_a_lent_device_session_gets_no_key(tmp_path: Path, flag: dict[str, bool]) -> None:
    """PlayReady has no service certificate, so the flag does not pass the refusal of a lent-device session."""
    service = EXAMPLE()
    service.answer = injector(b"")
    entry = session_entry(
        service_instance=service,
        tracks={"vid": one_key("hls", tmp_path, PR)},
        title_map={"t": SimpleNamespace()},
        licensing=LicensingMode(Licensor.LENT_DEVICE),
    )
    data: Any = {"track_id": "vid", "challenge": "Y2hhbGxlbmdl", "drm_type": PR, "pssh": PSSH[PR](KID_A), **flag}

    with pytest.raises(server_keys.APIError, match="its keys come only from a vault"):
        handlers.license_response(data, entry, "sess", None)
    assert service.seen == []


def client(answer: dict[str, Any]) -> RemoteService:
    svc = remote_session(StrictDevice(WV), answer)
    svc.licensing = LicensingMode(Licensor.CLIENT_DEVICE)
    return svc


@pytest.mark.parametrize(
    "keys",
    [
        None,
        [],
        [KID_A.hex],
        "keys",
        {KID_A.hex: KEY, "short": KEY},
        {str(KID_A): KEY},
        {KID_A.hex: "zz" * 16},
        {KID_A.hex: None},
        {KID_A.hex: "00" * 16},
        {KID_A.hex: KEY + "ab"},
        {KID_A.hex: KEY + "\n"},
        {"v-1": {KID_A.hex: KEY}},
    ],
    ids=str,
)
def test_malformed_keys_are_the_one_line_of_a_bad_licence(keys: Any) -> None:
    track: Any = SimpleNamespace(id="vid", drm=[widevine(KID_A)])

    with pytest.raises(click.ClickException, match="^The remote server sent no valid licence for track vid$") as raised:
        client({"license": "TElD", "keys": keys}).proxy_license(b"challenge", track, WV)

    assert raised.value.error_code == APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
    assert track.drm[0].content_keys == {}


@pytest.mark.parametrize("drms", [None, [playready(KID_A)]], ids=["no-drm", "other-system"])
def test_keys_for_a_system_the_track_does_not_carry_are_a_bad_licence(drms: Any) -> None:
    track: Any = SimpleNamespace(id="vid", drm=drms)

    with pytest.raises(click.ClickException, match="no valid licence for track vid"):
        client({"license": "", "keys": {KID_A.hex: KEY}}).proxy_license(b"challenge", track, WV)


@pytest.mark.parametrize("licence, message", [("", "No usable Widevine licence"), (None, "no valid licence")])
def test_an_older_server_that_sends_no_keys_fails_as_before(licence: str | None, message: str) -> None:
    svc = client({"license": licence})
    keys = resolver(cdm=StrictDevice(WV), source=svc)
    keys.service = svc
    track = SimpleNamespace(id="vid", drm=[widevine(KID_A)])

    with pytest.raises(click.ClickException, match=message):
        license_track(keys, track, track.drm[0], KID_A)
