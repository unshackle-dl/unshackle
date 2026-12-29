import ast
import contextlib
import gzip
import importlib.util
import inspect
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import traceback
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from fractions import Fraction
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import ParseResult, urlparse
from uuid import uuid4

import pycountry
from construct import ValidationError
from fontTools import ttLib
from langcodes import Language, closest_match
from langcodes.data_dicts import LIKELY_SUBTAGS
from langcodes.tag_parser import LanguageTagError
from pymp4.parser import Box
from unidecode import unidecode

from unshackle.core.config import config
from unshackle.core.constants import LANGUAGE_EXACT_DISTANCE, LANGUAGE_MAX_DISTANCE
from unshackle.core.utils.redact import redact_all

"""
Utility functions for the unshackle media archival tool.

This module provides various utility functions including:
- Font discovery for subtitle rendering, with metric-compatible substitutes
- Cross-platform system font scanning
- IP geolocation with caching and provider rotation
- Language matching utilities
- MP4/ISOBMFF box parsing
- File sanitization and path handling
- Structured JSON debug logging

Font System:
    The font subsystem finds the installed fonts that an ASS/SSA subtitle names. Windows, Linux and
    macOS use one index of each face. When a font is missing, it takes only a metric-compatible
    substitute that the renderer uses in its place (Liberation Sans for Arial). A missing script font of
    SCRIPT_FONTS gets subset copies of installed fonts that cover its text, renamed to it.

Main Font Functions:
    - get_system_fonts(): Index the installed fonts by family, full and PostScript name
    - find_font_with_fallbacks(): Find the index key of a font name, or of its substitute
    - subset_covering_fonts(): Write renamed subsets of the installed fonts that cover a script font's text
    - suggest_font_packages(): Recommend packages to install for missing fonts
"""


def import_module_by_path(path: Path) -> ModuleType:
    """Import a Python file by Path as a Module."""
    if not path:
        raise ValueError("Path must be provided")
    if not isinstance(path, Path):
        raise TypeError(f"Expected path to be a {Path}, not {path!r}")
    if not path.exists():
        raise ValueError("Path does not exist")

    # compute package hierarchy for relative import support
    if path.is_relative_to(config.directories.core_dir):
        parts: list[str] = []
        _path = path.parent
        while _path.stem != config.directories.core_dir.stem:
            parts.append(_path.stem)
            _path = _path.parent
        name = ".".join([config.directories.core_dir.stem] + parts[::-1])
    else:
        # is outside the src package
        if str(path.parent.parent) not in sys.path:
            sys.path.insert(1, str(path.parent.parent))
        name = path.parent.stem

    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)

    return module


RESOLUTION_TIERS = (4320, 2160, 1440, 1080, 720, 576, 540, 480, 360, 240)


def standard_resolution(width: int | None, height: int | None) -> int | None:
    """The resolution a release name uses: the nearest standard height within 10%, from the short side or a 16:9 width.

    A cropped 1920x800, a padded 1920x1088 and a 1080x1920 portrait picture are all 1080. A size with no
    standard height near it keeps its own, and a picture with no size gives None.
    """
    sides = [side for side in (width, height) if side]
    if not sides:
        return None
    short, long = min(sides), max(sides)
    # naming policy: a short side near 2160, 1440 or 1080 names the picture, so an ultrawide 2560x1080 is 1080
    # as other media tools name it, even though a 1440 scope crop has the same size
    by_height = next((tier for tier in (2160, 1440, 1080) if abs(short - tier) <= 16), None)
    if by_height:
        return by_height
    equivalent = max(short, long * 9 / 16)
    tier = min(RESOLUTION_TIERS, key=lambda t: abs(t - equivalent))
    return tier if abs(tier - equivalent) <= tier / 10 else round(equivalent)


def sanitize_filename(filename: str, spacer: str = ".", unicode: bool | None = None) -> str:
    """
    Sanitise a string to be filename safe.

    The spacer is safer to be a '.' for older DDL and p2p sharing spaces.
    This includes files served on the web through direct links and such.

    Set `unicode_filenames: true` in config to preserve the characters of the
    original language (for example Korean, Japanese, or Chinese) instead of
    transliterating them to ASCII equivalents. Pass ``unicode`` to decide that
    for one call instead of the config value. The name goes to NFC first, so
    composed and decomposed spellings of a title give the same name.
    `filename_replacements` in config replaces text first. A word that replaces text with no letters
    or digits gets a space on each side, so it stays a separate word.
    """
    filename = unicodedata.normalize("NFC", filename)
    for old, new in config.filename_replacements.items():
        word = any(c.isalnum() for c in new) and not any(c.isalnum() for c in old)
        filename = filename.replace(old, f" {new} " if word else new)
    if not (config.unicode_filenames if unicode is None else unicode):
        filename = unidecode(filename)
        filename = re.sub(r"\[\(+", "[", filename)
        filename = re.sub(r"\)+\]", "]", filename)
    filename = "".join(c for c in filename if unicodedata.category(c) != "Cc")
    filename = filename.replace("/", " & ").replace(";", " & ")  # e.g. multi-episode filenames
    if spacer == ".":
        filename = re.sub(r" - ", spacer, filename)  # title separators to spacer (avoids .-. pattern)
    filename = re.sub(r"[:; ]", spacer, filename)
    filename = re.sub(r"[\\*!?¿,'\"" "<>|$#~]", "", filename)
    filename = re.sub(rf"[{spacer}]{{2,}}", spacer, filename)  # remove extra neighbouring (spacer)s
    filename = filename.strip(" .")  # strip leading and trailing spaces and dots for OS path safety

    # A removed character can leave a letter next to a mark it did not have before.
    return unicodedata.normalize("NFC", filename)


def claim_path(path: Path, held: Path | None = None) -> Path:
    """Create an empty file at ``path``, or at its first free ``-2``, ``-3`` name, and return that path.

    The file reserves the name, so two runs never get the same path. ``held`` is a path that the
    caller already owns: the search stops there and creates nothing.
    """
    target = path
    n = 2
    while target != held:
        try:
            target.touch(exist_ok=False)
            break
        except FileExistsError:
            target = path.with_name(f"{path.stem}-{n}{path.suffix}")
            n += 1
    return target


def is_close_match(language: str | Language, languages: Sequence[str | Language | None]) -> bool:
    """Examine whether a language closely matches any of the given languages."""
    return _match_within(language, languages, LANGUAGE_MAX_DISTANCE)


def valid_language(language: Any) -> str | None:
    """Return the language tag as text, or None when it is not a valid tag."""
    if not language:
        return None
    try:
        Language.get(str(language))
    except LanguageTagError:
        logging.getLogger("utilities").warning("%r is not a valid language tag, ignoring it", language)
        return None
    return str(language)


