"""
Subtitle conversion backend registry.

Routing is data-driven: each backend declares which (source -> target) codec pairs it can
read/write, whether it is available in the current environment, and a preference rank.
``resolve_backends`` filters the registry to the available backends that can convert the
requested pair and orders them by rank. ``run_conversion`` tries each in turn (a real
fallback chain) until one succeeds.

The public entry point stays ``Subtitle.convert`` / ``Subtitle.strip_hearing_impaired`` in
subtitle.py. This module only holds the selection + conversion logic so subtitle.py keeps
the codec enum, ``parse``, sanitizers and cue helpers (the collaborators backends reuse).
"""

from __future__ import annotations

import html
import logging
import math
import re
import shutil
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from itertools import pairwise, product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import TYPE_CHECKING, Any, Protocol

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import SUBTITLES_CANCELLED, DownloadCancelled
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.tracks.subtitle import Subtitle
from unshackle.core.utils.subprocess import ToolFailed, run_tool

if TYPE_CHECKING:
    import pysubs2
    from pycaption import CaptionSet

log = logging.getLogger("subtitle")

Codec = Subtitle.Codec

# SubtitleEdit (and the cross-platform seconv port) /convert format names.
# Shared by SubtitleEditBackend and strip_hearing_impaired so the map lives once.
SUBTITLE_EDIT_FORMATS: dict[Codec, str] = {
    Codec.SubRip: "subrip",
    Codec.SubStationAlpha: "substationalpha",
    Codec.SubStationAlphav4: "advancedsubstationalpha",
    Codec.TimedTextMarkupLang: "timedtext1.0",
    Codec.WebVTT: "webvtt",
    Codec.SAMI: "sami",
    Codec.MicroDVD: "microdvd",
}


# pycaption can only WRITE these three formats.
PYCAPTION_WRITERS = frozenset({Codec.SubRip, Codec.TimedTextMarkupLang, Codec.WebVTT})

PYSUBS2_FORMATS: dict[Codec, str] = {
    Codec.SubRip: "srt",
    Codec.SubStationAlpha: "ssa",
    Codec.SubStationAlphav4: "ass",
    Codec.WebVTT: "vtt",
    Codec.TimedTextMarkupLang: "ttml",
    Codec.SAMI: "sami",
    Codec.MicroDVD: "microdvd",
    Codec.MPL2: "mpl2",
    Codec.TMP: "tmp",
}


def write_captions(caption_set: CaptionSet, target: Codec) -> str:
    """The text of ``caption_set`` in ``target``, a codec of ``PYCAPTION_WRITERS``."""
    from pycaption import DFXPWriter, SRTWriter

    from unshackle.core.tracks.captions import WebVTTWriter

    writers = {Codec.SubRip: SRTWriter, Codec.TimedTextMarkupLang: DFXPWriter, Codec.WebVTT: WebVTTWriter}
    return str(writers[target]().write(caption_set))


def is_seconv(binary: object) -> bool:
    """True for the SubtitleEdit 5+ CLI (seconv). 4.x binaries need legacy /convert syntax."""
    name = str(binary).replace("\\", "/").rsplit("/", 1)[-1]
    return name.lower().rsplit(".", 1)[0] == "seconv"


def subtitleedit_args(
    binary: object,
    src: Path,
    fmt: str,
    *,
    output_folder: Path | None = None,
    convert_colors: bool = False,
    remove_hi: bool = False,
) -> list[str]:
    """
    Assemble a SubtitleEdit batch-convert command in 5.x (seconv ``--flags``) or 4.x
    (``/convert /flags``) syntax, per ``is_seconv``.

    Both name the output ``<input-stem>.<format-ext>``. ``output_folder`` steers placement
    (a bare ``--output-filename`` resolves against the cwd, not the input dir). Overwrite is
    always set so re-runs and in-place transforms (SDH) do not fail on an existing file.
    """
    if not is_seconv(binary):
        args = [str(binary), "/convert", str(src), fmt, "/encoding:utf8", "/overwrite"]
        if output_folder is not None:
            args.append(f"/outputfolder:{output_folder}")
        if convert_colors:
            args.append("/ConvertColorsToDialog")
        if remove_hi:
            args.append("/RemoveTextForHI")
        return args

    args = [str(binary), str(src), fmt, "--encoding:utf-8", "--overwrite"]
    if output_folder is not None:
        args.append(f"--output-folder:{output_folder}")
    if convert_colors:
        args.append("--convert-colors-to-dialog")
    if remove_hi:
        args.append("--remove-text-for-hi")
    return args


