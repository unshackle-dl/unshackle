from typing import Any, TypeGuard
from uuid import UUID

from unshackle.core.drm.cenc import PLACEHOLDER_KIDS
from unshackle.core.drm.clearkey import ClearKey
from unshackle.core.drm.clearkey_cenc import ClearKeyCENC
from unshackle.core.drm.clearkey_ctr import ClearKeyCTR, whole_file_cipher
from unshackle.core.drm.custom import CustomDRM, custom_drm
from unshackle.core.drm.paged_aac import PAGED_AAC
from unshackle.core.drm.playready import PlayReady
from unshackle.core.drm.widevine import Widevine
from unshackle.core.vault import is_null_key

DRM_T = ClearKey | ClearKeyCENC | Widevine | PlayReady | CustomDRM


def own_cipher(drm: Any) -> bool:
    """True for a cipher that is not CENC: it has no KID to probe and no fragment to check."""
    return isinstance(drm, ClearKeyCTR) or (isinstance(drm, CustomDRM) and drm.plugin.media == "own")


def device_licensed(drm: Any) -> TypeGuard[CustomDRM]:
    """True for a plugin DRM that a plugin device licenses, which the server may license and the decode check judges."""
    return isinstance(drm, CustomDRM) and drm.plugin.licensing == "local"


def held_key(drm: Any) -> bool:
    """True for a plugin DRM that holds its content key from the start, so no licence step and no server key apply."""
    return isinstance(drm, CustomDRM) and drm.plugin.licensing == "held"


def drop_null_keys(drm: Any) -> None:
    """Remove the null keys from a DRM object's content keys. A read-only key view stays as it is."""
    content_keys = getattr(drm, "content_keys", None)
    if isinstance(content_keys, dict):
        for kid in [kid for kid, key in content_keys.items() if is_null_key(key)]:
            del content_keys[kid]


def real_kids(drm: Any) -> list[UUID]:
    """Return the KIDs a DRM object names, without the all-zero and test-pattern placeholders."""
    return [kid for kid in getattr(drm, "kids", None) or [] if kid not in PLACEHOLDER_KIDS]


def own_kids(drm: Any) -> list[UUID]:
    """Return the real KIDs that identify the track's own content key, as the DRM object knows them."""
    own = getattr(drm, "own_kids", None)
    kids = own() if callable(own) else getattr(drm, "kids", None) or []
    return [kid for kid in kids if kid not in PLACEHOLDER_KIDS]


__all__ = (
    "ClearKey",
    "ClearKeyCENC",
    "ClearKeyCTR",
    "Widevine",
    "PlayReady",
    "CustomDRM",
    "custom_drm",
    "PAGED_AAC",
    "DRM_T",
    "own_cipher",
    "held_key",
    "device_licensed",
    "whole_file_cipher",
    "drop_null_keys",
    "is_null_key",
    "real_kids",
    "own_kids",
)