def spoken_language(tag: Any) -> str:
    """
    Return the language a tag names, under its macrolanguage: cmn and zh-TW give zh, yue stays yue.

    nb and nn give no by hand, because CLDR makes no their parent outside its macrolanguage data.
    """
    if not tag:
        return ""
    try:
        language = Language.get(str(tag)).prefer_macrolanguage().language or ""
    except LanguageTagError:
        return ""
    return "no" if language in ("nb", "nn") else language


@cache
def multi_script_languages() -> frozenset[str]:
    """Return the languages whose likely script changes with the region in CLDR (zh, yue, sr, ...)."""
    found = set()
    for tag, likely in LIKELY_SUBTAGS.items():
        match = re.fullmatch(r"([a-z]{2,3})-(?:[A-Z]{2}|\d{3})", tag)
        if match and match[1] != "und" and Language.get(likely).script != Language.get(match[1]).maximize().script:
            found.add(match[1])
    return frozenset(found)


def with_script(language: Language) -> Language:
    """
    Add the script a region implies to a subtitle tag, e.g. zh-TW to zh-Hant-TW.

    Only a language written in several scripts gets one, and only when the tag has a region:
    a bare zh says nothing about the script, so it stays zh.
    """
    if language.script or not language.territory or language.language not in multi_script_languages():
        return language
    return language.update_dict({"script": language.maximize().script}).simplify_script()


def language_name(language: Language) -> str | None:
    """
    Return the name of a track language, or None for an unknown or private-use language.

    The name is English, or in the language itself when `muxing.track_names` is `native`. It leaves out a
    script or region that adds nothing: private use (but XK, Kosovo), 001, the CLDR default region of the
    language and script (pt-BR, zh-Hant-TW, but not pt-PT), a script named like the language.
    """
    code = language.language
    if not code or not Language.make(language=code).has_name_data():
        return None
    script, region = language.script, language.territory
    if script and (
        re.fullmatch(r"Qaa[a-z]|Qab[a-x]|Zzzz", script) or language.script_name() == language.language_name()
    ):
        script = None
    if region and (
        region == "001"
        or re.fullmatch(r"AA|Q[M-Z]|X[A-JL-Z]|ZZ", region)
        or Language.make(language=code, script=script).maximize().territory == region
    ):
        region = None
    shown = language.update_dict({"script": script, "territory": region})
    native = config.muxing.get("track_names") == "native"
    # names are filed under the full macrolanguage tag (zh-Hant): zh-TW or cmn-Hant named in itself falls back to English
    full = language.maximize()
    name = shown.prefer_macrolanguage().display_name(full.prefer_macrolanguage()) if native else shown.display_name()
    name = name.replace(" SAR China", "")
    if not native:
        return name
    name = re.sub(r"中[国國](香港|澳[门門])特[别別]行政[区區]", r"\1", name)
    if "（" in name:
        # the Traditional Chinese data separates with an ASCII comma, the Simplified with a full-width one
        name = name.replace(", ", "，")
    # Georgian has capitals (Mtavruli) but never starts a name with one
    return name[:1].upper() + name[1:] if full.script in ("Latn", "Cyrl", "Grek", "Armn") else name


def is_exact_match(language: str | Language, languages: Sequence[str | Language | None]) -> bool:
    """Examine whether a language exactly matches any of the given languages."""
    return _match_within(language, languages, LANGUAGE_EXACT_DISTANCE)


def _match_within(language: str | Language, languages: Sequence[str | Language | None], distance: int) -> bool:
    """Examine whether the closest of the given languages is at most ``distance`` from a language."""
    languages = [x for x in languages if x]
    if not languages:
        return False
    return closest_match(language, list(map(str, languages)))[1] <= distance


def partition_exclusions(tokens: Sequence[str] | None) -> tuple[list[str], list[str]]:
    """
    Split selection tokens into wanted values and values excluded with a leading '-'.

    Both sides keep the order the user wrote them in and drop later repeats. A bare '-'
    carries no value, so this function ignores it.

    Example:
        >>> partition_exclusions(["all", "-es"])
        (['all'], ['es'])
    """
    includes: list[str] = []
    excludes: list[str] = []
    for raw in tokens or []:
        token = str(raw).strip()
        if not token or token == "-":
            continue
        target = includes
        if token.startswith("-"):
            token = token[1:].strip()
            if not token:
                continue
            target = excludes
        if token not in target:
            target.append(token)
    return includes, excludes


def inherited_exclusions(own: Sequence[str], own_excl: Sequence[str], fallback_excl: Sequence[str]) -> list[str]:
    """A language flag's exclusions plus those of the flag it falls back to, unless it names languages of its own."""
    return list(dict.fromkeys([*own_excl, *([] if own else fallback_excl)]))


def matched_language_tags(
    tokens: Sequence[str],
    available: Sequence[str | Language | None],
    exact: bool = False,
    *,
    every_variant: bool = False,
) -> set[str]:
    """
    The language tags out of `available` that any of the tokens asks for.

    Matches through matching_languages. An exclusion passes every_variant, so "-es" drops
    every Spanish track. Untagged tracks never match.
    """
    return {tag for token in tokens for tag in matching_languages(token, available, exact, every_variant=every_variant)}


def plain_subtitle_tags(tokens: Sequence[str], subtitles: Sequence[Any], exact: bool = False) -> set[str]:
    """
    The non-forced subtitle tags the -sl tokens select.

    Each token is matched against the plain tracks before the SDH and CC ones, so an SDH track cannot win
    the string-equal preference over the plain variant: -sl en with plain en-US and SDH en takes
    en-US. An SDH track then joins when it is the same variant as a chosen tag.
    """
    plain = [x.language for x in subtitles if x.kind == "normal"]
    sdh = [x.language for x in subtitles if x.kind == "sdh"]
    tags: set[str] = set()
    for token in tokens:
        tags |= matching_languages(token, plain, exact) or matching_languages(token, sdh, exact)
    return tags | {str(lang) for lang in sdh if tags and matching_languages(lang, list(tags), exact=True)}


def kind_only_conflict(params: Mapping[str, Any]) -> tuple[str, str] | None:
    """
    Return the first (kind-only flag, flag that drops its track type) pair that are both set.

    The ``*_only`` track-type flags combine, so another one only drops the kind-only
    flag's track type when its own ``*_only`` flag is not set as well.
    """
    for flag, own_only, no_flag in (
        ("audio_description_only", "audio_only", "no_audio"),
        ("forced_subs_only", "subs_only", "no_subs"),
    ):
        if not params.get(flag):
            continue
        if params.get(no_flag):
            return flag, no_flag
        if params.get(own_only):
            continue
        for other in ("video_only", "audio_only", "subs_only", "chapters_only"):
            if params.get(other):
                return flag, other
    return None


def embedded_audio_langs(videos: Sequence[Any], keep_videos: bool) -> list[str]:
    """
    Return the audio languages carried inside video tracks rather than beside them.

    A muxed video keeps its audio in the video track, which a service declares by setting
    ``data["audio_language"]``. That audio is only available while the video is kept, so
    dropping the video (``--audio-only``, ``--no-video``) drops the language with it.
    """
    if not keep_videos:
        return []
    return [video.data["audio_language"] for video in videos if video.data.get("audio_language")]


