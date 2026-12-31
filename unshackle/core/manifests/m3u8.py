"""Utility functions for parsing M3U8 playlists."""

from __future__ import annotations

import m3u8
from requests import Session

from unshackle.core.manifests.hls import HLS
from unshackle.core.session import RnetSession
from unshackle.core.tracks import Tracks


def parse(
    master: m3u8.M3U8,
    language: str,
    *,
    session: Session | RnetSession | None = None,
    url: str | None = None,
) -> Tracks:
    """Parse a variant playlist to ``Tracks`` with basic information, defer DRM loading."""
    tracks = HLS(master, session=session, url=url).to_tracks(language)
    for t in tracks.videos + tracks.audio:
        t.needs_drm_loading = True
        t.session = session

    return tracks


__all__ = ["parse"]
