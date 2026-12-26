from __future__ import annotations

import logging
from collections.abc import Callable
from enum import Enum
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

import click
import m3u8
import mediaexport
import requests
from langcodes import tag_is_valid

from unshackle.core import plugins
from unshackle.core.config import config
from unshackle.core.constants import AnyTrack
from unshackle.core.credential import Credential
from unshackle.core.drm import ClearKey, real_kids
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.drm.custom import PEER_KEYS, CustomDRM
from unshackle.core.drm.discovery import drm_from_init_segment
from unshackle.core.export_writer import stand_in_items
from unshackle.core.manifests import DASH, HLS, ISM, MissingLanguageError, snapshot
from unshackle.core.manifests.hls_key_plan import uri_kid
from unshackle.core.manifests.hls_keys import uri_key
from unshackle.core.proxies.resolve import REGION_QUERY
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.remote_service import resolve_proxy_arg, segment_uri_filter
from unshackle.core.session import failure_response, record_requests
from unshackle.core.title_source import HeldKeys, KeyArrival, KeyBatch, TitleSource
from unshackle.core.titles import Album, Episode, Movies, Series, Song, Title_T, Titles_T, remap_titles
from unshackle.core.tracks import Audio, Chapter, Chapters, Subtitle, Tracks, Video
from unshackle.core.tracks.attachment import Attachment
from unshackle.core.tracks.track import Track
from unshackle.core.utils import run_proxy
from unshackle.core.utils.collections import ci_get
from unshackle.core.wire import apply_track_dict, build_title, drm_from_dict, export_system, track_from_dict

log = logging.getLogger("import")
E = TypeVar("E", bound=Enum)

PARSERS: dict[str, type[DASH] | type[HLS] | type[ISM]] = {"DASH": DASH, "HLS": HLS, "ISM": ISM}
MANIFEST_DATA_KEYS = {"DASH": "dash", "ISM": "ism"}
# None: no DRM is rebuilt from another tool's HLS AES-128 or from a v2 export's ClearKeyCENC
SHARED_SYSTEMS = {
    "widevine": "Widevine",
    "playready": "PlayReady",
    "clearkey": "ClearKeyCENC",
    "aes-128": None,
    "clearkeycenc": None,
}


def shared_system(system: str) -> str | None:
    """The export-form system of a shared-format DRM entry, or None for one that rebuilds no DRM."""
    if not system:
        return None
    return SHARED_SYSTEMS[system] if system in SHARED_SYSTEMS else export_system(system)


def representation_key(track: Any) -> tuple[str, str, str] | None:
    """The type, manifest URL without its query and DASH Representation id of a track, else None."""
    rep_id = (track.data.get("dash") or {}).get("representation_id")
    return (type(track).__name__, str(track.url).split("?")[0], str(rep_id)) if rep_id else None


def fallback_language(language: Any) -> Any | None:
    """The title language if the parsers would accept it, else None so they raise.

    DASH drops an und/invalid fallback but ISM does not, and a truthy 'und' there silently
    labels every track und instead of failing.
    """
    tag = str(language or "").strip()
    if not tag or not tag_is_valid(tag) or tag.startswith("und"):
        return None
    return language


def hls_audio_language(manifest: HLS) -> str | None:
    """The language of the default audio rendition, else of the first audio rendition, else None.

    An HLS master playlist gives no language for a video variant, so the parser needs a
    fallback. An export from another tool can give no title language.
    """
    audio = [m for m in manifest.manifest.media if m.type == "AUDIO" and fallback_language(m.language)]
    audio.sort(key=lambda m: m.default != "YES")
    return str(audio[0].language) if audio else None


def hls_playlist_kids(track: Any, session: requests.Session | None = None) -> set[UUID] | None:
    """Return the KIDs that the Widevine and PlayReady keys of the track's media playlist name.

    Return None when the playlist has no EXT-X-KEY tag, or only AES-128 and identity SAMPLE-AES tags: the download
    gets the content key of such a tag from its URI, so such a track takes no exported content key. An empty set means that
    the track is encrypted but names no KID that unshackle can read.
    """
    http = session or requests.Session()
    try:
        playlist = m3u8.loads(track.playlist_text(http), uri=str(track.url))
        keys = [k for k in playlist.keys if k is not None and k.method != "NONE" and not uri_key(k)]
    except Exception as e:
        log.warning(f"Cannot read the media playlist of {track.id} for its KIDs: {e!r}")
        return None
    kids: set[UUID] = set()
    for key in keys:
        try:
            kids.update(real_kids(HLS.get_drm_or_probe(key, playlist, track, probe_session=http)))
        except ImportError:
            raise
        except Exception as e:
            log.debug(f"Skipping HLS key {key.keyformat or key.method} of {track.id}: {e!r}")
    return kids if keys else None


def hls_tag_kids(track: Any, session: requests.Session) -> set[UUID]:
    """The stand-in Key ID (`uri_kid`) of each EXT-X-KEY tag of the media playlist of an HLS track, else none."""
    if track.descriptor != Track.Descriptor.HLS or not track.url:
        return set()
    try:
        playlist = m3u8.loads(track.playlist_text(session), uri=str(track.url))
    except Exception as e:
        log.debug(f"Cannot read the media playlist of {track.id} for its key tags: {e!r}")
        return set()
    return {uri_kid(key) for key in playlist.keys if key is not None and key.method != "NONE"}


