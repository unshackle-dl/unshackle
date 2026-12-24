from __future__ import annotations

import base64
import hashlib
import logging
import re
import struct
import urllib.parse
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

import requests
from langcodes import Language, tag_is_valid
from lxml.etree import Element
from pywidevine.pssh import PSSH
from requests import Session

from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY, AnyTrack
from unshackle.core.drm import DRM_T, CustomDRM, PlayReady, Widevine
from unshackle.core.drm.segment_decrypt import can_use
from unshackle.core.drm.verify import offsets_not_moof_relative, override_kids, overriding_kids
from unshackle.core.manifests.dash import DASH, missing_language
from unshackle.core.manifests.ism_init import (
    build_init_segment,
    parse_codec_private_data_vui,
    piff_senc_to_cenc,
    read_per_sample_iv_size,
    read_track_id,
)
from unshackle.core.manifests.segment_pipeline import (
    Engine,
    adopt_first,
    append_segment,
    check_boxes,
    check_merged,
    complete_track,
    engine_merges,
    fetch_segments,
    inflate_gzip,
    license_drm,
    licensing,
    merge_downloaded,
    prove_first,
    staging,
    text_subtitle_bytes,
)
from unshackle.core.session import RnetSession
from unshackle.core.tracks import Audio, DownloadContext, Subtitle, Track, Tracks, Video
from unshackle.core.tracks.segment_store import DownloadMode, SegmentStore
from unshackle.core.tracks.track import iter_top_level_boxes
from unshackle.core.utilities import log_event
from unshackle.core.utils import run_proxy
from unshackle.core.utils.redact import safe_display_url
from unshackle.core.utils.xml import load_xml

# MS-SSTR: FourCC may be absent; AudioTag carries the WAVE format tag instead.
AUDIO_TAG_FOURCC = {"255": "AACL", "65534": "EC-3"}

# Smooth FourCCs that Codec.from_mime (RFC 6381 names) doesn't know directly.
FOURCC_MIME = {"H264": "avc1", "H265": "hvc1", "HEVC": "hvc1", "AACL": "mp4a", "AACH": "mp4a", "AACP": "mp4a"}


def first_iv_size(path: Path) -> int:
    """The per-sample IV size of the first fragment of a merged output, which the merge read from fragment 0."""
    for box_type, offset, size in iter_top_level_boxes(path):
        if box_type == b"moof":
            with path.open("rb") as f:
                f.seek(offset)
                return read_per_sample_iv_size(f.read(size)) or 8
    return 8


def cenc_fragment(fragment: bytes, iv_size: int, kid: UUID | None, found: set[UUID]) -> bytes:
    """A fragment for the whole-file decrypt of a track with the KID `kid`: a senc box for its PIFF senc box.

    A PIFF senc box that sets another KID stays, and that KID goes into `found`.
    """
    fragment = piff_senc_to_cenc(fragment, iv_size, kid)
    if kid:
        found |= override_kids(fragment) - {kid}
    return fragment


