"""The writer of one ``dl --export`` run: the mediaexport file that ``unshackle import`` and unidl read."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

import mediaexport

from unshackle.core import __version__, wire
from unshackle.core.constants import AnyTrack
from unshackle.core.drm import own_kids
from unshackle.core.export_name import ExportNamer, move_export, plural, title_label
from unshackle.core.manifests.snapshot import capture
from unshackle.core.titles import Title_T
from unshackle.core.tracks import Audio, Subtitle, Tracks, Video
from unshackle.core.tracks.track import Track

if TYPE_CHECKING:
    from unshackle.core.title_source import TitleSource


def stand_in_items(entry: mediaexport.Entry | None) -> dict[str, Any]:
    """The stand-in Key ID keys that ``entry`` holds under ``x-unshackle``, by Key ID hex."""
    return ((entry.extensions.get("x-unshackle") or {}).get("stand_in_keys") or {}) if entry else {}


def cipher_keys(entry: mediaexport.Entry) -> int:
    """The number of whole-file cipher content keys that the tracks of ``entry`` hold under ``x-unshackle``."""
    tracks = (entry.extensions.get("x-unshackle") or {}).get("tracks") or {}
    return sum(
        1 for t in tracks.values() for d in t.get("drm") or [] if d.get("system") == "ClearKeyCTR" and d.get("key")
    )


class ExportWriter:
    """Writes the titles, tracks, DRM and keys of one run into its export file, and names the file after them.

    Every failure of the export is a warning: a download never stops over its export.
    """

    def __init__(self, path: Path, service_tag: str, source: TitleSource, proxy_requested: bool) -> None:
        self.path = path
        self.source = source
        self.proxy_requested = proxy_requested
        self.namer = ExportNamer(service_tag)
        self.snapshots: dict[str, dict[str, Any] | None] = {}
        self.lock = Lock()
        self.log = logging.getLogger("download")

    def record(self, title: Title_T, track: AnyTrack, drm: Any = None) -> None:
        """Write ``track`` of ``title``, with the DRM and keys of ``drm``, into the export file.

        Carries no HTTP session or cookies. The export records the region (country code)
        only when the run used ``--proxy``, as an import geofence. DRM init data and
        content keys live once per title. ``drm`` may be None (DRM-free track) or a DRM
        system without ``to_dict``/``content_keys`` (e.g. ClearKey) - the export still
        records the track, manifest, chapter and attachment info. unshackle's full track
        dicts, title meta and manifest snapshot go under ``x-unshackle`` for its own importer.
        A subtitle goes in as the service gave it: a stripped copy is left out, since the importer
        makes its own from its strip_sdh setting, and a track that strip_sdh replace made plain keeps its SDH flags.
        A DRM that is not ``vaulted`` has the stand-in Key ID of a key URI: its key goes under ``x-unshackle``
        ``stand_in_keys`` with its licence IV, key URI and DRM system, never into the shared key pool, whose readers
        match the Key ID of the media.
        """
        if track.data.get("stripped_copy"):
            return
        with self.lock:
            if str(title.id) not in self.snapshots:
                try:
                    fresh = capture(self.service_tracks(title))
                    self.snapshots[str(title.id)] = fresh if any(fresh.values()) else None
                except Exception as e:
                    self.log.warning(f"Not saving the manifest of {title.id} in {self.path}: {e!r}")
                    self.snapshots[str(title.id)] = None
            export = self.namer.path or self.path
            try:
                doc = (
                    mediaexport.read(export)
                    if export.is_file()
                    else mediaexport.Document(service_tag=self.namer.service_tag)
                )
            except mediaexport.ExportError as e:
                # a download mid-licensing must not die over the file it exports to
                self.log.warning(f"Not exporting {title.id}: {export} is not a usable export ({e})")
                return
            doc.generator.setdefault("app", "unshackle")
            doc.generator.setdefault("version", __version__)
            if not doc.region and self.proxy_requested:
                doc.region = self.source.current_region or ""

            entry = doc.get(str(title.id))
            if entry is None:
                entry = self._entry(title)
                doc.add(entry)

            tracks_map = entry.ext("unshackle").setdefault("tracks", {})
            track_dict = tracks_map.setdefault(str(track.id), {**track.to_dict(), **track.data.get("sdh_source", {})})
            unwanted = (track.data.get("hls") or {}).get("unwanted_segments")
            if unwanted:
                track_dict["unwanted_segments"] = unwanted
            elif unwanted is not None:
                track_dict.pop("unwanted_segments", None)
            if saved := self.snapshots[str(title.id)]:
                entry.ext("unshackle")["snapshot"] = saved
            if drm is not None and not getattr(drm, "vaulted", True):
                if drm.key:
                    entry.ext("unshackle").setdefault("stand_in_keys", {})[drm.kid.hex] = {
                        "key": drm.key.lower(),
                        "iv": drm.data.get("iv"),
                        "uri": drm.data.get("uri"),
                        "system": drm.label,
                    }
                drm = None
            # the row names the track's KIDs, so an import gives the track only their keys
            track_kids = [kid.hex for kid in own_kids(drm)] if drm is not None else []
            for row in entry.tracks:
                if row.get("id") == str(track.id):
                    row["selected"] = True
                    if track_kids:
                        row["kids"] = list(dict.fromkeys([*(row.get("kids") or []), *track_kids]))

            if drm is not None:
                if hasattr(drm, "to_dict"):
                    d = drm.to_dict()
                    if d.get("system") == "ClearKeyCTR":
                        track_dict["drm"] = [d]
                    elif d not in (own := entry.ext("unshackle").setdefault("drm", [])):
                        own.append(d)
                    system = str(d.get("system", "")).lower().replace("cenc", "")
                    pssh = str(d.get("pssh_b64") or "")
                    # the shared format names these systems only; a plugin DRM stays under x-unshackle
                    if system in ("widevine", "playready", "clearkey") and all(
                        x.pssh != pssh or x.system != system for x in entry.drm
                    ):
                        entry.drm.append(mediaexport.Drm(system, pssh))
                content_keys = getattr(drm, "content_keys", None) or {}
                pool = doc.key_pool()
                for kid, key in content_keys.items():
                    # a KID that already holds a different key must not be overwritten:
                    # the reader rejects a file that disagrees with itself
                    if pool.setdefault(kid.hex, key.lower()) != key.lower():
                        self.log.warning(
                            f"KID {kid.hex} already has a different key in {export}, keeping the existing one"
                        )
                        continue
                    try:
                        entry.add_key(kid.hex, key)
                    except mediaexport.ExportError as e:
                        # a key the format cannot hold (not 16 bytes of hex) costs the export that key,
                        # never the download
                        self.log.warning(f"Not exporting the key for KID {kid.hex}: {e}")

            try:
                mediaexport.write(export, doc)
            except (mediaexport.ExportError, OSError) as e:
                self.log.warning(f"Could not write export {export}: {e}")
                return
            self._rename(export, title, track)

    def _rename(self, export: Path, title: Title_T, track: AnyTrack) -> None:
        """Give the run's export a name that tells what it holds, after each write to it.

        The file on disk is complete after each write, so a run that stops early still leaves
        a usable file with a name that matches what it holds.
        """
        first = self.namer.path is None
        self.namer.add(title, track)
        try:
            self.namer.path = move_export(export, self.namer.name())
        except OSError as e:
            self.log.warning(f"Could not rename export {export}: {e}")
            self.namer.path = export
        if first:
            self.log.info(f"Exporting to {self.namer.path.name}")
        elif self.namer.path != export:
            self.log.debug(f"Renamed the export to {self.namer.path.name}")

    def log_title(self, title: Title_T) -> None:
        """Log what the export holds for one title: its track counts and its keys."""
        entry = None
        if self.namer.path:
            try:
                entry = mediaexport.read(self.namer.path).get(str(title.id))
            except (mediaexport.ExportError, OSError) as e:
                self.log.warning(f"Could not read export {self.namer.path}: {e}")
                return
        if entry is None:
            self.log.warning(f"Exported nothing for {title_label(title)}")
            return
        selected = [r.get("type") for r in entry.tracks if r.get("selected")]
        self.log.info(
            f"Exported {title_label(title)}: {selected.count('video')} video, {selected.count('audio')} audio, "
            f"{plural(selected.count('subtitle'), 'subtitle')}, {plural(len(entry.keys) + len(stand_in_items(entry)) + cipher_keys(entry), 'key')}"
        )

    def log_summary(self) -> None:
        """Log where the run's export is and what it holds, and that it must stay private."""
        if not self.namer.path:
            self.log.warning("Nothing was exported")
            return
        try:
            doc = mediaexport.read(self.namer.path)
        except (mediaexport.ExportError, OSError) as e:
            self.log.warning(f"Could not read export {self.namer.path}: {e}")
            return
        keys = len(doc.key_pool()) + sum(len(stand_in_items(entry)) + cipher_keys(entry) for entry in doc.titles)
        self.log.info(
            f"Saved the export to {self.namer.path}: {plural(len(doc.titles), 'title')}, {plural(keys, 'key')}"
        )
        if keys:
            self.log.warning("The export holds content keys: keep it private")

    @staticmethod
    def service_tracks(title: Title_T) -> Tracks:
        """The title's tracks without the stripped copies that strip_sdh added."""
        return title.tracks.filter(lambda t: not t.data.get("stripped_copy"))

    def _entry(self, title: Title_T) -> mediaexport.Entry:
        """A mediaexport entry for ``title``: manifests, chapters, a small track list, no keys yet."""
        meta = wire.stamp_service_flags(wire.title_to_meta(title), self.source)
        all_tracks = list(self.service_tracks(title))
        primary_url = title.tracks.manifest_url or next(
            (str(t.url) for t in all_tracks if t.descriptor != Video.Descriptor.URL), ""
        )
        manifest_type = next(
            (t.descriptor.name.lower() for t in all_tracks if t.descriptor != Video.Descriptor.URL), ""
        )
        # mediaexport drops Cookie and Authorization itself, on write and on read
        headers = dict(getattr(self.source.session, "headers", None) or {})
        manifests = (
            [
                mediaexport.Manifest(
                    primary_url,
                    manifest_type,
                    headers,
                    role="primary",
                    content_periods=self._content_periods(all_tracks, primary_url),
                )
            ]
            if primary_url
            else []
        )
        # the whole URL identifies a manifest: two profiles on one endpoint are two manifests
        seen = {primary_url}
        for t in all_tracks:
            url = str(t.url)
            if t.descriptor in (Video.Descriptor.DASH, Video.Descriptor.ISM) and url not in seen:
                seen.add(url)
                manifests.append(
                    mediaexport.Manifest(
                        url,
                        t.descriptor.name.lower(),
                        role="extra",
                        content_periods=self._content_periods(all_tracks, url),
                    )
                )

        rows = []
        for t in all_tracks:
            codec = getattr(t, "codec", None)
            row: dict[str, Any] = {
                "id": str(t.id),
                "type": t.__class__.__name__.lower(),
                # a subtitle side-load names its file format so another tool can fetch it
                "codec": (codec.value if isinstance(t, Subtitle) else codec.name).lower() if codec else "",
                "language": str(t.language) if t.language else "",
                "bitrate": int(bitrate) if (bitrate := getattr(t, "bitrate", None)) else None,
            }
            if isinstance(t, Video):
                row.update(width=t.width, height=t.height, range=t.range.name.lower() if t.range else "")
                if t.stereo:
                    row["stereo"] = True
            elif isinstance(t, Audio):
                row.update(channels=str(t.channels) if t.channels else "", atmos=t.atmos, descriptive=t.descriptive)
            elif isinstance(t, Subtitle):
                row.update(sdh=t.sdh, forced=t.forced, cc=t.cc)
                row.update(t.data.get("sdh_source", {}))
            if t.descriptor == Video.Descriptor.URL:
                row["url"] = str(t.url)
            rows.append({k: v for k, v in row.items() if v not in (None, "")})

        return mediaexport.Entry(
            id=str(title.id),
            kind=meta.get("type", "movie"),
            title=meta.get("name") or "",
            series=meta.get("series_title") or "",
            season=meta.get("season"),
            episode=meta.get("number"),
            year=meta.get("year"),
            language=meta.get("language") or "",
            artist=meta.get("artist") or "",
            album=meta.get("album") or "",
            track_number=meta.get("track"),
            manifests=manifests,
            chapters=[
                {"start_ms": mediaexport.ts_ms(c.timestamp), "title": c.name or ""}
                for c in (title.tracks.chapters or [])
            ],
            tracks=rows,
            extensions={
                "x-unshackle": {
                    "meta": meta,
                    "tracks": {},
                    "attachments": [a.to_dict() for a in (title.tracks.attachments or []) if a.url],
                }
            },
        )

    @staticmethod
    def _content_periods(tracks: Sequence[Track], url: str) -> list[str]:
        """The ids of the DASH periods a service kept in the manifest at ``url``, empty when it filtered none.

        An import re-fetches the manifest without the service, so its period filter must travel in the export.
        Empty also when a kept period has no id, since an id allow-list cannot name it.
        """
        dash = next(
            (d for t in tracks if (d := t.data.get("dash") or {}).get("filtered_period_ids") and str(t.url) == url),
            None,
        )
        if dash is None:
            return []
        kept = [
            p.get("id") for p in dash["manifest"].findall("Period") if p.get("id") not in dash["filtered_period_ids"]
        ]
        return kept if all(kept) else []
