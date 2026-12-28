import logging
import math
import os
import struct
from collections.abc import Callable, Collection, Iterator, Sequence
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple
from uuid import UUID

from unshackle.core.config import config
from unshackle.core.remote_protocol import APIErrorCode, coded

log = logging.getLogger(__name__)

DECRYPT_HOOK: Callable[..., None] | None = None
EARLY_HOOK: Callable[..., None] | None = None

CONTAINERS = {b"moov", b"trak", b"edts", b"mdia", b"minf", b"stbl", b"mvex", b"moof", b"traf", b"sinf", b"schi"}
PIFF_TENC = bytes.fromhex("8974dbce7be74c5184f97148f9882554")
PIFF_TFXD = bytes.fromhex("6d1d9b0542d544e680e2141daff757b2")
PIFF_SENC = bytes.fromhex("a2394f525a9b4f14a2446c427c648df4")
TENC = {b"tenc", b"uuid" + PIFF_TENC}
PROTECTION = {b"schm", *TENC}
ENCRYPTED_ENTRY = (b"enc", b"drm")
SENC = {b"senc", b"uuid" + PIFF_SENC}
# the fixed sample entry fields before the child boxes: visual; sound v0 (and ISO v1), QuickTime sound v1 and v2
ENTRY_FIELDS = {b"encv": (78,), b"enca": (28, 44, 64)}

Seig = tuple[bool, UUID, bytes]
"""A seig entry: protected, KID, ``iv_fields``."""
Fragment = tuple[int, int, int, set[UUID]]  # track, decode time, duration, KIDs
OwnKid = tuple[UUID | None, UUID | None]
"""The KID that mp4decrypt and shaka-packager read for the samples of a fragment, and the KID that the fragment sets.

The first is None when they misread the samples with every content key, the second for clear samples."""


class KidMap(NamedTuple):
    """The fragment windows of each KID in a fragmented MP4."""

    windows: dict[UUID, list[tuple[float, float]]]  # KID -> (start, end) seconds of its first, middle and last fragment
    video: bool  # the encrypted track is video
    origin: float = 0.0  # seconds: the decode time of the first fragment, which the windows count from
    exact: bool = True  # False when a last fragment had no duration and its end is a guess
    own: frozenset[OwnKid] = frozenset()
    """What ``overriding_kids`` gives for the file."""


class DownloadAgain(Exception):
    """The track must download again: another content key replaced one that did not decode, or its ranges failed on the
    network or in boltcutter (``DownloadContext.again``)."""


def decrypt_track(
    drm: Any,
    path: Path,
    licence: Callable | None = None,
    track_kid: UUID | None = None,
    decrypt: bool = True,
    track: Any = None,
    cipher_map: KidMap | None = None,
) -> None:
    """Decrypt ``path`` with ``drm`` through the installed hook, or directly when there is none.

    ``decrypt=False`` means the downloader already decrypted the segments in place; the hook
    then only checks the result, with ``cipher_map`` read from the ciphertext, and raises DownloadAgain
    when a content key failed and another replaced it.
    """
    if DECRYPT_HOOK:
        DECRYPT_HOOK(drm, path, licence, track_kid, decrypt, track=track, cipher_map=cipher_map)
    elif decrypt:
        drm.decrypt(path)


def prove_first(
    drm: Any,
    stage: Callable[[], Path],
    licence: Callable | None = None,
    track_kid: UUID | None = None,
    track: Any = None,
    kids: set[UUID] | None = None,
) -> None:
    """Test the vault content keys of ``drm`` on the ciphertext file that ``stage`` downloads, through the installed hook.

    The hook calls ``stage`` only for a content key of ``kids`` (all of them when empty) with no verdict in this run.
    """
    if EARLY_HOOK:
        EARLY_HOOK(drm, stage, licence, track_kid, track=track, kids=kids)


def children(data: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[bytes, int, int]]:
    """Yield (type, body start, box end) for each box in ``data[start:end]``."""
    end = len(data) if end is None else end
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, start)
        head = 8
        if size == 1:
            size, head = struct.unpack_from(">Q", data, start + 8)[0], 16
        elif size == 0:
            size = end - start
        if size < head or start + size > end:
            return
        if kind == b"uuid":
            kind, head = b"uuid" + data[start + head : start + head + 16], head + 16
        yield kind, start + head, start + size
        start += size


def walk(data: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[bytes, int, int]]:
    """Yield every box below ``data[start:end]``, descending into the container boxes."""
    for kind, body, box_end in children(data, start, end):
        yield kind, body, box_end
        if kind in CONTAINERS:
            yield from walk(data, body, box_end)


def iv_fields(data: bytes, pos: int) -> bytes:
    """The pattern, the IV size and the constant IV of a seig entry or of the fields of a tenc box, which start alike."""
    protected, iv_size = data[pos + 2], data[pos + 3]
    end = pos + 21 + int.from_bytes(data[pos + 20 : pos + 21], "big")
    constant = data[pos + 20 : end] if protected and not iv_size else b""
    return bytes([data[pos + 1], iv_size]) + constant