class ISM:
    def __init__(self, manifest: Element, url: str) -> None:
        if manifest.tag != "SmoothStreamingMedia":
            raise TypeError(f"Expected 'SmoothStreamingMedia' document, got '{manifest.tag}'")
        if not url:
            raise requests.URLRequired("ISM manifest URL must be provided for relative paths")
        self.manifest = manifest
        self.url = url

    @classmethod
    def from_url(cls, url: str, session: Session | RnetSession | None = None, **kwargs: Any) -> ISM:
        if not url:
            raise requests.URLRequired("ISM manifest URL must be provided")
        if not session:
            session = run_proxy.fallback_session()
        elif not isinstance(session, (Session, RnetSession)):
            raise TypeError(f"Expected session to be a {Session} or {RnetSession}, not {session!r}")
        res = session.get(url, **kwargs)
        if res.url != url:
            url = res.url
        res.raise_for_status()
        log_event(
            "manifest_ism_fetch",
            level="DEBUG",
            message=f"Fetched ISM manifest ({len(res.content)} bytes)",
            context={"url": safe_display_url(url), "size": len(res.content)},
        )
        return cls(load_xml(res.content), url)

    @classmethod
    def from_text(cls, text: str, url: str) -> ISM:
        if not text:
            raise ValueError("ISM manifest text must be provided")
        if not url:
            raise requests.URLRequired("ISM manifest URL must be provided for relative paths")
        return cls(load_xml(text), url)

    @staticmethod
    def get_drm(headers: list[Element]) -> list[DRM_T]:
        drm: list[DRM_T] = []
        for header in headers:
            # MS-SSTR manifests often write the GUID in registry format ({...}).
            system_id = (header.get("SystemID") or header.get("SystemId") or "").strip().strip("{}").lower()
            data = "".join(header.itertext()).strip()
            if not data:
                continue
            if system_id == "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed":
                try:
                    pssh = PSSH(base64.b64decode(data))
                # a dropped header can leave the track with no DRM, so never skip silently
                except Exception as e:
                    logging.getLogger("ISM").warning(f"Skipping unparseable Widevine ProtectionHeader: {e!r}")
                    continue
                kid = next(iter(pssh.key_ids), None)
                drm.append(Widevine(pssh=pssh, kid=kid))
            elif system_id == "9a04f079-9840-4286-ab92-e65be0885f95":
                try:
                    drm.append(PlayReady.from_pssh_b64(data))
                except Exception as e:
                    logging.getLogger("ISM").warning(f"Skipping unparseable PlayReady ProtectionHeader: {e!r}")
        return drm

    @staticmethod
    def get_video_range_and_fps(fourcc: str, codec_private_data: str) -> tuple[Video.Range, float | None]:
        """Derive colour range and fps from the SPS VUI in CodecPrivateData,
        since Smooth manifests carry neither as attributes. Range soft-fails to
        SDR. fps is None for non-HEVC codecs and VUIs without timing info."""
        fourcc = (fourcc or "").upper()
        try:
            cpd = bytes.fromhex(codec_private_data or "")
        except ValueError:
            cpd = b""
        cicp, fps = parse_codec_private_data_vui(fourcc, cpd)
        if fourcc in ("DVHE", "DVH1"):
            return Video.Range.DV, fps
        if not cicp:
            return Video.Range.SDR, fps
        return Video.Range.from_cicp(*cicp), fps

    @staticmethod
    def get_video_range(fourcc: str, codec_private_data: str) -> Video.Range:
        return ISM.get_video_range_and_fps(fourcc, codec_private_data)[0]

    @staticmethod
    def init_segment(track: AnyTrack, session_drm: DRM_T | None, first_segment: bytes | None = None) -> bytes | None:
        # Smooth fragments are moof+mdat only; rebuild the ftyp+moov init box from
        # the manifest CodecPrivateData (and KID, when encrypted) so the merged file
        # is a valid MP4 that shaka/mp4decrypt can parse.
        ism = track.data.get("ism") if isinstance(getattr(track, "data", None), dict) else None
        if not ism:
            return None
        stream_index = ism.get("stream_index")
        quality_level = ism.get("quality_level")
        manifest = ism.get("manifest")
        if stream_index is None or quality_level is None:
            return None
        # CodecPrivateData may legitimately be empty (AAC config is synthesized,
        # EC-3 decoders sync from the frames); the builder handles each case.
        cpd = quality_level.get("CodecPrivateData") or ""
        fourcc = quality_level.get("FourCC") or AUDIO_TAG_FOURCC.get(quality_level.get("AudioTag") or "") or ""

        root_timescale = manifest.get("TimeScale") if manifest is not None else None
        timescale = int(stream_index.get("TimeScale") or root_timescale or 10000000)
        duration = int((manifest.get("Duration") if manifest is not None else 0) or 0)
        # mdhd needs a 3-letter ISO-639-2 code; manifests often carry 2-letter tags.
        lang_attr = (stream_index.get("Language") or "").strip()
        language = "und"
        if lang_attr and tag_is_valid(lang_attr):
            try:
                language = Language.get(lang_attr).to_alpha3()
            except LookupError:
                language = "und"

        kid_uuid: UUID | None = getattr(session_drm, "kid", None)
        kid = kid_uuid.bytes if kid_uuid else None

        # Match the moov track_ID to the fragment's tfhd, else the muxer drops samples.
        track_id = (read_track_id(first_segment) if first_segment else None) or 1
        # NALUnitLengthField: bytes per NAL length prefix, default 4.
        nal_length_size = int(quality_level.get("NALUnitLengthField") or stream_index.get("NALUnitLengthField") or 4)
        # Per-sample IV size derived from the fragment senc/saiz (PIFF default 8).
        iv_size = (read_per_sample_iv_size(first_segment) if first_segment and kid else None) or 8

        try:
            if isinstance(track, Subtitle):
                if track.codec != Subtitle.Codec.fTTML:
                    return None  # plain-text subtitle formats concatenate fine
                return build_init_segment(
                    stream_type="text",
                    fourcc="TTML",
                    codec_private_data="",
                    timescale=timescale,
                    duration=duration,
                    language=language,
                    track_id=track_id,
                )
            if isinstance(track, Video):
                return build_init_segment(
                    stream_type="video",
                    fourcc=fourcc,
                    codec_private_data=cpd,
                    timescale=timescale,
                    duration=duration,
                    language=language,
                    width=int(quality_level.get("MaxWidth") or quality_level.get("Width") or 0)
                    or int(stream_index.get("MaxWidth") or stream_index.get("Width") or 0),
                    height=int(quality_level.get("MaxHeight") or quality_level.get("Height") or 0)
                    or int(stream_index.get("MaxHeight") or stream_index.get("Height") or 0),
                    track_id=track_id,
                    nal_length_size=nal_length_size,
                    kid=kid,
                    iv_size=iv_size,
                )
            return build_init_segment(
                stream_type="audio",
                fourcc=fourcc,
                codec_private_data=cpd,
                timescale=timescale,
                duration=duration,
                language=language,
                channels=int(quality_level.get("Channels") or 2),
                bits_per_sample=int(quality_level.get("BitsPerSample") or 16),
                sampling_rate=int(quality_level.get("SamplingRate") or 48000),
                track_id=track_id,
                kid=kid,
                iv_size=iv_size,
            )
        except (NotImplementedError, ValueError, struct.error) as e:
            # Unsupported codec, malformed CodecPrivateData or out-of-range field:
            # fall back to raw concatenation rather than aborting the download.
            log_event(
                "manifest_ism_init_unsupported",
                level="WARNING",
                message=f"Could not synthesize ISM init segment ({fourcc}): {e}",
                context={"track_id": getattr(track, "id", None), "fourcc": fourcc},
            )
            return None

    def to_tracks(self, language: str | Language | None = None) -> Tracks:
        if (self.manifest.get("IsLive") or "").upper() == "TRUE":
            raise ValueError("Live Smooth Streaming manifests are not supported")
        tracks = Tracks()
        base_url = self.url
        duration = int(self.manifest.get("Duration") or 0)
        drm = self.get_drm(self.manifest.xpath(".//ProtectionHeader"))

        for stream_index in self.manifest.findall("StreamIndex"):
            content_type = stream_index.get("Type")
            if not content_type:
                raise ValueError("No content type value could be found")
            for ql in stream_index.findall("QualityLevel"):
                codec = ql.get("FourCC") or AUDIO_TAG_FOURCC.get(ql.get("AudioTag") or "")
                if codec == "TTML":
                    codec = "STPP"
                track_lang = None
                lang = (stream_index.get("Language") or "").strip()
                if lang and tag_is_valid(lang) and not lang.startswith("und"):
                    track_lang = Language.get(lang)
                if not track_lang and not language:
                    # Language is optional in MS-SSTR; video streams commonly omit it.
                    raise missing_language("an ISM stream", language)

                track_urls: list[str] = []
                track_times: list[int] = []
                fragment_time = 0
                fragments = stream_index.findall("c")
                # MS-SSTR UrlPattern; regex over str.format so {Bitrate}/{start_time}
                # spellings work and unknown placeholders like {CustomAttributes}
                # or stray braces in query strings don't raise.
                url_template = urllib.parse.urljoin(
                    base_url,
                    re.sub(r"\{[Bb]itrate\}", str(ql.get("Bitrate") or 0), stream_index.get("Url") or ""),
                )
                # Some manifests omit the first fragment in the <c> list but
                # still expect a request for start time 0 which contains the
                # initialization segment. If the first declared fragment is not
                # at time 0, prepend the missing initialization URL.
                if fragments:
                    first_time = int(fragments[0].get("t") or 0)
                    if first_time != 0:
                        track_urls.append(re.sub(r"\{start[ _]time\}", "0", url_template))
                        track_times.append(first_time)

                for idx, frag in enumerate(fragments):
                    fragment_time = int(frag.get("t", fragment_time))
                    repeat = int(frag.get("r", 1))
                    duration_frag = int(frag.get("d") or 0)
                    if not duration_frag:
                        try:
                            next_time = int(fragments[idx + 1].get("t"))
                        except (IndexError, TypeError):
                            # no next fragment, or the next <c> omits t (get returns None)
                            next_time = duration
                        # floor division: float times would corrupt segment URLs;
                        # any drift is reset by the next fragment's explicit t.
                        duration_frag = (next_time - fragment_time) // repeat
                    for _ in range(repeat):
                        track_urls.append(re.sub(r"\{start[ _]time\}", str(fragment_time), url_template))
                        track_times.append(fragment_time)
                        fragment_time += duration_frag

                track_id = hashlib.md5(
                    "{codec}-{lang}-{bitrate}-{index}-{name}-{url}-{manifest}".format(
                        codec=codec,
                        lang=track_lang,
                        bitrate=ql.get("Bitrate") or 0,
                        index=ql.get("Index") or 0,
                        name=stream_index.get("Name") or "",
                        url=stream_index.get("Url") or "",
                        manifest=(self.url or "").split("?")[0],
                    ).encode()
                ).hexdigest()

                data = {
                    "ism": {
                        "manifest": self.manifest,
                        "stream_index": stream_index,
                        "quality_level": ql,
                        "segments": track_urls,
                        "segment_times": track_times,
                        "timescale": int(stream_index.get("TimeScale") or self.manifest.get("TimeScale") or 10000000),
                    }
                }

                if content_type == "video":
                    try:
                        vcodec = Video.Codec.from_mime(FOURCC_MIME.get(codec.upper(), codec)) if codec else None
                    except ValueError:
                        vcodec = None
                    range_, fps = self.get_video_range_and_fps(codec or "", ql.get("CodecPrivateData") or "")
                    tracks.add(
                        Video(
                            id_=track_id,
                            url=self.url,
                            codec=vcodec,
                            range_=range_,
                            fps=fps,
                            language=track_lang or language,
                            is_original_lang=bool(language and track_lang and str(track_lang) == str(language)),
                            bitrate=ql.get("Bitrate"),
                            # Width/Height are non-spec but common when Max* are absent
                            width=int(ql.get("MaxWidth") or ql.get("Width") or 0)
                            or int(stream_index.get("MaxWidth") or stream_index.get("Width") or 0),
                            height=int(ql.get("MaxHeight") or ql.get("Height") or 0)
                            or int(stream_index.get("MaxHeight") or stream_index.get("Height") or 0),
                            descriptor=Video.Descriptor.ISM,
                            drm=drm,
                            data=data,
                        )
                    )
                elif content_type == "audio":
                    try:
                        acodec = Audio.Codec.from_mime(FOURCC_MIME.get(codec.upper(), codec)) if codec else None
                    except ValueError:
                        acodec = None
                    tracks.add(
                        Audio(
                            id_=track_id,
                            url=self.url,
                            codec=acodec,
                            language=track_lang or language,
                            is_original_lang=bool(language and track_lang and str(track_lang) == str(language)),
                            bitrate=ql.get("Bitrate"),
                            channels=Audio.channels_from_count(ql.get("Channels")),
                            sample_rate=DASH.get_sample_rate(ql.get("SamplingRate")),
                            extra={"atmos": True} if (ql.get("HasAtmos") or "").lower() == "true" else None,
                            descriptor=Track.Descriptor.ISM,
                            drm=drm,
                            data=data,
                        )
                    )
                else:
                    try:
                        scodec = Subtitle.Codec.from_mime(codec) if codec else None
                    except ValueError:
                        scodec = None
                    tracks.add(
                        Subtitle(
                            id_=track_id,
                            url=self.url,
                            codec=scodec,
                            language=track_lang or language,
                            is_original_lang=bool(language and track_lang and str(track_lang) == str(language)),
                            descriptor=Track.Descriptor.ISM,
                            drm=drm,
                            data=data,
                        )
                    )
        tracks.manifest_url = self.url

        log_event(
            "manifest_ism_parse",
            level="INFO",
            message=(
                f"Parsed ISM manifest: {len(tracks.videos)} video, "
                f"{len(tracks.audio)} audio, {len(tracks.subtitles)} subtitle track(s)"
            ),
            context={
                "videos": len(tracks.videos),
                "audio": len(tracks.audio),
                "subtitles": len(tracks.subtitles),
                "ranges": sorted({str(v.range) for v in tracks.videos}),
                "vcodecs": sorted({str(v.codec) for v in tracks.videos}),
            },
        )
        return tracks

    @staticmethod
    def download_track(track: AnyTrack, ctx: DownloadContext) -> None:
        session = ctx.ensure_session()
        save_path = ctx.save_path
        save_dir = ctx.save_dir
        progress = ctx.progress

        if ctx.proxy:
            session.proxies.update({"all": ctx.proxy})

        segments: list[str] = track.data["ism"]["segments"]
        segment_times: list[int] = track.data["ism"].get("segment_times") or []
        if segment_times:
            kept = track.sample_slice(segment_times, track.data["ism"]["timescale"], config.sample)
            segments = segments[kept]
            track.data["ism"]["fragment_times"] = segment_times[kept]

        session_drm = track.get_drm_for_cdm(ctx.cdm)
        license_drm(track, session_drm, ctx)

        if DOWNLOAD_LICENCE_ONLY.is_set():
            progress(downloaded="[yellow]SKIPPED")
            return

        progress(total=len(segments))

        use_rolling_merge = config.merge_segments and not isinstance(track, Subtitle)
        urls = [{"url": url} for url in segments]
        filename = f"{{i:0{len(str(len(segments)))}}}.mp4"
        kid: UUID | None = getattr(session_drm, "kid", None)
        fragment_kids: set[UUID] = getattr(session_drm, "fragment_kids", set())
        engine = (
            Engine() if use_rolling_merge and not isinstance(session_drm, CustomDRM) and engine_merges(track) else None
        )
        first: bytes | None = None
        staged = staging(save_dir)
        if (
            engine
            and str(config.decryption).lower() == "boltcutter"
            and can_use(session_drm, "boltcutter", engine=True)
        ):
            # the init that decrypts comes from segment 0, also for a resumed output, whose head is clear
            first_file = staged / filename.format(i=0)
            first = ISM.fetch_first(track, ctx, session, urls[0], first_file)
            engine.init = ISM.init_segment(track, session_drm, first)
            # boltcutter places the samples of a segment on its own only from the start of its moof
            if engine.init and not offsets_not_moof_relative(first_file):
                times = track.data["ism"].get("fragment_times") or []
                durations = [(b - a) / track.data["ism"]["timescale"] for a, b in zip(times, times[1:], strict=False)]
                piff = read_per_sample_iv_size(first) or 8

                def append_piff(dst: BinaryIO, segment_file: Path) -> None:
                    dst.write(cenc_fragment(segment_file.read_bytes(), piff, kid, fragment_kids))

                prove_first(
                    track, ctx, session, session_drm, engine.init, urls, filename, staged, durations, None, append_piff
                )
                engine.drm, engine.piff = session_drm, piff
        if session_drm and engine and not engine.drm:
            # a merge of boltcutter that does not decrypt drops the KID that a fragment sets
            engine = None

        assert isinstance(track.url, str)
        store = SegmentStore(track, save_dir, save_path)
        store.open(
            track.url,
            [(url, None) for url in segments],
            # a kept output dropped each KID that a fragment sets, before this mark or for another KID of the track
            extra=("fragment-kid", str(kid)) if session_drm else (),
            mode=DownloadMode(segment_keys=engine.keys if engine else (), rolling_merge=use_rolling_merge),
        )
        head_file = save_dir / filename.format(i=0)
        if first is not None:
            adopt_first(staged, save_dir, store)
        elif engine and not store.cursor:
            # boltcutter writes the head before the first segment, and ISM builds the head from segment 0
            engine.init = ISM.init_segment(track, None, ISM.fetch_first(track, ctx, session, urls[0], head_file))
        iv_size = 8
        if store.cursor and session_drm and not engine:
            store.cut_back()
            iv_size = first_iv_size(save_path)
            fragment_kids |= overriding_kids(save_path)

        log_event(
            "manifest_ism_download_start",
            level="DEBUG",
            message="Starting ISM manifest download",
            context={
                "track_id": getattr(track, "id", None),
                "track_type": track.__class__.__name__,
                "total_segments": len(segments),
                "downloader": "requests",
                "has_drm": bool(session_drm),
                "drm_type": session_drm.__class__.__name__ if session_drm else None,
                "save_path": str(save_path),
            },
        )

        is_text_subtitle = (
            not session_drm
            and isinstance(track, Subtitle)
            and track.codec not in (Subtitle.Codec.fVTT, Subtitle.Codec.fTTML)
        )

        def append_ism(dst: BinaryIO, segment_file: Path) -> None:
            """Write one fragment; the first fragment of the output also synthesises the init box the fragments lack."""
            nonlocal iv_size
            # an empty output starts with fragment 0, also after a refused merge put the cursor back to 0
            if not dst.tell():
                segment_data = segment_file.read_bytes()
                if init_segment := ISM.init_segment(track, session_drm, segment_data):
                    dst.write(init_segment)
                if session_drm:
                    iv_size = read_per_sample_iv_size(segment_data) or 8
                    segment_data = cenc_fragment(segment_data, iv_size, kid, fragment_kids)
                elif is_text_subtitle:
                    segment_data = text_subtitle_bytes(segment_data)
                dst.write(segment_data)
            elif session_drm:
                dst.write(cenc_fragment(segment_file.read_bytes(), iv_size, kid, fragment_kids))
            else:
                append_segment(dst, segment_file, is_text_subtitle)

        merger, _ = fetch_segments(
            track,
            ctx,
            session,
            "ISM",
            urls,
            save_dir,
            filename,
            store,
            rolling=use_rolling_merge,
            append=append_ism,
            engine=engine,
        )

        if merger:
            store.merging()
            check_merged(merger, len(segments), track, "ISM", store)
        else:
            merge_downloaded(track, ctx, "ISM", store, None, append_ism)
        check_boxes(track, ctx, save_path, session_drm)

        kids = engine.kids if engine else None
        complete_track(track, ctx, session_drm, store, decrypt=not (merger and merger.decrypted), kids=kids)

    @staticmethod
    def fetch_first(track: AnyTrack, ctx: DownloadContext, session: Any, url: dict[str, Any], path: Path) -> bytes:
        """The bytes of the first segment, which the init segment comes from: of its kept file, else downloaded to path.

        A failure stops the other track downloads as a failed segment of the batch would.
        """
        try:
            with licensing(ctx):
                for _ in (
                    ()
                    if path.exists()
                    else track.downloader(
                        urls=[url],
                        output_dir=path.parent,
                        filename=path.name,
                        headers=session.headers,
                        cookies=session.cookies,
                        proxy=ctx.proxy,
                        max_workers=1,
                        session=session,
                    )
                ):
                    pass
                inflate_gzip(path)
                return path.read_bytes()
        except BaseException:
            path.unlink(missing_ok=True)
            raise


__all__ = ("ISM",)
