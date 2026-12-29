from __future__ import annotations

import logging
import re
import struct
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from enum import Enum
from functools import partial
from itertools import accumulate
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click
from langcodes import Language

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import SUBTITLES_CANCELLED
from unshackle.core.drm.verify import children, walk
from unshackle.core.session import AnySession
from unshackle.core.tracks.track import Track
from unshackle.core.utilities import try_ensure_utf8, with_script
from unshackle.core.utils.subprocess import run_tool
from unshackle.core.utils.webvtt import merge_segmented_webvtt, rebase_webvtt, trim_webvtt

if TYPE_CHECKING:
    import pycaption
    import pysubs2
    from pycaption import Caption, CaptionList

ASS_STYLE_COLUMNS = (
    "name",
    "fontname",
    "fontsize",
    "primarycolour",
    "secondarycolour",
    "outlinecolour",
    "backcolour",
    "bold",
    "italic",
)
ASS_SECTIONS = ("[script info]", "[v4 styles]", "[v4+ styles]", "[events]", "[fonts]")
ASS_EVENT_COLUMNS = ("layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text")
FULL_WIDTH_SDH = re.compile(
    "|".join(f"{a}[^（）［］【】〔〕\n]*{b}" for a, b in zip("（［【〔", "）］】〕", strict=True))
)
FORMAT_TAG = re.compile(r"<[^>]*>|\{[^}]*\}")
AN_TAG = r"\{\\an\d\}"
SRT_LINE_LEAD = re.compile(rf"((?:[\s\u200e\u200f]|{AN_TAG})*)(-\s*)?")
NO_DIALOGUE = re.compile(r"[\s♪♫～〜]*")

# silence srt library INFO logging
logging.getLogger("srt").setLevel(logging.ERROR)


def segment_boxes(data: bytes) -> Iterator[tuple[bytes, Any]]:
    """Yield (type, fields) for each box of a fragmented MP4 file that holds subtitle data or its timing, in file order.

    Stops at a cut or malformed box, so the segments before it stay usable. A box that overruns its container ends only
    that container. The composition offset of a trun is signed from version 1.
    """
    log = logging.getLogger("Subtitle")
    read = 0
    try:
        for kind, start, end in walk(data):
            body = data[start:end]
            if kind == b"mdhd":
                timescale, packed = struct.unpack_from(">20xI8xH" if body[:1] == b"\x01" else ">12xI4xH", body)
                yield kind, (timescale, "".join(chr(0x60 + (packed >> shift & 0x1F)) for shift in (10, 5, 0)))
            elif kind == b"stsd":
                yield kind, [entry for entry, _, _ in children(body, 8)]
            elif kind == b"trex":
                yield kind, struct.unpack_from(">12xII", body)
            elif kind == b"tfhd":
                (flags,) = struct.unpack_from(">I", body)
                pos = 8 + (8 if flags & 0x1 else 0) + (4 if flags & 0x2 else 0)
                fields = struct.unpack_from(">" + "I" * (flags & 0x18).bit_count(), body, pos)
                yield kind, (fields[0] if flags & 0x8 else 0, fields[-1] if flags & 0x10 else 0)
            elif kind == b"tfdt":
                yield kind, struct.unpack_from(">4xQ" if body[:1] == b"\x01" else ">4xI", body)[0]
            elif kind == b"trun":
                flags, count = struct.unpack_from(">II", body)
                pos = 8 + (4 if flags & 0x1 else 0) + (4 if flags & 0x4 else 0)
                present = [bit for bit in (0x100, 0x200, 0x400, 0x800) if flags & bit]
                row = struct.Struct(">" + "".join("i" if bit == 0x800 and body[0] else "I" for bit in present))
                samples = []
                for index in range(count):
                    sample = dict(zip(present, row.unpack_from(body, pos + index * row.size), strict=True))
                    samples.append((sample.get(0x100, 0), sample.get(0x200, 0), sample.get(0x800, 0)))
                yield kind, samples
            elif kind in (b"styp", b"mdat"):
                yield kind, body
            read = max(read, end)
    except struct.error as e:
        log.debug(f"Subtitle MP4 has a malformed box: {e}")
    if read < len(data):
        log.debug(f"Subtitle MP4 read up to byte {read} of {len(data)}")


def cue_boxes(data: bytes) -> list[list[tuple[bytes, str]]]:
    """The (type, text) of the payl and sttg boxes in each box of WebVTT sample data, none for a box that is not a cue.

    Stops at a malformed box or at text that is not UTF-8, and keeps what comes before it.
    """
    cues: list[list[tuple[bytes, str]]] = []
    try:
        for kind, start, end in children(data):
            cue: list[tuple[bytes, str]] = []
            cues.append(cue)
            if kind == b"vttc":
                for name, text_start, text_end in children(data, start, end):
                    if name in (b"payl", b"sttg"):
                        cue.append((name, data[text_start:text_end].decode("utf8")))
    except (struct.error, UnicodeDecodeError) as e:
        logging.getLogger("Subtitle").debug(f"WebVTT sample has a malformed box: {e}")
    return cues


