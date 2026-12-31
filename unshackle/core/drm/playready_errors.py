"""PlayReady HRESULT names and texts, read from pyplayready's DrmResult.

_LOCAL holds the codes that DrmResult lacks or writes one digit short (0x8004DFF for 0x8004DFFC-F).
"""

from __future__ import annotations

from pyplayready.misc.drmresults import DrmResult

_LOCAL: dict[int, tuple[str, str]] = {
    0x80041100: ("DRM_E_CH_BASECODE", ""),
    0x80048000: ("DRM_E_LEGACY_BASECODE", ""),
    0x8004DFFC: ("DRM_E_OEM_CONSTRAINT_1_FAIL", "Failed while OEM CONSTRAINT-1 check"),
    0x8004DFFD: ("DRM_E_OEM_CONSTRAINT_2_FAIL", "Failed while OEM CONSTRAINT-2 check"),
    0x8004DFFE: ("DRM_E_OEM_CONSTRAINT_3_FAIL", "Failed while OEM CONSTRAINT-3 check"),
    0x8004DFFF: ("DRM_E_HDCP_NON_SECURE", "Attempt to play back through insecure HDMI output path"),
}

ERRORS: dict[int, tuple[str, str]] = {
    **{m.value[0]: (m.name, m.message) for m in DrmResult if m.value[0] != 0x8004DFF},
    **_LOCAL,
}

REVOCATION_CODES: frozenset[int] = frozenset(
    {
        DrmResult.DRM_E_DEVCERT_REVOKED.value[0],
        DrmResult.DRM_E_CERTIFICATE_REVOKED.value[0],
        DrmResult.DRM_E_ACTIVATION_GROUP_CERT_REVOKED_ERROR.value[0],
    }
)


def is_revocation(code: int) -> bool:
    """True if the HRESULT means a revoked device or a revoked certificate (signed or unsigned)."""
    return (code & 0xFFFFFFFF) in REVOCATION_CODES


def describe(code: int) -> str | None:
    """Human string for a PlayReady/DRM HRESULT, or None if unknown.

    Accepts signed or unsigned 32-bit ints (license servers often return the
    signed form, e.g. -2147172251 == 0x8004C065).
    """
    key = code & 0xFFFFFFFF
    entry = ERRORS.get(key)
    if entry is None:
        return None
    name, text = entry
    return f"{name} (0x{key:08X}){f': {text}' if text else ''}"
