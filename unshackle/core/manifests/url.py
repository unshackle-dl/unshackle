"""The download step of a URL track: one file, fetched whole or cut to the sample window."""

from __future__ import annotations

import contextlib
import logging
import shutil

import click

from unshackle.core.config import config
from unshackle.core.constants import (
    DOWNLOAD_ALL_DRM,
    DOWNLOAD_CANCELLED,
    DOWNLOAD_LICENCE_ONLY,
    AnyTrack,
    DownloadCancelled,
)
from unshackle.core.drm import PlayReady, Widevine, own_cipher
from unshackle.core.manifests.segment_pipeline import complete_track, license_drm, text_subtitle_bytes
from unshackle.core.session import AnySession
from unshackle.core.tracks import Audio, DownloadContext, Subtitle, Video
from unshackle.core.tracks.segment_store import SegmentStore


def download_track(track: AnyTrack, ctx: DownloadContext, session: AnySession) -> None:
    """Find the DRM of the track, license it, download the file and hand it to complete_track.

    `session` reads the init and the KID, ctx.session downloads the file. A failure shows FAILED and cancels
    the pending track downloads.
    """
    log = logging.getLogger("track")
    progress = ctx.progress
    save_path = ctx.save_path
    media = isinstance(track, (Video, Audio))
    try:
        track.ensure_url()
        if (
            DOWNLOAD_ALL_DRM.is_set()
            and media
            and not {Widevine, PlayReady} <= {type(d) for d in track.drm or []}
            and all(type(d) in (Widevine, PlayReady) for d in track.drm or [])
        ):
            track.add_init_drm(track.get_init_segment(session=session), ctx.cdm)
        elif not track.drm and media:
            track.drm_from_pssh(ctx.cdm, lambda system: system.from_track(track, session), log)

        drm = track.get_drm_for_cdm(ctx.cdm) if track.drm else None
        track_kid = track.get_key_id(session=session) if drm and not own_cipher(drm) else None
        if drm:
            license_drm(track, drm, ctx, track_kid)

        if DOWNLOAD_LICENCE_ONLY.is_set():
            progress(downloaded="[yellow]SKIPPED")
            return

        dl_session = ctx.ensure_session()
        sample_range = None
        if config.sample and media:
            sample_range = track.sample_byte_range(dl_session)
            if not sample_range:
                raise click.ClickException("--sample cannot cut this track: it is one file with no segment index.")
        for status_update in track.downloader(
            urls=[{"url": track.url, "headers": {"Range": f"bytes={sample_range[1]}"}}] if sample_range else track.url,
            output_dir=save_path.parent,
            filename=save_path.name,
            headers=dl_session.headers,
            cookies=dl_session.cookies,
            proxy=ctx.proxy,
            max_workers=ctx.max_workers,
            session=dl_session,
            adaptive=ctx.adaptive_workers,
        ):
            if not status_update.get("file_downloaded"):
                downloaded = status_update.get("downloaded")
                if downloaded and downloaded.endswith("/s"):
                    status_update["downloaded"] = f"URL {downloaded}"
                progress(**status_update)

        if sample_range:
            media_path = save_path.with_name(f"{save_path.name}.media")
            save_path.replace(media_path)
            with save_path.open("wb") as joined, media_path.open("rb") as body:
                joined.write(sample_range[0])
                shutil.copyfileobj(body, joined)
            with contextlib.suppress(OSError):
                media_path.unlink()

        complete_track(track, ctx, drm, store=SegmentStore(track, ctx.save_dir, save_path), kid=track_kid)

        if isinstance(track, Subtitle) and track.codec and track.codec.name not in ("fVTT", "fTTML"):
            save_path.write_bytes(text_subtitle_bytes(save_path.read_bytes()))
    except KeyboardInterrupt:
        DOWNLOAD_CANCELLED.set()
        progress(downloaded="[yellow]CANCELLED")
        raise
    except DownloadCancelled:
        raise
    except Exception:
        DOWNLOAD_CANCELLED.set()
        progress(downloaded="[red]FAILED")
        raise


__all__ = ("download_track",)
