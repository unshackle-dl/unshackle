"""
CDM helpers and implementations.

Keep this module import-light: downstream code frequently imports helpers from
`unshackle.core.cdm.detect`, which requires importing this package first.
Some CDM implementations pull in optional/heavy dependencies, so we lazily
import them through `__getattr__` (PEP 562).
"""

from __future__ import annotations

from typing import Any

from .detect import is_custom_cdm, is_playready_cdm, is_remote_cdm, is_widevine_cdm

__all__ = [
    "DecryptLabsRemoteCDM",
    "CustomRemoteCDM",
    "load_cdm",
    "load_custom_cdm",
    "resolve_custom_device_path",
    "is_custom_cdm",
    "is_remote_cdm",
    "is_playready_cdm",
    "is_widevine_cdm",
]


def __getattr__(name: str) -> Any:
    if name == "DecryptLabsRemoteCDM":
        from .decrypt_labs_remote_cdm import DecryptLabsRemoteCDM

        return DecryptLabsRemoteCDM
    if name == "CustomRemoteCDM":
        from .custom_remote_cdm import CustomRemoteCDM

        return CustomRemoteCDM
    if name == "load_cdm":
        from .loader import load_cdm

        return load_cdm
    if name == "load_custom_cdm":
        from .loader import load_custom_cdm

        return load_custom_cdm
    if name == "resolve_custom_device_path":
        from .loader import resolve_custom_device_path

        return resolve_custom_device_path

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
