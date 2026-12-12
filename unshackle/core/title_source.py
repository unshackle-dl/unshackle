"""Where a download takes its titles, tracks, chapters and content keys from: a Service, a remote session or an import."""

from __future__ import annotations

import logging
from abc import ABCMeta, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from http.cookiejar import CookieJar
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol
from uuid import UUID

import click
import requests

from unshackle.core import plugins
from unshackle.core.constants import AnyTrack
from unshackle.core.credential import Credential
from unshackle.core.drm import DRM_T
from unshackle.core.title_cacher import TitleCacher, get_account_hash
from unshackle.core.titles import Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks
from unshackle.core.utilities import declared_kwargs

if TYPE_CHECKING:
    from unshackle.core.drm.cbcs import SampleDecrypter
    from unshackle.core.remote_service import ServerVault


class KeyArrival(Enum):
    """How the content keys of a title source reach dl.

    ``CALLBACK``: dl's CDM licenses each track through the source's licence callbacks. ``SERVER``: the server CDM
    licenses, and dl asks ``ServerKeySource.license_track``. ``EXPORT``: the keys come in the export file.
    """

    CALLBACK = "callback"
    SERVER = "server"
    EXPORT = "export"

    @property
    def needs_no_cdm(self) -> bool:
        """True when the keys arrive with no licence from dl's own CDM: from the server or the export."""
        return self is not KeyArrival.CALLBACK


class CacheIdentity(NamedTuple):
    """The cache and the keys that the title and metadata caches file the entries of a source under."""

    cacher: TitleCacher | None
    title_id: str | None
    region: str | None
    account_hash: str | None


@dataclass(frozen=True)
class HeldKeys:
    """The content keys a server key source holds for one track, where each came from, and the DRM they go on.

    A content key whose KID is in ``vault_kids`` came from a server vault and stays unproven until a decode passes;
    any other came from a licence. The content keys go on a stub of ``system`` that names ``kids``, a FairPlay
    bridge stub when ``bridged``, or on the track's own DRM when ``own_drm`` and the track has one. A ``system`` that
    is not a CDM system is the DRM type of a keys-only DRM, which only the server licenses. ``file_key``
    is the content key of a whole-file cipher. ``ivs`` maps each stand-in KID (of a ``SAMPLE-AES`` key tag with no init
    segment, or of a tag over an init segment with a placeholder Key ID) to the IV its licence gave, or None.
    """

    keys: dict[UUID, str] = field(default_factory=dict)
    vault_kids: frozenset[UUID] = frozenset()
    system: str = "widevine"
    kids: tuple[UUID, ...] = ()
    bridged: bool = False
    own_drm: bool = False
    file_key: str | None = None
    ivs: dict[UUID, str | None] = field(default_factory=dict)


@dataclass(frozen=True)
class KeyBatch:
    """The content keys of the tracks of one title by track id, and the ids of the tracks asked for keys that got none."""

    tracks: dict[str, HeldKeys] = field(default_factory=dict)
    unanswered: frozenset[str] = frozenset()


class ServerKeySource(Protocol):
    """A title source whose content keys dl gets before ``prepare_drm``: a remote session or an import."""

    @property
    def key_arrival(self) -> KeyArrival:
        """``SERVER`` or ``EXPORT`` when dl licenses with no CDM of its own, else ``CALLBACK``."""

    @property
    def server_cdm_type(self) -> str:
        """``widevine`` or ``playready``: the DRM system the keys came from."""

    @property
    def local_cdm(self) -> Any:
        """The CDM of this machine for a track ``licenses_locally`` names, or None."""

    def batch_keys(self, title: Title_T) -> KeyBatch:
        """The content keys the server or the export holds for the tracks of ``title``."""

    def licenses_locally(self, track: AnyTrack) -> bool:
        """True when this machine's own CDM licenses ``track`` instead of the server."""

    def license_track(self, track: AnyTrack, drm: Any, kid: UUID | None = None) -> HeldKeys | None:
        """The content keys the server licenses for ``drm`` of ``track``, or None when it hands ``track`` to this machine's CDM.

        Call it only for a track ``licenses_locally`` does not name; after None, it names the track. ``kid`` is
        the KID the answer must hold. A failed request or an answer without that content key hands the track to
        this machine only when the service's own ``cdm`` entry named its device. Otherwise it, a track with no
        header and a refusal this machine cannot take over raise a DRM_ERROR ClickException.
        """

    def license_file(self, track: AnyTrack) -> str:
        """The content key the server licenses for the whole-file cipher of ``track``; a refusal raises."""

    @property
    def server_vault(self) -> ServerVault | None:
        """The server's vaults, which take the content keys a decrypt proved, or None."""