SUBSTATION: frozenset[Codec] = frozenset({Codec.SubStationAlpha, Codec.SubStationAlphav4})

# Styled SubStation formats flattened to SRT lose positioning/colours/italics.
# Never performed automatically, only when the user explicitly forces a target format.
LOSSY_DOWNCONVERTS: frozenset[tuple[Codec, Codec]] = frozenset(
    {
        (Codec.SubStationAlpha, Codec.SubRip),
        (Codec.SubStationAlphav4, Codec.SubRip),
    }
)


class SubtitleBackend(Protocol):
    name: str

    def is_available(self) -> bool: ...

    def can_convert(self, source: Codec, target: Codec) -> bool: ...

    def rank(self, source: Codec, target: Codec) -> int: ...

    def convert(self, source: Codec, src: Path, target: Codec, out: Path) -> None:
        """Convert ``src`` (a ``source`` file) to ``target``, writing to ``out``. Raise on failure."""
        ...


class SubtitleEditBackend:
    """SubtitleEdit / seconv CLI. Highest fidelity (keeps positioning + italics) when present."""

    name = "subtitleedit"
    reads = frozenset(SUBTITLE_EDIT_FORMATS)
    writes = frozenset(SUBTITLE_EDIT_FORMATS)

    def is_available(self) -> bool:
        return bool(binaries.SubtitleEdit)

    def can_convert(self, source: Codec, target: Codec) -> bool:
        # Segmented box formats cannot be read by SubtitleEdit.
        if source in (Codec.fTTML, Codec.fVTT):
            return False
        return source in self.reads and target in self.writes

    def rank(self, source: Codec, target: Codec) -> int:
        if source in SUBSTATION and target in (Codec.TimedTextMarkupLang, Codec.WebVTT):
            return 3
        return 0

    @staticmethod
    def run(source: Codec, src: Path, target: Codec, folder: Path, label: str, *extra: str, **options: Any) -> None:
        args = subtitleedit_args(
            binaries.SubtitleEdit,
            src,
            SUBTITLE_EDIT_FORMATS[target],
            output_folder=folder,
            convert_colors=(target == Codec.SubRip),
        )
        run_tool(
            "SubtitleEdit",
            [*args, *extra],
            label,
            cancel=SUBTITLES_CANCELLED,
            source=str(source),
            target=str(target),
            **options,
        )

    def convert(self, source: Codec, src: Path, target: Codec, out: Path) -> None:
        self.run(source, src, target, out.parent, "SubtitleEdit convert")
        # SE5 names the output <input-stem>.<format-ext>, which may differ from our target
        # suffix (e.g. timedtext1.0 -> .ttml). Normalise it onto `out`.
        if not out.exists():
            produced = next((p for p in out.parent.glob(f"{src.stem}.*") if p not in (src, out)), None)
            if produced is None:
                raise FileNotFoundError(f"SubtitleEdit produced no output for {src.name} -> {target.name}")
            produced.replace(out)
        if source == Codec.WebVTT and target in SUBSTATION:
            layer_zero(out)


class Pysubs2Backend:
    """pysubs2: pure Python, broad format support, best fidelity for SSA/ASS (native style model)."""

    name = "pysubs2"
    formats = frozenset(PYSUBS2_FORMATS)

    def is_available(self) -> bool:
        return True

    def can_convert(self, source: Codec, target: Codec) -> bool:
        return source in self.formats and target in self.formats

    def rank(self, source: Codec, target: Codec) -> int:
        # Preferred reader for styled SubStation sources; solid general fallback otherwise.
        return 1 if source in SUBSTATION else 2

    def convert(self, source: Codec, src: Path, target: Codec, out: Path) -> None:
        import pysubs2

        subs = pysubs2.load(str(src), encoding="utf-8-sig")
        subs.save(str(out), format_=PYSUBS2_FORMATS[target], encoding="utf-8")


