"""Find a track's DRM headers without a licence: from its manifest data, its playlist or its init segment."""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any

import click
import m3u8

from unshackle.core import plugins
from unshackle.core.drm import own_cipher
from unshackle.core.drm.cenc import cenc_key
from unshackle.core.drm.custom import custom_drm
from unshackle.core.drm.playready import PlayReady
from unshackle.core.drm.widevine import Widevine
from unshackle.core.manifests import DASH, HLS, ISM
from unshackle.core.manifests.hls_keys import identity_sample_aes, keyformat
from unshackle.core.tracks import Track
from unshackle.core.utils import run_proxy

log = logging.getLogger(__name__)


def track_pssh(track: Any, drm_type: str, drm: Any = None) -> str | None:
    """The base64 PSSH of one DRM system's header: ``drm``'s own when it is of that system, else the track's first.

    None when no header of that system has a PSSH.
    """
    for drm_obj in [drm, *(getattr(track, "drm", None) or [])]:
        drm_class = drm_obj.__class__.__name__
        if drm_type == "widevine" and drm_class == "Widevine":
            return str(drm_obj.pssh.dumps())
        if drm_type == "playready" and drm_class == "PlayReady" and drm_obj.pssh_b64:
            return str(drm_obj.pssh_b64)
    return None


def fetch_init_segment(track: Any, session: Any = None) -> bytes | None:
    """The init segment of a DASH track, or the head of a one-file track with DRM; None otherwise, or when the fetch fails.

    A track whose DRM is all ciphers that are not CENC has no KID to read, so its head is not fetched.
    """
    session = getattr(track, "session", None) or session
    if session is None:
        return None

    dash = (getattr(track, "data", None) or {}).get("dash") or {}
    if not all(dash.get(k) is not None for k in ("period", "adaptation_set", "representation", "manifest")):
        drm = getattr(track, "drm", None)
        if getattr(track, "descriptor", None) is not Track.Descriptor.URL or not drm or all(own_cipher(d) for d in drm):
            return None
        try:
            return track.get_init_segment(session=session)
        except Exception as e:
            log.debug(f"Init segment fetch failed for {track.id}: {e!r}")
            return None

    try:
        return DASH.get_period_segments(
            period=dash["period"],
            adaptation_set=dash["adaptation_set"],
            representation=dash["representation"],
            manifest=dash["manifest"],
            track=track,
            track_url=track.url,
            session=session,
        )[0]
    except Exception as e:
        log.warning(f"Init segment fetch failed for {track.id}: {e!r}")
        return None


def drm_from_init_segment(track: Any, session: Any = None, init_data: bytes | None = None) -> list:
    """Read the DRM headers out of a DASH track's init segment.

    Some manifests carry no ContentProtection PSSH; the real header reaches the player only
    in the init segment.
    """
    if init_data is None:
        init_data = fetch_init_segment(track, session)
    if not init_data:
        return []

    drms = []
    for drm_cls in (Widevine, PlayReady):
        try:
            drms.append(drm_cls.from_init_data(init_data))
        except ImportError:
            raise
        except Exception as e:
            log.debug(f"No usable {drm_cls.__name__} PSSH in the init segment of {track.id}: {e!r}")
    return drms