def seig_entries(data: bytes, body: int) -> list[Seig] | None:
    """Parse an ``sgpd`` box. Returns its seig entries, or None for another grouping."""
    version = data[body]
    if data[body + 4 : body + 8] != b"seig":
        return None
    pos, default_length = body + 8, 0
    if version >= 1:
        default_length = struct.unpack_from(">I", data, pos)[0]
        pos += 4
    if version >= 2:
        pos += 4  # default_group_description_index
    count = struct.unpack_from(">I", data, pos)[0]
    pos += 4
    entries = []
    for _ in range(count):
        length = default_length
        if version >= 1 and not length:
            length = struct.unpack_from(">I", data, pos)[0]
            pos += 4
        fields = iv_fields(data, pos)
        if version == 0:
            # version 0 gives no entry length; a constant IV follows the KID when samples carry no IV
            length = 18 + len(fields)
        entries.append((bool(data[pos + 2]), UUID(bytes=data[pos + 4 : pos + 20]), fields))
        pos += length
    return entries


def sbgp_runs(data: bytes, body: int) -> list[tuple[int, int]] | None:
    """Parse an ``sbgp`` box. Returns its seig runs as (sample count, group index), or None for another grouping."""
    version = data[body]
    if data[body + 4 : body + 8] != b"seig":
        return None
    pos = body + (12 if version == 1 else 8)
    count = struct.unpack_from(">I", data, pos)[0]
    if count * 8 > len(data) - pos - 4:
        raise ValueError("sbgp entry count is larger than the box")
    runs = struct.unpack_from(f">{count * 2}I", data, pos + 4)
    return list(zip(runs[::2], runs[1::2], strict=True))


def entry_tenc(data: bytes, kind: bytes, entry: int, end: int) -> tuple[UUID, bytes] | None:
    """Return the default KID and the ``iv_fields`` of an encrypted sample entry, or None for a clear one."""
    for fields in ENTRY_FIELDS.get(kind, ()):
        boxes = list(walk(data, entry + fields, end))
        if not any(box_kind == b"sinf" for box_kind, _, _ in boxes):
            continue
        for box_kind, body, _ in boxes:
            if box_kind in TENC:
                # CENC isProtected and the last byte of the PIFF AlgorithmID share this offset; both are 0 for clear
                return (UUID(bytes=data[body + 8 : body + 24]), iv_fields(data, body + 4)) if data[body + 6] else None
        return None
    return None


def sample_entries(data: bytes, body: int, end: int) -> tuple[list[tuple[UUID, bytes] | None], bool]:
    """Parse an ``stsd`` box. Returns the ``entry_tenc`` of each sample entry, and whether any entry is encrypted."""
    found = list(children(data, body + 8, end))
    entries = [entry_tenc(data, kind, entry, entry_end) for kind, entry, entry_end in found]
    return entries, any(kind[:3] in ENCRYPTED_ENTRY for kind, _, _ in found)


def protection_boxes(init: bytes) -> tuple[bytes, ...]:
    """The schm and tenc boxes of each encrypted sample entry of an init segment: its scheme, KID, IV size and constant IV.

    Empty for a clear init. An init this reader cannot parse gives itself, so only the same bytes match it.
    """
    found: list[bytes] = []
    try:
        for kind, body, end in walk(init):
            if kind != b"stsd":
                continue
            for entry_kind, entry, entry_end in children(init, body + 8, end):
                for fields in ENTRY_FIELDS.get(entry_kind, ()):
                    boxes = [k + init[b:e] for k, b, e in walk(init, entry + fields, entry_end) if k in PROTECTION]
                    if boxes:
                        found += boxes
                        break
    except (struct.error, IndexError, ValueError, RecursionError):
        return (init,)
    return tuple(found)


def clear_entry(data: bytes, kind: bytes, entry: int, end: int) -> bytes:
    """A sample entry as a reader sees it with no encryption: an encv or enca entry takes the format in its frma box
    and loses its sinf box."""
    for fields in ENTRY_FIELDS.get(kind, ()):
        start, kept, original = entry + fields, b"", None
        for child, body, child_end in children(data, entry + fields, end):
            if child == b"sinf":
                original = next(
                    (data[at : at + 4] for k, at, _ in children(data, body, child_end) if k == b"frma"), kind
                )
            else:
                kept += data[start:child_end]
            start = child_end
        if original is not None:
            return original + data[entry : entry + fields] + kept
    return kind + data[entry:end]


def clear_header(init: bytes) -> bytes:
    """An init segment with each encrypted sample entry as a clear one, so that it reads clear samples: the entry takes
    the format in its frma box and its sinf boxes become free boxes. Every box keeps its place."""
    out = bytearray(init)
    for kind, body, end in walk(init):
        if kind != b"stsd":
            continue
        for entry_kind, entry, entry_end in children(init, body + 8, end):
            for fields in ENTRY_FIELDS.get(entry_kind, ()):
                sinfs = [box for box in children(init, entry + fields, entry_end) if box[0] == b"sinf"]
                if sinfs:
                    out[entry - 4 : entry] = clear_entry(init, entry_kind, entry, entry_end)[:4]
                    for _, sinf, _ in sinfs:
                        out[sinf - 4 : sinf] = b"free"
                    break
    return bytes(out)


def encrypted_entries(data: bytes) -> Iterator[bool]:
    """Whether each sample entry of an init segment or moov box is of an encrypted type (`enc*` or `drm*`)."""
    for kind, body, end in walk(data):
        if kind == b"stsd":
            yield from (entry[:3] in ENCRYPTED_ENTRY for entry, _, _ in children(data, body + 8, end))


def only_encrypted_entries(init: bytes) -> bool:
    """True if an init segment holds encrypted sample entries and no clear one for its clear samples."""
    entries = list(encrypted_entries(init))
    return bool(entries) and all(entries)