class SubbyBackend:
    """subby: purpose-built for streaming subs. WebVTT/SAMI -> SRT + CommonIssuesFixer cleanup.

    fVTT is left to pycaption: subby times a sample that holds several cues one after the other.
    """

    name = "subby"
    reads = frozenset({Codec.WebVTT, Codec.SAMI})
    # Native SRT output; non-SRT targets re-encoded from the SRT intermediate via pycaption.
    writes = PYCAPTION_WRITERS

    def is_available(self) -> bool:
        return True

    def can_convert(self, source: Codec, target: Codec) -> bool:
        return source in self.reads and target in self.writes

    def rank(self, source: Codec, target: Codec) -> int:
        # Great for *->SRT (adds cleanup); the SRT intermediate is lossy for other targets.
        return 1 if target == Codec.SubRip else 5

    def convert(self, source: Codec, src: Path, target: Codec, out: Path) -> None:
        from subby import CommonIssuesFixer, SAMIConverter, WebVTTConverter

        converter = WebVTTConverter if source == Codec.WebVTT else SAMIConverter
        srt_subtitles = converter().from_file(src)
        fixed_srt, _ = CommonIssuesFixer().from_srt(srt_subtitles)
        if target == Codec.SubRip:
            fixed_srt.save(out, encoding="utf8")
            return
        temp_srt = src.with_suffix(".temp.srt")
        fixed_srt.save(temp_srt, encoding="utf8")
        try:
            caption_set = Subtitle.parse(temp_srt.read_bytes(), Codec.SubRip)
            Subtitle.merge_same_cues(caption_set)
            out.write_text(write_captions(caption_set, target), encoding="utf8")
        finally:
            temp_srt.unlink(missing_ok=True)


class PycaptionBackend:
    """pycaption: first for TTML, which it reads through Subtitle.parse with its timing and div fixes; last otherwise."""

    name = "pycaption"
    reads = frozenset(
        {Codec.SubRip, Codec.TimedTextMarkupLang, Codec.WebVTT, Codec.SAMI, Codec.SCC, Codec.fTTML, Codec.fVTT}
    )
    writes = PYCAPTION_WRITERS

    def is_available(self) -> bool:
        return True

    def can_convert(self, source: Codec, target: Codec) -> bool:
        return source in self.reads and target in self.writes

    def rank(self, source: Codec, target: Codec) -> int:
        return 1 if source == Codec.TimedTextMarkupLang else 9

    def convert(self, source: Codec, src: Path, target: Codec, out: Path) -> None:
        out.write_text(self.write(source, src, target), encoding="utf8")

    @staticmethod
    def write(source: Codec, src: Path, target: Codec) -> str:
        caption_set = Subtitle.parse(src.read_bytes(), source)
        Subtitle.merge_same_cues(caption_set)
        if target == Codec.WebVTT:
            Subtitle.filter_unwanted_cues(caption_set)
        return write_captions(caption_set, target)


class SrtRouteBackend:
    """WebVTT or TTML to SSA/ASS through SRT, and TTML to SRT through WebVTT.

    pysubs2 alone drops WebVTT line: and TTML italics and regions, and pycaption writes no position in SRT. TTML goes to
    WebVTT with pycaption, subby writes SRT with {\\an8} on a top cue, and pysubs2 writes SSA/ASS from that SRT. Bold and
    underline go through subby as SSA/ASS tags, as subby drops <b> and <u>. The route skips CommonIssuesFixer, which
    joins a top and a bottom cue of the same time into one top cue.
    """

    name = "srt-route"
    pairs = frozenset(
        {(Codec.TimedTextMarkupLang, Codec.SubRip), *product((Codec.WebVTT, Codec.TimedTextMarkupLang), SUBSTATION)}
    )

    def is_available(self) -> bool:
        return True

    def can_convert(self, source: Codec, target: Codec) -> bool:
        return (source, target) in self.pairs

    def rank(self, source: Codec, target: Codec) -> int:
        return 1

    def convert(self, source: Codec, src: Path, target: Codec, out: Path) -> None:
        if source == Codec.TimedTextMarkupLang:
            text = PycaptionBackend.write(source, src, Codec.WebVTT)
        else:
            text = src.read_text(encoding="utf-8-sig")
        from subby import WebVTTConverter

        if target == Codec.SubRip:
            WebVTTConverter().from_string(text).save(out, encoding="utf8")
            return
        import pysubs2

        text = re.sub(r"<(/?)([bu])>", lambda m: f"{{\\{m[2]}{0 if m[1] else 1}}}", text)
        srt = WebVTTConverter().from_string(text).export()
        subs = pysubs2.SSAFile.from_string(srt, format_="srt", keep_unknown_html_tags=True)
        subs.save(str(out), format_=PYSUBS2_FORMATS[target], encoding="utf-8")