def apply_original_language(title: Any, language: Language) -> None:
    """
    Make ``language`` the title's original language over the one the service set.

    A service tags its videos and original-language flags with its own guess, so the videos that
    carry that guess move to ``language`` and every track's flag is set again.
    """
    guess = title.language
    if guess == language:
        return
    for video in title.tracks.videos:
        if guess and video.language == guess:
            video.language = language
    for track in title.tracks:
        track.is_original_lang = bool(track.language and is_close_match(track.language, [language]))
    title.language = language


def find_missing_langs(
    requested: Sequence[str],
    available: Sequence[str | Language | None],
    *,
    exact: bool = False,
) -> list[str]:
    """Return the requested language tokens that match no available language."""
    skip = {"all", "best", "orig"}
    return [tok for tok in requested if tok not in skip and not matching_languages(tok, available, exact)]


def missing_required_langs(
    required: Sequence[str],
    available: Sequence[str | Language | None],
    original: str | Language | None = None,
    *,
    exact: bool = False,
) -> list[str]:
    """
    Return the required language tokens that match no available track language.

    "orig" becomes the title language, and drops out when the title has none. An exclusion
    token ("-fr") asks for a language to be absent, so it is never a required language.
    """
    wanted, _ = partition_exclusions(list(required))
    return find_missing_langs(resolve_sort_langs(wanted, original, exact=exact), available, exact=exact)


def as_requested(tokens: Sequence[str], orig_token: str | None) -> str:
    """Return language tokens as the user wrote them, so 'orig' reads as 'orig' and not the language it resolved to."""
    return ", ".join("orig" if tok == orig_token else tok for tok in tokens)


def matching_languages(
    language: str | Language,
    available: Sequence[str | Language | None],
    exact: bool = False,
    *,
    every_variant: bool = False,
) -> set[str]:
    """
    The languages out of `available` that `language` asks for, by the rules Tracks.by_language uses.

    A tag asks for the variant it means. A tag with a region (en-US, es-419) gets only that
    variant. A bare tag gets the variant it implies (pt means pt-BR, es means es-ES) and, when
    the title has none, every regional form, unless exact or the caller sets every_variant,
    which always returns every form. A ServiceTag falls back the same way, from its own tag. The meant variant follows RFC 4647 Lookup: the string-equal
    tag, else CLDR distance 0 (zh matches cmn, en-US matches en). Distance alone cannot do it,
    because it rates a base language and its paradigm variant (en/en-US) the same.
    """
    tags = {str(x) for x in available if x}
    try:
        requested = Language.get(str(language))
    except LanguageTagError:
        # e.g. a config typo in language_priority; an unparseable tag matches nothing
        return set()
    want = requested.to_tag().casefold()
    variants: set[str] = set()
    if not exact and (isinstance(language, ServiceTag) or not requested.territory):
        variants = {tag for tag in tags if is_close_match(language, [tag])}
        if every_variant:
            return variants
    string_equal = {tag for tag in tags if Language.get(tag).to_tag().casefold() == want}
    return string_equal or {tag for tag in tags if is_exact_match(language, [tag])} or variants


class ServiceTag(str):
    """A language the service supplied, such as the title language "orig" becomes.

    matching_languages takes its own variant first and falls back to the close regional forms,
    because the service, not the user, chose its region.
    """


def original_tag(language: str | Language, exact: bool = False) -> str:
    """The tag to match a service-supplied language with: a ServiceTag, or the plain tag in exact mode."""
    return str(language) if exact else ServiceTag(str(language))


def orig_token(requested: Sequence[str], language: str | Language | None, exact: bool = False) -> str | None:
    """The tag 'orig' resolved to, for as_requested. None when 'orig' did not resolve or the user also named that tag."""
    if "orig" not in requested or not language:
        return None
    tag = original_tag(language, exact)
    return None if tag in requested else tag


def resolve_sort_langs(
    tokens: Sequence[str], original: str | Language | None = None, *, exact: bool = False
) -> list[str]:
    """
    Resolve language tokens for selection, exclusion and the Tracks.sort_* by_language argument.

    "orig" becomes the title language through original_tag. This function drops it when the
    title has none. "all" and "best" pass through, because the sort methods find them among
    the tracks. The result keeps the first position of each language and drops later repeats.
    """
    resolved: list[str] = []
    for token in tokens:
        if token != "orig":
            language = str(token)
        elif original:
            language = original_tag(original, exact)
        else:
            continue
        if language not in resolved:
            resolved.append(language)
    return resolved


# construct 2.8 gives each bit-field struct one shared stream, so two threads in a pymp4
# parse or build of a box with bit fields (tenc, senc, trun, sidx, ...) read each other's bytes
PYMP4_LOCK = threading.Lock()


def get_boxes(data: bytes, box_type: bytes, as_bytes: bool = False) -> Box:  # type: ignore
    """
    Scan a byte array for a wanted MP4/ISOBMFF box, then parse and yield each find.

    This function searches through binary MP4 data to find and parse specific box types.
    The MP4/ISOBMFF box format consists of:
    - 4 bytes: size of the box (including size and type fields)
    - 4 bytes: box type identifier (e.g., 'moov', 'trak', 'pssh')
    - Remaining bytes: box data

    The function uses slicing to directly locate the requested box type in the data
    rather than recursively traversing the box hierarchy. This is efficient when
    looking for specific box types regardless of their position in the hierarchy.

    Parameters:
        data: Binary data containing MP4/ISOBMFF boxes
        box_type: 4-byte identifier of the box type to find (e.g., b'pssh')
        as_bytes: If True, returns the box as bytes, otherwise returns parsed box object

    Yields:
        Box objects of the requested type found in the data

    Notes:
        - For each box found, the function updates the search offset to skip past
          the current box to avoid finding the same box multiple times
        - The function handles validation errors for certain box types (e.g., tenc)
        - The size field sits 4 bytes before the box type identifier
    """
    # using slicing to get to the wanted box is done because parsing the entire box and recursively
    # scanning through each box and its children often wouldn't scan far enough to reach the wanted box.
    # since it doesn't care what child box the wanted box is from, this works fine.
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("data must be bytes")

    offset = 0
    while offset < len(data):
        try:
            index = data[offset:].index(box_type)
        except ValueError:
            break

        pos = offset + index

        if pos < 4:
            offset = pos + len(box_type)
            continue

        box_start = pos - 4

        try:
            with PYMP4_LOCK:
                box = Box.parse(data[box_start:])
                built = Box.build(box)

            yield built if as_bytes else box

            offset = box_start + len(built)

        except OSError:
            break
        except ValidationError as e:
            if box_type == b"tenc":
                offset = pos + len(box_type)
                continue
            raise e


