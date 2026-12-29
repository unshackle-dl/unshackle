from __future__ import annotations

import re
from abc import abstractmethod
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from langcodes import Language
from pymediainfo import MediaInfo

from unshackle.core.config import config
from unshackle.core.constants import (
    AUDIO_CODEC_MAP,
    DYNAMIC_RANGE_MAP,
    SPACED_AUDIO_CODECS,
    VIDEO_CODEC_MAP,
)
from unshackle.core.tracks import Tracks, Video
from unshackle.core.utilities import spoken_language, standard_resolution


def rename(name: str | None) -> str:
    """Return the user's `codec_names` override for a filename label, read here so per-service overrides are covered."""
    value = config.codec_names.get(name, name) if name else name
    return "" if value is None else str(value)


OPEN_KEY = re.compile(r"(!?)(\d+)x(\d+)\+")


class WantedKeys(frozenset[str]):
    """Parsed ``-w`` keys with the lowest open episode of each mark and season, so a match costs a few lookups."""

    def __init__(self, keys: Iterable[str]) -> None:
        self.open_from: dict[tuple[str, int], int] = {}
        for key in self:
            if key.endswith("+") and (m := OPEN_KEY.fullmatch(key)):
                at, first = (m[1], int(m[2])), int(m[3])
                self.open_from[at] = min(first, self.open_from.get(at, first))


def wanted_selects(wanted: Collection[str], season: int, number: int, *extra: str) -> bool:
    """Whether parsed ``-w`` keys select ``{season}x{number}`` or one of the ``extra`` keys.

    An open key ``{s}x{e}+`` takes episode e and every later one of season s. A ``!`` key excludes and wins.
    A caller with many titles passes one ``WantedKeys``, because a plain collection is read again for each title.
    """
    known = wanted if isinstance(wanted, WantedKeys) else WantedKeys(wanted)
    keys = (f"{season}x{number}", *extra)

    def named(mark: str) -> bool:
        first = known.open_from.get((mark, season))
        return (first is not None and first <= number) or any(f"{mark}{k}" in known for k in keys)

    return named("") and not named("!")