REGISTRY: list[SubtitleBackend] = [
    SubtitleEditBackend(),
    SrtRouteBackend(),
    SubbyBackend(),
    Pysubs2Backend(),
    PycaptionBackend(),
]


def resolve_backends(source: Codec, target: Codec, *, pin: str | None = None) -> list[SubtitleBackend]:
    """Available backends that can convert source->target, ordered by rank. A pinned backend goes first."""
    available = [b for b in REGISTRY if b.is_available() and b.can_convert(source, target)]
    if pin:
        pinned = [b for b in available if b.name == pin]
        rest = sorted((b for b in available if b.name != pin), key=lambda b: b.rank(source, target))
        return pinned + rest
    return sorted(available, key=lambda b: b.rank(source, target))


# Formats with no entity syntax of their own. WebVTT and TTML keep theirs escaped.
PLAIN_TEXT_TARGETS: frozenset[Codec] = frozenset({Codec.SubRip, Codec.SubStationAlpha, Codec.SubStationAlphav4})


def layer_zero(out: Path) -> None:
    """Put every Dialogue of an SSA/ASS file on layer 0.

    SubtitleEdit gives each WebVTT cue its own layer, and libass skips collision detection between layers, so
    overlapping cues draw over each other.
    """
    text = out.read_text(encoding="utf8")
    out.write_text(re.sub(r"(?m)^Dialogue:\s*\d+,", "Dialogue: 0,", text), encoding="utf8")


def decode_entities(out: Path) -> None:
    """
    Turn HTML entities into real characters in a format that has no entity syntax.

    FFmpeg's SubRip reader (mpv, VLC, Plex, Jellyfin) and libass draw ``&amp;`` and the
    other entities as literal text. Backends differ here: subby and SubtitleEdit
    decode, pysubs2 does not.
    """
    text = out.read_text(encoding="utf8")
    if "&" not in text:
        return
    decoded = re.sub(
        r"&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});",
        lambda m: html.unescape(m.group(0)),
        text,
    )
    if decoded != text:
        out.write_text(decoded, encoding="utf8")


ASS_CANVAS_HEIGHT = 1080
ASS_STYLE_DEFAULTS: dict[str, Any] = {
    "fontsize": 72,
    "bold": True,
    "outline": 3.6,
    "shadow": 1.5,
    "backcolor": "&HA0000000",
    "marginl": 100,
    "marginr": 100,
    "marginv": 60,
}
NON_NEGATIVE_STYLE_FIELDS = frozenset({"fontsize", "outline", "shadow", "scalex", "scaley"})


def ass_color(text: str) -> pysubs2.Color:
    """Read an ``&HAABBGGRR`` colour, the form an ASS style line uses."""
    import pysubs2

    value = int(text.strip().upper().removeprefix("&H").rstrip("&"), 16)
    if not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"{text!r} is not an &HAABBGGRR colour")
    return pysubs2.Color(value & 0xFF, value >> 8 & 0xFF, value >> 16 & 0xFF, value >> 24 & 0xFF)


def style_field_value(name: str, current: Any, value: Any) -> Any:
    """``value`` as the type of the style field that holds ``current``; ValueError or TypeError when it does not fit."""
    import pysubs2

    if isinstance(current, pysubs2.Color):
        if not isinstance(value, str):
            raise ValueError
        return ass_color(value)
    if isinstance(current, bool) != isinstance(value, bool):
        raise ValueError
    if isinstance(current, bool):
        return value
    if isinstance(current, str):
        if not isinstance(value, str) or not value.strip() or "," in value or not value.isprintable():
            raise ValueError
        return value
    number = float(value)
    if not math.isfinite(number) or (name in NON_NEGATIVE_STYLE_FIELDS and number < 0):
        raise ValueError
    if isinstance(current, float):
        return number
    if not number.is_integer():
        raise ValueError
    return type(current)(int(number))


def build_ass_style(fields: Mapping[str, Any]) -> pysubs2.SSAStyle:
    """Build the style for converted subtitles from style fields over ``ASS_STYLE_DEFAULTS``.

    A field is a pysubs2 name (``primarycolor``) or an ASS one (``PrimaryColour``). Sizes and margins are for a
    1080-line canvas. A value that does not fit its field raises ValueError.
    """
    import pysubs2

    style = pysubs2.SSAStyle()
    for name, value in {**ASS_STYLE_DEFAULTS, **fields}.items():
        field = str(name).lower().replace("colour", "color")
        if field not in vars(style):
            raise ValueError(f"ass_style has no field {name!r}")
        try:
            setattr(style, field, style_field_value(field, getattr(style, field), value))
        except (ValueError, TypeError):
            raise ValueError(f"ass_style {name}: {value!r} is not valid") from None
    return style