def content_period_filter(manifest: Any, kept: Any, title: Any) -> Callable[[Any], bool] | None:
    """A DASH period_filter that drops every period not in ``kept``, the export's ``content_periods`` for this manifest.

    None when there is nothing to filter, or when no kept id is in the re-fetched manifest: the server can name its
    periods again on each fetch, so the import then warns and keeps every period.
    """
    if not kept or not isinstance(manifest, DASH):
        return None
    if not set(kept) & {p.get("id") for p in manifest.manifest.findall("Period")}:
        log.warning(f"No exported content period of '{title}' is in its re-fetched DASH manifest, keeping every period")
        return None
    return lambda period: period.get("id") not in kept


def manifest_fetch_error(manifest_type: str, title: Any, error: Exception) -> click.ClickException:
    """The error for a failed manifest fetch, with the API error code of an HTTP status that has only one cause.

    An expired signed URL can also answer 200 with an error page, so every failure names a possible expiry.
    A 403 can be an expiry, a region or a proxy, so it and a failure with no answer keep the keyword code.
    """
    status = getattr(failure_response(error), "status_code", None)
    status = status if isinstance(status, int) else None
    answered = f" (HTTP {status})" if status else ""
    failure = click.ClickException(
        f"Failed to fetch the {manifest_type} manifest for '{title}'{answered}, the URL may have expired: {error}"
    )
    if status in (404, 410):
        return coded(failure, APIErrorCode.NOT_FOUND)
    if status == 429:
        return coded(failure, APIErrorCode.RATE_LIMITED)
    if status and status >= 500:
        return coded(failure, APIErrorCode.SERVICE_UNAVAILABLE)
    return failure


def resolve_import_manifest_data(
    tracks: Tracks,
    manifest_type: str | None,
    *,
    session: requests.Session,
    language: Any,
    title: Title_T,
    saved: dict[str, Any] | None = None,
    content_periods: dict[str, list[str]] | None = None,
) -> None:
    """Fill ``track.data`` for DASH/ISM tracks rebuilt from export dicts, and the saved HLS playlist text of each track.

    Exports can be without ``manifest_url`` (for example, when the service never set
    ``title.tracks.manifest_url``) or carry one MPD per adaptation set. A track takes its
    data from the export's manifest snapshot first; else its ``url`` is re-fetched and
    matched to a locally parsed representation before download. A track that matches none is
    dropped with a warning, since without its manifest data it fails only when it downloads.
    """
    snapshot.restore_playlists(tracks, saved)
    if manifest_type not in MANIFEST_DATA_KEYS:
        return

    parser = PARSERS[manifest_type]
    data_key = MANIFEST_DATA_KEYS[manifest_type]
    pending = [
        track
        for track in [*tracks.videos, *tracks.audio, *tracks.subtitles]
        if track.descriptor.name == manifest_type and not track.data.get(data_key)
    ]
    fallback_lang = fallback_language(language)
    snapshot.restore(Tracks(*pending), saved, language=fallback_lang)
    pending = [track for track in pending if not track.data.get(data_key)]
    if not pending:
        return

    for url in {str(track.url) for track in pending if track.url}:
        try:
            manifest = parser.from_url(url=url, session=session)
            kept = content_period_filter(manifest, (content_periods or {}).get(url), title)
            parsed = (
                manifest.to_tracks(language=fallback_lang, period_filter=kept)
                if kept and isinstance(manifest, DASH)
                else manifest.to_tracks(language=fallback_lang)
            )
        except MissingLanguageError:
            raise click.ClickException(
                f"No language for '{title}': the {manifest_type} manifest has none and Title.language is unset"
            ) from None
        except ValueError as e:
            raise click.ClickException(f"Failed to parse the {manifest_type} manifest for '{title}': {e}")  # noqa: B904
        except Exception as e:
            raise manifest_fetch_error(manifest_type, title, e)  # noqa: B904

        local_tracks = [*parsed.videos, *parsed.audio, *parsed.subtitles]
        for track in pending:
            if track.data.get(data_key) or str(track.url) != url:
                continue
            matched = snapshot.match_track(track, local_tracks)
            if matched and matched.data.get(data_key):
                track.data.update(matched.data)

    unmatched = {str(track.id) for track in pending if not track.data.get(data_key)}
    for track_id in unmatched:
        log.warning(f"Skipping exported track {track_id}: its {manifest_type} manifest no longer lists it")
    tracks.drop(unmatched)


def parse_codec(codec: type[E], parse: Callable[[str], E], value: Any) -> E | None:
    """The codec a row names by enum name (``hevc``) or as ``parse`` reads it, else None."""
    if not value:
        return None
    if str(value).upper() in codec.__members__:
        return codec[str(value).upper()]
    try:
        return parse(str(value))
    except ValueError:
        return None