class Subtitle(Track):
    class Codec(str, Enum):
        SubRip = "SRT"  # https://wikipedia.org/wiki/SubRip
        SubStationAlpha = "SSA"  # https://wikipedia.org/wiki/SubStation_Alpha
        SubStationAlphav4 = "ASS"  # https://wikipedia.org/wiki/SubStation_Alpha#Advanced_SubStation_Alpha=
        TimedTextMarkupLang = "TTML"  # https://wikipedia.org/wiki/Timed_Text_Markup_Language
        WebVTT = "VTT"  # https://wikipedia.org/wiki/WebVTT
        SAMI = "SMI"  # https://wikipedia.org/wiki/SAMI
        MicroDVD = "SUB"  # https://wikipedia.org/wiki/MicroDVD
        MPL2 = "MPL2"  # MPL2 subtitle format
        TMP = "TMP"  # TMP subtitle format
        SCC = "SCC"  # https://wikipedia.org/wiki/EIA-608 (Scenarist SCC)
        # MPEG-DASH box-encapsulated subtitle formats
        fTTML = "STPP"  # https://www.w3.org/TR/2018/REC-ttml-imsc1.0.1-20180424
        fVTT = "WVTT"  # https://www.w3.org/TR/webvtt1

        @property
        def extension(self) -> str:
            return self.value.lower()

        @staticmethod
        def from_mime(mime: str) -> Subtitle.Codec:
            mime = mime.lower().strip().split(".")[0]
            if mime == "srt":
                return Subtitle.Codec.SubRip
            elif mime == "ssa":
                return Subtitle.Codec.SubStationAlpha
            elif mime == "ass":
                return Subtitle.Codec.SubStationAlphav4
            elif mime in ("ttml", "ttml+xml"):
                return Subtitle.Codec.TimedTextMarkupLang
            elif mime == "vtt":
                return Subtitle.Codec.WebVTT
            elif mime in ("smi", "sami"):
                return Subtitle.Codec.SAMI
            elif mime in ("sub", "microdvd"):
                return Subtitle.Codec.MicroDVD
            elif mime == "mpl2":
                return Subtitle.Codec.MPL2
            elif mime == "tmp":
                return Subtitle.Codec.TMP
            elif mime == "stpp":
                return Subtitle.Codec.fTTML
            elif mime == "wvtt":
                return Subtitle.Codec.fVTT
            elif mime in ("scc", "x-scc"):
                return Subtitle.Codec.SCC
            raise ValueError(f"The MIME '{mime}' is not a supported Subtitle Codec")

        @staticmethod
        def from_codecs(codecs: str) -> Subtitle.Codec:
            for codec in codecs.lower().split(","):
                mime = codec.strip().split(".")[0]
                try:
                    return Subtitle.Codec.from_mime(mime)
                except ValueError:
                    pass
            raise ValueError(f"No MIME types matched any supported Subtitle Codecs in '{codecs}'")

    # WebVTT sanitization patterns (compiled once for performance)
    CUE_ID_PATTERN = re.compile(r"^[A-Za-z]+\d+$")
    TIMING_START_PATTERN = re.compile(r"^\d+:\d+[:\.]")
    TIMING_LINE_PATTERN = re.compile(
        r"^[\s\ufeff\u200b\u200e\u200f]*((?:\d+:)?\d+:\d+[.,]\d+)\s*-->\s*((?:\d+:)?\d+:\d+[.,]\d+)(.*)$"
    )
    LINE_POS_PATTERN = re.compile(r"line:(\d+(?:\.\d+)?%?)")

    def __init__(
        self,
        *args: Any,
        codec: Subtitle.Codec | None = None,
        cc: bool = False,
        sdh: bool = False,
        forced: bool = False,
        **kwargs: Any,
    ) -> None:
        """
        Make a new Subtitle track object.

        Parameters:
            codec: A Subtitle.Codec enum representing the subtitle format.
                If not specified, unshackle uses MediaInfo to get the format
                after it downloads the track.
            cc: Closed Caption.
                - Intended as if you could not hear the audio at all.
                - Can have Sound as well as Dialogue, but does not have to.
                - Original source would be from EIA-CC encoded video. Typically all
                  upper-case characters.
                Indicators of it being CC without knowing original source:
                  - Extracted with CCExtractor, or
                  - >>> (or similar) at the start of some or all lines, or
                  - All text is uppercase or at least the majority, or
                  - Subtitles use the scrolling-text style (one line appears, oldest
                    line then disappears).
                The fact that you downloaded it as a SRT or VTT or such does not mean it
                 is not from an EIA-CC stream. And I would not take the streaming services
                 (CC) as gospel either as they tend to get it wrong too.
            sdh: Deaf or Hard-of-Hearing. Also known as HOH in the UK (EU?).
                 - Intended as if you could not hear the audio at all.
                 - MUST have Sound as well as Dialogue to count as SDH.
                 - It has no "syntax" or "format", but it is not transmitted in
                   archaic forms like EIA-CC streams. It is intended for transmission
                   through SubRip (SRT), WebVTT (VTT), TTML, and the other modern
                   subtitle formats.
                 If you can see important audio/sound transcriptions and not only dialogue
                  and it does not have the indicators of CC, then it is most likely SDH.
                 If it does not have important audio/sounds transcriptions it might only be
                  regular subtitling (you would not mark as CC or SDH). This would be the
                  case for most translation subtitles. Like Anime for example.
            forced: Typically used if there is important information at some point in time
                     like watching a Dubbed title and an important Sign or Letter is shown
                     or someone talking in a different language.
                    The Matroska Spec recommends that the player plays Forced tracks if
                     the player's current playback audio language matches a subtitle
                     marked as "forced".
                    However, that does not mean every player works like this but there is
                     no other way to reliably work with Forced subtitles where multiple
                     forced subtitles may be in the output file. Know what to expect
                     with "forced" subtitles.

        Note: If codec is not specified, unshackle can skip some checks or assume a value.
        Give as much information as possible.

        Information on Subtitle Types:
            https://bit.ly/2Oe4fLC (3PlayMedia Blog on SUB vs CC vs SDH).
            However, I would not pay much attention to the claims about SDH needing to
            be in the original language. It is logically not true.

            CC == Closed Captions. Source: Every site.
            SDH = Subtitles for the Deaf or Hard-of-Hearing. Source: Every site.
            HOH = Exact same as SDH. Is a term used in the UK. Source: https://bit.ly/2PGJatz (ICO UK)

            More in-depth information, examples, and stuff to look for can be found in the Parameter
            explanation list above.
        """
        super().__init__(*args, **kwargs)

        if not isinstance(codec, (Subtitle.Codec, type(None))):
            raise TypeError(f"Expected codec to be a {Subtitle.Codec}, not {codec!r}")
        if not isinstance(cc, (bool, int)) or (isinstance(cc, int) and cc not in (0, 1)):
            raise TypeError(f"Expected cc to be a {bool} or bool-like {int}, not {cc!r}")
        if not isinstance(sdh, (bool, int)) or (isinstance(sdh, int) and sdh not in (0, 1)):
            raise TypeError(f"Expected sdh to be a {bool} or bool-like {int}, not {sdh!r}")
        if not isinstance(forced, (bool, int)) or (isinstance(forced, int) and forced not in (0, 1)):
            raise TypeError(f"Expected forced to be a {bool} or bool-like {int}, not {forced!r}")

        self.codec = codec

        self.cc = bool(cc)
        self.sdh = bool(sdh)
        self.forced = bool(forced)

        if self.cc and self.sdh:
            raise ValueError("A text track cannot be both CC and SDH.")

        if self.forced and (self.cc or self.sdh):
            raise ValueError("A text track cannot be CC/SDH as well as Forced.")

        self.ass_style: pysubs2.SSAStyle | None = None
        self.ass_video_size: tuple[int, int] | None = None
        self.batch_output: bytes | None = None

        # Called after Track has been converted to another format, on the thread that converted it
        self.OnConverted: Callable[[Subtitle.Codec], None] | None = None

    @property
    def mux_language(self) -> Language:
        """The language tag written to the output file, with the script its region implies."""
        return with_script(self.language)

    def __str__(self) -> str:
        return " | ".join(
            filter(
                None,
                [
                    "SUB",
                    f"[{self.codec.value}]" if self.codec else None,
                    str(self.language),
                    self.get_track_name(),
                    self.note,
                ],
            )
        )

    @property
    def kind(self) -> str:
        """The subtitle type that the config names: "forced", "sdh" (CC counts as SDH) or "normal"."""
        return "forced" if self.forced else "sdh" if (self.sdh or self.cc) else "normal"

    def get_track_name(self) -> str | None:
        """Return the base Track Name."""
        track_name = super().get_track_name() or ""
        flag = self.cc and "CC" or self.sdh and "SDH" or self.forced and "Forced"
        if flag:
            if track_name:
                flag = f" ({flag})"
            track_name += flag
        return track_name or None

    def download(
        self,
        session: AnySession,
        prepare_drm: partial,
        max_workers: int | None = None,
        progress: partial | None = None,
        *,
        cdm: object | None = None,
        no_proxy_download: bool = False,
        proxy_download: str | None = None,
        adaptive_workers: bool = False,
        on_segments: Callable[[Track, list[Any]], None] | None = None,
        fairplay_bridge: bool = False,
        on_merge: Callable[[Track, Path, bool | None], None] | None = None,
    ) -> None:
        super().download(
            session,
            prepare_drm,
            max_workers,
            progress,
            cdm=cdm,
            no_proxy_download=no_proxy_download,
            proxy_download=proxy_download,
            adaptive_workers=adaptive_workers,
            on_segments=on_segments,
            fairplay_bridge=fairplay_bridge,
            on_merge=on_merge,
        )
        if not self.path:
            return

        if self.codec == Subtitle.Codec.fTTML and self.descriptor == Track.Descriptor.ISM:
            self.unwrap_ism_ttml()
        elif self.codec == Subtitle.Codec.fTTML:
            self.convert(Subtitle.Codec.TimedTextMarkupLang)
            self.rebase_ttml(*self.dash_offset_ms())
        elif self.codec == Subtitle.Codec.fVTT:
            self.convert(Subtitle.Codec.WebVTT)
            self.path.write_text(rebase_webvtt(self.path.read_text("utf8"), *self.dash_offset_ms()), encoding="utf8")
        elif self.codec == Subtitle.Codec.WebVTT:
            text = self.path.read_text("utf8")
            text = Subtitle.strip_webvtt_timestamp_map(text)
            text = rebase_webvtt(text, *self.dash_offset_ms())
            text = Subtitle.sanitize_webvtt_timestamps(text)
            if self.descriptor == Track.Descriptor.DASH:
                if len(self.data["dash"]["segment_durations"]) > 1:
                    text = merge_segmented_webvtt(
                        text,
                        segment_durations=self.data["dash"]["segment_durations"],
                        timescale=self.data["dash"]["timescale"],
                    )
            elif self.descriptor == Track.Descriptor.HLS:
                if len(self.data["hls"]["segment_durations"]) > 1:
                    text = merge_segmented_webvtt(
                        text,
                        segment_durations=self.data["hls"]["segment_durations"],
                        timescale=1,  # ?
                    )

            text = Subtitle.sanitize_webvtt_cue_identifiers(text)
            text = Subtitle.merge_overlapping_webvtt_cues(text)
            text = Subtitle.strip_webvtt_cue_classes(text)

            preserve_formatting = config.subtitle.get("preserve_formatting", True)

            if preserve_formatting:
                self.path.write_text(text, encoding="utf8")
            else:
                import pycaption

                try:
                    caption_set = pycaption.WebVTTReader().read(text)
                    Subtitle.merge_same_cues(caption_set)
                    Subtitle.filter_unwanted_cues(caption_set)
                    subtitle_text = pycaption.WebVTTWriter().write(caption_set)
                    self.path.write_text(subtitle_text, encoding="utf8")
                except pycaption.exceptions.CaptionReadNoCaptions:
                    # some renditions carry headers but no cues; write them out rather than fail the download
                    self.path.write_text(text, encoding="utf8")
                except pycaption.exceptions.CaptionReadSyntaxError:
                    text = Subtitle.sanitize_webvtt(text)
                    try:
                        caption_set = pycaption.WebVTTReader().read(text)
                        Subtitle.merge_same_cues(caption_set)
                        Subtitle.filter_unwanted_cues(caption_set)
                        subtitle_text = pycaption.WebVTTWriter().write(caption_set)
                        self.path.write_text(subtitle_text, encoding="utf8")
                    except Exception:
                        # Keep the sanitized version even if parsing failed
                        self.path.write_text(text, encoding="utf8")

    def dash_offset_ms(self) -> tuple[int, int]:
        """
        The DASH presentationTimeOffset and one segment's length, in ms, from the merged SegmentTemplate.
        Returns (0, 0) for a track that is not DASH or has no SegmentTemplate.
        """
        if self.descriptor != Track.Descriptor.DASH:
            return 0, 0
        from unshackle.core.manifests import DASH

        # SegmentBase/SegmentList offsets and later periods of a multi-period MPD are not read;
        # add them when a stream needs it.
        dash = self.data["dash"]
        template = DASH.merge_segment_templates(dash["adaptation_set"], dash["representation"])
        if template is None:
            return 0, 0
        timescale = int(template.get("timescale", "1"))
        first = template.find("SegmentTimeline/S")
        duration = template.get("duration") or (first is not None and first.get("d")) or "0"
        return int(template.get("presentationTimeOffset", "0")) * 1000 // timescale, int(duration) * 1000 // timescale

    def rebase_ttml(self, offset_ms: int, segment_ms: int) -> None:
        """
        Move the TTML cues back by offset_ms, under the same first-cue guard as rebase_webvtt.
        A cue carried in from before the offset starts at 0; this method drops a cue that ends by then.
        """
        if offset_ms <= 0 or not self.path:
            return
        from pycaption import CaptionList, DFXPWriter

        caption_set = Subtitle.parse(self.path.read_bytes(), Subtitle.Codec.TimedTextMarkupLang)
        offset_us = offset_ms * 1000
        first = Subtitle.first_cue_start(caption_set)
        if first is None or first < offset_us - segment_ms * 1000:
            return
        for language in caption_set.get_languages():
            kept = CaptionList()
            for caption in caption_set.get_captions(language):
                caption.start = max(caption.start - offset_us, 0)
                caption.end -= offset_us
                if caption.end > 0:
                    kept.append(caption)
            caption_set.set_captions(language, kept)
        self.path.write_text(DFXPWriter().write(caption_set), encoding="utf8")

    @staticmethod
    def mdat_payloads(data: bytes) -> list[bytes]:
        """The payload of every mdat box in a fragmented MP4 file, in file order."""
        return [body for kind, body in segment_boxes(data) if kind == b"mdat"]

    @staticmethod
    def append_cue(kept: CaptionList, caption: Caption) -> None:
        """Append caption to kept, or extend the cue that a segment or sample boundary cut and caption carries on.

        The cue to extend ends where caption starts; cues that overlap caption are looked past.
        """
        for cue in reversed(kept):
            if cue.end == caption.start and cue.get_text() == caption.get_text():
                cue.end = caption.end
                return
            if cue.end < caption.start:
                break
        kept.append(caption)

    @staticmethod
    def first_cue_start(caption_set: pycaption.CaptionSet) -> int | None:
        """The start of the first cue, in microseconds, looking past empty languages; None with no cues."""
        return next(
            (c.start for language in caption_set.get_languages() for c in caption_set.get_captions(language)[:1]),
            None,
        )

    def unwrap_ism_ttml(self) -> None:
        """
        Convert ISM fTTML to TTML with every cue on the stream timeline, counted from its first fragment.
        Smooth Streaming packagers often time the cues of a fragment from that fragment's start. A cue
        that starts before the previous fragment does marks the stream as timed that way.
        """
        from pycaption import CaptionList, CaptionSet, DFXPWriter

        from unshackle.core.tracks.subtitle_convert import finalize

        if not self.path:
            return
        ism = self.data["ism"]
        times = ism.get("fragment_times") or []
        payloads = Subtitle.mdat_payloads(self.path.read_bytes()) if times else []
        captions: dict[str, CaptionList] = defaultdict(CaptionList)
        if times and len(payloads) == len(times):
            fragments = [Subtitle.parse(payload, Subtitle.Codec.TimedTextMarkupLang) for payload in payloads]
            starts = [t * 1_000_000 // ism["timescale"] for t in times]
            origin = ism["segment_times"][0] * 1_000_000 // ism["timescale"]
            relative = any(
                (first := Subtitle.first_cue_start(fragment)) is not None and first < previous
                for previous, fragment in zip(starts, fragments[1:], strict=False)
            )
            for start, fragment in zip(starts, fragments, strict=True):
                shift = (start if relative else 0) - origin
                for language in fragment.get_languages():
                    kept = captions[language]
                    for caption in fragment.get_captions(language):
                        caption.start = max(caption.start + shift, 0)
                        caption.end += shift
                        if caption.end > 0:
                            Subtitle.append_cue(kept, caption)
        if not any(captions.values()):
            logging.getLogger("Subtitle").debug(f"ISM text: {len(payloads)} fragments, {len(times)} fragment times")
            self.convert(Subtitle.Codec.TimedTextMarkupLang)
            return

        caption_set = CaptionSet(captions)
        Subtitle.merge_same_cues(caption_set)
        out = self.path.with_suffix(f".{Subtitle.Codec.TimedTextMarkupLang.value.lower()}")
        out.write_text(DFXPWriter().write(caption_set), encoding="utf8")
        finalize(self, Subtitle.Codec.TimedTextMarkupLang, out)

    @staticmethod
    def strip_webvtt_cue_classes(text: str) -> str:
        """
        Reduce a cue payload to the markup every target format shares: ``<i>``, ``<b>``
        and ``<u>`` without their class list. It removes class spans (``<c.foo>``),
        ``<v>``, ``<lang>``, ``<rp>`` and karaoke timestamps (``<00:00:01.000>``), and
        writes ruby as ``base(reading)``, as subby does.

        A class only selects a CSS ``::cue`` rule that no player receives, so it never
        carries styling, but it does break rendering. FFmpeg's SubRip reader treats a tag
        name as a tag only while it matches ``[0-9a-zA-Z_/]``. The dot fails that test, so
        FFmpeg prints ``<i.loud>`` as cue text and then emits the closing italic-off with
        nothing opened. FFmpeg's WebVTT reader matches ``i``/``b``/``u`` exactly and drops
        the rest, so there a class silently loses the styling instead. The tags this
        method removes outright are the ones both readers already discard, and that
        libass would draw as text if a conversion carried them into ASS.
        """
        text = re.sub(r"</?c(?:\.[^\s>]*)?(?:\s[^>]*)?>", "", text)
        text = re.sub(r"(</?)([ibu])\.[^\s>]*", r"\1\2", text)
        text = re.sub(r"</?(?:v|lang)(?:\.[^\s>]*)?(?:\s[^>]*)?>", "", text)
        text = re.sub(r"<rt>([^<]*)</rt>", r"(\1)", text)
        text = re.sub(r"</?ruby>|<rp>[^<]*</rp>", "", text)
        return re.sub(r"<\d{2,}:\d{2}(?::\d{2})?\.\d{3}>", "", text)

    @staticmethod
    def strip_webvtt_timestamp_map(text: str) -> str:
        """
        Remove X-TIMESTAMP-MAP header lines (RFC 8216 §3.5, HLS only).

        Cue times are already absolute, but SubtitleEdit reads the header and offsets
        every cue by it during conversion.
        """
        # IGNORECASE: SubtitleEdit matches the header case-insensitively, so must the strip
        return re.sub(r"^[ \t]*X-TIMESTAMP-MAP[^\n]*\n?", "", text, flags=re.MULTILINE | re.IGNORECASE)

    @staticmethod
    def sanitize_webvtt_timestamps(text: str) -> str:
        """
        Set each negative time of a timing line to 00:00:00.000. Cue text stays as it is.

        Parameters:
            text: The WebVTT text as string

        Returns:
            Sanitized WebVTT text
        """

        def clamp(time: re.Match[str]) -> str:
            return "00:00:00.000" if "-" in time[0] else time[0]

        return "\n".join(
            re.sub(r"(?<!\d)(?:-?\d+:){1,2}-?\d+\.\d+", clamp, line) if "-->" in line else line
            for line in text.split("\n")
        )

    @staticmethod
    def is_cue_identifier(lines: list[str], i: int) -> bool:
        """Whether line ``i`` is a cue identifier: a ``CUE_ID_PATTERN`` line that starts a block before a timing line."""
        if not Subtitle.CUE_ID_PATTERN.match(lines[i].strip()) or (i and lines[i - 1].strip()):
            return False
        timing = next((line.strip() for line in lines[i + 1 :] if line.strip()), "")
        return "-->" in timing or bool(Subtitle.TIMING_START_PATTERN.match(timing))

    @staticmethod
    def has_webvtt_cue_identifiers(text: str) -> bool:
        """
        Examine WebVTT text for cue identifiers that need removal.

        Parameters:
            text: The WebVTT text as string

        Returns:
            True if the text has cue identifiers, False otherwise
        """
        lines = text.split("\n")
        return any(Subtitle.is_cue_identifier(lines, i) for i in range(len(lines)))

    @staticmethod
    def sanitize_webvtt_cue_identifiers(text: str) -> str:
        """
        Remove WebVTT cue identifiers that can confuse subtitle parsers.

        Some services use cue identifiers such as "Q0" and "Q1"
        that appear on their own line before the timing line. These can be
        incorrectly parsed as part of the previous cue's text by
        some parsers (like pysubs2).

        Parameters:
            text: The WebVTT text as string

        Returns:
            Sanitized WebVTT text with cue identifiers removed
        """
        lines = text.split("\n")
        return "\n".join(line for i, line in enumerate(lines) if not Subtitle.is_cue_identifier(lines, i))

    @staticmethod
    def parse_vtt_time(t: str) -> int:
        """Parse WebVTT timestamp to milliseconds. Returns 0 for malformed input."""
        try:
            t = t.replace(",", ".")
            parts = t.split(":")
            if len(parts) == 2:
                m, s = parts
                h = "0"
            elif len(parts) >= 3:
                h, m, s = parts[:3]
            else:
                return 0
            sec_parts = s.split(".")
            secs = int(sec_parts[0])
            # Handle variable millisecond digits (e.g., .5 = 500ms, .50 = 500ms, .500 = 500ms)
            ms = int(sec_parts[1].ljust(3, "0")[:3]) if len(sec_parts) > 1 else 0
            return int(h) * 3600000 + int(m) * 60000 + secs * 1000 + ms
        except (ValueError, IndexError):
            return 0

    @staticmethod
    def has_overlapping_webvtt_cues(text: str) -> bool:
        """
        Examine WebVTT text for overlapping cues that need merging.

        Detects cues with start times within 50ms of each other and the same end time,
        which indicates multi-line subtitles split into separate cues.

        Parameters:
            text: The WebVTT text as string

        Returns:
            True if the text has overlapping cues, False otherwise
        """
        timings = []
        for line in text.split("\n"):
            match = Subtitle.TIMING_LINE_PATTERN.match(line)
            if match:
                start_str, end_str = match.group(1), match.group(2)
                timings.append((Subtitle.parse_vtt_time(start_str), Subtitle.parse_vtt_time(end_str)))

        for i in range(len(timings) - 1):
            curr_start, curr_end = timings[i]
            next_start, next_end = timings[i + 1]
            if abs(curr_start - next_start) <= 50 and curr_end == next_end:
                return True

        return False

    @staticmethod
    def merge_overlapping_webvtt_cues(text: str) -> str:
        """
        Merge WebVTT cues that have overlapping/near-identical times but different line positions.

        Some services use separate cues for each line of a multi-line subtitle, with
        slightly different start times (1ms apart) and different line: positions.
        This merges them into single cues with proper line ordering based on the
        line: position (lower percentage = higher on screen = first line).

        A line of white space is cue text. A line between it and the next timing line is the
        identifier of the next cue.

        Parameters:
            text: The WebVTT text as string

        Returns:
            WebVTT text with overlapping cues merged
        """
        if not Subtitle.has_overlapping_webvtt_cues(text):
            return text

        lines = text.split("\n")
        cues: list[dict[str, Any]] = []
        header_lines = []
        in_header = True
        i = 0

        while i < len(lines):
            line = lines[i]

            if in_header:
                if "-->" in line:
                    in_header = False
                else:
                    header_lines.append(line)
                    i += 1
                    continue

            match = Subtitle.TIMING_LINE_PATTERN.match(line)
            if match:
                start_str, end_str, settings = match.groups()
                line_pos = 100.0  # Default to bottom
                line_match = Subtitle.LINE_POS_PATTERN.search(settings)
                if line_match:
                    pos_str = line_match.group(1).rstrip("%")
                    line_pos = float(pos_str)

                content_lines = []
                i += 1
                while i < len(lines) and lines[i].strip("\r") and "-->" not in lines[i]:
                    content_lines.append(lines[i])
                    i += 1
                if i < len(lines) and "-->" in lines[i] and content_lines[1:] and not content_lines[-2].strip():
                    content_lines.pop()
                while content_lines and not content_lines[-1].strip():
                    content_lines.pop()

                cues.append(
                    {
                        "start_ms": Subtitle.parse_vtt_time(start_str),
                        "end_ms": Subtitle.parse_vtt_time(end_str),
                        "start_str": start_str,
                        "end_str": end_str,
                        "line_pos": line_pos,
                        "content": "\n".join(content_lines),
                        "settings": settings,
                    }
                )
            else:
                i += 1

        # Merge overlapping cues (within 50ms of each other with same end time)
        merged_cues = []
        i = 0
        while i < len(cues):
            current = cues[i]
            group = [current]

            j = i + 1
            while j < len(cues):
                other = cues[j]
                if abs(current["start_ms"] - other["start_ms"]) <= 50 and current["end_ms"] == other["end_ms"]:
                    group.append(other)
                    j += 1
                else:
                    break

            if len(group) > 1:
                group.sort(key=lambda x: x["line_pos"])
                earliest = min(group, key=lambda x: x["start_ms"])
                merged_cues.append(
                    {
                        "start_str": earliest["start_str"],
                        "end_str": group[0]["end_str"],
                        "content": "\n".join(c["content"] for c in group),
                        "settings": "",
                    }
                )
            else:
                merged_cues.append(
                    {
                        "start_str": current["start_str"],
                        "end_str": current["end_str"],
                        "content": current["content"],
                        "settings": current["settings"],
                    }
                )

            i = j if len(group) > 1 else i + 1

        result_lines = header_lines[:]
        if result_lines and result_lines[-1].strip():
            result_lines.append("")

        for cue in merged_cues:
            result_lines.append(f"{cue['start_str']} --> {cue['end_str']}{cue['settings']}")
            result_lines.append(cue["content"])
            result_lines.append("")

        return "\n".join(result_lines)

    @staticmethod
    def sanitize_webvtt(text: str) -> str:
        """
        More thorough sanitization of WebVTT files that corrects multiple potential issues.

        This is lossy, so use it only as a fallback once normal parsing has failed. This method reduces
        the header line to a bare "WEBVTT" line, and adds one when the text has none.
        Negative timestamps become 00:00:00.000, and it pads timestamps that have no hours field to
        HH:MM:SS.mmm.

        Parameters:
            text: The WebVTT text as string

        Returns:
            Sanitized WebVTT text
        """
        text = Subtitle.sanitize_webvtt_timestamps(text.lstrip())
        if not text.startswith("WEBVTT"):
            text = "WEBVTT\n\n" + text

        sanitized_lines = ["WEBVTT"]
        timestamp_pattern = re.compile(r"^((?:\d+:)?\d+:\d+\.\d+)\s+-->\s+((?:\d+:)?\d+:\d+\.\d+)")

        for line in text.split("\n")[1:]:
            match = timestamp_pattern.match(line)
            if match:
                start_time = match.group(1)
                end_time = match.group(2)

                if start_time.count(":") == 1:
                    start_time = f"00:{start_time}"
                if end_time.count(":") == 1:
                    end_time = f"00:{end_time}"

                line = f"{start_time} --> {end_time}"

            sanitized_lines.append(line)

        return "\n".join(sanitized_lines)

    def convert(self, codec: Subtitle.Codec, *, forced: bool = False) -> Path:
        """
        Convert this Subtitle to another format.

        Backend selection is data-driven (see ``tracks/subtitle_convert.py``): unshackle
        uses the best available backend that can convert source->target, and falls back
        through the capability chain on failure. The ``conversion_method`` config key
        (``auto`` | ``subby`` | ``pysubs2`` | ``subtitleedit`` | ``pycaption``) pins the
        backend, and ``preferred_conversion_method`` nudges it per-service. An explicit
        config value always wins.

        ``forced`` marks an explicit user request (``--sub-format``). unshackle skips lossy
        downconverts of styled formats (SSA/ASS -> SRT) unless ``forced`` is True.
        """
        from unshackle.core.tracks.subtitle_convert import run_conversion

        if not self.path or not self.path.exists():
            raise ValueError("You must download the subtitle track first.")

        return run_conversion(self, codec, pin=self.conversion_pin, forced=forced)

    @property
    def conversion_pin(self) -> str | None:
        """The name of the backend that the config or the service puts first, or None."""
        method = config.subtitle.get("conversion_method") or getattr(self, "preferred_conversion_method", None)
        return None if method == "auto" else method or None

    @staticmethod
    def used_fonts(text: str) -> dict[tuple[str, bool, bool], set[str]]:
        """
        The fonts that the Dialogue lines of an ASS/SSA subtitle can ask for, each as (name, bold, italic), with the
        characters of the lines that use it, outside the override blocks.

        A line asks for the font of its style, of each \\r style and of each \\fn name in its override blocks. A \\b or
        \\i tag opens both values for the fonts of that line. Sections and style names follow libass: a style name
        that is not an exact match (libass then draws the Default style) keeps every style, with the built-in Arial
        Default when the file has none, and a bold weight keeps both bold values.
        """
        styles: dict[str, tuple[str, set[tuple[bool, bool]]]] = {"Default": ("Arial", {(False, False)})}
        lines: list[tuple[str, str]] = []
        section = ""
        columns: Sequence[str] = ()
        for line in text.splitlines():
            stripped = line.strip()
            lower = stripped.lower()
            if header := next((h for h in ASS_SECTIONS if lower.startswith(h)), None):
                section = header
                columns = ASS_STYLE_COLUMNS if "styles" in header else ASS_EVENT_COLUMNS
                continue
            key, _, value = stripped.partition(":")
            key = key.strip().lower()
            if key == "format":
                columns = [column.strip().lower() for column in value.split(",")]
            elif key == "style" and "styles" in section:
                style = dict(zip(columns, (field.strip() for field in value.split(",")), strict=False))
                bold = style.get("bold", "0")
                bolds = {bold not in ("", "0")} if bold in ("", "0", "1", "-1") else {False, True}
                italic = style.get("italic", "0") not in ("", "0")
                faces = {(b, italic) for b in bolds}
                styles[style.get("name") or "Default"] = (style.get("fontname", "Arial").lstrip("@"), faces)
            elif key == "dialogue" and section == "[events]":
                event = dict(zip(columns, value.split(",", len(columns) - 1), strict=False))
                lines.append((event.get("style", ""), event.get("text", "")))

        fonts: dict[tuple[str, bool, bool], set[str]] = {}
        for style_name, body in lines:
            tags = "".join(re.findall(r"\{[^}]*\}", body))
            named = (n.strip().lstrip("*") for n in (style_name, *re.findall(r"\\\s*r([^\\}]*)", tags)) if n.strip())
            names = {"Default" if n.lower() == "default" else n for n in named}
            used = [styles[n] for n in names] if names <= styles.keys() else list(styles.values())
            values = set().union(*(faces for _, faces in used))
            overrides = (n.strip() for n in re.findall(r"\\\s*fn([^\\}]*)", tags))
            overrides = (n[:-1].strip() if n.endswith(")") and "(" not in n else n for n in overrides)
            wanted = [*used, *((n.lstrip("@"), values) for n in overrides if n != "0")]
            any_bold = (False, True) if re.search(r"\\\s*b\d", tags) else None
            any_italic = (False, True) if re.search(r"\\\s*i\d", tags) else None
            chars = set(re.sub(r"\{[^}]*\}|\\[Nn]", "", body).replace("\\h", "\xa0"))
            for face in (
                (name.strip(), nb, ni)
                for name, faces in wanted
                if name.strip()
                for b, i in faces
                for nb in any_bold or (b,)
                for ni in any_italic or (i,)
            ):
                fonts.setdefault(face, set()).update(chars)
        return fonts

    @staticmethod
    def parse(data: bytes, codec: Subtitle.Codec) -> pycaption.CaptionSet:
        """Parse a subtitle, without the XML declaration of a TTML file, which makes bs4 warn when pycaption reads it."""
        if not isinstance(data, bytes):
            raise ValueError(f"Subtitle data must be parsed as bytes data, not {type(data).__name__}")

        import pycaption

        try:
            if codec == Subtitle.Codec.SubRip:
                text = try_ensure_utf8(data).decode("utf8")
                caption_set = pycaption.SRTReader().read(text)
            elif codec == Subtitle.Codec.fTTML:
                caption_lists: dict[str | None, pycaption.CaptionList] = defaultdict(pycaption.CaptionList)
                for segment in (
                    Subtitle.parse(payload, Subtitle.Codec.TimedTextMarkupLang)
                    for payload in Subtitle.mdat_payloads(data)
                ):
                    for lang in segment.get_languages():
                        for caption in segment.get_captions(lang):
                            Subtitle.append_cue(caption_lists[lang], caption)
                caption_set = pycaption.CaptionSet(caption_lists)
            elif codec == Subtitle.Codec.TimedTextMarkupLang:
                text = try_ensure_utf8(data).decode("utf8")
                text = re.sub(r"(?i)^[^<]*<\?xml\s[^>]*>", "", text)
                text = re.sub(r"<[^>]*>", lambda m: re.sub(r"(?<=[<\s/])tt:", "", m[0]), text)
                # pycaption reads no viewport unit and no negative size
                text = re.sub(
                    r"tts:(\w+)\s*=\s*(\"[^\"]*\"|'[^']*')",
                    lambda m: re.sub(
                        r"-(\d+(?:\.\d+)?)(px|em|%|c|pt)",
                        r"0\2",
                        re.sub(r"(?<=\d)[vr][wh]\b", "%", m[0]) if m[1] in ("extent", "origin", "padding") else m[0],
                    ),
                    text,
                )
                from unshackle.core.tracks.captions import TtmlReader

                caption_set = TtmlReader().read(Subtitle.ttml_times_to_ms(text))
            elif codec == Subtitle.Codec.fVTT:
                caption_lists = defaultdict(pycaption.CaptionList)
                caption_list, language = Subtitle.merge_segmented_wvtt(data)
                caption_lists[language] = caption_list
                caption_set = pycaption.CaptionSet(caption_lists)
            elif codec == Subtitle.Codec.WebVTT:
                text = try_ensure_utf8(data).decode("utf8")
                text = Subtitle.sanitize_broken_webvtt(text)
                text = Subtitle.space_webvtt_headers(text)
                caption_set = pycaption.WebVTTReader().read(text)
            elif codec == Subtitle.Codec.SAMI:
                # Use subby for SAMI parsing
                from subby import SAMIConverter

                converter = SAMIConverter()
                srt_subtitles = converter.from_bytes(data)
                # Convert SRT back to CaptionSet for compatibility
                srt_text = str(srt_subtitles).encode("utf8")
                caption_set = Subtitle.parse(srt_text, Subtitle.Codec.SubRip)
            elif codec == Subtitle.Codec.SCC:
                try:
                    caption_set = pycaption.SCCReader().read(try_ensure_utf8(data).decode("utf8"))
                except ValueError as e:
                    raise pycaption.exceptions.CaptionReadSyntaxError(e) from e
            else:
                raise ValueError(f'Unknown Subtitle format "{codec}"...')
        except pycaption.exceptions.CaptionReadSyntaxError as e:
            raise SyntaxError(f'A syntax error has occurred when reading the "{codec}" subtitle: {e}') from e
        except pycaption.exceptions.CaptionReadNoCaptions:
            return pycaption.CaptionSet({"en": []})

        # remove empty caption lists or some code breaks, especially if it's the first list
        for language in caption_set.get_languages():
            if not caption_set.get_captions(language):
                # noinspection PyProtectedMember
                del caption_set._captions[language]

        return caption_set

    @staticmethod
    def ttml_times_to_ms(text: str) -> str:
        """Rewrite each begin, end and dur of a TTML document to whole milliseconds on the document timeline.

        pycaption reads no tick time, counts frames at 30 fps and ignores the begin of a parent element.
        """
        root = re.search(r"<tt\b[^>]*>", text)

        def rate(name: str) -> float | None:
            found = root and re.search(rf"\s[\w.-]+:{name}\s*=\s*[\"']\s*([\d.]+)(?:\s+([\d.]+))?\s*[\"']", root[0])
            try:
                return (found and float(found[1]) / float(found[2] or 1)) or None
            except (ValueError, ZeroDivisionError):
                return None

        frame_rate = rate("frameRate")
        fps = (frame_rate or 30) * (rate("frameRateMultiplier") or 1)
        sub_frame_rate = rate("subFrameRate") or 1
        tick_rate = rate("tickRate") or (fps * sub_frame_rate if frame_rate else 1)
        units = {"h": 3600, "m": 60, "s": 1, "ms": 0.001, "f": 1 / fps, "t": 1 / tick_rate}

        def seconds(value: str) -> float | None:
            if clock := re.fullmatch(r"\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)(?::(\d+)(?:\.(\d+))?)?\s*", value):
                h, m, s, frames, sub_frames = clock.groups()
                frame_part = (int(frames or 0) + int(sub_frames or 0) / sub_frame_rate) / fps
                return int(h) * 3600 + int(m) * 60 + float(s) + frame_part
            offset = re.fullmatch(r"\s*(\d+(?:\.\d+)?)(h|ms|m|s|f|t)\s*", value)
            return float(offset[1]) * units[offset[2]] if offset else None

        begins = [0.0]

        def retime(tag: re.Match[str]) -> str:
            if tag[2] not in ("body", "div", "p", "span"):
                return tag[0]
            if tag[1]:
                if len(begins) > 1:
                    begins.pop()
                return tag[0]
            parent = begins[-1]

            def to_ms(attribute: re.Match[str]) -> str:
                value = seconds(attribute[4])
                if value is None:
                    return attribute[0]
                if attribute[2] != "dur":
                    value += parent
                return f"{attribute[1]}{attribute[3]}{round(value * 1000)}ms{attribute[3]}"

            if not tag[3]:
                begin = re.search(r"\sbegin\s*=\s*[\"']([^\"']*)", tag[0])
                own = seconds(begin[1]) if begin else None
                begins.append(parent + (own or 0))
            return re.sub(r"(\s(begin|end|dur)\s*=\s*)([\"'])([^\"']*)\3", to_ms, tag[0])

        return re.sub(r"<!--.*?-->|<(/?)([\w:.-]+)(?:\s[^>]*?)?(/?)>", retime, text, flags=re.DOTALL)

    @staticmethod
    def sanitize_broken_webvtt(text: str) -> str:
        """
        Remove or fix corrupted WebVTT lines, particularly those with invalid timestamps.

        Parameters:
            text: The WebVTT text as string

        Returns:
            Sanitized WebVTT text with corrupted lines removed
        """
        lines = text.splitlines()
        sanitized_lines = []

        i = 0
        while i < len(lines):
            if not lines[i].strip():
                sanitized_lines.append(lines[i])
                i += 1
                continue

            if "-->" in lines[i]:
                timestamp_parts = lines[i].split("-->")
                if len(timestamp_parts) != 2 or not timestamp_parts[1].strip() or timestamp_parts[1].strip() == "0":
                    j = i + 1
                    while j < len(lines) and "-->" not in lines[j] and lines[j].strip():
                        j += 1
                    i = j
                    continue

                sanitized_lines.append(lines[i])
            else:
                sanitized_lines.append(lines[i])

            i += 1

        return "\n".join(sanitized_lines)

    @staticmethod
    def space_webvtt_headers(data: str | bytes) -> str:
        """
        Space out the WEBVTT Headers from Captions.

        Segmented VTT when merged may have the WEBVTT headers part of the next caption
        as they were not separated far enough from the previous caption and ended up
        as caption text rather than the header for the next segment.

        A header starts a line or touches the text before it, and white space follows it. This stays
        ambiguous: cue text such as "(WEBVTT format)" reads as a header, and a header after a segment
        that ends in a space reads as cue text.
        """
        if isinstance(data, bytes):
            data = try_ensure_utf8(data).decode("utf8")
        elif not isinstance(data, str):
            raise ValueError(f"Expecting data to be a str, not {data!r}")

        text = re.sub(
            r"(?m)(?:^[^\S\n]*|(?<=\S))\ufeff?WEBVTT(?=\s|\ufeff|WEBVTT|$)", "\n\nWEBVTT", data.replace("\r", "")
        )
        return text.replace("\n\n\n", "\n \n\n").replace("\n\n<", "\n<")

    @staticmethod
    def merge_same_cues(caption_set: pycaption.CaptionSet) -> None:
        """Merge captions with the same timecodes and text as one in-place."""
        import pycaption

        for lang in caption_set.get_languages():
            captions = caption_set.get_captions(lang)
            last_caption = None
            concurrent_captions = pycaption.CaptionList()
            merged_captions = pycaption.CaptionList()
            for caption in captions:
                if last_caption:
                    if (caption.start, caption.end) == (last_caption.start, last_caption.end):
                        if caption.get_text() != last_caption.get_text():
                            concurrent_captions.append(caption)
                        last_caption = caption
                        continue
                    else:
                        merged_captions.append(pycaption.base.merge(concurrent_captions))
                concurrent_captions = [caption]
                last_caption = caption

            if concurrent_captions:
                merged_captions.append(pycaption.base.merge(concurrent_captions))
            if merged_captions:
                caption_set.set_captions(lang, merged_captions)

    @staticmethod
    def filter_unwanted_cues(caption_set: pycaption.CaptionSet) -> None:
        """
        Filter out subtitle cues containing only &nbsp; or whitespace.
        """
        import pycaption

        for lang in caption_set.get_languages():
            captions = caption_set.get_captions(lang)
            filtered_captions = pycaption.CaptionList()

            for caption in captions:
                text = caption.get_text().strip()
                if not text or text == "&nbsp;" or all(c in " \t\n\r\xa0" for c in text.replace("&nbsp;", "\xa0")):
                    continue

                filtered_captions.append(caption)

            caption_set.set_captions(lang, filtered_captions)

    @staticmethod
    def merge_segmented_wvtt(data: bytes, period_start: float = 0.0) -> tuple[CaptionList, str | None]:
        """
        Convert Segmented DASH WebVTT cues into a pycaption Caption List.
        Also returns an ISO 639-2 alpha-3 language tag if available.

        Code ported originally by xhlove to Python from shaka-player.
        rlaphoenix has since improved it with pycaption functions.
        """
        from pycaption import Caption, CaptionList, CaptionNode, WebVTTReader
        from pycaption.geometry import Layout

        captions = CaptionList()

        # init:
        saw_wvtt_box = False
        timescale = None
        language = None
        trex_duration = trex_size = None

        # media:
        # > tfhd
        default_duration = None
        default_size = None
        # > tfdt
        saw_tfdt_box = False
        base_time = 0
        # > trun
        saw_trun_box = False
        samples: list[tuple[int, int, int]] = []

        for kind, fields in segment_boxes(data):
            # init
            if kind == b"mdhd":
                timescale, language = fields

            if kind == b"stsd" and b"wvtt" in fields:
                saw_wvtt_box = True

            if kind == b"trex":
                trex_duration, trex_size = fields

            # media
            if kind == b"styp":
                # styp opens a new segment, so reset per-segment fragment state
                saw_tfdt_box = False
                base_time = 0
                saw_trun_box = False
                samples = []

            if kind == b"tfhd":
                default_duration = fields[0] or trex_duration
                default_size = fields[1] or trex_size

            if kind == b"tfdt":
                saw_tfdt_box = True
                base_time = fields

            if kind == b"trun":
                saw_trun_box = True
                samples = fields

            if kind == b"mdat":
                if not timescale:
                    raise ValueError("Timescale was not found in the Segmented WebVTT.")
                if not saw_wvtt_box:
                    raise ValueError("The WVTT box was not found in the Segmented WebVTT.")
                if not saw_tfdt_box:
                    raise ValueError("The TFDT box was not found in the Segmented WebVTT.")
                if not saw_trun_box:
                    raise ValueError("The TRUN box was not found in the Segmented WebVTT.")

                sizes = [size or default_size or 0 for _, size, _ in samples]
                if all(sizes) and sum(sizes) == len(fields):
                    sample_cues = [
                        cue_boxes(fields[start : start + size])
                        for start, size in zip(accumulate(sizes, initial=0), sizes, strict=False)
                    ]
                else:
                    sample_cues = [[cue] for cue in cue_boxes(fields)]
                decode_time = base_time + period_start

                for (sample_duration, _, composition_offset), cues in zip(samples, sample_cues, strict=False):
                    duration = sample_duration or default_duration or 0
                    start_time = decode_time + composition_offset
                    end_time = start_time + duration
                    decode_time += duration
                    for cue in cues:
                        layout: Layout | None = None
                        nodes: list[CaptionNode] = []
                        for name, text in cue:
                            if name == b"sttg":
                                layout = Layout(webvtt_positioning=text)
                            else:
                                nodes.extend(
                                    [
                                        node
                                        for line in text.split("\n")
                                        for node in [
                                            CaptionNode.create_text(WebVTTReader()._decode(line)),
                                            CaptionNode.create_break(),
                                        ]
                                    ]
                                )
                                nodes.pop()

                        if nodes:
                            caption = Caption(
                                start=start_time * 1_000_000 / timescale,
                                end=end_time * 1_000_000 / timescale,
                                nodes=nodes,
                                layout_info=layout,
                            )
                            Subtitle.append_cue(captions, caption)

        return captions, language

    def sample_slice(
        self, starts: Sequence[float], timescale: float = 1, window: tuple[int, int] | None = None
    ) -> slice:
        """Return the segments of ``window`` plus one segment on each side.

        Cue times in a segment are absolute, so ``sample_start`` stays zero and ``trim`` makes the cut.
        A track that ends before the window keeps only its last segment.
        """
        try:
            keep = super().sample_slice(starts, timescale, window)
        except click.ClickException:
            keep = slice(len(starts) - 1, None)
        self.sample_start = 0.0
        if keep.start is None:
            return keep
        return slice(max(keep.start - 1, 0), None if keep.stop is None else keep.stop + 1)

    def trim(self, start: float, end: float) -> bool:
        """Keep the cues between ``start`` and ``end`` seconds and move them to start at zero.

        WebVTT is cut as text, so the cue settings stay. Returns False and leaves the file whole
        when pysubs2 cannot read or write its format.
        """
        import pysubs2

        low, high = round(start * 1000), round(end * 1000)
        try:
            if self.codec == Subtitle.Codec.WebVTT and self.path:
                self.path.write_text(trim_webvtt(self.path.read_text("utf8"), low, high), "utf8")
            else:
                subs = pysubs2.load(str(self.path), encoding="utf-8")
                subs.events = [event for event in subs.events if event.end > low and event.start < high]
                for event in subs.events:
                    event.start = max(event.start, low) - low
                    event.end = min(event.end, high) - low
                subs.save(str(self.path))
        except (pysubs2.exceptions.Pysubs2Error, UnicodeDecodeError, NotImplementedError):
            return False
        self.sample_start = start
        return True

    def strip_hearing_impaired(self) -> None:
        """
        Remove the SDH captions.

        Full-width bracket SDH, which no SDH method finds, goes first: the track becomes SRT and
        strip_full_width_sdh runs. A Japanese track then skips the SDH method, because each method also removes the
        ruby readings that the track writes in ASCII brackets.

        The 'sdh_method' setting in config gives the SDH stripping method:
        - 'auto' (default): subby for SRT; otherwise SubtitleEdit, or SRT conversion and subby; filter-subs last
        - 'subby': subby, after SRT conversion of a non-SRT track
        - 'subtitleedit': Uses SubtitleEdit when available
        - 'filter-subs': Uses subtitle-filter library
        """
        if not self.path or not self.path.exists():
            raise ValueError("You must download the subtitle track first.")

        styled_codec = self.codec if self.ass_style else None
        text = self.path.read_text("utf-8", errors="replace")
        full_width = bool(FULL_WIDTH_SDH.search(text))
        if full_width:
            if self.codec != Subtitle.Codec.SubRip:
                self.convert(Subtitle.Codec.SubRip, forced=True)
                text = self.path.read_text("utf-8", errors="replace")
            self.path.write_text(self.strip_full_width_sdh(text), encoding="utf-8")
        if not (full_width and self.language.language == "ja"):
            self.strip_with_sdh_method()
        if styled_codec and self.codec != styled_codec and self.path.read_text("utf-8", errors="replace").strip():
            self.convert(styled_codec)

    def strip_with_sdh_method(self) -> None:
        """Strip SDH with the method that the 'sdh_method' setting gives."""
        assert self.path is not None
        sdh_method = config.subtitle.get("sdh_method", "auto")
        was_srt = self.codec == Subtitle.Codec.SubRip

        if sdh_method == "subby" and was_srt:
            self.strip_with_subby()
            return
        elif sdh_method == "subtitleedit" and binaries.SubtitleEdit:
            pass  # Continue to SubtitleEdit section below
        elif sdh_method == "auto" and was_srt:
            try:
                self.strip_with_subby()
                return
            except ImportError:
                raise
            except Exception as e:  # Fall through to other methods
                logging.getLogger("Subtitle").debug(f"subby SDH strip failed, falling back: {e!r}")

        conversion_method = config.subtitle.get("conversion_method", "auto")
        use_subtitleedit = sdh_method == "subtitleedit" or (
            sdh_method == "auto" and conversion_method in ("auto", "subtitleedit")
        )

        if binaries.SubtitleEdit and use_subtitleedit:
            from unshackle.core.tracks.subtitle_convert import SUBTITLE_EDIT_FORMATS, subtitleedit_args

            assert self.codec is not None
            output_format = SUBTITLE_EDIT_FORMATS.get(self.codec, self.codec.name.lower())
            run_tool(
                "SubtitleEdit",
                subtitleedit_args(
                    binaries.SubtitleEdit, self.path, output_format, output_folder=self.path.parent, remove_hi=True
                ),
                "SubtitleEdit strip SDH",
                cancel=SUBTITLES_CANCELLED,
                format=output_format,
            )
        else:
            if config.subtitle.get("convert_before_strip", True) and not was_srt:
                # subby and filter-subs read SRT only; force the (possibly lossy) conversion so content and
                # codec label stay in sync. convert() relabels path/codec only on real conversion.
                self.convert(Subtitle.Codec.SubRip, forced=True)

            if sdh_method in ("auto", "subby") and not was_srt and self.codec == Subtitle.Codec.SubRip:
                try:
                    self.strip_with_subby()
                except ImportError:
                    raise
                except Exception as e:
                    logging.getLogger("Subtitle").debug(f"subby SDH strip failed, falling back: {e!r}")
                    self.strip_with_filter_subs()
            else:
                self.strip_with_filter_subs()

    @staticmethod
    def strip_full_width_sdh(text: str) -> str:
        """
        Remove each full-width bracket group, such as （雷鳴） or a （美咲） speaker label, from SRT text.

        Only the bracket width tells a label from a ruby reading in ASCII brackets (寒(さみ)い), so ASCII brackets
        stay. A line left with no text but tags, music notes or ～ goes, and so does a cue left with no line. A cue
        of two speakers left with one line loses its hyphen. A dropped line gives its {\\anN} tag to the first line
        that stays. A block with no timing line is text of the cue before it.
        """
        cues: list[tuple[str, list[str]]] = []
        for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
            lines = block.split("\n")
            at = next((i for i, line in enumerate(lines[:2]) if Subtitle.TIMING_LINE_PATTERN.match(line)), None)
            if at is not None:
                cues.append((lines[at], lines[at + 1 :]))
            elif cues:
                cues[-1][1].extend(lines)
        out: list[str] = []
        for timing, lines in cues:
            kept: list[list[str]] = []
            tags, dashes = "", 0
            for line in lines:
                lead = SRT_LINE_LEAD.match(line)
                assert lead is not None
                dashes += bool(lead[2])
                body = line[lead.end() :]
                while (cut := FULL_WIDTH_SDH.sub("", body)) != body:
                    body = cut.strip()
                if NO_DIALOGUE.fullmatch(FORMAT_TAG.sub("", body)):
                    tags += "".join(re.findall(AN_TAG, lead[1]))
                else:
                    kept.append([lead[1], lead[2] or "", body])
            if not kept:
                continue
            if len(kept) == 1 and dashes > 1:
                kept[0][1] = ""
            if not re.search(AN_TAG, kept[0][0]):
                kept[0][0] = tags + kept[0][0]
            out.append("\n".join([str(len(out) + 1), timing, *("".join(line) for line in kept)]))
        return "\n\n".join(out) + "\n" if out else ""

    def strip_with_subby(self) -> None:
        """Strip SDH from this SRT file with subby."""
        from subby import CommonIssuesFixer, SDHStripper

        assert self.path is not None
        srt, _ = CommonIssuesFixer().from_file(self.path)
        stripped, status = SDHStripper().from_srt(srt)
        if status is True:
            stripped.save(self.path)

    def strip_with_filter_subs(self) -> None:
        """Strip SDH from this SRT file with filter-subs, which also removes speaker names."""
        from subtitle_filter import Subtitles

        assert self.path is not None
        try:
            sub = Subtitles(self.path)
            try:
                sub.filter(rm_fonts=True, rm_ast=True, rm_music=True, rm_effects=True, rm_names=True, rm_author=True)
            except ValueError as e:
                if "too many values to unpack" in str(e):
                    # Retry without name removal if the error is due to multiple colons in time references
                    # This can happen with lines like "at 10:00 and 2:00"
                    sub = Subtitles(self.path)
                    sub.filter(
                        rm_fonts=True, rm_ast=True, rm_music=True, rm_effects=True, rm_names=False, rm_author=True
                    )
                else:
                    raise
            sub.save()
        except OSError as e:
            if "is not valid subtitle file" in str(e):
                log = logging.getLogger("Subtitle")
                log.warning(f"Failed to strip SDH from {self.path.name}, keeping it as is: {e}")
            else:
                raise


__all__ = ("Subtitle",)