def header_shape(init: bytes) -> tuple[bytes, ...] | None:
    """What a reader takes from an init segment to read its fragments: the track ID and timescale of each track, its
    trex defaults and each sample entry as `clear_entry` gives it. None when the init holds no stsd it can read."""
    shape: list[bytes] = []
    try:
        for kind, body, end in walk(init):
            if kind in (b"tkhd", b"mdhd"):
                at = body + (20 if init[body] == 1 else 12)
                shape.append(kind + init[at : at + 4])
            elif kind == b"trex":
                shape.append(kind + init[body:end])
            elif kind == b"stsd":
                shape += [b"stsd", *(clear_entry(init, *entry) for entry in children(init, body + 8, end))]
    except (struct.error, IndexError, ValueError, RecursionError):
        return None
    return tuple(shape) if b"stsd" in shape else None


def first_entry(path: Path) -> tuple[bytes, bytes] | None:
    """The handler type and the first sample entry, as `clear_entry` gives it, of the moov at the head of an MP4 file.

    None when the file has no moov or the moov holds no sample entry it can read.
    """
    moov, handler = read_top_level_box(path, b"moov") or b"", b""
    try:
        for kind, body, end in walk(moov):
            if kind == b"hdlr":
                handler = handler or moov[body + 8 : body + 12]
            elif kind == b"stsd":
                for entry in children(moov, body + 8, end):
                    return handler, clear_entry(moov, *entry)
    except (struct.error, IndexError, ValueError, RecursionError):
        pass
    return None


def hevc_config(entry: bytes) -> bytes | None:
    """The hvcC header and the VPS, SPS and PPS of an H.265 sample entry from `clear_entry`, without its SEI arrays.

    None for an entry of another format, or with no hvcC box it can read.
    """
    hvcc = find_child_box(entry, b"hvcC") if entry[:4] in (b"hvc1", b"hev1", b"dvh1", b"dvhe") else None
    if not hvcc or len(hvcc) < 31:
        return None
    config, at = hvcc[8:30], 31
    try:
        for _ in range(hvcc[30]):
            kind, count, at = hvcc[at] & 0x3F, int.from_bytes(hvcc[at + 1 : at + 3], "big"), at + 3
            for _ in range(count):
                end = at + 2 + int.from_bytes(hvcc[at : at + 2], "big")
                config += hvcc[at:end] if kind in (32, 33, 34) else b""
                at = end
    except IndexError:
        return None
    return config


def drop_hvcc_arrays(path: Path) -> None:
    """Cut the parameter set arrays off each hev1 hvcC in the moov of `path` into a free box, in place, or leave the
    file as it is.

    A hev1 track carries its parameter sets in band. A raw H.265 extraction puts the hvcC ones before the in-band
    ones at each IRAP, so a decoder sees a config change there and drops the leading pictures of an open GOP.
    The box size goes last, so a write that stops halfway leaves a valid hvcC.
    """
    try:
        with path.open("r+b") as f:
            moov = next((box for kind, box in read_top_boxes(f) if kind == b"moov" and box), None)
            if not moov:
                return
            start = f.tell() - len(moov)
            hvccs = [
                (body, end)
                for stsd, stsd_body, stsd_end in walk(moov)
                if stsd == b"stsd"
                for entry, entry_body, entry_end in children(moov, stsd_body + 8, stsd_end)
                if entry == b"hev1"
                for kind, body, end in children(moov, entry_body + ENTRY_FIELDS[b"encv"][0], entry_end)
                if kind == b"hvcC" and moov[body - 4 : body] == b"hvcC" and end - body >= 31
            ]
            for body, end in hvccs:
                f.seek(start + body + 22)
                f.write(b"\0" + struct.pack(">I", end - body - 23) + b"free")
                f.seek(start + body - 8)
                f.write(struct.pack(">I", 31))
    except (OSError, struct.error, ValueError, IndexError, RecursionError) as e:
        log.debug(f"Kept the hvcC parameter sets of {path.name}: {e}")


def audio_entry_config(entry: bytes) -> bytes:
    """The format, the `channelcount` and `samplerate` fields and the child boxes of an audio sample entry from
    `clear_entry`, without the bitrates and the free boxes of `clear_header`: no btrt box, and an esds box gives only
    its DecoderSpecificInfo."""
    fields = ENTRY_FIELDS[b"enca"][min(int.from_bytes(entry[12:14], "big"), 2)]
    config = entry[:4] + entry[20:22] + entry[28:32]
    for kind, body, end in children(entry, 4 + fields):
        if kind == b"esds":
            config += kind + decoder_info(entry[body + 4 : end])
        elif kind not in (b"btrt", b"free"):
            config += entry[body - 8 : end]
    return config


def decoder_info(esds: bytes) -> bytes:
    """The DecoderSpecificInfo of an esds box after its version and flags, or all of `esds` when it holds none."""
    at = 0
    try:
        while at < len(esds):
            tag, size, at = esds[at], 0, at + 1
            for byte in esds[at : at + 4]:
                size, at = size << 7 | byte & 0x7F, at + 1
                if byte < 0x80:
                    break
            if tag == 0x05:
                return esds[at : at + size]
            if tag == 0x03:
                flags, at = esds[at + 2], at + 3 + 2 * (esds[at + 2] >> 7)
                at += (1 + esds[at] if flags & 0x40 else 0) + 2 * (flags >> 5 & 1)
            else:
                at += 13 if tag == 0x04 else size
    except IndexError:
        pass
    return esds