def ap_case(text: str, keep_spaces: bool = False, stop_words: tuple[str, ...] | None = None) -> str:
    """
    Convert a string to title case using AP/APA style.
    Based on https://github.com/words/ap-style-title-case

    Parameters:
        text: The text string to title case with AP/APA style.
        keep_spaces: To keep the original whitespace, or to use a normal space.
            You need this only if you have special whitespace between words.
        stop_words: Override the default stop words with your own ones.
    """
    if not text:
        return ""

    if not stop_words:
        stop_words = (
            "a",
            "an",
            "and",
            "at",
            "but",
            "by",
            "for",
            "in",
            "nor",
            "of",
            "on",
            "or",
            "so",
            "the",
            "to",
            "up",
            "yet",
        )

    splitter = re.compile(r"(\s+|[-‑–—])")
    words = splitter.split(text)

    return "".join(
        [
            [" ", word][keep_spaces]
            if re.match(r"\s+", word)
            else word
            if splitter.match(word)
            else word.lower()
            if i != 0 and i != len(words) - 1 and word.lower() in stop_words
            else word.capitalize()
            for i, word in enumerate(words)
        ]
    )


# Common country code aliases that differ from ISO 3166-1 alpha-2
COUNTRY_CODE_ALIASES = {
    "uk": "gb",  # United Kingdom -> Great Britain
}


def get_country_name(code: str) -> str | None:
    """
    Convert a 2-letter country code to full country name.

    Args:
        code: ISO 3166-1 alpha-2 country code (e.g., 'ca', 'us', 'gb', 'uk')

    Returns:
        Full country name (e.g., 'Canada', 'United States', 'United Kingdom') or None if not found

    Examples:
        >>> get_country_name('ca')
        'Canada'
        >>> get_country_name('US')
        'United States'
        >>> get_country_name('uk')
        'United Kingdom'
    """
    code = COUNTRY_CODE_ALIASES.get(code.lower(), code.lower())

    try:
        country = pycountry.countries.get(alpha_2=code.upper())
        if country:
            return country.name
    except (KeyError, LookupError):
        pass
    return None


def get_country_code(name: str) -> str | None:
    """
    Convert a country name to its 2-letter ISO 3166-1 alpha-2 code.

    Args:
        name: Full country name (e.g., 'Canada', 'United States', 'United Kingdom')

    Returns:
        2-letter country code in uppercase (e.g., 'CA', 'US', 'GB') or None if not found

    Examples:
        >>> get_country_code('Canada')
        'CA'
        >>> get_country_code('united states')
        'US'
        >>> get_country_code('United Kingdom')
        'GB'
    """
    try:
        country = pycountry.countries.get(name=name.title())
        if country:
            return country.alpha_2.upper()

        country = pycountry.countries.get(common_name=name.title())
        if country:
            return country.alpha_2.upper()

        results = pycountry.countries.search_fuzzy(name)
        if results:
            return results[0].alpha_2.upper()
    except (KeyError, LookupError):
        pass
    return None


def time_elapsed_since(start: float) -> str:
    """
    Get time elapsed since a `time.monotonic()` timestamp as a string.
    E.g., `1h56m2s`, `15m12s`, `0m55s`, e.t.c.
    """
    elapsed = int(time.monotonic() - start)

    minutes, seconds = divmod(elapsed, 60)
    hours, minutes = divmod(minutes, 60)

    time_string = f"{minutes:d}m{seconds:d}s"
    if hours:
        time_string = f"{hours:d}h{time_string}"

    return time_string


def try_ensure_utf8(data: bytes) -> bytes:
    """
    Try to make sure that the given data is in UTF-8.

    This function first decompresses gzip or zlib compressed input, which it detects
    by magic bytes.
    Callers hand in bytes read from files and from responses they fetched
    themselves, so there is no Content-Encoding header left to consult.

    Parameters:
        data: Input data that may or may not yet be UTF-8 or another encoding.

    Returns the data as-is when it is valid UTF-8 after decompression, else decoded as
    CP-1252 with unknown bytes replaced and encoded in UTF-8.
    """
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError, zlib.error):
            pass
    elif data[:1] == b"\x78" and len(data) > 1 and data[1:2] in (b"\x01", b"\x5e", b"\x9c", b"\xda"):
        try:
            data = zlib.decompress(data)
        except zlib.error:
            pass

    try:
        data.decode("utf8")
        return data
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace").encode("utf8")


def get_free_port() -> int:
    """
    Get an available port to use between a-b (inclusive).

    This function frees the port as soon as it returns. Thus something else
    can take the port before you use it.
    """
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("", 0))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return s.getsockname()[1]


def get_extension(value: str | Path | ParseResult) -> str | None:
    """
    Get a URL or Path file extension/suffix, or None when it is not plain letters and digits.

    Note: The returned value will begin with `.`. It names local files, and a manifest chooses the URL.
    """
    if isinstance(value, ParseResult):
        value_parsed = value
    elif isinstance(value, (str, Path)):
        value_parsed = urlparse(str(value))
    else:
        raise TypeError(f"Expected {str}, {Path}, or {ParseResult}, got {type(value)}")

    if value_parsed.path:
        ext = os.path.splitext(value_parsed.path)[1]
        if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", ext):
            return ext
    return None


def extract_font_faces(font_path: Path) -> list[tuple[list[str], list[str], int, int]]:
    """Each face of a TTF/OTF font or of the fonts in a TTC/OTC collection: its family names, its full and PostScript
    names, its head.macStyle bold (1) and italic (2) bits and its weight; empty when the file is unreadable.

    The English names come first. The other Windows names count too, as libass matches each of them.
    """
    # Suppress verbose fontTools logging during font table parsing
    import io

    logging.getLogger("fontTools").setLevel(logging.ERROR)
    logging.getLogger("fontTools.ttLib").setLevel(logging.ERROR)
    logging.getLogger("fontTools.ttLib.tables").setLevel(logging.ERROR)
    logging.getLogger("fontTools.ttLib.tables._n_a_m_e").setLevel(logging.ERROR)
    stderr_backup = sys.stderr
    sys.stderr = io.StringIO()

    faces: list[tuple[list[str], list[str], int, int]] = []
    try:
        if font_path.suffix.lower() in (".ttc", ".otc"):
            fonts = ttLib.TTCollection(font_path, lazy=True).fonts
        else:
            fonts = [ttLib.TTFont(font_path, lazy=True)]
        for font in fonts:
            style = font["head"].macStyle & 3
            weight = font["OS/2"].usWeightClass if "OS/2" in font else (700 if style & 1 else 400)
            names = font["name"]
            windows = [(r.nameID, r.toUnicode()) for r in names.names if r.platformID == 3 and r.nameID in (1, 4, 6)]
            families = [names.getDebugName(1), *(name for i, name in windows if i == 1)]
            full_names = [names.getDebugName(4), names.getDebugName(6), *(name for i, name in windows if i != 1)]
            faces.append(([n for n in families if n], [n for n in full_names if n], style, weight))
    except Exception:
        pass
    finally:
        sys.stderr = stderr_backup

    return faces


WINDOWS_FONTS_DIR = Path(r"C:\Windows\Fonts")
FONT_SUFFIXES = frozenset({".ttf", ".otf", ".ttc", ".otc"})