class Title:
    def __init__(
        self, id_: Any, service: type, language: str | Language | None = None, data: Any | None = None
    ) -> None:
        """
        Media Title from a Service.

        Parameters:
            id_: An identifier for this specific title. It must be unique. Can be of any
                value.
            service: Service class that this title is from.
            language: The original recorded language for the title. If that information
                is not available, this should not be set to anything.
            data: Arbitrary storage for the title. Often used to store extra metadata
                information, IDs, URIs, and so on.
        """
        if not id_:  # includes 0, false, and similar values, this is intended
            raise ValueError("A unique ID must be provided")
        if hasattr(id_, "__len__") and len(id_) < 4:
            raise ValueError("The unique ID is not large enough, clash likely.")

        if not service:
            raise ValueError("Service class must be provided")
        if not isinstance(service, type):
            raise TypeError(f"Expected service to be a Class (type), not {service!r}")

        if language is not None:
            if isinstance(language, str):
                language = Language.get(language)
            elif not isinstance(language, Language):
                raise TypeError(f"Expected language to be a {Language} or str, not {language!r}")

        self.id = id_
        self.service = service
        self.language = language
        self.data: Any = data
        self.anime: bool | None = None
        self.daily: bool | None = None
        self.metadata_provider: str | None = None

        self.tracks = Tracks()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Title):
            return NotImplemented
        return self.id == other.id

    def build_base_template_context(self, media_info: MediaInfo, show_service: bool = True) -> dict:
        """Build base template context dictionary from MediaInfo.

        {atmos} also reads Audio.atmos of the title tracks in the file, since MediaInfo shows no
        JOC on AC-4: the track the file was parsed from, else each track of a codec the file holds.
        With filename_audio first, the audio variables and {atmos} describe only the first audio track of the file.

        Extracts video, audio, HDR, HFR, and multi-language information shared
        across all title types. Subclasses should call this and extend the
        returned dict with their specific fields (e.g., season/episode).
        """
        primary_video_track = next(iter(media_info.video_tracks), None)
        original_lang_tag = spoken_language(self.language)
        spoken_audio = [spoken_language(t.language) for t in media_info.audio_tracks]
        first_audio = config.filename_audio == "first"
        primary_audio_track = (
            next(iter(media_info.audio_tracks), None)
            if first_audio
            else next(
                (
                    t
                    for t, lang in zip(media_info.audio_tracks, spoken_audio, strict=True)
                    if original_lang_tag and lang == original_lang_tag
                ),
                next(iter(media_info.audio_tracks), None),
            )
        )
        audio_languages = set(spoken_audio) - {""}
        unique_audio_languages = len(audio_languages)

        context: dict[str, Any] = {
            "source": self.service.__name__ if show_service else "",
            "tag": config.tag or "",
            "repack": "REPACK" if getattr(config, "repack", False) else "",
            "quality": "",
            "resolution": "",
            "audio": "",
            "audio_channels": "",
            "audio_full": "",
            "atmos": "",
            "dual": "",
            "multi": "",
            "dubbed": "",
            "video": "",
            "hdr": "",
            "hfr": "",
            "3d": "",
            "edition": "",
            "lang_tag": "",
            "title_type": {"Movie": "movie", "Episode": "series", "Song": "music"}.get(
                type(self).__name__, type(self).__name__.lower()
            ),
        }

        if self.tracks:
            first_track = next(iter(self.tracks), None)
            if first_track and first_track.edition:
                context["edition"] = " ".join(first_track.edition)

        if primary_video_track:
            resolution = standard_resolution(primary_video_track.width, primary_video_track.height)

            scan_suffix = "i" if str(getattr(primary_video_track, "scan_type", "")).lower() == "interlaced" else "p"

            context.update(
                {
                    "quality": f"{resolution}{scan_suffix}" if resolution else "",
                    "resolution": str(resolution) if resolution else "",
                    "video": rename(VIDEO_CODEC_MAP.get(primary_video_track.format, primary_video_track.format)),
                }
            )

            hdr_format = primary_video_track.hdr_format_commercial
            trc = primary_video_track.transfer_characteristics or primary_video_track.transfer_characteristics_original
            if hdr_format:
                if (primary_video_track.hdr_format or "").startswith("Dolby Vision"):
                    context["hdr"] = "DV"
                    base_layer = DYNAMIC_RANGE_MAP.get(hdr_format)
                    profile = getattr(primary_video_track, "hdr_format_profile", None) or ""
                    if (
                        base_layer in (None, "DV")
                        and trc
                        and "PQ" in trc
                        and profile.startswith(("dvhe.07", "dvhe.08"))
                    ):
                        base_layer = "HDR"
                    if "HDR Vivid" in primary_video_track.hdr_format:
                        base_layer = DYNAMIC_RANGE_MAP["HDR Vivid"]
                    if base_layer and base_layer != "DV":
                        context["hdr"] += f".{base_layer}"
                elif (primary_video_track.hdr_format or "").startswith("HDR Vivid"):
                    context["hdr"] = DYNAMIC_RANGE_MAP["HDR Vivid"]
                else:
                    context["hdr"] = DYNAMIC_RANGE_MAP.get(hdr_format, "")
                    if context["hdr"] == "HDR" and any(v.range == Video.Range.HDR10P for v in self.tracks.videos[:1]):
                        context["hdr"] = DYNAMIC_RANGE_MAP["HDR10+"]
            elif trc and "HLG" in trc:
                context["hdr"] = "HLG"
            elif trc and "PQ" in trc:
                context["hdr"] = "HDR"
            else:
                context["hdr"] = ""
            context["hdr"] = ".".join(filter(None, map(rename, context["hdr"].split("."))))

            frame_rate = float(primary_video_track.frame_rate) if primary_video_track.frame_rate else 0.0
            context["hfr"] = "HFR" if frame_rate > 30 else ""
            context["3d"] = "3D" if any(v.stereo for v in self.tracks.videos[:1]) else ""

        if primary_audio_track:
            codec = primary_audio_track.format
            channel_layout = primary_audio_track.channel_layout or primary_audio_track.channellayout_original

            positions = channel_layout.split(" ") if channel_layout else []
            heights = sum(1 for position in positions if position.upper().startswith("T"))
            lfe = sum(1 for position in positions if position.upper().startswith("LFE"))

            if channel_layout:
                channels = float(sum(0.1 if p.upper().startswith("LFE") else 1 for p in positions))
            else:
                channel_count = primary_audio_track.channel_s or primary_audio_track.channels or 0
                channels = float(channel_count)

            file_path = next(
                (Path(g.complete_name) for g in getattr(media_info, "general_tracks", ()) if g.complete_name), None
            )
            named_audio = [primary_audio_track] if first_audio else media_info.audio_tracks
            file_codecs = {AUDIO_CODEC_MAP.get(t.format, t.format) for t in named_audio}
            file_audio = [a for a in self.tracks.audio if file_path and a.path == file_path]
            if not file_audio:
                file_audio = [
                    a
                    for a in self.tracks.audio
                    if a.codec and AUDIO_CODEC_MAP.get(a.codec.value, a.codec.value) in file_codecs
                ]
                if first_audio:
                    file_audio = [a for a in file_audio if spoken_language(a.language) == spoken_audio[0]][:1]
            has_atmos = any("JOC" in (t.format_additionalfeatures or "") or t.joc for t in named_audio) or any(
                a.atmos for a in file_audio
            )

            if heights:
                channels_str = f"{len(positions) - heights - lfe}.{lfe}.{heights}"
            else:
                channels_str = f"{channels:.1f}"
            profile = getattr(primary_audio_track, "format_profile", None)
            builtin = AUDIO_CODEC_MAP.get(f"{codec} {profile}") or AUDIO_CODEC_MAP.get(codec, codec)
            audio = rename(builtin)
            spacer = " " if builtin in SPACED_AUDIO_CODECS or audio[-1:].isdigit() else ""

            context.update(
                {
                    "audio": audio,
                    "audio_channels": channels_str,
                    "audio_full": f"{audio}{spacer}{channels_str}",
                    "atmos": "Atmos" if has_atmos else "",
                }
            )

        strict = config.dual_multi_mode != "count"
        if unique_audio_languages > 2:
            context["multi"] = "MULTi"
        elif unique_audio_languages == 2:
            if not strict or (original_lang_tag and original_lang_tag in audio_languages):
                context["dual"] = "DUAL"
        elif unique_audio_languages == 1 and strict:
            if original_lang_tag and original_lang_tag not in audio_languages:
                context["dubbed"] = "DUBBED"

        language_tags = config.language_tags if isinstance(config.language_tags, dict) else {}
        lang_tag_rules = language_tags.get("rules")
        if lang_tag_rules and self.tracks:
            from unshackle.core.utils.language_tags import evaluate_language_tag

            audio_langs = [a.language for a in self.tracks.audio]
            sub_langs = [s.language for s in self.tracks.subtitles]
            states = {name: bool(context[name]) for name in ("dual", "multi", "dubbed")}
            context["lang_tag"] = evaluate_language_tag(lang_tag_rules, audio_langs, sub_langs, states, self.language)

        if config.tag_rules:
            from unshackle.core.utils.tag_rules import evaluate_tag_rules

            override = evaluate_tag_rules(config.tag_rules, context)
            if override:
                context["tag"] = override

        return context

    @abstractmethod
    def get_filename(self, media_info: MediaInfo, folder: bool = False, show_service: bool = True) -> str:
        """
        Get a Filename for this Title with the provided MediaInfo.
        All filenames should be sanitized with the sanitize_filename() utility function.

        Parameters:
            media_info: MediaInfo object of the file this name will be used for.
            folder: This filename will be used as a folder name. Some changes may want to
                be made if this is the case.
            show_service: Show the service tag in the filename.
        """


__all__ = ("Title",)