def has_encrypted_entry(moov: bytes) -> bool:
    """True if a moov box holds a sample entry of an encrypted type (``enc*`` or ``drm*``)."""
    return any(encrypted_entries(moov))


def read_top_level_box(path: Path, box_type: bytes) -> bytes | None:
    """Read a single top-level box from an MP4 file.

    This function walks only the box headers, so the wanted box is the only payload it reads into memory.
    Returns None if the file has no such top-level box, or if a box header is truncated or declares a size
    below 8 or past the end of the file.
    """
    file_size = path.stat().st_size
    with path.open("rb") as f:
        start = 0
        while start + 8 <= file_size:
            header = f.read(8)
            if len(header) < 8:
                return None
            size = int.from_bytes(header[:4], "big")
            if size == 1:
                large = f.read(8)
                if len(large) < 8:
                    return None
                size = int.from_bytes(large, "big")
            elif size == 0:
                size = file_size - start
            if size < 8 or start + size > file_size:
                return None
            if header[4:8] == box_type:
                f.seek(start)
                return f.read(size)
            start += size
            f.seek(start)
    return None


def has_encrypted_sample_entry(path: Path) -> bool:
    """True if the MP4's moov still carries an encrypted sample entry (``enc*`` or ``drm*``).

    A faithful decrypt rewrites the entry back to the real codec 4CC through frma, so a
    survivor means the decrypt tool skipped/failed the track. Only the moov is read, and its
    stsd boxes are parsed, so byte runs in mdat or in metadata cannot match. Any read or
    parse error -> False.
    """
    try:
        moov = read_top_level_box(path, b"moov")
        return moov is not None and has_encrypted_entry(moov)
    except (OSError, struct.error, RecursionError):
        return False


def kidless_kid(data: bytes, kind: bytes, entry: int, end: int) -> UUID | None:
    """Return the KID of an encrypted sample entry whose first sinf holds no CENC tenc (a PIFF sinf, say)."""
    for fields in ENTRY_FIELDS.get(kind, ()):
        sinfs = [(body, box_end) for box, body, box_end in children(data, entry + fields, end) if box == b"sinf"]
        if sinfs:
            if any(box == b"tenc" for box, _, _ in walk(data, *sinfs[0])):
                return None
            tenc = entry_tenc(data, kind, entry, end)
            return tenc and tenc[0]
    return None


def kidless_track_kids(data: bytes) -> dict[int, UUID]:
    """Map each track of a moov or init segment whose first sinf has no tenc for mp4decrypt to read to its KID."""
    kids: dict[int, UUID] = {}
    track = 0
    try:
        for kind, body, end in walk(data):
            if kind == b"tkhd":
                track = struct.unpack_from(">I", data, body + (20 if data[body] == 1 else 12))[0]
            elif kind == b"stsd" and track:
                for entry in children(data, body + 8, end):
                    kid = kidless_kid(data, *entry)
                    if kid:
                        kids[track] = kid
    except (struct.error, IndexError, ValueError, RecursionError):
        return {}
    return kids


def find_child_box(buf: bytes, box_type: bytes) -> bytes | None:
    """Return the first box of the given type nested anywhere in buf, header included."""
    i = buf.find(box_type, 4)
    while i != -1:
        size = int.from_bytes(buf[i - 4 : i], "big")
        if 8 <= size <= len(buf) - (i - 4):
            return buf[i - 4 : i - 4 + size]
        i = buf.find(box_type, i + 1)
    return None


def has_second_view(path: Path) -> bool:
    """True if the MP4 holds a second video layer (an ``lhvC`` box, as stereoscopic MV-HEVC has)."""
    try:
        return find_child_box(read_top_level_box(path, b"moov") or b"", b"lhvC") is not None
    except OSError:
        return False


def moof_not_self_relative(moof: bytes) -> bool:
    """True if a moof box has a tfhd base data offset, or a trun with no data offset."""
    flags = {(kind, moof[body + 3] & 0x01) for kind, body, end in walk(moof) if end - body >= 4}
    return (b"tfhd", 1) in flags or (b"trun", 0) in flags


def offsets_not_moof_relative(path: Path) -> bool:
    """`moof_not_self_relative` of the first moof of an MP4 file."""
    try:
        return moof_not_self_relative(read_top_level_box(path, b"moof") or b"")
    except (OSError, struct.error, RecursionError):
        return False


FIRST_MOOF_LIMIT = 256 * 1024
"""The bytes to read of the first segment of a track for `moves_whole`: more than the moof of a long fragment takes."""


def moves_whole(segment: bytes) -> bool:
    """Whether the samples of a fragment stay readable at another place in the file: the first moof in `segment` is whole
    and gives their place from itself. False for bytes that cannot be read."""
    try:
        moof = next((segment[body:end] for kind, body, end in children(segment) if kind == b"moof"), None)
        return moof is not None and not moof_not_self_relative(moof)
    except (struct.error, RecursionError):
        return False


def is_webm(head: bytes) -> bool:
    """Whether a file or an init segment that starts with ``head`` is WebM (EBML), not MP4."""
    return head.startswith(b"\x1a\x45\xdf\xa3")