def style_substation(path: Path, style: pysubs2.SSAStyle, video_size: tuple[int, int] | None) -> None:
    """Give every style of a converted SSA/ASS file the look of ``style``.

    A file with no PlayResY gets a 1080-line canvas in the shape of the video. A file with one keeps it, so positions
    a converter wrote stay put, and the style scales to it. Each style keeps its own alignment and italic flag.
    """
    import pysubs2

    try:
        subs = pysubs2.load(str(path), encoding="utf-8-sig")
    except (pysubs2.exceptions.Pysubs2Error, UnicodeDecodeError, ValueError) as e:
        log.warning(f"Cannot style {path.name}: {e}")
        return
    try:
        height = float(subs.info["PlayResY"])
    except (KeyError, ValueError):
        height = 0.0
    if height <= 0:
        width, video_height = video_size or (16, 9)
        height = ASS_CANVAS_HEIGHT
        subs.info["PlayResX"] = str(round(height * width / video_height))
        subs.info["PlayResY"] = str(ASS_CANVAS_HEIGHT)
        if video_size:
            subs.info["LayoutResX"], subs.info["LayoutResY"] = str(width), str(video_height)
    subs.info["ScaledBorderAndShadow"] = "yes"

    scale = height / ASS_CANVAS_HEIGHT
    scaled = style.copy()
    for name in ("fontsize", "outline", "shadow", "spacing"):
        setattr(scaled, name, getattr(style, name) * scale)
    for name in ("marginl", "marginr", "marginv"):
        setattr(scaled, name, round(getattr(style, name) * scale))

    styles = {}
    for name, old in subs.styles.items():
        styles[name] = scaled.copy()
        styles[name].alignment, styles[name].italic = old.alignment, old.italic
    styles["Default"] = scaled
    subs.styles = styles
    subs.save(str(path), format_=subs.format, encoding="utf-8")


def finalize(sub: Subtitle, target: Codec, out: Path) -> Path:
    """Swap the track onto the converted file and fire the OnConverted callback."""
    original = sub.path
    if original and original.exists() and original != out:
        original.unlink()
    sub.path = out
    sub.codec = target
    if callable(sub.OnConverted):
        sub.OnConverted(target)
    return out


def time_sorted_copy(src: Path) -> Path | None:
    """
    Copy an SSA/ASS file with its events in start-time order, or return None when it is already in order.

    Layered sign events are often out of time order, and SubtitleEdit and the pysubs2 SRT writer keep file order.
    The source stays as it is, because ASS draws the events of one layer in file order.
    """
    import pysubs2

    try:
        subs = pysubs2.load(str(src), encoding="utf-8-sig")
    except (pysubs2.exceptions.Pysubs2Error, UnicodeDecodeError, ValueError) as e:
        log.debug(f"Cannot read {src.name} to sort it by start time, converting it unsorted: {e}")
        return None
    if all(a.start <= b.start for a, b in pairwise(subs.events)):
        return None
    subs.sort()
    copy = src.with_name(f"{src.stem}.sorted{src.suffix}")
    subs.save(str(copy), format_=subs.format, encoding="utf-8")
    return copy


BATCH_MARKS: dict[Codec, bytes] = {
    Codec.WebVTT: b"-->",
    Codec.SubRip: b"-->",
    Codec.TimedTextMarkupLang: b"begin=",
}
"""What a file holds when it has a cue. seconv gives a file with no text the start of another file of the batch."""