def index_fonts(files: Iterable[Path]) -> dict[str, dict[int, Path]]:
    """Map each family name to its file for each style (0 regular, 1 bold, 2 italic, 3 bold italic), and each full
    and PostScript name to the file of that face under its own style.

    A style and a full name keep the face nearest to weight 400, or 700 when bold, and the first file on a tie.
    Family names win over the same full name.
    """
    slots: dict[str, dict[int, tuple[int, Path]]] = {}
    faces: dict[str, tuple[int, int, Path]] = {}
    for path in files:
        for families, full_names, style, weight in extract_font_faces(path):
            distance = abs(weight - (700 if style & 1 else 400))
            for family in families:
                best = slots.setdefault(family, {}).get(style)
                if best is None or distance < best[0]:
                    slots[family][style] = (distance, path)
            for name in full_names:
                if name not in faces or distance < faces[name][0]:
                    faces[name] = (distance, style, path)
    fonts = {family: {style: slot[style][1] for style in sorted(slot)} for family, slot in slots.items()}
    for name, (_, style, path) in faces.items():
        fonts.setdefault(name, {style: path})
    return fonts


def pick_faces(faces: dict[int, Path], styles: set[int]) -> list[Path]:
    """The files of the wanted styles of a font, or every file it has when one is not there: the renderer builds the
    missing face from another."""
    if styles <= faces.keys():
        return list(dict.fromkeys(faces[style] for style in sorted(styles)))
    return list(dict.fromkeys(faces.values()))


def get_windows_fonts() -> dict[str, dict[int, Path]]:
    """
    Get the fonts installed for all users and for the current user from the Windows registry.

    Only TrueType and OpenType files that exist are kept: a bitmap font cannot be attached, and a per-user entry
    can outlive its file. The index takes the names inside each file, because a registry name can differ from them
    (``GandhiSansPL-Bold`` for the family ``Gandhi Sans PL``). A registry name finds its own file when no name
    inside a font is the same.

    Returns:
        The font index of ``index_fonts``
    """
    if sys.platform != "win32":
        raise OSError("Windows font registry is only available on Windows")
    import winreg

    registered: dict[str, Path] = {}
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            key = winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts", 0, winreg.KEY_READ)
        except OSError:
            continue
        with key:
            for n in range(winreg.QueryInfoKey(key)[1]):
                name, filename, _ = winreg.EnumValue(key, n)
                if not isinstance(filename, str):
                    continue
                path = Path(WINDOWS_FONTS_DIR, filename)
                if path.suffix.lower() in FONT_SUFFIXES and path.is_file():
                    registered.setdefault(name.replace(" (TrueType)", ""), path)
    fonts = index_fonts(dict.fromkeys(registered.values()))
    for name, path in registered.items():
        fonts.setdefault(name, {0: path})
    return fonts


UNIX_FONT_DIRS = (
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "~/.fonts",
    "~/.local/share/fonts",
    "/System/Library/Fonts",
    "/Library/Fonts",
    "~/Library/Fonts",
)


def get_unix_fonts() -> dict[str, dict[int, Path]]:
    """
    Get fonts from Linux/macOS standard directories, also through linked folders; each folder is read once, so a
    link loop ends.

    Returns:
        The font index of ``index_fonts``
    """
    log = logging.getLogger("get_system_fonts")
    files: list[Path] = []
    seen: set[str] = set()

    for font_dir in (Path(name).expanduser() for name in UNIX_FONT_DIRS):
        if not font_dir.is_dir():
            continue
        for root, folders, names in os.walk(
            font_dir, followlinks=True, onerror=lambda e: log.warning(f"Failed to scan {e.filename}: {e.strerror}")
        ):
            if (real := os.path.realpath(root)) in seen:
                folders.clear()
                continue
            seen.add(real)
            files += (Path(root, name) for name in names if Path(name).suffix.lower() in FONT_SUFFIXES)
    return index_fonts(files)


@cache
def get_system_fonts() -> dict[str, dict[int, Path]]:
    """
    Get the index of the system fonts, scanned once per process.

    On Windows: Uses registry to get font display names
    On Linux/macOS: Scans standard font directories and extracts family names using fontTools

    Returns:
        The font index of ``index_fonts``
    """
    if sys.platform == "win32":
        return get_windows_fonts()
    return get_unix_fonts()


FONT_ALIASES = {
    "arial": ["Liberation Sans", "Arimo"],
    "times new roman": ["Liberation Serif", "Tinos"],
    "courier new": ["Liberation Mono", "Cousine"],
    "georgia": ["Gelasio"],
    "calibri": ["Carlito"],
    "cambria": ["Caladea"],
}


def find_case_insensitive(font_name: str, fonts: Iterable[str]) -> str | None:
    """
    Find a font by a case-insensitive name.

    Args:
        font_name: Font name to find
        fonts: The font index

    Returns:
        The matched index key, or None if not found
    """
    font_lower = font_name.lower()
    return next((name for name in fonts if name.lower() == font_lower), None)


def find_font_with_fallbacks(font_name: str, system_fonts: dict[str, dict[int, Path]]) -> str | None:
    """
    Find a font by name: the exact name, the name without regard to case, then a metric-compatible substitute.

    Args:
        font_name: The requested font name (e.g., "Arial", "Times New Roman Bold")
        system_fonts: The font index of ``index_fonts``

    Returns:
        The matched index key, or None when no font matches
    """
    if not system_fonts:
        return None

    if font_name in system_fonts:
        return font_name

    if result := find_case_insensitive(font_name, system_fonts):
        return result

    return next(
        (
            key
            for alias in FONT_ALIASES.get(font_name.lower(), [])
            if (key := find_case_insensitive(alias, system_fonts))
        ),
        None,
    )


SCRIPT_FONTS = {
    "adobe arabic": ["Noto Sans Arabic"],
    "arial unicode ms": ["Noto Sans", "Noto Sans CJK SC"],
    "noto sans thai": ["Noto Sans Thai", "Leelawadee UI"],
    "noto sans kr": ["Noto Sans CJK KR", "Malgun Gothic"],
}
"""Script fonts that are rarely installed, with the families that cover their text best. A missing one gets subset
copies of these families and then of COVERING_FONTS under its own name: libass ignores a covering font under the name
of that font."""

COVERING_FONTS = (
    "Noto Sans",
    "Noto Sans Arabic",
    "Noto Sans Thai",
    "Noto Sans CJK SC",
    "Noto Sans CJK KR",
    "Segoe UI",
    "Leelawadee UI",
    "Microsoft YaHei",
    "Malgun Gothic",
    "Tahoma",
    "Geeza Pro",
    "Thonburi",
    "PingFang SC",
    "Apple SD Gothic Neo",
    "DejaVu Sans",
)

MATCHED_NAME_IDS = frozenset({1, 2, 3, 4, 6, 16, 18, 20, 21, 25})
"""The name IDs that a renderer can match a font by, and the style name that goes with the family name."""