def decrypter_for(path: Path) -> str:
    """The configured decrypter, mp4decrypt for a track that shaka-packager misreads, or shaka for a WebM file.

    shaka-packager refuses a version 3 dvvC (Dolby Vision profile 20) and, before v3.5.0, drops lhvC and vexu.
    shaka-packager also ignores the tfhd base data offset and reads a trun with no data offset as offset 0 of the moof.
    mp4decrypt writes an empty file for WebM and exits 0.
    """
    configured = str(getattr(config, "decryption", "")).lower()
    if configured == "mp4decrypt":
        with path.open("rb") as f:
            if not is_webm(f.read(4)):
                return configured
        log.debug(f"Decrypting {path.name} with shaka-packager: it is WebM, which mp4decrypt cannot read")
        return "shaka"
    if has_second_view(path):
        log.debug(f"Decrypting {path.name} with mp4decrypt: it holds a second video layer (lhvC)")
        return "mp4decrypt"
    if offsets_not_moof_relative(path):
        log.debug(f"Decrypting {path.name} with mp4decrypt: its sample offsets are not relative to the moof")
        return "mp4decrypt"
    return configured


def senc_protects_samples(buf: bytes, body: int, end: int) -> bool:
    """True if a senc/PIFF-uuid box describes protected samples.

    An empty senc (sample_count 0) sits on a genuinely clear fragment, so treating it as
    a skipped one would raise on a healthy file. Field order follows
    read_per_sample_iv_size.
    """
    flags = int.from_bytes(buf[body + 1 : body + 4], "big")
    pos = body + 4 + (20 if flags & 0x1 else 0)  # PIFF override: AlgorithmID(3)+IV_size(1)+KID(16)
    if pos + 4 > end:
        return False
    return int.from_bytes(buf[pos : pos + 4], "big") > 0


def override_kid(buf: bytes, body: int, end: int) -> UUID | None:
    """The KID that the override header of a PIFF senc box sets for the samples of its traf.

    None for a box with no override or no samples, and for an override that marks clear samples or names an all-zero KID.
    """
    if not senc_protects_samples(buf, body, end) or not buf[body + 3] & 0x1:
        return None
    algorithm, kid = buf[body + 4 : body + 7], UUID(bytes=buf[body + 8 : body + 24])
    return kid if any(algorithm) and kid.int else None


def kid_forms(kid: UUID | None) -> set[UUID]:
    """``kid`` and the KID with its bytes in the order of a GUID, which names the same content key."""
    return {kid, UUID(bytes_le=kid.bytes)} if kid else set()


def traf_override(moof: bytes, traf: int, end: int) -> UUID | None:
    """The KID that the PIFF senc box of a traf sets. A senc box beside it wins, as in boltcutter."""
    boxes = [box for box in children(moof, traf, end) if box[0] in SENC]
    if not boxes or any(kind == b"senc" for kind, _, _ in boxes):
        return None
    return override_kid(moof, *boxes[0][1:])


def overriding_kids(path: Path) -> set[OwnKid]:
    """The KIDs that fragments of an MP4 file set in place of the KID of their sample entry, as ``read_fragment`` finds
    them. Reads each moof body.

    Raises ValueError for a file it cannot read to the end, so that a decrypter is never chosen on half an answer.
    """
    moov, own = Moov(), set[OwnKid]()
    try:
        with path.open("rb", buffering=4096) as f:
            for kind, box in read_top_boxes(f):
                if kind == b"moov" and box:
                    moov.read(box)
                elif kind == b"moof" and box:
                    for _ in read_fragment(box, moov, {}, own):
                        pass
    except (struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError) as e:
        raise coded(ValueError(f"Cannot read the fragments of {path.name}: {e}"), APIErrorCode.DRM_ERROR) from e
    return own


def read_top_boxes(f: BinaryIO) -> Iterator[tuple[bytes, bytes | None]]:
    """Yield each top-level box type, with the body of a moov or moof. Every other body is skipped.

    Raises ValueError when a moov or moof claims more bytes than the file has left, or when the file
    ends inside the largesize field of a box.
    """
    file_size = os.fstat(f.fileno()).st_size
    while True:
        head = f.read(8)
        if len(head) < 8:
            return
        size, kind = struct.unpack(">I4s", head)
        body_size = size - 8
        if size == 1:
            large = f.read(8)
            if len(large) < 8:
                raise ValueError(f"{kind!r} box is larger than the rest of the file")
            body_size = struct.unpack(">Q", large)[0] - 16
        elif size == 0:
            return
        if body_size < 0:
            return
        if kind in (b"moov", b"moof"):
            if body_size > file_size - f.tell():
                raise ValueError(f"{kind!r} box is larger than the rest of the file")
            yield kind, f.read(body_size)
        else:
            f.seek(body_size, 1)
            yield kind, None