def batch_convert(subtitles: Sequence[Subtitle], source: Codec, target: Codec, fewest: int) -> None:
    """Convert the ``source`` subtitles with one seconv process when ``fewest`` or more can take it.

    The start of a process takes the CPU time of about ten conversions. The copies keep their names, which seconv
    writes into SSA/ASS and SAMI. seconv exits 1 when some of the files failed, and the others are good.
    ``run_conversion`` takes each ``batch_output``, and gives a subtitle that has none a process of its own.
    """
    mark = BATCH_MARKS.get(source)
    if not mark or len(subtitles) < fewest or not is_seconv(binaries.SubtitleEdit):
        return
    batch: dict[str, Subtitle] = {}
    for sub in subtitles:
        first = next(iter(resolve_backends(source, target, pin=sub.conversion_pin)), None)
        if isinstance(first, SubtitleEditBackend) and sub.path and sub.path.exists() and mark in sub.path.read_bytes():
            batch.setdefault(sub.path.stem, sub)
    if len(batch) < fewest:
        return
    try:
        with TemporaryDirectory(prefix="seconv_", dir=config.directories.temp, ignore_cleanup_errors=True) as folder:
            made = Path(folder, "out")
            made.mkdir()
            for sub in batch.values():
                assert sub.path
                shutil.copyfile(sub.path, Path(folder, sub.path.name))
            try:
                SubtitleEditBackend.run(
                    source,
                    Path("*.*"),
                    target,
                    made,
                    "SubtitleEdit batch convert",
                    f"--input-folder:{folder}",
                    handled=(1,),
                    files=len(batch),
                )
            except ToolFailed as e:
                if e.returncode != 1:
                    return
            for out in made.iterdir():
                if owner := batch.get(out.stem):
                    if source == Codec.WebVTT and target in SUBSTATION:
                        layer_zero(out)
                    owner.batch_output = out.read_bytes()
    except (OSError, UnicodeDecodeError) as e:
        log.debug(f"SubtitleEdit batch convert of {len(batch)} files failed: {e}")


PYTHON_BACKEND_LOCK = Lock()


def stop_if_cancelled() -> None:
    """Raise DownloadCancelled when the run no longer needs its subtitles."""
    if SUBTITLES_CANCELLED.is_set():
        raise DownloadCancelled()


def run_conversion(sub: Subtitle, target: Codec, *, pin: str | None = None, forced: bool = False) -> Path:
    """
    Convert ``sub`` to ``target`` using the best available backend, falling back through the
    capability chain on failure.

    ``forced`` is True only for explicit user requests (``--sub-format``). unshackle skips
    lossy downconverts (styled SubStation -> SRT) unless ``forced`` is True.

    Several threads can convert at a time, but only SubtitleEdit runs in parallel. The Python backends take turns: the
    GIL makes them slower together, and the TTML writer of pysubs2 changes the xml.etree prefixes of the whole process.
    """
    if sub.path is None or not sub.path.exists():
        raise ValueError("You must download the subtitle track first.")
    if sub.codec is None:
        raise ValueError("Subtitle has no codec to convert from.")
    source, src = sub.codec, sub.path

    if source == target:
        return src

    if (source, target) in LOSSY_DOWNCONVERTS and not forced:
        log.info(
            f"Keeping {source.name} subtitle as-is "
            f"(skipping lossy auto-conversion to {target.name}; pass --sub-format to force)"
        )
        return src

    chain = resolve_backends(source, target, pin=pin)
    if not chain:
        raise NotImplementedError(f"Cannot convert {source.name} to {target.name}.")

    out = src.with_suffix(f".{target.value.lower()}")
    sorted_src = time_sorted_copy(src) if source in SUBSTATION and target not in SUBSTATION else None
    last_exc: Exception | None = None
    made, sub.batch_output = sub.batch_output, None
    try:
        for backend in chain:
            try:
                with nullcontext() if isinstance(backend, SubtitleEditBackend) else PYTHON_BACKEND_LOCK:
                    stop_if_cancelled()
                    if made and backend is chain[0]:
                        out.write_bytes(made)
                    else:
                        backend.convert(source, sorted_src or src, target, out)
            except (ImportError, DownloadCancelled):
                raise
            except Exception as e:
                last_exc = e
                log.debug(f"Subtitle backend {backend.name} failed ({source.name}->{target.name}): {e}")
                continue
            if target in PLAIN_TEXT_TARGETS:
                decode_entities(out)
            if sub.ass_style and target in SUBSTATION and source not in SUBSTATION:
                style_substation(out, sub.ass_style, sub.ass_video_size)
            return finalize(sub, target, out)
    finally:
        if sorted_src:
            sorted_src.unlink(missing_ok=True)

    failed = RuntimeError(f"All subtitle backends failed for {source.name}->{target.name}: {last_exc}")
    raise coded(failed, APIErrorCode.INTERNAL_ERROR) from last_exc