def open_face(path: Path, family: str) -> ttLib.TTFont:
    """The font of a file, or the face of a TTC/OTC collection that has the family or full name, else its first."""
    if path.suffix.lower() not in (".ttc", ".otc"):
        return ttLib.TTFont(path)
    faces = (
        {name.lower() for name in families + full_names} for families, full_names, _, _ in extract_font_faces(path)
    )
    return ttLib.TTFont(path, fontNumber=next((n for n, found in enumerate(faces) if family.lower() in found), 0))


def save_renamed_subset(font: ttLib.TTFont, unicodes: set[int], name: str, folder: Path) -> Path:
    """Save the glyphs of the characters with all layout features and the style bits, under the family ``name`` and
    a PostScript name of its own, to a new file in the folder. A variable font becomes its regular instance: libass
    draws an attached variable font at its default instance."""
    from fontTools import subset
    from fontTools.varLib import instancer

    options = subset.Options(
        layout_features=["*"],
        name_IDs=["*"],
        name_languages=["*"],
        legacy_kern=True,
        notdef_outline=True,
        prune_codepage_ranges=False,
    )
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=unicodes)
    subsetter.subset(font)
    if "fvar" in font:
        font = instancer.instantiateVariableFont(
            font,
            {
                axis.axisTag: min(max(400, axis.minValue), axis.maxValue) if axis.axisTag == "wght" else None
                for axis in font["fvar"].axes
            },
        )

    cff = "CFF " in font
    path = folder / f"{uuid4().hex}{'.otf' if cff or 'CFF2' in font else '.ttf'}"
    style = ("Regular", "Bold", "Italic", "Bold Italic")[font["head"].macStyle & 3]
    full_name = name if style == "Regular" else f"{name} {style}"
    ps_name = f"{re.sub(r'[^A-Za-z0-9]', '', name)[:40]}-{path.stem[:16]}"
    table = font["name"]
    table.names = [record for record in table.names if record.nameID not in MATCHED_NAME_IDS]
    for name_id, value in ((1, name), (2, style), (4, full_name), (6, ps_name)):
        table.setName(value, name_id, 3, 1, 0x409)
    if cff:
        top = font["CFF "].cff
        top.fontNames = [ps_name]
        top.topDictIndex[0].FamilyName = name
        top.topDictIndex[0].FullName = full_name
    folder.mkdir(parents=True, exist_ok=True)
    font.save(path)
    return path


def subset_covering_fonts(
    name: str, styles: set[int], chars: Iterable[str], system_fonts: dict[str, dict[int, Path]], folder: Path
) -> tuple[dict[str, list[Path]], set[str]]:
    """
    Write subset copies of the installed fonts that draw the characters, renamed to a missing script font of
    SCRIPT_FONTS; nothing for another name.

    The families of the script font come first, then COVERING_FONTS. Each family in order gets only the characters
    that the families before it do not have: libass takes the next file of a family for a glyph that the first one
    does not have. The compatibility decomposition of each character
    goes in too, because a shaper splits some characters, such as the Thai vowel U+0E33, before it looks up the glyphs.
    The function skips a file that it cannot subset.

    Args:
        name: The requested font name
        styles: The wanted styles of ``pick_faces``
        chars: The characters that the subtitles draw in the font
        system_fonts: The font index of ``index_fonts``
        folder: Where the copies go

    Returns:
        The copies of each source family, empty when no installed font has one of the characters, and the visible
        characters that no installed font has
    """

    def visible(codes: set[int]) -> set[str]:
        return {chr(code) for code in codes if unicodedata.category(chr(code))[0] not in "CZ"}

    made: dict[str, list[Path]] = {}
    if name.lower() not in SCRIPT_FONTS:
        return made, set()
    wanted = {ord(char) for char in chars}
    left = {ord(part) for char in chars for part in char + unicodedata.normalize("NFKD", char)} - {32}
    for family in dict.fromkeys([*SCRIPT_FONTS[name.lower()], *COVERING_FONTS]):
        if not visible(left):
            break
        if not (key := find_case_insensitive(family, system_fonts)):
            continue
        covered: set[int] = set()
        for path in pick_faces(system_fonts[key], styles):
            try:
                font = open_face(path, family)
                cmap = set(font.getBestCmap() or ())
                if have := left & cmap:
                    copy = save_renamed_subset(font, have | {32}, name, folder)
                    made.setdefault(key, []).append(copy)
                covered |= cmap
            except Exception as e:
                logging.getLogger("fonts").warning(f"Font file {path} could not be subset: {e}")
        left -= covered
    return made, visible(wanted & left)


# Mapping of font families to system packages that provide them
FONT_PACKAGES: dict[str, dict[str, Any]] = {
    "liberation": {
        "debian": "fonts-liberation fonts-liberation2",
        "fonts": ["Liberation Sans", "Liberation Serif", "Liberation Mono"],
    },
    "carlito": {
        "debian": "fonts-crosextra-carlito",
        "fonts": ["Carlito"],
    },
    "caladea": {
        "debian": "fonts-crosextra-caladea",
        "fonts": ["Caladea"],
    },
    "dejavu": {
        "debian": "fonts-dejavu fonts-dejavu-core fonts-dejavu-extra",
        "fonts": ["DejaVu Sans", "DejaVu Serif", "DejaVu Sans Mono"],
    },
    "noto": {
        "debian": "fonts-noto fonts-noto-core",
        "fonts": ["Noto Sans", "Noto Serif", "Noto Sans Mono", "Noto Sans Arabic", "Noto Sans Thai"],
    },
    "noto-cjk": {
        "debian": "fonts-noto-cjk",
        "fonts": ["Noto Sans CJK SC", "Noto Sans CJK KR"],
    },
    "ubuntu": {
        "debian": "fonts-ubuntu",
        "fonts": ["Ubuntu", "Ubuntu Mono"],
    },
    "mscorefonts": {
        "debian": "ttf-mscorefonts-installer",
        "fonts": [
            "Andale Mono",
            "Arial",
            "Arial Black",
            "Comic Sans MS",
            "Courier New",
            "Georgia",
            "Impact",
            "Times New Roman",
            "Trebuchet MS",
            "Verdana",
            "Webdings",
        ],
    },
}
FONT_STYLE_WORDS = frozenset({"regular", "bold", "italic", "oblique"})


def strip_style_words(font_name: str) -> str:
    """The font name without its trailing style words: "Georgia" for "Georgia Bold Italic"."""
    words = font_name.split()
    while len(words) > 1 and words[-1].lower() in FONT_STYLE_WORDS:
        words.pop()
    return " ".join(words)