class TitleSource(metaclass=ABCMeta):
    """The titles, tracks, chapters and content keys of one download, as dl reads them.

    Its three adapters are ``Service``, the remote client (``RemoteService``) and the import (``ImportService``).
    ``server_keyformats`` holds the EXT-X-KEY KEYFORMAT values whose tags the server licenses for a remote session.
    dl asks the source what it can do (``key_arrival``, ``key_source``, ``cache_identity``, ``login_cookies``).
    """

    NO_SUBTITLES: bool = False
    ANIME: bool = False
    METADATA_PROVIDER: str | None = None
    DAILY: bool = False
    LICENSE_FIRST: bool = False

    ctx: click.Context
    log: logging.Logger
    session: requests.Session
    credential: Credential | None = None
    cookie_file: str | None = None
    current_region: str | None = None
    title_cache: TitleCacher | None = None
    server_keyformats: frozenset[str] = frozenset()

    @property
    def key_arrival(self) -> KeyArrival:
        """How the content keys of this source reach dl."""
        return KeyArrival.CALLBACK

    @property
    def key_source(self) -> ServerKeySource | None:
        """The source dl asks for content keys and vault answers before ``prepare_drm``, or None when only the licence callbacks give keys."""
        return None

    @property
    def login_cookies(self) -> CookieJar | None:
        """The cookies dl saves to the profile's cookie file after each title, or None when the login is not on this machine."""
        return None

    def cache_identity(self) -> CacheIdentity:
        """The cache, and the title ID, region and account that this source files its cached titles and metadata under.

        A service keeps its title ID in ``title`` or ``title_id``, whichever it sets.
        """
        if hasattr(self, "title"):
            title_id = self.title
        elif hasattr(self, "title_id"):
            title_id = self.title_id
        else:
            title_id = None
        account = get_account_hash(self.credential, self.cookie_file)
        return CacheIdentity(self.title_cache, title_id, self.current_region, account)

    @abstractmethod
    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        """Log in, before any title, track or chapter call."""

    def get_widevine_service_certificate(
        self, *, challenge: bytes, title: Title_T, track: AnyTrack
    ) -> bytes | str | None:
        """
        Get the Widevine Service Certificate used for Privacy Mode.

        :param challenge: The service challenge, providing this to a License endpoint should return the
            privacy certificate that the service uses.
        :param title: The current `Title` from get_titles that unshackle processes now. unshackle
            gives this in case it holds data you need, for example for an HTTP request.
        :param track: The current `Track` needing decryption. Provided for same reason as `title`.
        :return: The Service Privacy Certificate as Bytes or a Base64 string. Do not Base64 Encode or
            Decode the data, return as is to reduce unnecessary computations.
        """

    def get_widevine_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes | str | None:
        """
        Get a Widevine License message by sending a License Request (challenge).

        This License message contains the encrypted content keys and will be
        read by the Cdm and decrypted.

        This is a very important request to get correct. A bad, unexpected, or missing
        value in the request can cause the service to detect your CDM device.
        The service can then ban, revoke, disable, or downgrade that device.

        :param challenge: The license challenge from the Widevine CDM.
        :param title: The current `Title` from get_titles that unshackle processes now. unshackle
            gives this in case it holds data you need, for example for an HTTP request.
        :param track: The current `Track` needing decryption. Provided for same reason as `title`.
        :return: The License response as Bytes or a Base64 string. Do not Base64 Encode or
            Decode the data, return as is to reduce unnecessary computations.
        """

    def get_playready_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes | str | None:
        """
        Get a PlayReady License message by sending a License Request (challenge).

        This License message contains the encrypted content keys and will be
        read by the CDM and decrypted.

        This is a very important request to get correct. A bad, unexpected, or missing
        value in the request can cause the service to detect your CDM device.
        The service can then ban, revoke, disable, or downgrade that device.

        :param challenge: The license challenge from the PlayReady CDM.
        :param title: The current `Title` from get_titles that unshackle processes now. unshackle
            gives this in case it holds data you need, for example for an HTTP request.
        :param track: The current `Track` needing decryption. Provided for same reason as `title`.
        :return: The License response as Bytes or a Base64 string. Do not Base64 Encode or
            Decode the data, return as is to reduce unnecessary computations.
        """
        # A service that implements Widevine licensing only still gets PlayReady, with the
        # arguments its own signature declares.
        return self.get_widevine_license(
            **declared_kwargs(self.get_widevine_license, {"challenge": challenge, "title": title, "track": track})
        )

    def get_clearkey_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes | str | dict | None:
        """
        Get a W3C ClearKey License (JWK Set) by sending a License Request (challenge).

        Used for DASH `org.w3.clearkey` tracks. unshackle uses no CDM here: the challenge is
        the W3C EME JSON license request, e.g. ``{"kids": ["<base64url>"], "type": "temporary"}``,
        and the license is a JWK Set, e.g. ``{"keys": [{"kty": "oct", "k": "...", "kid": "..."}]}``.

        :param challenge: The JSON license request bytes to POST to the license server.
        :param title: The current `Title` from get_titles that unshackle processes now. unshackle
            gives this in case it holds data you need, for example for an HTTP request.
        :param track: The current `Track` needing decryption. Provided for same reason as `title`.
        :return: The JWK Set license as a dict, JSON str, or raw bytes. Return None (the default)
            to let the framework POST the challenge to the manifest-provided Laurl, if any.
            Services with no license server can instead pre-populate the DRM object's
            `signatures` in get_tracks.
        """
        return None

    def fairplay_bridge(self) -> Callable[..., Any] | None:
        """The service's ``get_fairplay_bridge_license``, or None: only a service with it gets FairPlay-only tracks bridged.

        The hook gets a PlayReady or Widevine challenge for the key IDs of the init segments, with ``challenge``,
        ``title``, ``track``, ``drm_system`` and the extras of that system's licence callback.
        """
        return getattr(self, "get_fairplay_bridge_license", None)

    @abstractmethod
    def get_titles(self) -> Titles_T:
        """The titles of the title ID."""

    def get_titles_cached(self, title_id: str | None = None) -> Titles_T:
        """The titles as dl uses them: through the title cache and the ``title_map`` where the adapter has them."""
        return self.get_titles()

    @abstractmethod
    def get_tracks(self, title: Title_T) -> Tracks:
        """The tracks of ``title``."""

    @abstractmethod
    def get_chapters(self, title: Title_T) -> Chapters:
        """The chapters of ``title``."""

    def close(self) -> None:
        """Release what the source holds open once dl has finished every title."""

    # Optional sample decryption

    def decrypts_samples(self, track: AnyTrack) -> bool:
        """Whether this service decrypts the cbcs file of `track` after the download, through `get_sample_decrypter`."""
        return False

    def get_sample_decrypter(self, track: AnyTrack, entry: int) -> bytes | SampleDecrypter:
        """The content key, or a `cbcs.SampleDecrypter`, for `stsd` entry `entry` (1-based) of `track`.

        unshackle calls this only for a track `decrypts_samples` names, before TRACK_DOWNLOADED. A remote session
        runs it on the server, so a decrypter that needs a local process works for remote clients too.
        """
        raise NotImplementedError(f"{self.__class__.__name__} does not decrypt samples")

    def sample_decrypter(self, track: AnyTrack) -> Callable[[int], bytes | SampleDecrypter] | None:
        """`get_sample_decrypter` for `track`, when `decrypts_samples` names it."""
        return partial(self.get_sample_decrypter, track) if self.decrypts_samples(track) else None

    # Optional Event methods

    def on_segment_downloaded(self, track: AnyTrack, segment: Path) -> None:
        """
        Called when one of a Track's Segments has finished downloading.

        Parameters:
            track: The Track object that had a Segment downloaded.
            segment: The Path to the downloaded Segment.
        """

    def on_track_downloaded(self, track: AnyTrack) -> None:
        """
        Called once when a Track has finished downloading, after unshackle decrypted it.
        In a licence-only run the track has no file.

        Parameters:
            track: The downloaded Track object.
        """

    def on_track_decrypted(self, track: AnyTrack, drm: DRM_T | None, segment: Path | None = None) -> None:
        """
        Called when a Track has finished decrypting.

        Parameters:
            track: The decrypted Track object.
            drm: The DRM object it decrypted with. None for a track `get_sample_decrypter` decrypted.
            segment: The file that holds one decrypted key or discontinuity range of an HLS track; the merge deletes
                it after the call. None for DASH and ISM tracks and for an HLS track that merged during the download.
        """

    def on_track_repacked(self, track: AnyTrack) -> None:
        """
        Called when a Track has finished repacking.

        Parameters:
            track: The repacked Track object.
        """

    def on_track_multiplex(self, track: AnyTrack) -> None:
        """
        Called immediately before unshackle multiplexes a Track into a Container.

        Note: Right now unshackle multiplexes only MKV containers. In the future
        unshackle can also call this when it multiplexes to other containers like
        MP4 with FFmpeg/mp4box.

        Parameters:
            track: The repacked Track object.
        """


