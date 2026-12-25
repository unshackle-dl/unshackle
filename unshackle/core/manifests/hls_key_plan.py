"""The EXT-X-KEY plan of an HLS track: the tag, Key ID and DRM of each keyed span of its wanted segments."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from threading import Event
from typing import Any, TypeGuard
from urllib.parse import urljoin
from uuid import NAMESPACE_URL, UUID, uuid5

import click
import m3u8
import requests
from m3u8 import M3U8

from unshackle.core import plugins
from unshackle.core.cdm.choice import drm_system
from unshackle.core.cdm.detect import cdm_system
from unshackle.core.constants import DOWNLOAD_ALL_DRM, AnyTrack
from unshackle.core.drm import DRM_T, CustomDRM, PlayReady, Widevine, drm_type_name, own_cipher
from unshackle.core.drm.cenc import PLACEHOLDER_KIDS, cenc_key, init_pssh_kid, is_clear_init
from unshackle.core.drm.custom import PEER_KEYS, not_over_remote, wrong_key
from unshackle.core.drm.sample_aes import SampleAES
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.hls_keys import KeySpan, ReadInit, identity_sample_aes, key_spans, keyformat, uri_key
from unshackle.core.manifests.segment_pipeline import license_drm, licensing
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.session import NETWORK_ERRORS, failure_reason, failure_response
from unshackle.core.tracks.track import DownloadContext, Track

log = logging.getLogger("HLS")

KEY_FETCHES = ThreadPoolExecutor(8, thread_name_prefix="hls-key")
"""One pool for all tracks: the host of the keys is no CDN, so it gets at most 8 requests at the same time."""


def host_down(error: BaseException) -> bool:
    """Whether a content key request failed on a server error or on the network, not on a refusal such as 403 or 429."""
    status = getattr(failure_response(error), "status_code", None)
    if status is not None:
        return status >= 500
    # a requests RetryError has no response, only the status in its text
    network = isinstance(error.__cause__ or error, (requests.RequestException, *NETWORK_ERRORS))
    return network and "too many 429" not in str(error)


TagAt = tuple[str, str | None, tuple[tuple[str, Any], ...], UUID | None]


def tag_at(key: m3u8.model.Key, kid: UUID | None) -> TagAt:
    """The pair of tag and Key ID by which a plan holds a DRM.

    It reads the extra attributes too: `str(key)` leaves out KEYID, and an m3u8 tag object is not hashable.
    """
    return str(key), key.base_uri, tuple(sorted(key._extra_params.items())), kid


def segment_key(
    keys: list[m3u8.model.Key], cdm: object, drm_preference: str | None = None, fmp4: bool = False
) -> m3u8.Key | None:
    """The EXT-X-KEY of a span that unshackle uses: one of the preferred plugin, else one the CDM can license first.

    None for METHOD=NONE. `fmp4` is true for a span with an init segment.
    """
    preferred = plugins.get(drm_preference)
    if preferred and (
        claimed := [key for key in keys if key.method == "NONE" or keyformat(key) in preferred.keyformats]
    ):
        return HLS.get_supported_key(claimed, fmp4)
    if cdm and (cdm_keys := HLS.filter_keys_for_cdm(keys, cdm, drm_preference)):
        return HLS.get_supported_key(cdm_keys, fmp4)
    return HLS.get_supported_key(keys, fmp4)


def claimed_plugin(key: m3u8.model.Key) -> plugins.DrmPlugin | None:
    """The DRM plugin that claims the KEYFORMAT of `key`, which names no CENC system."""
    return None if cenc_key(key) else plugins.claiming(key.keyformat)


def uri_kid(key: m3u8.model.Key) -> UUID:
    """The stand-in Key ID of a tag: a hash of its key URI, for a span with no init segment or with a placeholder init
    Key ID."""
    return uuid5(NAMESPACE_URL, urljoin(key.base_uri or "", key.uri or ""))


def served_key(span: KeySpan, served: dict[UUID, CustomDRM]) -> m3u8.model.Key | None:
    """The tag of a span whose `uri_kid` names a keys-only DRM in `served`: a span with no init segment, or one whose
    init segment has a placeholder Key ID."""
    if not served:
        return None
    return next((key for key in span.keys if key and uri_kid(key) in served), None)


def no_key_id(track: Track, plugin: plugins.DrmPlugin) -> click.ClickException:
    """The coded stop of an init segment that names no real Key ID for a tag that `plugin` claims."""
    return coded(
        click.ClickException(f"The init segment of track {track.id} names no Key ID for its {plugin.label} key tag"),
        APIErrorCode.DRM_ERROR,
    )


def claimed_drm(track: Track, plugin: plugins.DrmPlugin, key: m3u8.model.Key, kid: UUID | None) -> CustomDRM:
    """The DRM of `plugin` for its tag `key` with the init Key ID `kid`; a coded ClickException when `kid` is no real one.

    With the `uri_kid` of the tag it never reaches a vault.
    """
    if kid is None or kid in PLACEHOLDER_KIDS:
        raise no_key_id(track, plugin)
    return CustomDRM(plugin.id, kids=[kid], data={"uri": key.uri}, vaulted=kid != uri_kid(key))


@dataclass
class ClaimedTag:
    """The init segments of the wanted spans under one EXT-X-KEY tag that a DRM plugin claims, by tag URI.

    `plugin` claims the tag. `lone` is true while the playlist holds exactly one tag of the plugin. `kids` holds the
    Key IDs that `HLS.tag_kids` read from the init segments, from the first read on.
    """

    inits: list[m3u8.model.InitializationSection]
    plugin: plugins.DrmPlugin
    lone: bool
    kids: list[UUID] | None = None


def real_kid(kid: UUID | None) -> TypeGuard[UUID]:
    """Whether `kid` is a real Key ID: not None and no placeholder."""
    return kid is not None and kid not in PLACEHOLDER_KIDS


def claimed_key(key: m3u8.model.Key | None, plugin: plugins.DrmPlugin) -> bool:
    """Whether `key` is an EXT-X-KEY tag that encrypts with a KEYFORMAT that `plugin` claims; a METHOD=NONE tag is none."""
    return key is not None and key.method != "NONE" and keyformat(key) in plugin.keyformats


def claimed_tags(manifest: M3U8, wanted_segments: list[Any]) -> dict[str, ClaimedTag]:
    """The init segments of the wanted segments under each EXT-X-KEY tag that a DRM plugin claims, by tag URI.

    The pssh boxes of an init segment name the content key of a track only under the one tag of the plugin (`ClaimedTag.lone`),
    for the reason that `HLS.tag_kids` gives.
    """
    tags = [key for key in manifest.keys or [] if key and key.method != "NONE"]
    found = {plugin.id: plugin for tag in tags if (plugin := plugins.claiming(keyformat(tag)))}
    claimed: dict[str, ClaimedTag] = {}
    if not found:
        return claimed
    spans = key_spans(manifest, wanted_segments)
    for plugin in found.values():
        uris = {key.uri for key in tags if claimed_key(key, plugin)}
        for uri in uris:
            inits: list[m3u8.model.InitializationSection] = []
            for span in spans:
                if span.init_section and span.init_section not in inits and uri in {k.uri for k in span.keys if k}:
                    inits.append(span.init_section)
            if inits:
                claimed[uri] = ClaimedTag(inits, plugin, len(uris) == 1)
    return claimed


def claimed_kid(
    track: Track,
    init_section: m3u8.model.InitializationSection,
    claim: ClaimedTag | None,
    read_init: ReadInit,
) -> UUID | None:
    """The Key ID of the init segment of a span under a key tag: its real tenc Key ID, else that of its pssh boxes.

    The pssh boxes count only under the one tag that a DRM plugin claims in a playlist (`claim.lone`, from `claimed_tags`),
    and they must name a Key ID of `HLS.tag_kids`. An init segment whose pssh boxes name none, such as a clear one,
    takes the first of them. Else None or the placeholder stays.
    """
    tenc = HLS.get_track_kid_from_init(track, read_init, init_section)
    if claim is None or not claim.lone or real_kid(tenc):
        return tenc
    if claim.kids is None:
        claim.kids = HLS.tag_kids(claim.inits, track, read_init, one_key=True)
    own = HLS.get_track_kid_from_init(track, read_init, init_section, pssh=True)
    if own is None and claim.kids:
        own = claim.kids[0]
    return own if own in claim.kids else tenc


def clear_init(read_init: ReadInit, init_section: m3u8.model.InitializationSection) -> bool:
    """Whether the init segment is clear: it holds no encrypted sample entry and no tenc box."""
    return is_clear_init(read_init(init_section) or b"")


def stand_in_kid(
    track: Track,
    init_section: m3u8.model.InitializationSection,
    key: m3u8.model.Key,
    tags: dict[str, ClaimedTag],
    read_init: ReadInit,
    served: Iterable[UUID] = (),
) -> UUID | None:
    """The Key ID of the init segment of a span under `key` (`claimed_kid`), else the stand-in Key ID of the tag.

    An init segment with an all-zero tenc box names none: FFprobe gives the Key ID of all zeros, or nothing. Under two
    or more tags of the plugin it takes the stand-in Key ID of its tag, and so does one whose tag the server licensed
    (`served` holds its stand-in Key ID). A clear init segment takes none: it is not encrypted. An init segment that
    cannot be read, and a placeholder one whose pssh boxes name the Key ID of an init segment under another tag of the
    plugin, raise `no_key_id`: the second names the key of the other tag.
    """
    claim = tags.get(key.uri)
    kid = claimed_kid(track, init_section, claim, read_init)
    stand_in = uri_kid(key)
    if real_kid(kid):
        return kid
    if stand_in in served:
        return stand_in
    if claim is None or claim.lone:
        return kid
    data = read_init(init_section) or b""
    if is_clear_init(data):
        return kid
    others = [
        init
        for uri, tag in tags.items()
        if tag.plugin is claim.plugin and uri != key.uri
        for init in tag.inits
        if init != init_section
    ]
    if not data or (
        (own := init_pssh_kid(data)) is not None
        and any(own == HLS.get_track_kid_from_init(track, read_init, init, pssh=True) for init in others)
    ):
        raise no_key_id(track, claim.plugin)
    return stand_in


def served_drms(
    manifest: M3U8, wanted_segments: list[Any], track: Track, plugin: plugins.DrmPlugin, read_init: ReadInit
) -> list[DRM_T]:
    """One DRM of `plugin` for each pair of its key tag and init Key ID, for the server to license.

    A SAMPLE-AES span with no init segment (MPEG-TS, packed audio) gets the DRM of the `uri_kid` of its tag, which
    never reaches a vault, and so does a span whose init segment has a placeholder Key ID under one of two or more
    tags of the plugin. A span with a clear init segment gets none. Raises a coded ClickException for another span
    with no init segment, and for an init segment that names no real Key ID, in its tenc box or in the pssh boxes.
    """
    claimed = claimed_tags(manifest, wanted_segments)
    drms: dict[tuple[str, UUID | None], DRM_T] = {}
    for span in key_spans(manifest, wanted_segments):
        tag = next((key for key in span.keys if claimed_key(key, plugin)), None)
        if tag is None:
            continue
        if span.init_section is None and tag.method != "SAMPLE-AES":
            raise not_over_remote(plugin.label, track.id)
        kid = (
            uri_kid(tag)
            if span.init_section is None
            else stand_in_kid(track, span.init_section, tag, claimed, read_init)
        )
        if kid is None and span.init_section is not None and clear_init(read_init, span.init_section):
            continue
        if (tag.uri, kid) not in drms:
            drms[(tag.uri, kid)] = claimed_drm(track, plugin, tag, kid)
    return list(drms.values())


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
    drms: dict[TagAt, list[DRM_T]] = field(default_factory=dict)
    """The DRM of each pair of tag and init Key ID, then under --all-drm the one that its span offers of the other system."""
    ciphers: dict[UUID, SampleAES] = field(default_factory=dict)
    claimed: dict[str, ClaimedTag] = field(default_factory=dict)
    """The init segments under each EXT-X-KEY tag that a DRM plugin claims, by tag URI (`claimed_tags`)."""
    served: dict[UUID, CustomDRM] = field(default_factory=dict)
    """The keys-only DRM that the server licensed for a claimed tag, by the `uri_kid` of the tag.

    The tag covers a span with no init segment, or one whose init segment has a placeholder Key ID.
    """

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
        becomes its DRM, as does a keys-only DRM from the server. A keys-only DRM of a stand-in Key ID keeps the tags: its
        tag takes it in place of a plugin, with or without an init segment. A preference that names a DRM plugin keeps the
        tags and never bridges. `claimed_tags` runs before that, because the drop clears the tags.
        Raises NotImplementedError for a keyed span with no EXT-X-KEY tag that unshackle can use, and for a METHOD=NONE
        span that shares its init segment with a span under a tag that a DRM plugin claims (`HLS.clear_shares_init`).
        """
        drm = track.get_drm_for_cdm(cdm) if track.drm else None
        stub = None
        system = drm_system(track.drm_preference) or cdm_system(cdm)
        served = {
            held.kids[0]: held
            for held in track.drm or []
            if isinstance(held, CustomDRM) and held.plugin is PEER_KEYS and not held.vaulted
        }
        keys_only = isinstance(drm, CustomDRM) and drm.plugin is PEER_KEYS and not served
        claimed = claimed_tags(manifest, wanted_segments)
        if drm is None and bridge and system in ("widevine", "playready"):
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
        elif (
            keys_only or (isinstance(drm, (Widevine, PlayReady)) and not plugins.get(track.drm_preference))
        ) and HLS.drop_unsupported_keys(manifest):
            log.debug(f"{track.id}: its key tags name key systems unshackle cannot license, using the DRM of the track")

        spans = key_spans(manifest, wanted_segments)
        keys = {
            span.start: served_key(span, served)
            or segment_key(span.keys, cdm, track.drm_preference, span.init_section is not None)
            for span in spans
            if span.keys
        }
        claiming = {start: plugin for start, key in keys.items() if key and (plugin := claimed_plugin(key))}
        shared = [s for s in spans if s.init_section and (s.start in claiming or not HLS.encrypts(s.keys))]
        if claiming and HLS.clear_shares_init(shared):
            label = next(iter(claiming.values())).label
            raise NotImplementedError(
                f"The METHOD=NONE segments of track {track.id} share the init segment of its {label} key tag"
            )
        first_init = next((segment.init_section for segment in wanted_segments if segment.init_section), None)
        return cls(
            track,
            session,
            read_init,
            spans,
            keys,
            drm,
            first_init,
            claimed=claimed,
            served=served,
        )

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
        """The Key ID of the init segment of a span under `key`; an AES-128 or identity key has none.

        On a span with no init segment (MPEG-TS, packed audio), a SAMPLE-AES tag that a DRM plugin claims, or whose
        keys-only DRM the server licensed, has the `uri_kid` of the tag.
        Under the one such tag of the playlist, an init segment whose tenc box names no Key ID takes the Key ID of the
        pssh boxes. Under two or more tags, and when the server licensed the tag, a placeholder Key ID takes the
        `uri_kid` of the tag, a clear init segment takes none, and `stand_in_kid` names the two stops.
        `read_init` reads the init segments in place of the reader of the plan.
        """
        if uri_key(key):
            return None
        if init_section is None:
            served = uri_kid(key) in self.served
            return uri_kid(key) if key.method == "SAMPLE-AES" and (served or claimed_plugin(key)) else None
        return stand_in_kid(self.track, init_section, key, self.claimed, read_init or self.read_init, self.served)

    def key_drm(
        self, key: m3u8.model.Key, kid: UUID | None, init_section: m3u8.model.InitializationSection | None = None
    ) -> tuple[DRM_T, bool]:
        """The DRM of `key` with the Key ID `kid` of `init_section`, and whether this call built it.

        A tag whose keys-only DRM the server licensed gets that DRM, with the tag URI in its data for the export, and a
        tag that a DRM plugin claims its `claimed_drm`.
        Under --all-drm the tags of the other system in the same span give its alternate.
        """
        at = tag_at(key, kid)
        if at in self.drms:
            return self.drms[at][0], False
        if kid is not None and kid in self.served:
            self.served[kid].data.setdefault("uri", key.uri)
            drm: DRM_T = self.served[kid]
        elif plugin := claimed_plugin(key):
            drm = claimed_drm(self.track, plugin, key, kid)
            if kid == uri_kid(key):
                log.debug(f"{self.track.id}: the {plugin.label} key of {key.uri} has no Key ID, so no vault holds it")
        elif identity_sample_aes(key):
            drm = SampleAES.from_m3u_key(key, self.session)
        else:
            drm = HLS.get_drm(key, self.session, **({"kid": kid} if kid else {}))
        self.drms[at] = [drm]
        if DOWNLOAD_ALL_DRM.is_set() and isinstance(drm, (Widevine, PlayReady)):
            spans = (span for span in self.spans if key in span.keys and span.init_section == init_section)
            tags = [tag for span in spans for tag in span.keys]
            self.drms[at] += HLS.alternate_drm(tags, drm, self.session, kid)
        return drm, True

    def fetch_keys(self, ctx: DownloadContext) -> None:
        """Fetch the content key of each AES-128 tag that has a key URL, so that `key_drm` finds it in the cache.

        The first key goes alone, so a refused token costs one request and the HTTP session has its default
        User-Agent before the threads read it. An error of a later key drops the keys that still wait, and
        `failed` drops the one that a pool thread takes before this thread can cancel it. `switch` then fetches each
        missing key on its own, because a host can refuse only the parallel requests. A host that is down fails the
        track here, so that it does not get the retries of each content key again.
        """
        tags = {
            tag_at(key, None): key
            for key in self.keys.values()
            if key
            and key.method == "AES-128"
            and key.uri
            and not key.uri.startswith("data:")
            and not claimed_plugin(key)
        }
        if tags:
            with licensing(ctx):
                self.key_drm(next(iter(tags.values())), None)
        failed = Event()

        def fetch_key(key: m3u8.model.Key) -> None:
            if failed.is_set():
                return
            try:
                self.key_drm(key, None)
            except Exception:
                failed.set()
                raise

        fetches = [KEY_FETCHES.submit(fetch_key, key) for at, key in tags.items() if at not in self.drms]
        wait(fetches, return_when=FIRST_EXCEPTION)
        wait([fetch for fetch in reversed(fetches) if not fetch.cancel()])
        errors = [error for fetch in fetches if not fetch.cancelled() and (error := fetch.exception())]
        if errors:
            log.debug(f"{len(errors)} of {len(fetches)} parallel key requests failed: {failure_reason(errors[0])}")
            if host_down(errors[0]):
                with licensing(ctx):
                    raise errors[0]

    def span_drms(self, drm: DRM_T) -> list[DRM_T] | None:
        """The DRM objects that are alternatives for the span of `drm`, `drm` first; None when no EXT-X-KEY tag gave it."""
        return next((drms for drms in self.drms.values() if drms[0] is drm), None)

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
        drm, _ = self.key_drm(key, kid, span.init_section)
        if isinstance(drm, (Widevine, PlayReady)):
            for held in self.track.drm or []:
                drm.content_keys.update(getattr(held, "content_keys", None) or {})
        self.drm = drm
        self.track.drm = self.span_drms(drm)
        if not isinstance(drm, (Widevine, PlayReady, CustomDRM)):
            return
        license_drm(self.track, drm, ctx, kid)
        self.drm = self.cipher(drm, key, span.init_section)

    def license_later(self, ctx: DownloadContext) -> None:
        """License each later pair of EXT-X-KEY tag and init Key ID once; of a claimed tag, only each DRM the merge switches to.

        It fetches no AES-128 or identity key: a licence-only run needs none.
        """
        self.license_spans(ctx, every=True)

    def switch(
        self,
        ctx: DownloadContext,
        key: m3u8.model.Key,
        previous: DRM_T | None,
        map_data: tuple[m3u8.model.InitializationSection, bytes] | None,
    ) -> DRM_T:
        """The licensed DRM of `key` for the init segment in `map_data`, with the content keys of `previous` as well.

        The Key ID comes from the init bytes the merge holds, and from each other init segment under the tag through
        the reader of the plan. Only content keys of the same DRM system carry over.
        """
        init_section, init_data = map_data or (None, b"")
        drm, _ = self.licensed(
            ctx, key, init_section, lambda at: init_data if at == init_section else self.read_init(at)
        )
        if (
            isinstance(drm, (Widevine, PlayReady))
            and isinstance(previous, (Widevine, PlayReady))
            and isinstance(previous, type(drm))
        ):
            for prev_kid, prev_key in previous.content_keys.items():
                drm.content_keys.setdefault(prev_kid, prev_key)
        return self.cipher(drm, key, init_section)

    def licensed(
        self,
        ctx: DownloadContext,
        key: m3u8.model.Key,
        init_section: m3u8.model.InitializationSection | None,
        read_init: ReadInit | None = None,
    ) -> tuple[DRM_T, UUID | None]:
        """The DRM of `key` for `init_section` and its init Key ID; a pair of tag and Key ID gets one licence."""
        with licensing(ctx):
            kid = self.kid(key, init_section, read_init)
            drm, new = self.key_drm(key, kid, init_section)
        if new:
            license_drm(self.track, drm, ctx, kid, span_drms=self.span_drms(drm))
        return drm, kid

    def check_keys(self, ctx: DownloadContext) -> None:
        """Stop the track before its download when a decrypter would lack a content key, or get two for one Key ID.

        A bridge stub needs the key of each of its Key IDs. Each other DRM the merge switches to gets its licence here
        (`license_spans`): the DRM the merge keeps over a claimed span must hold the init Key ID of that span, and two
        claimed tags that give one init Key ID two content keys cannot both decrypt it. Two tags over an init segment with a placeholder
        Key ID each take the stand-in Key ID of their tag, so they share none.
        """
        used: Sequence[tuple[Widevine | PlayReady | CustomDRM, UUID]] = (
            [(bridged, kid) for kid in bridged.kids] if (bridged := self.bridged) else self.license_spans(ctx)
        )
        held: dict[UUID, str] = {}
        for drm, kid in used:
            if (key := drm.content_keys.get(kid)) is None:
                raise drm.Exceptions.CEKNotFound(f"No content key for KID {kid.hex} of track {self.track.id}")
            if held.setdefault(kid, key.lower()) != key.lower():
                raise wrong_key(drm_type_name(drm), kid, self.track.id)

    def license_spans(self, ctx: DownloadContext, every: bool = False) -> list[tuple[CustomDRM, UUID]]:
        """License each DRM the merge switches to, in span order; return each claimed DRM with the init Key ID of each span it keeps.

        The merge switches the DRM only where the EXT-X-KEY tag changes. With `every` a later init Key ID under the tag
        in force gets its licence too, except under a claimed tag. An AES-128 or identity tag fetches no key here. Under
        a claimed tag in force, an encrypted init segment that names no real Key ID keeps the stop of `claimed_drm`.
        """
        used: list[tuple[CustomDRM, UUID]] = []
        current: m3u8.model.Key | None = None
        drm: DRM_T | None = None
        for span in self.spans:
            if span.start not in self.keys:
                continue
            key = self.keys[span.start]
            switches = key != current
            current = key
            if key is None or uri_key(key):
                continue
            plugin = claimed_plugin(key)
            if switches or (every and not plugin):
                drm, kid = self.licensed(ctx, key, span.init_section)
            elif plugin:
                with licensing(ctx):
                    kid = self.kid(key, span.init_section)
                    if not real_kid(kid) and not clear_init(self.read_init, span.init_section):
                        raise no_key_id(self.track, plugin)
            else:
                continue
            if plugin and real_kid(kid):
                assert isinstance(drm, CustomDRM)
                used.append((drm, kid))
        return used

    def cipher(
        self, drm: DRM_T, key: m3u8.model.Key, init_section: m3u8.model.InitializationSection | None = None
    ) -> DRM_T:
        """The SampleAES of the content key of a plugin DRM licensed by its key URI, which decrypts its segments; else `drm`.

        Only a span with no init segment gets the cipher: a span with one keeps the DRM, which decrypts each merged
        span, also when its init Key ID is a stand-in. Its IV is the IV of the tag, else the one the licence put in
        `data["iv"]`. Each content key keeps one SampleAES, so a switch back to it skips the decode check.
        """
        if isinstance(drm, CustomDRM) and not drm.vaulted and init_section is None:
            kid = drm.kids[0]
            if kid not in self.ciphers:
                cipher = self.ciphers[kid] = SampleAES(drm.content_keys[kid], key.iv or drm.data.get("iv"))
                cipher.licence_iv = not key.iv and bool(drm.data.get("iv"))
            return self.ciphers[kid]
        return drm

    def first_kid(self) -> UUID | None:
        """The Key ID of the first wanted init segment, under the claimed tag that holds it as `kid` reads it.

        None for a keys-only DRM: the server read the Key ID of the track, so the licence step takes the first Key ID
        of the DRM.
        """
        if not self.first_init or (isinstance(self.drm, CustomDRM) and self.drm.plugin is PEER_KEYS):
            return None
        claim = next((held for held in self.claimed.values() if self.first_init in held.inits), None)
        return claimed_kid(self.track, self.first_init, claim, self.read_init)

    def single_init(self, wanted_segments: list[Any], blocks: bool = False) -> bool:
        """Whether every wanted segment shares one init segment and one EXT-X-KEY tag, with no discontinuity.

        With `blocks` a discontinuity is no reason against it.

        Only then does the track merge into a single file with one init segment and one set of content keys, which
        segment-by-segment decryption needs. A cipher that is not CENC decrypts every segment alike, so it needs neither
        an init segment nor an EXT-X-KEY tag.
        """
        if len(self.spans) != 1 or (not blocks and any(segment.discontinuity for segment in wanted_segments[1:])):
            return False
        span = self.spans[0]
        return own_cipher(self.drm) or (bool(span.init_section) and (not span.keys or self.first is not None))