class Moov:
    """What a moov tells about the fragments of its tracks: timescale, handler, sample entry KIDs, trex defaults and seig groups."""

    def __init__(self) -> None:
        self.timescales: dict[int, int] = {}
        self.handlers: dict[int, bytes] = {}
        self.entries: dict[int, list[tuple[UUID, bytes] | None]] = {}
        self.defaults: dict[int, tuple[int, int]] = {}
        self.groups: dict[int, list[Seig]] = {}
        self.protected: set[int] = set()

    @classmethod
    def of(cls, init: bytes) -> "Moov":
        """The moov of an init segment."""
        moov = cls()
        for kind, body, end in children(init):
            if kind == b"moov":
                moov.read(init[body:end])
        return moov

    @property
    def kids(self) -> set[UUID]:
        """The KIDs that the sample entries and the seig groups name, without an all-zero one."""
        named = {entry[0] for entries in self.entries.values() for entry in entries if entry}
        named |= {kid for groups in self.groups.values() for protected, kid, _ in groups if protected}
        return {kid for kid in named if kid.int}

    def read(self, box: bytes) -> None:
        """Read the body of a moov box."""
        for trak_kind, trak, trak_end in children(box):
            if trak_kind == b"mvex":
                for kind_, body, _ in children(box, trak, trak_end):
                    if kind_ == b"trex":
                        track, index, duration = struct.unpack_from(">III", box, body + 4)
                        self.defaults[track] = (index, duration)
            if trak_kind != b"trak":
                continue
            track = 0
            for kind_, body, box_end in walk(box, trak, trak_end):
                if kind_ == b"tkhd":
                    track = struct.unpack_from(">I", box, body + (20 if box[body] == 1 else 12))[0]
                elif kind_ == b"mdhd":
                    self.timescales[track] = struct.unpack_from(">I", box, body + (20 if box[body] == 1 else 12))[0]
                elif kind_ == b"hdlr":
                    # the mdia handler comes first; a QuickTime minf can hold a data handler after it
                    self.handlers.setdefault(track, box[body + 8 : body + 12])
                elif kind_ == b"stsd":
                    self.entries[track], encrypted = sample_entries(box, body, box_end)
                    if encrypted:
                        self.protected.add(track)
                elif kind_ == b"sgpd":
                    groups = seig_entries(box, body)
                    if groups is not None:
                        self.groups[track] = groups


def kid_windows(
    path: Path, init: bytes | None = None, traf_kids: Sequence[set[UUID]] | None = None, tail: bool = False
) -> KidMap | None:
    """Map each KID that encrypts part of a fragmented MP4 to a few fragment time windows, in seconds.

    Reads only the moov and moof boxes of the ciphertext and skips every mdat, so a large
    file costs little. A fragment takes the KID of its sample entry's tenc (or PIFF tenc), or of
    the override in its PIFF senc, unless a seig sample group names another KID or marks the samples clear. For each KID
    the result holds up to three (start, end) windows from ``pick_windows``, relative to
    the first fragment of the track. A fragment ends where the next fragment of the track
    starts. The last fragment ends after its sample durations, or after 3 seconds when
    they are not known. Returns an empty map for a clear MP4: no track with fragments (or,
    without fragments, no track) has an encrypted sample entry or a senc. Returns None when
    the file has no encrypted fragment this reader can place in time, so the caller must
    use another check; that includes an encrypted sample entry whose fragments are all clear.

    The clear output of a segment decrypter keeps the moof times but not the tenc and the seig groups: ``init`` gives the
    moov of the ciphertext in place of the moov of the file, and ``traf_kids`` the KIDs of each traf of the file in
    order, which count only when the file has as many trafs. With ``tail`` they are the KIDs of the last trafs only,
    and the trafs before them judge no KID but keep their place in time.
    """
    moov = Moov()
    fragments: list[Fragment | None] = []
    clock: dict[int, int] = {}
    own: set[OwnKid] = set()
    try:
        if init is not None:
            moov = Moov.of(init)
        with path.open("rb") as f:
            for kind, box in read_top_boxes(f):
                if kind == b"moov" and box and init is None:
                    moov.read(box)
                elif kind == b"moof" and box:
                    fragments.extend(read_fragment(box, moov, clock, own))
    except (OSError, struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError):
        return None
    if traf_kids is not None and (len(traf_kids) == len(fragments) or tail and len(traf_kids) < len(fragments)):
        known: list[set[UUID]] = [set() for _ in range(len(fragments) - len(traf_kids))] + [
            set(kids) for kids in traf_kids
        ]
        fragments = [fragment and (*fragment[:3], kids) for fragment, kids in zip(fragments, known, strict=True)]

    tracks: dict[int, list[Fragment]] = {}
    for fragment in fragments:
        if fragment:
            tracks.setdefault(fragment[0], []).append(fragment)
    spans: dict[UUID, list[tuple[float, float]]] = {}
    video, exact, origin = False, True, math.inf
    for track, track_fragments in tracks.items():
        timescale = moov.timescales.get(track)
        if not timescale:
            return None
        track_fragments.sort(key=lambda fragment: fragment[1])
        first = track_fragments[0][1]
        origin = min(origin, first / timescale)
        for i, (_, time, duration, kids) in enumerate(track_fragments):
            if not kids:
                continue
            start = (time - first) / timescale
            if i + 1 < len(track_fragments):
                end = (track_fragments[i + 1][1] - first) / timescale
            else:
                end = start + (duration / timescale if duration else 3.0)
                exact = exact and bool(duration)
            video = video or moov.handlers.get(track) == b"vide"
            for kid in kids:
                spans.setdefault(kid, []).append((start, end))
    if not spans:
        return KidMap({}, False) if moov.entries and moov.protected.isdisjoint(tracks or moov.entries) else None
    windows = {kid: pick_windows(fragment_spans) for kid, fragment_spans in spans.items()}
    return KidMap(windows, video, origin, exact, frozenset(own))