def plugin_licence(source: Any, plugin_id: str) -> Callable[..., Any] | None:
    """The service callback ``get_<plugin_id>_license`` of ``source``, or None.

    A DRM plugin that licenses through the service sends it ``challenge``, ``title`` and ``track``, and ``uri``
    (the URI of its EXT-X-KEY tag) to a callback that declares it.
    """
    return getattr(source, f"get_{plugin_id}_license", None)


@dataclass(frozen=True)
class ServiceCarry:
    """What the licence of a plugin that licenses through the service gets: a call sends a challenge to
    ``get_<id>_license``, and ``certificate()`` returns the answer of ``get_<id>_service_certificate`` (DER
    bytes or base64 text), or None when the service has no such callback.

    ``uri`` is the URI attribute of the EXT-X-KEY tag the DRM licenses, as the playlist writes it. The callback gets
    it only when it declares it.
    """

    source: Any
    plugin_id: str
    title: Any
    track: Any
    uri: str | None = None

    def __call__(self, challenge: bytes) -> Any:
        callback = getattr(self.source, f"get_{self.plugin_id}_license")
        offered = {"challenge": challenge, "title": self.title, "track": self.track, "uri": self.uri}
        return callback(**declared_kwargs(callback, offered, optional={"uri"}))

    def certificate(self) -> Any:
        callback = getattr(self.source, f"get_{self.plugin_id}_service_certificate", None)
        return None if callback is None else callback(title=self.title, track=self.track)