def suggest_font_packages(missing_fonts: list[str]) -> dict[str, list[str]]:
    """
    Suggest system packages to install for missing fonts.

    A package that gives the missing font itself counts too, also for a full name such as "Georgia Bold".

    Args:
        missing_fonts: List of font names that could not be found

    Returns:
        Dictionary mapping package names to lists of fonts they would give
    """
    suggestions: dict[str, list[str]] = {}

    wanted = {strip_style_words(font).lower() for font in missing_fonts}
    for font in missing_fonts:
        wanted.update(alias.lower() for alias in FONT_ALIASES.get(font.lower(), []))
        wanted.update(family.lower() for family in SCRIPT_FONTS.get(font.lower(), []))

    # Map needed aliases to packages
    for package_info in FONT_PACKAGES.values():
        provided_fonts = package_info["fonts"]
        matching_fonts = [f for f in provided_fonts if f.lower() in wanted]
        if matching_fonts:
            suggestions[package_info["debian"]] = matching_fonts

    return suggestions


class FPS(ast.NodeVisitor):
    def visit_BinOp(self, node: ast.BinOp) -> float:
        if isinstance(node.op, ast.Div):
            return self.visit(node.left) / self.visit(node.right)
        raise ValueError(f"Invalid operation: {node.op}")

    def visit_Constant(self, node: ast.Constant) -> float:
        if not isinstance(node.value, (int, float)):
            raise ValueError(f"Invalid fps value: {node.value!r}")
        return node.value

    def visit_Expr(self, node: ast.Expr) -> float:
        return self.visit(node.value)

    @classmethod
    def parse(cls, expr: str) -> float:
        return cls().visit(ast.parse(expr).body[0])

    @staticmethod
    def exact(fps: float) -> Fraction:
        """The frame rate as a fraction; a rate within 0.05% of an N*1000/1001 rate becomes that rate."""
        rate = Fraction(fps)
        ntsc = Fraction(round(rate * Fraction(1001, 1000)) * 1000, 1001)
        return ntsc if abs(rate - ntsc) < rate / 2000 else rate.limit_denominator(1001)


"""
Structured JSON debug logging for unshackle.

Provides comprehensive debugging information for service developers and troubleshooting.
When enabled, logs all operations, requests, responses, DRM operations, and errors in JSON format.
"""