def video_range(value: Any) -> Video.Range | None:
    """The range a row names, by enum name (``hdr10p``) or value (``HDR10+``), else None for SDR."""
    name = str(value or "").upper()
    if name in Video.Range.__members__:
        return Video.Range[name]
    return next((r for r in Video.Range if r.value.upper() == name), None)


def int_or_none(value: Any) -> int | None:
    """The integer a row field holds, else None."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


class ImportService(TitleSource):
    """Reconstructs a download from an export JSON.

    ImportService does not authenticate and does not license. It rebuilds the tracks from
    the export and injects the keys directly. It is its own ``key_source``, so dl takes the keys
    from the tracks and licenses nothing itself.
    """

    local_cdm = None

    def __init__(self, ctx: click.Context, service_tag: str, title: str, import_file: str | None) -> None:
        self.__class__.__name__ = service_tag
        self.service_tag = service_tag
        self.title_id = title
        self.ctx = ctx
        self.log = logging.getLogger(service_tag)

        if not import_file:
            raise click.ClickException("No export file was provided to import from.")
        export_path = Path(import_file)
        if not export_path.is_file():
            raise click.ClickException(f"Export file not found: {export_path}")

        try:
            self.doc = mediaexport.read(export_path)
        except mediaexport.ExportError as e:
            raise click.ClickException(f"Cannot import {export_path.name}: {e}") from e
        for refused in self.doc.refused:
            self.log.warning(f"Skipping exported title {refused.raw.get('id')!r}: {refused.reason}")
        if not self.doc.titles:
            raise click.ClickException(f"Cannot import {export_path.name}: it has no title unshackle can use")

        self.titles_data: dict[str, Any] = {e.id: self.legacy_entry(e) for e in self.doc.titles}
        self.region: str | None = self.doc.region or None
        self.titles: Titles_T | None = None
        self.tracks_by_title: dict[str, Tracks] = {}

        self.server_cdm_type = "playready" if self.exported_drm_system() == "playready" else "widevine"

        first = self.doc.titles[0]
        # a title with no manifest keeps its request headers on its file rows
        headers = (
            first.primary.headers
            if first.primary
            else next((r["headers"] for r in first.tracks if r.get("url") and r.get("headers")), {})
        )
        self.session = self.build_session(ctx, self.region, headers)
        record_requests(self.session)

    @staticmethod
    def legacy_entry(entry: mediaexport.Entry) -> dict[str, Any]:
        """The per-title dict the rest of this class reads, from a mediaexport entry.

        unshackle's own exports carry the full title meta and track dicts under
        ``x-unshackle``; a file from another tool has only the shared fields, so the meta is
        rebuilt from those and the track map stays empty (the manifest is parsed instead).
        """
        x = entry.extensions.get("x-unshackle") or {}
        meta = x.get("meta") or {
            "type": entry.kind if entry.kind in ("movie", "episode", "song") else "movie",
            "id": entry.id,
            "name": entry.title,
            "series_title": entry.series,
            "season": entry.season,
            "number": entry.episode,
            "year": entry.year,
            "language": entry.language or None,
            "artist": entry.artist,
            "album": entry.album,
            "track": entry.track_number,
        }
        primary = entry.primary
        manifest_type = x.get("manifest_type") or (
            (primary.type or mediaexport.guess_type(primary.url)).upper() if primary else ""
        )
        return {
            "meta": meta,
            "manifest_url": primary.url if primary else None,
            "manifest_type": manifest_type or None,
            "tracks": x.get("tracks") or {},
            "snapshot": x.get("snapshot"),
            "chapters": entry.chapters,
            "attachments": x.get("attachments") or [],
            "content_periods": {m.url: m.content_periods for m in entry.manifests if m.content_periods},
        }

    @staticmethod
    def build_session(
        ctx: click.Context, region: str | None = None, headers: dict[str, str] | None = None
    ) -> requests.Session:
        """HTTP session for re-fetching the manifest.

        Exported request headers go over the config defaults, since a CDN can gate the
        manifest on the User-Agent the exporter used. Honours the importer's ``--proxy``.
        Without one, it falls back to the export region as a geofence. An explicit proxy
        that unshackle cannot find raises an error. A region fallback gives a warning.
        """
        session = requests.Session()
        session.headers.update(config.headers)
        session.headers.update(headers or {})

        params = ctx.parent.params if ctx.parent else {}
        if params.get("no_proxy"):
            return session

        explicit = params.get("proxy")
        proxy_query = explicit or region
        if not proxy_query:
            return session

        if not explicit and not REGION_QUERY.fullmatch(proxy_query):
            log.warning(f"No proxy for export region '{region}', continuing without one")
            return session
        try:
            proxy = resolve_proxy_arg(proxy_query)
        except Exception as e:
            if explicit:
                raise click.ClickException(f"Failed to resolve proxy '{proxy_query}': {e}") from None
            log.warning(f"No proxy for export region '{region}', continuing without one: {e}")
            proxy = None

        if proxy:
            session.proxies.update({"all": proxy})
            run_proxy.pin(session)
            if not explicit:
                log.info(f"No --proxy given; using export region '{region}' via your proxy provider.")
        return session

    @property
    def title(self) -> str:
        return self.title_id

    @property
    def key_arrival(self) -> KeyArrival:
        """``EXPORT``: the keys come in the export file, and nothing licenses."""
        return KeyArrival.EXPORT

    @property
    def key_source(self) -> ImportService:
        """This import, which puts the exported keys on the tracks."""
        return self

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        self.credential = credential

    def get_titles(self) -> Titles_T:
        if self.titles is not None:
            return self.titles
        titles_list = [
            build_title(self.title_meta(entry), self.service_tag, fallback_id=title_id)
            for title_id, entry in self.titles_data.items()
        ]
        first = titles_list[0] if titles_list else None
        if isinstance(first, Episode):
            self.titles = Series(titles_list)
        elif isinstance(first, Song):
            self.titles = Album(titles_list)
        else:
            self.titles = Movies(titles_list)
        return self.titles

    @staticmethod
    def title_meta(entry: dict[str, Any]) -> dict[str, Any]:
        """The title meta, with the language of an exported track when the title has none.

        A service can set no title language yet label its tracks. The manifest re-parse and
        ``-l orig`` need a title language, so an original-language track gives it, else a video.
        """
        meta = entry.get("meta") or {}
        if fallback_language(meta.get("language")):
            return meta
        source = min(
            (d for d in (entry.get("tracks") or {}).values() if fallback_language(d.get("language"))),
            key=lambda d: (not d.get("is_original_lang"), d.get("type") != "Video"),
            default=None,
        )
        return {**meta, "language": source["language"]} if source else meta

    def get_titles_cached(self, title_id: str | None = None) -> Titles_T:
        """Apply the service's title_map to titles reconstructed from the export sidecar."""
        title_map = (ci_get(config.services, self.service_tag) or {}).get("title_map") or {}
        return remap_titles(self.get_titles(), title_map)

    def get_tracks(self, title: Title_T) -> Tracks:
        """Reconstruct the title's tracks from the export.

        DASH/ISM: re-fetch and re-parse ``manifest_url`` for the full ladder on that MPD (the importer
        picks quality with normal dl flags, and injects the keys by KID later). A re-parsed track takes
        the values its exported dict records, since the service can set them after the parse. Then
        merge in exported DASH/ISM tracks from other MPDs (e.g. a separate HEVC manifest) and direct-URL
        side-loads.
        A service side-loads its own subtitles when the manifest's are the worse copy, so any
        direct-URL subtitle in the export means unshackle drops the whole re-parsed subtitle
        set in favour of the exported one.
        HLS/URL: rebuild from the stored per-track dicts, since the variant is re-fetched from
        track.url at download time and a master playlist can hand out a new token on every fetch.
        An export from another tool with no manifest gets all its tracks from its file rows.
        A stripped copy that an older export holds is left out, since the run makes its own from strip_sdh.
        A DRM system of the title that this version does not know stops the title (``title_drm_dicts``).
        The import drops the re-parsed copy of a track that a one-track fragment restores under its
        exported id, since the re-parse cannot rebuild an id that hashes the language the service parsed with.
        """
        title_id = str(title.id)
        if title_id in self.tracks_by_title:
            return self.tracks_by_title[title_id]
        self.title_drm_dicts(title_id)

        entry = self.titles_data.get(title_id, {})
        tracks_map: dict[str, Any] = entry.get("tracks") or {}
        manifest_url = entry.get("manifest_url")
        manifest_type = entry.get("manifest_type")

        tracks = Tracks()
        tracks.manifest_url = manifest_url

        parsed_ids: set[str] = set()
        parser = PARSERS.get(manifest_type or "")
        # An export from another tool has no track dicts, so HLS is parsed from the manifest too
        if manifest_url and parser is not None and (manifest_type in ("DASH", "ISM") or not tracks_map):
            no_language = (
                f"No language for '{title}': the {manifest_type} manifest has none and Title.language is unset"
            )
            language = fallback_language(title.language)
            try:
                parsed = snapshot.parse(entry.get("snapshot"), str(manifest_url), language)
            except MissingLanguageError:
                raise click.ClickException(no_language) from None
            if parsed is None:
                try:
                    manifest = parser.from_url(url=manifest_url, session=self.session)
                except Exception as e:
                    raise manifest_fetch_error(manifest_type, title, e)  # noqa: B904
                if language is None and isinstance(manifest, HLS):
                    language = hls_audio_language(manifest)
                    if language is None:
                        raise click.ClickException(
                            f"No language for '{title}': the export and the HLS manifest have none"
                        )
                kept = content_period_filter(manifest, entry.get("content_periods", {}).get(manifest_url), title)
                try:
                    parsed = (
                        manifest.to_tracks(language=language, period_filter=kept)
                        if kept and isinstance(manifest, DASH)
                        else manifest.to_tracks(language=language)
                    )
                except MissingLanguageError:
                    raise click.ClickException(no_language) from None
                except Exception as e:
                    raise click.ClickException(  # noqa: B904
                        f"Failed to parse the {manifest_type} manifest for '{title}': {e}"
                    )
            for parsed_track in parsed:
                exported = tracks_map.get(str(parsed_track.id))
                if exported and exported.get("type") == type(parsed_track).__name__:
                    try:
                        apply_track_dict(parsed_track, exported)
                    except Exception as e:
                        self.log.warning(f"Keeping the manifest values of exported track {parsed_track.id!r}: {e}")
                tracks.add(parsed_track)
            parsed_ids = {str(t.id) for t in tracks}
            url_dicts = [t for t in tracks_map.values() if t.get("descriptor", "URL") == "URL"]
            # Merge back only tracks from another manifest, such as a separate HEVC one, or that
            # the snapshot restores by id (a one-track fragment, another tree of the same URL); the
            # re-parse already covers the rest (its copy of a fragment track is dropped after the
            # restore). Query stripped when comparing, since a service can sign the URL it fetches
            # and register the bare one for the same manifest.
            manifest_base = str(manifest_url).split("?")[0]
            fragments = snapshot.restored_ids(entry.get("snapshot"), str(manifest_url))
            foreign_dicts = [
                t
                for t in tracks_map.values()
                if t.get("descriptor") == manifest_type
                and (str(t.get("url")).split("?")[0] != manifest_base or str(t.get("id")) in fragments)
                and str(t.get("id")) not in parsed_ids
            ]
            track_dicts = [*url_dicts, *foreign_dicts]
            # Only a side-loaded subtitle replaces the re-parsed set, since the service chose its
            # own copy over the manifest's. A subtitle on another manifest is an addition.
            if any(t.get("type") == "Subtitle" for t in url_dicts):
                tracks.subtitles.clear()
        else:
            track_dicts = list(tracks_map.values())

        # a side-load from another tool is only a tracks[] row with a url, not a track dict
        for sideloaded in self.sideloaded_tracks(title_id, skip=set(tracks_map)):
            tracks.add(sideloaded, warn_only=True)

        for track_dict in track_dicts:
            try:
                track = track_from_dict(track_dict)
            except Exception as e:
                self.log.warning(f"Skipping exported track {track_dict.get('id')!r}: {e}")
                continue
            drm = self.rebuild_drm(track_dict, title_id)
            if drm:
                track.drm = drm
            if track_dict.get("unwanted_segments"):
                track.OnSegmentFilter = segment_uri_filter(track_dict["unwanted_segments"])
                # HLS.download_track warns when none of these is in the playlist
                track.data["hls"]["unwanted_segments"] = list(track_dict["unwanted_segments"])
            tracks.add(track, warn_only=True)

        if manifest_url and parser is None and not [*tracks.videos, *tracks.audio, *tracks.subtitles]:
            raise click.ClickException(
                f"Cannot import '{title}': unshackle cannot read its manifest {str(manifest_url)[:80]!r}."
            )

        resolve_import_manifest_data(
            tracks,
            manifest_type,
            session=self.session,
            language=title.language,
            title=title,
            saved=entry.get("snapshot"),
            content_periods=entry.get("content_periods"),
        )
        fragmented = snapshot.fragment_ids(entry.get("snapshot"))
        if fragmented and parsed_ids:
            restored = {representation_key(t) for t in tracks if str(t.id) in fragmented} - {None}
            copies = parsed_ids - fragmented
            tracks.drop({str(t.id) for t in tracks if str(t.id) in copies and representation_key(t) in restored})

        for attachment in entry.get("attachments") or []:
            url = attachment.get("url")
            if not url:
                continue
            try:
                tracks.attachments.append(
                    Attachment.from_url(
                        url,
                        name=attachment.get("name"),
                        mime_type=attachment.get("mime_type"),
                        description=attachment.get("description"),
                        session=self.session,
                    )
                )
            except Exception as e:
                self.log.warning(f"Skipping attachment '{attachment.get('name')}': {e}")

        tracks.drop({f"{s.id}_stripped" for s in tracks.subtitles if s.kind == "sdh"})
        self.tracks_by_title[title_id] = tracks
        return tracks

    def release_tracks(self, title: Title_T) -> None:
        self.tracks_by_title.pop(str(title.id), None)

    def sideloaded_tracks(self, title_id: str, skip: set[str]) -> list[AnyTrack]:
        """Tracks for the ``tracks[]`` rows with a ``url``, except the ids in ``skip``.

        Each row is one complete file. A row names its codec by name or as an RFC 6381 codecs
        string, or not at all. Then the download finds the codec with MediaInfo. A subtitle row
        with no language cannot be muxed, so it is skipped. A video or audio row with no
        language takes the title language, else ``und``. A video or audio track gets the keys
        for the KIDs of its row.
        """
        entry = self.doc.get(title_id)
        out: list[AnyTrack] = []
        for row in entry.tracks if entry else []:
            kind = row.get("type")
            if kind not in ("video", "audio", "subtitle") or not row.get("url") or str(row.get("id")) in skip:
                continue
            language = str(row.get("language") or (entry.language if entry else "") or "")
            track_id, url = str(row.get("id") or ""), str(row["url"])
            if kind == "subtitle":
                if not language:
                    self.log.warning(f"Skipping exported subtitle {row.get('id')!r}: it has no language")
                    continue
                out.append(
                    Subtitle(
                        id_=track_id,
                        url=url,
                        language=language,
                        codec=parse_codec(Subtitle.Codec, Subtitle.Codec.from_mime, row.get("codec")),
                        sdh=bool(row.get("sdh")),
                        forced=bool(row.get("forced")),
                        cc=bool(row.get("cc")),
                    )
                )
                continue
            track: Video | Audio
            try:
                if kind == "video":
                    track = Video(
                        id_=track_id,
                        url=url,
                        language=language or "und",
                        codec=parse_codec(Video.Codec, Video.Codec.from_codecs, row.get("codec")),
                        range_=video_range(row.get("range")),
                        bitrate=int_or_none(row.get("bitrate")),
                        width=int_or_none(row.get("width")),
                        height=int_or_none(row.get("height")),
                        fps=row.get("fps") or None,
                        stereo=bool(row.get("stereo")),
                    )
                else:
                    track = Audio(
                        id_=track_id,
                        url=url,
                        language=language or "und",
                        codec=parse_codec(Audio.Codec, Audio.Codec.from_codecs, row.get("codec")),
                        bitrate=int_or_none(row.get("bitrate")),
                        channels=row.get("channels") or None,
                        descriptive=bool(row.get("descriptive")),
                        extra={"atmos": True} if row.get("atmos") else None,
                    )
            except (TypeError, ValueError, NotImplementedError) as e:
                self.log.warning(f"Skipping exported track {row.get('id')!r}: {e}")
                continue
            track.drm = self.rebuild_drm({"id": track_id, "type": type(track).__name__}, title_id)
            out.append(track)
        return out

    def key_pool(self, title_id: str | None = None) -> dict[UUID, str]:
        """Exported KID:KEY pairs as {UUID: key_hex}, for one title or across every title."""
        entry = self.doc.get(title_id) if title_id else None
        keys = entry.keys if entry else self.doc.key_pool()
        return {UUID(hex=kid): key for kid, key in keys.items()}

    def title_drm_dicts(self, title_id: str) -> list[dict[str, Any]]:
        """The title's DRM entries in ``drm_from_dict`` form; a system this version does not know raises.

        unshackle's own export keeps the exact ``to_dict`` output under ``x-unshackle``, so a
        ClearKeyCENC licence URL or a PlayReady PSSH comes back byte for byte.
        """
        entry = self.doc.get(title_id)
        if entry is None:
            return []
        own = (entry.extensions.get("x-unshackle") or {}).get("drm")
        if own:
            for d in own:
                export_system(d.get("system"))
            return list(own)
        out = []
        for d in entry.drm:
            if system := shared_system(d.system):
                out.append({"system": system, "pssh_b64": d.pssh, "kids": list(entry.keys)})
        return out

    def exported_kids(self, title_id: str, track_id: str) -> set[str] | None:
        """Return the KIDs (hex) the export's row for the track lists, or None when it lists none."""
        entry = self.doc.get(title_id)
        row = next((r for r in (entry.tracks if entry else []) if str(r.get("id", "")) == track_id), None)
        return set(row["kids"]) if row and row.get("kids") else None

    def lists_track_kids(self, title_id: str) -> bool:
        """Return True when the export lists the KIDs of at least one track of the title."""
        entry = self.doc.get(title_id)
        return any(row.get("kids") for row in (entry.tracks if entry else []))

    def exported_keys(self, title_id: str, track_id: str) -> dict[UUID, str]:
        """Return the exported content keys for the KIDs the row of the track lists, else all of the title."""
        entry = self.doc.get(title_id)
        return {UUID(hex=kid): key for kid, key in (entry.keys_for(track_id) if entry else {}).items()}

    def stand_in_keys(self, title_id: str) -> dict[UUID, dict[str, Any]]:
        """The exported keys of the stand-in Key IDs of the title, with the IV, key URI and DRM system of each.

        An entry whose Key ID, content key or IV is not hex of 16 bytes is left out with a warning.
        """
        out: dict[UUID, dict[str, Any]] = {}
        for kid, item in stand_in_items(self.doc.get(title_id)).items():
            try:
                if len(bytes.fromhex(item["key"])) != 16 or (item.get("iv") and len(bytes.fromhex(item["iv"])) != 16):
                    raise ValueError("not 16 bytes")
                out[UUID(hex=kid)] = item
            except (KeyError, TypeError, ValueError) as e:
                self.log.warning(f"Skipping the exported stand-in key {kid!r} of {title_id}: {e!r}")
        return out

    def rebuild_drm(self, track_dict: dict[str, Any], title_id: str) -> list[Any] | None:
        """Rebuild a DRM object (from stored PSSH, falling back to a stub) with the exported keys.

        A DRM system that this version does not know stops the track instead of becoming a stub.

        Keys and DRM are title-level in the shared format; a legacy v2 track dict that still
        carries its own is honoured first. The track's row in the export can list its KIDs;
        then the track gets only their keys, and the DRM entry that names them. Without that
        list, a title with more than one DRM entry does not say which entry is this track's,
        so the track gets a stub that names every exported KID instead of a guess, bridged when
        any entry is. A rebuilt PSSH holds only the keys for the KIDs it names.

        A whole-file cipher is the track's own entry, with its key: it has no KID to match.

        A track that declares no content key, DRM or KID of its own is clear if it is a subtitle,
        or if the export lists the KIDs of its other tracks. Only a video or audio track in an
        export with no KID lists takes the title keys, because that export cannot tell.
        """
        own_keys = track_dict.get("keys")
        own_drm = track_dict.get("drm")
        if own_drm and export_system(own_drm[0].get("system")) == "ClearKeyCTR":
            return [drm_from_dict(own_drm[0])]
        row_kids = None if own_keys else self.exported_kids(title_id, str(track_dict.get("id", "")))
        if not (own_keys or own_drm or row_kids) and (
            track_dict.get("type") not in ("Video", "Audio") or self.lists_track_kids(title_id)
        ):
            return None
        if own_keys:
            keys = own_keys
        else:
            keys = {kid.hex: key for kid, key in self.exported_keys(title_id, str(track_dict.get("id", ""))).items()}
        drm_dicts = own_drm or self.title_drm_dicts(title_id)
        if row_kids and not own_drm:
            drm_dicts = [d for d in drm_dicts if row_kids & {str(kid).lower() for kid in d.get("kids") or []}]
        if not drm_dicts and not keys and not row_kids:
            return None
        systems = [export_system(d.get("system")) for d in drm_dicts]

        drm_obj: Any = None
        if drm_dicts and (own_drm or len(drm_dicts) == 1):
            try:
                drm_obj = drm_from_dict(drm_dicts[0])
            except Exception as e:
                self.log.debug(f"Falling back to DRM stub (PSSH rebuild failed: {e})")
            if drm_obj is not None and not own_keys and not row_kids:
                declared = {kid.hex for kid in real_kids(drm_obj)}
                if declared:
                    keys = {kid_hex: key for kid_hex, key in keys.items() if kid_hex in declared}

        stub_kids = list(keys) or sorted(row_kids or [])
        if drm_obj is None and stub_kids:
            if systems and systems[0] in (PEER_KEYS.id, *plugins.DRM_TYPES):
                drm_obj = CustomDRM(PEER_KEYS.id, kids=stub_kids, drm_type=systems[0])
            else:
                drm_obj = drm_stub(systems[0].lower() if systems else "widevine", stub_kids)
                drm_obj.bridged = any(d.get("bridged") for d in drm_dicts)

        if drm_obj is None:
            return None

        for kid_hex, key in keys.items():
            drm_obj.content_keys[UUID(hex=kid_hex)] = key
        return [drm_obj]

    def licenses_locally(self, track: AnyTrack) -> bool:
        """Always False: an import licenses nothing."""
        return False

    def license_track(self, track: AnyTrack, drm: Any, kid: UUID | None = None) -> HeldKeys | None:
        """The exported content key of ``kid``, for a KID that a fragment sets and the row of the track does not list.

        Raises the error that names the KIDs of ``track`` neither the export nor a vault holds.
        """
        if kid and kid in getattr(drm, "fragment_kids", ()) and (key := self.key_pool().get(kid)):
            return HeldKeys({kid: key})
        raise self.missing_key(track)

    def license_file(self, track: AnyTrack) -> str:
        """Raise the error that names the track: the export holds no content key of its whole-file cipher."""
        raise self.missing_key(track)

    @property
    def server_vault(self) -> None:
        """Always None: an import has no server to push content keys to."""
        return None

    def batch_keys(self, title: Title_T) -> KeyBatch:
        """The exported keys of the selected encrypted tracks by KID.

        dl.py calls this method after selection. It keys only encrypted video and audio
        tracks, and never an HLS AES-128 track, which fetches its own key. A track gets only
        the content keys for the KIDs it declares: first the KIDs its row in the export lists,
        which needs no probe, then the KIDs of its DRM, manifest
        or init segment. It gets the whole title pool only when it declares no KID. Encrypted
        DASH tracks (no DRM at parse time)
        get a stub holding the content keys, which DASH.download_track preserves. The
        decrypters then match each content key to the media by KID, and give the all-zero KID
        only the content key of the track. A stand-in key goes with its IV to each track whose media playlist has a key
        tag of its Key ID (`uri_kid`); a stand-in key that no tag names is not used. Only a title with stand-in keys reads
        the media playlists for their tags.
        """
        title_id = str(title.id)
        pool = self.key_pool(title_id) or self.key_pool()
        stand_ins = self.stand_in_keys(title_id)
        if not pool and not stand_ins:
            return KeyBatch()

        system = self.exported_drm_system()
        entries: dict[str, HeldKeys] = {}
        used: set[UUID] = set()

        for track in title.tracks:
            if not isinstance(track, (Video, Audio)):
                continue
            row_kids = self.exported_kids(title_id, str(track.id))
            if row_kids:
                declared: set[UUID] | None = {UUID(hex=kid) for kid in row_kids}
                keys = self.exported_keys(title_id, str(track.id))
            else:
                declared = self.track_kids(track, self.session)
                if declared is None:
                    continue
                keys = {kid: key for kid, key in pool.items() if kid in declared} if declared else pool
            own = next(iter(track.drm), None) if track.drm else None
            if isinstance(own, ClearKey):
                continue
            tagged = hls_tag_kids(track, self.session) & stand_ins.keys() if stand_ins else set()
            ivs = {kid: stand_ins[kid].get("iv") for kid in tagged}
            if not pool and not ivs:
                continue
            used |= ivs.keys()
            entries[str(track.id)] = HeldKeys(
                keys={**keys, **{kid: stand_ins[kid]["key"] for kid in ivs}},
                system=next((str(stand_ins[kid].get("system") or system) for kid in ivs), system),
                kids=tuple(declared or pool),
                own_drm=True,
                ivs=ivs,
            )
            self.server_cdm_type = (
                own.__class__.__name__.lower() if own else ("playready" if system == "playready" else "widevine")
            )
        if unused := stand_ins.keys() - used:
            named = ", ".join(sorted(f"{kid.hex} ({stand_ins[kid].get('uri')})" for kid in unused))
            self.log.debug(f"No key tag of {title_id} names the stand-in Key ID {named}")
        return KeyBatch(entries)

    @classmethod
    def track_is_encrypted(cls, track: Any, session: requests.Session | None = None) -> bool:
        """True if the track carries DRM, its manifest declares protection, or its init segment does."""
        return cls.track_kids(track, session) is not None

    @staticmethod
    def track_kids(track: Any, session: requests.Session | None = None) -> set[UUID] | None:
        """Return the KIDs an encrypted track declares, or None when the track is not encrypted.

        An empty set means that the track is encrypted but declares no KID. The KIDs come from
        the track's DRM, then from the DASH ContentProtection default_KID, then from the DRM in
        the init segment. This method examines ISM as well as DASH, because ISM.download_track
        reads only ``track.drm``. A rung that misses content key injection here downloads
        encrypted and muxes without error. A DASH manifest with no ContentProtection can still
        describe an encrypted track, with the PSSH only in the init segment, so that case
        probes the init segment with `session`. An HLS track with no DRM gets its KIDs from the
        EXT-X-KEY tags of its media playlist, because a master playlist can name no KID.
        """
        data = getattr(track, "data", None) or {}
        dash = data.get("dash")
        if track.drm:
            drm_kids = {kid for drm in track.drm for kid in real_kids(drm)}
            return drm_kids | DASH.period_kids(track)
        if dash:
            protections = [
                cp
                for element in (dash.get("representation"), dash.get("adaptation_set"))
                if element is not None
                for cp in element.findall("ContentProtection")
            ]
            if protections:
                kids: set[UUID] = set()
                for cp in protections:
                    value = cp.get("{urn:mpeg:cenc:2013}default_KID") or cp.get("default_KID")
                    try:
                        kid = UUID(value) if value else None
                    except ValueError:
                        kid = None
                    if kid and kid.int:
                        kids.add(kid)
                return kids | DASH.period_kids(track)
            init_drm = drm_from_init_segment(track, session)
            if init_drm:
                return {kid for drm in init_drm for kid in real_kids(drm)}
        ism = data.get("ism")
        if ism:
            manifest = ism.get("manifest")
            if manifest is not None and manifest.findall(".//ProtectionHeader"):
                return set()
        if track.descriptor == Track.Descriptor.HLS and track.url:
            return hls_playlist_kids(track, session)
        return None

    def exported_drm_system(self) -> str:
        """The first DRM system this version knows that the exporter licensed (e.g. 'playready'), defaulting to widevine."""
        for entry in self.doc.titles:
            for d in entry.drm:
                if d.system in SHARED_SYSTEMS:
                    return d.system
        return "widevine"

    def get_chapters(self, title: Title_T) -> Chapters:
        entry = self.doc.get(str(title.id))
        return Chapters(
            [
                Chapter(int(ch["start_ms"]), ch.get("title") or None)
                for ch in (entry.chapters if entry else [])
                if ch.get("start_ms") is not None
            ]
        )

    def get_clearkey_license(self, *, challenge: bytes, title: Title_T, track: AnyTrack) -> bytes | str | dict | None:
        raise self.missing_key(track)

    @staticmethod
    def missing_key(track: AnyTrack) -> click.ClickException:
        """Return the error for a content key that neither the export nor a vault holds.

        An import uses only the content keys in the export and in the vaults, and never
        licenses through a CDM. dl then asks for a licence, and this error stops the download.
        """
        kids = sorted(
            {
                kid.hex
                for drm in getattr(track, "drm", None) or []
                for kid in [*real_kids(drm), *getattr(drm, "fragment_kids", ())]
                if kid not in (getattr(drm, "content_keys", None) or {})
            }
        )
        subject = f"KID {', '.join(kids)}" if kids else f"track {track}"
        return coded(
            click.ClickException(f"The export has no content key to decrypt {subject}, and no vault has it"),
            APIErrorCode.DRM_ERROR,
        )

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
