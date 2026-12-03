"""The EXT-X-KEY plan of an HLS track: the tag, Key ID and DRM of each keyed span of its wanted segments."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import m3u8
from m3u8 import M3U8

from unshackle.core.cdm.choice import drm_system
from unshackle.core.cdm.detect import cdm_system
from unshackle.core.constants import DOWNLOAD_ALL_DRM, AnyTrack
from unshackle.core.drm import DRM_T, PlayReady, Widevine, own_cipher
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.hls_keys import KeySpan, ReadInit, key_spans
from unshackle.core.manifests.segment_pipeline import license_drm, licensing
from unshackle.core.tracks.track import DownloadContext


def segment_key(keys: list[m3u8.model.Key], cdm: object, drm_preference: str | None = None) -> m3u8.Key | None:
    """The EXT-X-KEY of a span that unshackle uses, one the CDM can license first; None for METHOD=NONE."""
    if cdm and (cdm_keys := HLS.filter_keys_for_cdm(keys, cdm, drm_preference)):
        return HLS.get_supported_key(cdm_keys)
    return HLS.get_supported_key(keys)


@dataclass
class HlsKeyPlan:
    """Which EXT-X-KEY tag, Key ID and DRM decrypt each keyed span of the wanted segments of an HLS track.

    `keys` maps the start of each keyed span to its EXT-X-KEY tag. `drm` is the DRM in force before the first
    tag: the track's own DRM or a FairPlay bridge stub, until `license` puts the DRM of the first tag in its place.
    Each pair of tag and init Key ID gets one DRM and one licence.
    """

    track: AnyTrack
    session: Any
    read_init: ReadInit
    spans: list[KeySpan]
    keys: dict[int, m3u8.model.Key | None]
    drm: DRM_T | None
    first_init: m3u8.model.InitializationSection | None = None
    drms: dict[tuple[str, str | None, tuple[tuple[str, Any], ...], UUID | None], DRM_T] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        manifest: M3U8,
        wanted_segments: list[Any],
        track: AnyTrack,
        cdm: object,
        bridge: bool,
        read_init: ReadInit,
        session: Any,
    ) -> HlsKeyPlan:
        """The plan of `wanted_segments`, which bridges a track with no DRM when `bridge` is true.

        A bridged track, or one whose own DRM stands in, loses the EXT-X-KEY tags of `manifest`, and the bridge stub
        becomes its DRM. Raises NotImplementedError for a keyed span with no EXT-X-KEY tag that unshackle can use.
        """
        log = logging.getLogger("HLS")
        drm = track.get_drm_for_cdm(cdm) if track.drm else None
        stub = None
        if drm is None and bridge and (system := drm_system(track.drm_preference) or cdm_system(cdm)):
            kids = HLS.get_bridge_kids(manifest, wanted_segments, track, read_init)
            stub = HLS.bridge_stub(system, kids) if kids else None
        if stub:
            HLS.drop_unsupported_keys(manifest)
            drm = stub
            track.drm = [stub]
            log.debug(
                f"{track.id}: licensing key IDs {', '.join(kid.hex for kid in stub.kids)} "
                f"of its init segments as {stub.NAME}"
            )
        elif isinstance(drm, (Widevine, PlayReady)) and HLS.drop_unsupported_keys(manifest):
            log.debug(f"{track.id}: its key tags name key systems unshackle cannot license, using the DRM of the track")

        spans = key_spans(manifest, wanted_segments)
        keys = {span.start: segment_key(span.keys, cdm, track.drm_preference) for span in spans if span.keys}
        first_init = next((segment.init_section for segment in manifest.segments if segment.init_section), None)
        return cls(track, session, read_init, spans, keys, drm, first_init)

    @property
    def first(self) -> m3u8.model.Key | None:
        """The first EXT-X-KEY tag of the wanted segments that is not METHOD=NONE."""
        return next((key for key in self.keys.values() if key), None)

    @property
    def bridged(self) -> Widevine | PlayReady | None:
        """The DRM in force when it is a bridge stub, of this run or preset by the server."""
        return self.drm if isinstance(self.drm, (Widevine, PlayReady)) and self.drm.bridged else None

    def kid(
        self,
        key: m3u8.model.Key,
        init_section: m3u8.model.InitializationSection | None,
        read_init: ReadInit | None = None,
    ) -> UUID | None:
        """The Key ID of the init segment of a span under `key`; an AES-128 key, or a span with no init, has none."""
        if key.method == "AES-128" or init_section is None:
            return None
        return HLS.get_track_kid_from_init(self.track, read_init or self.read_init, init_section)

    def key_drm(self, key: m3u8.model.Key, kid: UUID | None) -> tuple[DRM_T, bool]:
        """The DRM of `key` with the init Key ID `kid`, and whether this call built it.

        The cache reads the extra attributes of the tag too: `str(key)` leaves out KEYID, and an m3u8 tag object is not
        hashable.
        """
        at = (str(key), key.base_uri, tuple(sorted(key._extra_params.items())), kid)
        if at in self.drms:
            return self.drms[at], False
        drm = self.drms[at] = HLS.get_drm(key, self.session, **({"kid": kid} if kid else {}))
        return drm, True

    def license(self, ctx: DownloadContext) -> None:
        """License the DRM in force at the first wanted segment.

        The DRM of the first EXT-X-KEY tag replaces the track's DRM and keeps its content keys; under --all-drm the
        tag of the other system joins it. Without an EXT-X-KEY tag it licenses the track's own DRM, a bridge stub once
        per Key ID.
        """
        span = next((span for span in self.spans if self.keys.get(span.start)), None)
        if span is None:
            bridged = self.bridged
            for kid in bridged.kids if bridged else (None,):
                license_drm(self.track, self.drm, ctx, kid, probe=self.first_kid)
            return
        key = self.keys[span.start]
        assert key is not None
        kid = self.kid(key, span.init_section)
        drm, _ = self.key_drm(key, kid)
        if isinstance(drm, (Widevine, PlayReady)):
            for held in self.track.drm or []:
                drm.content_keys.update(getattr(held, "content_keys", None) or {})
        self.drm = drm
        self.track.drm = [drm]
        if not isinstance(drm, (Widevine, PlayReady)):
            return
        if DOWNLOAD_ALL_DRM.is_set():
            tags = {id(tag): tag for span in self.spans for tag in span.keys if tag}
            self.track.drm += HLS.alternate_drm(list(tags.values()), drm, self.session, kid)
        license_drm(self.track, drm, ctx, kid)

    def license_later(self, ctx: DownloadContext) -> None:
        """License each later pair of EXT-X-KEY tag and init Key ID once.

        It fetches no AES-128 key: a licence-only run needs none.
        """
        for span in self.spans:
            key = self.keys.get(span.start)
            if key is None or key.method == "AES-128":
                continue
            kid = self.kid(key, span.init_section)
            drm, new = self.key_drm(key, kid)
            if new:
                license_drm(self.track, drm, ctx, kid)

    def switch(
        self,
        ctx: DownloadContext,
        key: m3u8.model.Key,
        previous: DRM_T | None,
        map_data: tuple[m3u8.model.InitializationSection, bytes] | None,
    ) -> DRM_T:
        """The licensed DRM of `key` for the init segment in `map_data`, with the content keys of `previous` as well.

        The Key ID comes from the init bytes the merge holds. A pair of tag and Key ID gets one licence, and only
        content keys of the same DRM system carry over.
        """
        init_section, init_data = map_data or (None, b"")
        with licensing(ctx):
            kid = self.kid(key, init_section, lambda _: init_data)
            drm, new = self.key_drm(key, kid)
        if new:
            license_drm(self.track, drm, ctx, kid)
        if (
            isinstance(drm, (Widevine, PlayReady))
            and isinstance(previous, (Widevine, PlayReady))
            and isinstance(previous, type(drm))
        ):
            for prev_kid, prev_key in previous.content_keys.items():
                drm.content_keys.setdefault(prev_kid, prev_key)
        return drm

    def first_kid(self) -> UUID | None:
        """The Key ID of the first init segment of the playlist."""
        if not self.first_init:
            return None
        return HLS.get_track_kid_from_init(self.track, self.read_init, self.first_init)

    def single_init(self, wanted_segments: list[Any]) -> bool:
        """Whether every wanted segment shares one init segment and one EXT-X-KEY tag, with no discontinuity.

        Only then does the track merge into a single file with one init segment and one set of content keys, which
        segment-by-segment decryption needs. A cipher that is not CENC decrypts every segment alike, so it needs neither
        an init segment nor an EXT-X-KEY tag.
        """
        if len(self.spans) != 1 or any(segment.discontinuity for segment in wanted_segments[1:]):
            return False
        span = self.spans[0]
        return own_cipher(self.drm) or (bool(span.init_section) and (not span.keys or self.first is not None))