class DebugLogger:
    """
    Structured JSON debug logger for unshackle.

    Outputs JSON Lines format where each line is a complete JSON object.
    This makes it easy to parse, filter, and analyse logs programmatically.
    """

    def __init__(self, log_path: Path | None = None, enabled: bool = False, log_keys: bool = False) -> None:
        """
        Initialise the debug logger.

        Args:
            log_path: Path to the log file. None turns logging off.
            enabled: True to turn debug logging on.
            log_keys: True to log the content keys (to debug content key issues).
        """
        self.enabled = enabled and log_path is not None
        self.log_path = log_path
        self.session_id = str(uuid4())[:8]
        self.file_handle = None
        self.body_count = 0
        self.body_lock = threading.Lock()
        self.log_keys = log_keys

        if self.enabled and self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.file_handle = open(self.log_path, "a", encoding="utf-8")
            self.log_session_start()

    def log_session_start(self) -> None:
        """Log the ``session_start`` entry, with environment information."""
        import platform

        from unshackle.core import __code_hash__, __version__

        self.log(
            level="INFO",
            operation="session_start",
            message="Debug logging session started",
            context={
                "unshackle_version": __version__,
                "unshackle_code_hash": __code_hash__ or None,
                "python_version": sys.version,
                "platform": platform.platform(),
                "platform_system": platform.system(),
                "platform_release": platform.release(),
            },
        )

    def log(
        self,
        level: str = "DEBUG",
        operation: str = "",
        message: str = "",
        context: dict[str, Any] | None = None,
        service: str | None = None,
        error: BaseException | None = None,
        request: dict[str, Any] | None = None,
        response: dict[str, Any] | None = None,
        duration_ms: float | None = None,
        success: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """
        Log a structured JSON entry.

        Args:
            level: Log level (DEBUG, INFO, WARNING, ERROR)
            operation: Name of the operation
            message: Human-readable message
            context: Additional context information
            service: Service tag
            error: Exception object if an error occurred
            request: Request details (URL, method, headers, body)
            response: Response details (status, headers, body)
            duration_ms: Operation duration in milliseconds
            success: Whether the operation succeeded
            **kwargs: Additional fields to include in the log entry
        """
        if not self.enabled or not self.file_handle:
            return

        try:
            entry: dict[str, Any] = {
                "timestamp": datetime.now(UTC).isoformat(),
                "session_id": self.session_id,
                "level": level,
            }

            if operation:
                entry["operation"] = operation
            if message:
                entry["message"] = self.sanitize_data(message)
            if service:
                entry["service"] = service
            if context:
                entry["context"] = self.sanitize_data(context)
            if request:
                entry["request"] = self.sanitize_data(request)
            if response:
                entry["response"] = self.sanitize_data(response)
            if duration_ms is not None:
                entry["duration_ms"] = duration_ms
            if success is not None:
                entry["success"] = success

            if error:
                entry["error"] = {
                    "type": type(error).__name__,
                    "message": redact_all(str(error)),
                    "traceback": [
                        redact_all(line) for line in traceback.format_exception(type(error), error, error.__traceback__)
                    ],
                }

            for key, value in kwargs.items():
                if key not in entry:
                    entry[key] = self.sanitize_data(value)

            self.file_handle.write(json.dumps(entry, default=str) + "\n")
            self.file_handle.flush()
        except Exception as e:
            print(f"Failed to write debug log: {e}", file=sys.stderr)

    def sanitize_data(self, data: Any) -> Any:
        """
        Sanitise data for JSON serialization.
        Handles complex objects and removes sensitive information.
        """
        if data is None:
            return None

        if isinstance(data, str):
            # mask secrets, collapse content/CDN URLs, and strip local path prefixes
            return redact_all(data)

        if isinstance(data, (int, float, bool)):
            return data

        if isinstance(data, (list, tuple)):
            return [self.sanitize_data(item) for item in data]

        if isinstance(data, dict):
            sanitized = {}
            for key, value in data.items():
                key_lower = str(key).lower()
                has_prefix = key_lower.startswith("has_")

                is_always_sensitive = not has_prefix and any(
                    sensitive in key_lower for sensitive in ["password", "token", "secret", "auth", "cookie"]
                )

                is_key_field = (
                    "key" in key_lower
                    and not has_prefix
                    and not any(safe in key_lower for safe in ["_count", "_id", "_type", "kid", "keys_", "key_found"])
                )

                should_redact = is_always_sensitive or (is_key_field and not self.log_keys)

                if should_redact:
                    sanitized[key] = "[REDACTED]"
                else:
                    sanitized[key] = self.sanitize_data(value)
            return sanitized

        if isinstance(data, bytes):
            try:
                return data.hex()
            except Exception:
                return "[BINARY_DATA]"

        if isinstance(data, Path):
            return redact_all(str(data))

        try:
            return str(data)
        except Exception:
            return f"[{type(data).__name__}]"

    def log_service_call(self, method: str, url: str, **kwargs: Any) -> None:
        """
        Log a service API call.

        Args:
            method: HTTP method (for example GET or POST)
            url: Request URL
            **kwargs: Additional request details (for example headers or body)
        """
        message = kwargs.pop("message", "")
        level = kwargs.pop("level", "DEBUG")
        self.log(
            level=level, operation="service_call", message=message, request={"method": method, "url": url, **kwargs}
        )

    def log_drm_operation(self, drm_type: str, operation: str, **kwargs: Any) -> None:
        """
        Log a DRM operation (PSSH extraction, license request, content key retrieval).

        Args:
            drm_type: DRM type (for example Widevine or PlayReady)
            operation: DRM operation name
            **kwargs: Additional context. Pass ``message=``/``level=`` to override the defaults.
        """
        message = kwargs.pop("message", None) or f"{drm_type} {operation}"
        level = kwargs.pop("level", "DEBUG")
        self.log(level=level, operation=f"drm_{operation}", message=message, drm_type=drm_type, **kwargs)

    def log_vault_query(self, vault_name: str, operation: str, **kwargs: Any) -> None:
        """
        Log a vault query operation.

        Args:
            vault_name: Name of the vault
            operation: Vault operation (for example get_key or add_key)
            **kwargs: Additional context. Pass ``message=``/``level=`` to override the defaults.
        """
        message = kwargs.pop("message", None) or f"Vault {vault_name}: {operation}"
        level = kwargs.pop("level", "DEBUG")
        self.log(
            level=level,
            operation=f"vault_{operation}",
            message=message,
            vault=vault_name,
            **kwargs,
        )

    def log_error(self, operation: str, error: Exception, **kwargs: Any) -> None:
        """
        Log an error with full context.

        Args:
            operation: Operation that failed
            error: Exception that occurred
            **kwargs: Additional context
        """
        self.log(
            level="ERROR",
            operation=operation,
            message=f"Error in {operation}: {str(error)}",
            error=error,
            success=False,
            **kwargs,
        )

    def body_number(self) -> int:
        """The next body file number of the run; download threads record at the same time."""
        with self.body_lock:
            self.body_count += 1
            return self.body_count

    def write_body(self, number: int, name_parts: list[str], extension: str, data: bytes) -> str | None:
        """Write one body file in the folder of the run, named after the log; the first body makes the folder.

        The name parts come from a URL, so each keeps only safe characters and a capped length, and the name has no
        path separator. Gives the file name, or None when the log is closed or the write fails.
        """
        if not self.file_handle or self.log_path is None:
            return None
        safe = [re.sub(r"[^A-Za-z0-9._-]", "_", part[:40]) for part in name_parts if part]
        name = "_".join([f"{number:04d}", *safe]) + extension
        folder = self.log_path.with_suffix("")
        try:
            folder.mkdir(exist_ok=True)
            with open(folder / name, "xb") as file:
                file.write(data)
        except OSError as e:
            print(f"Failed to write debug body file {name}: {e}", file=sys.stderr)
            return None
        return name

    def close(self) -> None:
        """Close the log file and clean up resources."""
        if self.file_handle:
            self.log(level="INFO", operation="session_end", message="Debug logging session ended")
            self.file_handle.close()
            self.file_handle = None


# Global debug logger instance
debug_logger: DebugLogger | None = None


def get_debug_logger() -> DebugLogger | None:
    """Get the global debug logger instance."""
    return debug_logger


def log_event(operation: str, *, level: str = "DEBUG", message: str = "", **kwargs: Any) -> None:
    """Send a single structured debug-log entry. No-op when debug logging is off.

    The canonical one-shot logging primitive. Replaces the
    ``if dl := get_debug_logger(): dl.log(...)`` guard boilerplate. To add logging to a new
    feature, call ``log_event("my_feature_event", message="...", context={...})``.
    """
    dl = debug_logger
    if dl:
        dl.log(level=level, operation=operation, message=message, **kwargs)


@contextlib.contextmanager
def timed_operation(operation: str, *, level: str = "DEBUG", message: str = "", **kwargs: Any) -> Iterator[None]:
    """Time a block and log ``operation`` once it finishes, with ``duration_ms``.

    Logs at ``level`` with ``success=True`` on normal exit, or at ERROR with the exception and
    ``success=False`` if the block raises (then re-raises). No-op when debug logging is off,
    so it is always safe to wrap a block in it.

    Example::

        with timed_operation("mux", context={"output": str(path)}):
            run_mkvmerge(...)
    """
    dl = debug_logger
    if not dl:
        yield
        return
    start = time.monotonic()
    try:
        yield
    except Exception as e:
        dl.log(
            level="ERROR",
            operation=operation,
            message=message or f"{operation} failed",
            error=e,
            success=False,
            duration_ms=round((time.monotonic() - start) * 1000, 1),
            **kwargs,
        )
        raise
    dl.log(
        level=level,
        operation=operation,
        message=message,
        success=True,
        duration_ms=round((time.monotonic() - start) * 1000, 1),
        **kwargs,
    )


def init_debug_logger(log_path: Path | None = None, enabled: bool = False, log_keys: bool = False) -> None:
    """
    Initialise the global debug logger.

    Args:
        log_path: Path to the log file
        enabled: True to turn debug logging on
        log_keys: True to log the content keys (to debug content key issues)
    """
    global debug_logger
    if debug_logger:
        debug_logger.close()
    debug_logger = DebugLogger(log_path=log_path, enabled=enabled, log_keys=log_keys)


def close_debug_logger() -> None:
    """Close the global debug logger."""
    global debug_logger
    if debug_logger:
        debug_logger.close()
        debug_logger = None


def declared_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any], optional: Iterable[str] = ()) -> dict[str, Any]:
    """Keep only the arguments ``fn`` declares, so an extra one never raises TypeError.

    A service licence function that never asked for ``pssh`` or ``session_id`` must not fail
    on them. Filter only against a signature this function can read and call by keyword.
    Anything else, such as the licence function of a compiled service, gets every argument,
    and ``call_licence`` drops each extra it rejects. A name in ``optional`` goes only to a
    function that declares it: one with ``**kwargs`` or without a readable signature gets none.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {k: v for k, v in kwargs.items() if k not in optional}
    if "challenge" not in params or any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return {k: v for k, v in kwargs.items() if k not in optional}
    return {k: v for k, v in kwargs.items() if k in params}


def call_licence(licence: Callable[..., Any], challenge: Any, **extras: Any) -> Any:
    """Call ``licence`` with ``challenge`` and ``extras``, and drop each extra the call names as unexpected.

    A TypeError that names no offered extra comes from inside the licence function, so it
    raises at once, and the challenge does not go to the licence server again.
    """
    while True:
        try:
            return licence(challenge=challenge, **extras)
        except TypeError as e:
            rejected = next((k for k in extras if f"'{k}'" in str(e)), None)
            if rejected is None:
                raise
            del extras[rejected]


__all__ = (
    "DebugLogger",
    "get_debug_logger",
    "init_debug_logger",
    "close_debug_logger",
    "log_event",
    "timed_operation",
)
