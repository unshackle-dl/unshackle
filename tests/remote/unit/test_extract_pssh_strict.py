"""track_pssh must answer for the requested DRM system only.

A loose match made the batch candidate loop a no-op: the first candidate always won, so the
loop licensed a PlayReady-only track as Widevine by accident. A Widevine device can still
license PlayReady-only content, but only as a deliberate step in the batch loop.
"""

import json
from types import SimpleNamespace

import pytest

from tests.remote.sessions import session_entry
from unshackle.core.api import handlers, server_keys
from unshackle.core.drm.discovery import track_pssh

pytestmark = pytest.mark.unit


class _WV:
    def __init__(self, b64):
        self.pssh = SimpleNamespace(dumps=lambda: b64)


_WV.__name__ = "Widevine"


class _PR:
    def __init__(self, b64):
        self.pssh_b64 = b64


_PR.__name__ = "PlayReady"


def test_extractor_is_type_strict():
    track = SimpleNamespace(drm=[_PR("pr")])
    assert track_pssh(track, "playready") == "pr"
    assert track_pssh(track, "widevine") is None

    track = SimpleNamespace(drm=[_WV("wv"), _PR("pr")])
    assert track_pssh(track, "widevine") == "wv"
    assert track_pssh(track, "playready") == "pr"
    assert track_pssh(SimpleNamespace(drm=None), "widevine") is None


def test_a_playready_header_without_a_pssh_is_skipped():
    track = SimpleNamespace(drm=[_PR(None), _PR("pr")])
    assert track_pssh(track, "playready") == "pr"
    assert track_pssh(SimpleNamespace(drm=[_PR(None)]), "playready") is None


def test_the_given_drm_goes_before_the_track_drm():
    track = SimpleNamespace(drm=[_WV("track")])
    assert track_pssh(track, "widevine", _WV("given")) == "given"
    assert track_pssh(track, "widevine", _PR("pr")) == "track"


async def _run_batch(monkeypatch, tracks, cdm_type, calls):
    session = session_entry(tracks=tracks)

    async def fake_get_session(session_id, request):
        return session

    def fake_single(
        service,
        title,
        track,
        pssh_str,
        drm_type,
        request,
        sources=None,
        refusal=None,
        **_,
    ):
        calls.append((pssh_str, drm_type))
        return {"00" * 16: "key"}

    monkeypatch.setattr(handlers, "get_validated_session", fake_get_session)
    monkeypatch.setattr(handlers, "ensure_track_drm", lambda track, session=None, init_data=None, **_: None)
    monkeypatch.setattr(server_keys, "ensure_track_drm", lambda track, session=None, init_data=None, **_: None)
    monkeypatch.setattr(server_keys, "find_title_for_track", lambda tid, session: SimpleNamespace())
    monkeypatch.setattr(server_keys, "detect_cdm_type_for_service", lambda tag, cfg, client=None: cdm_type)
    monkeypatch.setattr(server_keys, "resolve_device_name", lambda *a, **k: "dev")
    monkeypatch.setattr(server_keys, "handle_single_server_cdm", fake_single)
    monkeypatch.setattr(handlers.config, "serve", {"users": {}}, raising=False)
    resp = await handlers.session_license_handler(
        {"mode": "server_cdm", "track_ids": list(tracks), "drm_type": cdm_type}, "sess", None
    )
    return json.loads(resp.body)


async def test_playready_only_track_uses_playready_when_preferred(monkeypatch):
    calls: list = []
    payload = await _run_batch(monkeypatch, {"vid": SimpleNamespace(id="vid", drm=[_PR("pr")])}, "playready", calls)
    assert calls == [("pr", "playready")]
    assert payload["drm_types"] == {"vid": "playready"}


async def test_playready_only_track_converted_for_widevine_device(monkeypatch):
    calls: list = []
    payload = await _run_batch(monkeypatch, {"vid": SimpleNamespace(id="vid", drm=[_PR("pr")])}, "widevine", calls)
    assert calls == [("pr", "widevine")]  # deliberate: Widevine.__init__ converts the PlayReady PSSH
    assert payload["drm_types"] == {"vid": "widevine"}


async def test_widevine_pssh_wins_for_widevine_device(monkeypatch):
    calls: list = []
    await _run_batch(monkeypatch, {"vid": SimpleNamespace(id="vid", drm=[_PR("pr"), _WV("wv")])}, "widevine", calls)
    assert calls == [("wv", "widevine")]
