"""A service without the licence callback of a DRM plugin leaves the tracks only that plugin licenses out of the selection."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.commands import test_fairplay_selection_gate as gate
from tests.core.test_claimed_key_tag import CLAIMED, CLAIMED_KEY
from tests.core.test_hls_service_drm_keys import playlist
from unshackle.core import plugins
from unshackle.core.drm import discovery
from unshackle.core.tracks.track import Track

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def claimed_playlists(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 2160p video and the first audio track carry only a claimed tag, and the CLAIMED plugin is loaded."""
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    for name in ("2160", "a-fp"):
        monkeypatch.setitem(gate.PLAYLISTS, f"{gate.BASE}{name}.m3u8", playlist(CLAIMED_KEY))


class Uncarried(gate.Example):
    """EXAMPLE with neither the bridge hook nor the CLAIMED callback."""

    def __getattr__(self, name: str) -> Any:
        if name == "get_claimed_license":
            raise AttributeError(name)
        return super().__getattr__(name)


class Carried(Uncarried):
    """EXAMPLE with the CLAIMED callback."""

    def get_claimed_license(self, **_: Any) -> bytes:
        return b""


def test_without_the_callback_the_claimed_tracks_leave_with_one_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ids = gate.run(monkeypatch, caplog, Uncarried())

    assert ids["video"] == ["1080"] and ids["audio"] == ["a"]
    assert (
        caplog.text.count("Left out 2 FairPlay-only tracks: FAKE has no FairPlay bridge hook or get_claimed_license")
        == 1
    )


def test_with_the_callback_the_claimed_tracks_compete(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ids = gate.run(monkeypatch, caplog, Carried())

    assert ids["video"] == ["2160"] and ids["audio"] == ["a-fp"]
    assert "FairPlay-only" not in caplog.text


class Remote(Carried):
    """EXAMPLE over --remote: the callback is on the server, out of reach of this machine."""

    @property
    def key_source(self) -> Any:
        return SimpleNamespace()


def test_over_remote_the_claimed_tracks_leave_with_one_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ids = gate.run(monkeypatch, caplog, Remote())

    assert ids["video"] == ["1080"] and ids["audio"] == ["a"]
    assert "Left out 2 FairPlay-only tracks: FAKE has no FairPlay bridge hook and --remote cannot license CLAIMED" in (
        caplog.text
    )


class Served(Remote):
    """EXAMPLE over --remote whose server licenses the claimed tags."""

    server_keyformats = frozenset(CLAIMED.keyformats)


@pytest.mark.parametrize("client_plugins", [{CLAIMED.id: CLAIMED}, {}], ids=["plugin", "no-plugin"])
@pytest.mark.parametrize("ts", [False, True], ids=["fmp4", "mpeg-ts"])
def test_over_remote_the_claimed_tracks_compete_when_the_server_licenses_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, client_plugins: dict, ts: bool
) -> None:
    """The server sends the IV of a SAMPLE-AES tag with no init segment with its content key."""
    monkeypatch.setattr(plugins, "PLUGINS", client_plugins)
    if ts:
        for name in ("2160", "a-fp"):
            monkeypatch.setitem(gate.PLAYLISTS, f"{gate.BASE}{name}.m3u8", ts_playlist())

    ids = gate.run(monkeypatch, caplog, Served())

    assert ids["video"] == ["2160"] and ids["audio"] == ["a-fp"]
    assert "FairPlay-only" not in caplog.text


def clear_lead_playlist() -> str:
    """A claimed fMP4 playlist whose first segment is clear under METHOD=NONE and shares the init segment."""
    return playlist(f"#EXT-X-KEY:METHOD=NONE\n#EXTINF:6.0,\nlead.m4s\n{CLAIMED_KEY}")


@pytest.mark.parametrize("text", ["clear-lead", "ts-sample-aes-ctr"])
def test_over_remote_a_claimed_track_the_client_cannot_decrypt_whole_leaves_at_selection_with_one_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})
    served = clear_lead_playlist() if text == "clear-lead" else ts_playlist().replace("SAMPLE-AES,", "SAMPLE-AES-CTR,")
    for name in ("2160", "a-fp"):
        monkeypatch.setitem(gate.PLAYLISTS, f"{gate.BASE}{name}.m3u8", served)

    ids = gate.run(monkeypatch, caplog, Served())

    assert ids["video"] == ["1080"] and ids["audio"] == ["a"]
    assert (
        caplog.text.count(
            "Left out 2 FairPlay-only tracks: FAKE has no FairPlay bridge hook "
            "and --remote cannot decrypt the key tags of their playlists"
        )
        == 1
    )


def ts_playlist() -> str:
    return playlist(CLAIMED_KEY).replace('#EXT-X-MAP:URI="init.mp4",BYTERANGE="994@0"\n', "")


@pytest.mark.parametrize("fmp4", [True, False], ids=["fmp4", "mpeg-ts"])
def test_a_claimed_tag_licenses_an_fmp4_or_mpeg_ts_playlist(fmp4: bool) -> None:
    text = playlist(CLAIMED_KEY) if fmp4 else ts_playlist()
    session = SimpleNamespace(get=lambda url, **_: SimpleNamespace(text=text, ok=True))

    assert discovery.fairplay_only(gate.video("v", 1080, Track.Descriptor.HLS), session, CLAIMED.keyformats) is False
