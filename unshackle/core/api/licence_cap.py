"""The server CDM licence cap: ``server_cdm_max_height``, the tallest video the server's device licenses live.

:class:`KeyPolicy` reads the setting from ``serve.users``; this module validates it, measures tracks, and answers the
request and track questions with the SERVER_CDM_CAPPED refusal that a remote client reads.
"""

from __future__ import annotations

from typing import Any

import click

from unshackle.core.api.errors import APIError
from unshackle.core.remote_protocol import APIErrorCode, cap_note
from unshackle.core.tracks.tracks import quality_heights
from unshackle.core.tracks.video import Video
from unshackle.core.utils.click_types import QUALITY_LIST
from unshackle.core.utils.collections import as_list, ci_get


def is_whole_number(value: Any) -> bool:
    """True for a non-negative int that is not a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def setting_error(where: str, value: Any) -> str | None:
    """Why *value* cannot serve as ``server_cdm_max_height``, or None when it can (unset included)."""

    def bad(height: Any) -> bool:
        return height is not None and not is_whole_number(height)

    if isinstance(value, dict):
        if any(bad(height) for height in value.values()):
            return f"{where}.server_cdm_max_height values must be whole numbers of pixels, not {value!r}"
        return None
    if bad(value):
        return (
            f"{where}.server_cdm_max_height must be a whole number of pixels or a map of service to one, not {value!r}"
        )
    return None


def cap_for(setting: Any, service: str | None) -> int | None:
    """The cap that *setting* gives the service tag *service*; None for no cap. In a map, ``default`` covers a
    missing or null tag."""
    if isinstance(setting, dict):
        own = ci_get(setting, service) if service else None
        setting = own if own is not None else ci_get(setting, "default")
    return setting if is_whole_number(setting) else None


def capped_error(message: str, cap: int | None = None) -> APIError:
    """The SERVER_CDM_CAPPED refusal; a client reads ``details`` to license the track itself."""
    details = {"reason": "server_cdm_max_height", "max_height": cap} if cap is not None else {"reason": "client_device"}
    return APIError(APIErrorCode.SERVER_CDM_CAPPED, message, details=details)


def requested_heights(quality: Any) -> list[int]:
    """The heights a client asked for with ``-q``, as the dl option gives them; empty for the best there is."""
    try:
        heights = QUALITY_LIST.convert(quality or [])
    except click.BadParameter as e:
        raise APIError(APIErrorCode.INVALID_PARAMETERS, f"quality: {e.message}") from e
    if any(height <= 0 for height in heights):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, f"quality: every height must be above 0, not {quality!r}")
    return heights


def requested_height(quality: Any) -> int | None:
    """The tallest height a client asked for with ``-q``; None when it asked for the best there is."""
    heights = requested_heights(quality)
    return max(heights) if heights else None


def session_fits(cap: int | None, service: str, quality: Any, has_device: bool) -> bool:
    """Whether the server CDM licenses a remote session that asks for *quality*.

    Above the cap the client's own device licenses the whole session, and a client with no device gets the refusal.
    """
    wanted = requested_height(quality)
    if cap is None or wanted is None or wanted <= cap:
        return True
    if has_device:
        return False
    raise capped_error(
        f"The server CDM licenses {service} up to {cap}p for this API key, {wanted}p needs a local CDM",
        cap,
    )


def check_job(cap: int | None, params: dict[str, Any]) -> None:
    """Refuse a download job that could license a track above *cap*.

    A job has no client device to hand a track to, so it must pass a quality at or under the cap, no
    ``best_available`` and no HYBRID range.
    """
    if cap is None:
        return
    capped = f"Download jobs license with the server CDM, up to {cap}p for this API key"
    wanted = requested_height(params.get("quality"))
    if wanted is None or wanted > cap:
        raise capped_error(f"{capped}: pass a quality", cap)
    if params.get("best_available"):
        raise capped_error(f"{capped}: drop best_available", cap)
    if any(str(getattr(r, "value", r)).upper() == "HYBRID" for r in as_list(params.get("range") or [])):
        raise capped_error(f"{capped}: drop HYBRID", cap)


def track_refusal(cap: int | None, track: Any) -> APIError | None:
    """The refusal of a live licence for *track* above *cap*; None when it may have one.

    A video measures as the smallest ``-q`` that selects it, by dl's own rule, so a track that ``-q <cap>`` selects
    always passes. Another track, or a video with no size, passes.
    """
    heights = quality_heights(track) if isinstance(track, Video) else set()
    height = min(heights, default=None)
    if cap is None or height is None or height <= cap:
        return None
    return capped_error(f"{cap_note(cap)}; license this {height}p track with your own device.", cap)