class CipherKids:
    """The KIDs of each traf of the ciphertext segments of a track, which a segment decrypter clears before the merge.

    The mp4decrypt pool reads them from each segment, boltcutter reports them in its kids event, and the segment store
    gives back those of the segments that an earlier run decrypted. A segment that ``read`` cannot parse has none: when
    such segments come first, their fragments judge no KID, else every fragment takes the KIDs of the init.
    """

    def __init__(self, init: bytes) -> None:
        self.init = init
        self.segments: dict[int, list[set[UUID]]] = {}
        try:
            self.moov = Moov.of(init)
        except (struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError):
            self.moov = Moov()

    def read(self, index: int, segment: Path) -> set[OwnKid]:
        """Record the KIDs of the ciphertext segment file of ``index``; a segment this reader cannot parse records none.

        Returns the KIDs that its fragments set in place of the KID of their sample entry, up to the box it cannot parse.
        """
        own: set[OwnKid] = set()
        try:
            with segment.open("rb") as f:
                fragments = [
                    fragment
                    for kind, box in read_top_boxes(f)
                    if kind == b"moof" and box
                    for fragment in read_fragment(box, self.moov, {}, own)
                ]
        except (OSError, struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError):
            return own
        self.segments[index] = [fragment[3] if fragment else set() for fragment in fragments]
        return own

    def add(self, index: int, kids: list[list[str]]) -> None:
        """Record the KIDs of segment ``index`` as boltcutter reports them: the hex KIDs of each traf."""
        self.segments[index] = [{UUID(hex=kid) for kid in traf} for traf in kids]

    def drop(self, trafs: Collection[int], total: int) -> None:
        """Forget the trafs that a trim cut whole, by their place in the file, which had ``total`` before the trim."""
        at = total - sum(map(len, self.segments.values()))
        for index in sorted(self.segments):
            kids = self.segments[index]
            self.segments[index] = [traf for place, traf in enumerate(kids, at) if place not in trafs]
            at += len(kids)

    def kid_map(self, path: Path, indexes: Sequence[int] | None = None) -> KidMap | None:
        """The KID map of the clear file ``path``, which holds the segments ``indexes`` (all from 0) after the init."""
        if indexes is None:
            indexes = range(max(self.segments, default=-1) + 1)
        known = [index in self.segments for index in indexes]
        if not any(known) or known != sorted(known):
            return kid_windows(path, self.init)
        traf_kids = [kids for i in indexes if i in self.segments for kids in self.segments[i]]
        return kid_windows(path, self.init, traf_kids, tail=not all(known))

    def protects(self, index: int) -> bool:
        """True when a traf of segment ``index`` encrypts samples."""
        return any(self.segments.get(index, ()))