def carry_plugin_licence(source: Any, drm: Any, title: Any, track: Any) -> bool:
    """License the plugin DRM ``drm`` through the service callback of its plugin; False when ``source`` has none."""
    if plugin_licence(source, drm.plugin_id) is None:
        return False
    drm.license(ServiceCarry(source, drm.plugin_id, title, track, drm.data.get("uri")))
    return True


def carried_keyformats(source: Any) -> frozenset[str]:
    """The EXT-X-KEY KEYFORMAT values of the DRM plugins that license through a service callback of ``source``."""
    return frozenset(
        keyformat
        for plugin in plugins.plugins().values()
        if plugin.licensing == "service" and plugin_licence(source, plugin.id)
        for keyformat in plugin.keyformats
    )


def service_licence(source: TitleSource, drm_system: str, **kwargs: Any) -> Any:
    """Call the licence callback of ``source`` for a ``drm_system`` challenge, with the ``kwargs`` it declares.

    A track with a bridged stub goes to ``source.fairplay_bridge()`` with ``drm_system``; any other track goes to
    ``get_playready_license`` or ``get_widevine_license``.
    """
    bridged = any(getattr(drm, "bridged", False) for drm in getattr(kwargs.get("track"), "drm", None) or [])
    hook = source.fairplay_bridge() if bridged else None
    fn = hook or (source.get_playready_license if drm_system == "playready" else source.get_widevine_license)
    return fn(**declared_kwargs(fn, {**kwargs, "drm_system": drm_system} if hook else kwargs))


__all__ = (
    "CacheIdentity",
    "KeyArrival",
    "ServerKeySource",
    "ServiceCarry",
    "TitleSource",
    "carried_keyformats",
    "carry_plugin_licence",
    "plugin_licence",
    "service_licence",
)