def fairplay_only(
    track: Any, session: Any = None, claims: Collection[str] = (), served_claims: Collection[str] = ()
) -> bool:
    """Whether a track with no DRM object is encrypted only for DRM systems that unshackle cannot license.

    DASH reads its ContentProtection and then its init segment, HLS its media playlist. A playlist that cannot be
    read counts as false, so the download reports it. An EXT-X-KEY whose KEYFORMAT is in ``claims`` is one that a DRM
    plugin licenses. The server licenses one in ``served_claims`` and sends only its content keys, so it is usable
    only in an fMP4 playlist that decrypts whole (``HLS.only_unsupported_keys``), or as a SAMPLE-AES tag in a playlist
    with no EXT-X-MAP, whose IV the licence gives too. An identity SAMPLE-AES tag is usable in a playlist with no
    EXT-X-MAP (MPEG-TS, packed audio).
    """
    dash = track.data.get("dash") or {}
    if dash.get("adaptation_set") is not None:
        protections = DASH.find_elements("ContentProtection", dash["adaptation_set"], dash.get("representation"), True)
        return DASH.only_unsupported_systems(protections) and not drm_from_init_segment(track, session)
    if track.descriptor is not Track.Descriptor.HLS:
        return False
    try:
        track.ensure_url()
        http = track.session or session or run_proxy.fallback_session()
        playlist = m3u8.loads(track.playlist_text(http, keep=True), track.url)
    except Exception as e:
        track.take_playlist(None)
        log.debug(f"Could not read the playlist of {track.id} for its key tags: {e!r}")
        return False
    keys = [key for key in playlist.keys if key]
    whole = HLS.only_unsupported_keys(playlist)
    served = any(keyformat(key) in served_claims for key in keys)
    if served and not any(keyformat(key) in claims or cenc_key(key) for key in keys):
        sample_aes = any(key.method == "SAMPLE-AES" and keyformat(key) in served_claims for key in keys)
        return not (whole if playlist.segment_map else sample_aes)
    usable = any(keyformat(key) in claims or (not playlist.segment_map and identity_sample_aes(key)) for key in keys)
    return whole and not usable


def ensure_track_drm(
    track: Any,
    session: Any = None,
    init_data: bytes | None = None,
    bridge: bool = False,
    claims: Collection[str] = (),
) -> None:
    """Fill ``track.drm`` from the manifest when the track has none; a failure leaves it empty.

    Reads DASH ContentProtection and then the init segment, the HLS playlist keys, or the ISM ProtectionHeader.
    With ``bridge`` (the service has a FairPlay bridge hook) a FairPlay-only HLS track gets the bridged stubs; an EXT-X-KEY
    tag whose KEYFORMAT is in ``claims`` gets the DRM of the plugin that claims it (``Track.load_drm_from_playlist``),
    and of the failures it raises only the coded ClickException of a track that the server cannot license.
    An HLS track whose ``drm_preference`` names a plugin of ``claims`` takes that plugin's DRM in place of the
    Widevine or PlayReady DRM of the master playlist, as the local key plan does; it keeps its DRM when the media
    playlist gives no DRM of the plugin.
    """
    held = track.drm
    if held:
        preferred = plugins.get(getattr(track, "drm_preference", None))
        hls = getattr(track, "descriptor", None) is Track.Descriptor.HLS
        claimed = hls and preferred and set(preferred.keyformats) & set(claims)
        if not (claimed and all(isinstance(d, (Widevine, PlayReady)) for d in held)):
            return
    track.drm = None
    try:
        find_track_drm(track, session, init_data, bridge, claims)
    finally:
        if held and not custom_drm(track):
            track.drm = held


def find_track_drm(track: Any, session: Any, init_data: bytes | None, bridge: bool, claims: Collection[str]) -> None:
    """Read the DRM of a track that has none, in the order ``ensure_track_drm`` gives."""
    if track.data.get("dash"):
        rep = track.data["dash"].get("representation")
        ada = track.data["dash"].get("adaptation_set")
        if rep is not None and ada is not None:
            track.drm = DASH.get_drm(rep.findall("ContentProtection") + ada.findall("ContentProtection"))
            if track.drm:
                return

        track.drm = drm_from_init_segment(track, session, init_data) or None
        if track.drm:
            return

    if (track.data.get("hls") or getattr(track, "descriptor", None) is Track.Descriptor.HLS) and track.url:
        try:
            if track.load_drm_from_playlist(session, bridge=bridge, claims=claims):
                return
        except click.ClickException:
            raise
        except Exception as e:
            log.debug(f"HLS DRM prefetch failed for {track.id}: {e!r}")

    if track.data.get("ism"):
        try:
            manifest = track.data["ism"].get("manifest")
            if manifest is not None:
                track.drm = ISM.get_drm(manifest.xpath(".//ProtectionHeader"))
        # a swallowed error here means the track silently gets no DRM, so it must be loud
        except Exception as e:
            log.warning(f"ISM DRM extraction failed for {track.id}: {e!r}")