def pick_windows(spans: list[tuple[float, float]], longest: float = 4.0) -> list[tuple[float, float]]:
    """Pick up to three windows from one KID's fragment (start, end) spans: at its first, middle and last fragment.

    A window starts at a fragment and runs on through the next fragments of the same KID, up
    to ``longest`` seconds, but never into a fragment of another KID or a clear one. A short
    window can decode noise without an error: the decoder often needs several frames to find it.
    ``longest`` buys decoder frames, not certainty; every second of it is decoded in full for
    a right key.
    The last window ends where the KID's last run of fragments ends.
    """
    spans = sorted(span for span in spans if span[1] > span[0])  # a duplicated tfdt gives an empty span
    if not spans:
        return []
    runs: list[list[float]] = []  # [start, end] of each run of back-to-back fragments
    for start, end in spans:
        if runs and abs(start - runs[-1][1]) <= 1e-3:
            runs[-1][1] = end
        else:
            runs.append([start, end])

    def run_end(start: float) -> float:
        return next(end for run_start, end in runs if run_start <= start < end)

    last_from = max(runs[-1][0], runs[-1][1] - longest)
    last = max(i for i, (start, _) in enumerate(spans) if start <= last_from + 1e-3)
    return [(spans[i][0], min(run_end(spans[i][0]), spans[i][0] + longest)) for i in sorted({0, len(spans) // 2, last})]


def trun_totals(moof: bytes, truns: list[int], default_duration: int) -> tuple[int, int]:
    """Return the sample count and the summed sample duration of the ``trun`` boxes at the given body offsets."""
    samples = ticks = 0
    for body in truns:
        flags = int.from_bytes(moof[body + 1 : body + 4], "big")
        count = struct.unpack_from(">I", moof, body + 4)[0]
        samples += count
        if flags & 0x100:
            pos = body + 8 + (4 if flags & 0x01 else 0) + (4 if flags & 0x04 else 0)
            stride = 4 * bin(flags & 0xF00).count("1")
            ticks += sum(struct.unpack_from(">I", moof, pos + i * stride)[0] for i in range(count))
        else:
            ticks += count * default_duration
    return samples, ticks


def media_span(path: Path) -> tuple[int, int, int, int] | None:
    """The decode time of the first sample, the end of the last sample, the timescale, and the first presentation time
    minus the first decode time (composition offset less the edit list start) of a fragmented MP4 of one track.

    Reads only the moov and moof bodies. None for a file of another shape or with more than one track.
    """
    moov = Moov()
    fragments: list[Fragment | None] = []
    clock: dict[int, int] = {}
    edit, offset = 0, None
    try:
        with path.open("rb") as f:
            for kind, box in read_top_boxes(f):
                if kind == b"moov" and box:
                    moov.read(box)
                    edit = edit_start(box)
                elif kind == b"moof" and box:
                    fragments.extend(read_fragment(box, moov, clock, set()))
                    offset = first_offset(box) if offset is None else offset
    except (OSError, struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError):
        return None
    found = [fragment for fragment in fragments if fragment]
    tracks = {fragment[0] for fragment in found}
    timescale = moov.timescales.get(tracks.pop()) if len(tracks) == 1 else None
    if not timescale:
        return None
    return min(f[1] for f in found), max(f[1] + f[2] for f in found), timescale, (offset or 0) - edit


def edit_start(moov: bytes) -> int:
    """The media time of the first edit of the first elst in the body of a moov that is not an empty edit; 0 for none."""
    for kind, body, _ in walk(moov):
        if kind == b"elst":
            size = 20 if moov[body] == 1 else 12
            for at in range(body + 8, body + 8 + struct.unpack_from(">I", moov, body + 4)[0] * size, size):
                start: int = struct.unpack_from(">q" if size == 20 else ">i", moov, at + (8 if size == 20 else 4))[0]
                if start >= 0:
                    return start
            return 0
    return 0


def first_offset(moof: bytes) -> int:
    """The composition offset of the first sample of the first trun in the body of a moof; 0 when it gives none."""
    for kind, body, _ in walk(moof):
        if kind == b"trun":
            flags = int.from_bytes(moof[body + 1 : body + 4], "big")
            if not flags & 0x800 or not struct.unpack_from(">I", moof, body + 4)[0]:
                return 0
            at = body + 8 + 4 * bin(flags & 0x705).count("1")
            return int(struct.unpack_from(">i" if moof[body] else ">I", moof, at)[0])
    return 0


def read_fragment(moof: bytes, moov: Moov, clock: dict[int, int], own: set[OwnKid]) -> Iterator[Fragment | None]:
    """Yield (track, decode time, duration, KIDs that encrypt samples) for each track fragment in a moof.

    A traf of a track the moov lacks, or with no time, yields None. A fragment without a tfdt or tfxd starts where the
    track's previous fragment ended, by the running sum of sample durations in ``clock``. A track with a senc that
    protects samples goes into the protected tracks of the moov.

    A KID that a seig sample group or a PIFF senc box sets in place of the KID of the sample entry goes into ``own``. So
    do the KID of a group with other ``iv_fields`` than the sample entry, and clear samples of a fragment with a senc;
    without one, mp4decrypt leaves the fragment clear too. An all-zero KID and the byte order of a GUID name no other KID.
    """
    entries, defaults, moov_groups, protected = moov.entries, moov.defaults, moov.groups, moov.protected
    for kind, traf, traf_end in children(moof):
        if kind != b"traf":
            continue
        track, time, entry, default_duration, senc = 0, None, 0, 0, False
        groups: list[Seig] = []
        runs: list[tuple[int, int]] | None = None
        truns: list[int] = []
        for kind_, body, box_end in children(moof, traf, traf_end):
            if kind_ == b"tfhd":
                flags = int.from_bytes(moof[body + 1 : body + 4], "big")
                track = struct.unpack_from(">I", moof, body + 4)[0]
                pos = body + 8 + (8 if flags & 0x01 else 0)
                if flags & 0x02:
                    entry = struct.unpack_from(">I", moof, pos)[0]
                    pos += 4
                if flags & 0x08:
                    default_duration = struct.unpack_from(">I", moof, pos)[0]
            elif kind_ == b"tfdt":
                time = struct.unpack_from(">Q" if moof[body] == 1 else ">I", moof, body + 4)[0]
            elif kind_ == b"uuid" + PIFF_TFXD and time is None:
                time = struct.unpack_from(">Q" if moof[body] == 1 else ">I", moof, body + 4)[0]
            elif kind_ == b"trun":
                truns.append(body)
            elif kind_ == b"sgpd":
                groups = seig_entries(moof, body) or groups
            elif kind_ == b"sbgp":
                runs = sbgp_runs(moof, body) or runs
            elif kind_ in SENC and senc_protects_samples(moof, body, box_end):
                protected.add(track)
                senc = True
        if track not in entries:
            yield None
            continue
        default_entry, trex_duration = defaults.get(track, (1, 0))
        samples, duration = trun_totals(moof, truns, default_duration or trex_duration)
        track_entries = entries[track]
        entry = entry or default_entry
        default, fields = (track_entries[entry - 1] if 0 < entry <= len(track_entries) else None) or (None, b"")
        same = kid_forms(default)
        base: tuple[UUID | None, bytes] = default, fields
        if override := traf_override(moof, traf, traf_end):
            base = override, fields if override in same else b""
        indexes = [0]
        if runs is not None:
            indexes = [index for count, index in runs if count]
            if samples > sum(count for count, _ in runs):
                indexes.append(0)  # samples past the last run take the sample entry's tenc
        used: set[tuple[UUID | None, bytes]] = set()
        for index in indexes:
            if index == 0:
                used.add(base)
                continue
            local = index > 0x10000
            table = groups if local else moov_groups.get(track, [])
            position = (index - 0x10001) if local else index - 1
            if 0 <= position < len(table):
                encrypted, kid, group_fields = table[position]
                used.add((kid, group_fields) if encrypted else (None, b""))
        for own_kid, own_fields in used:
            if own_kid is None:
                if default and senc:
                    own.add((default, None))
            elif own_kid.int and (own_fields != fields or own_kid not in same):
                own.add((default if own_fields == fields else None, own_kid))
        if time is None:
            if not duration:
                yield None
                continue
            time = clock.get(track, 0)
        clock[track] = time + duration
        yield track, time, duration, {kid for kid, _ in used if kid}
