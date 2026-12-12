"""Which device and DRM system a ``cdm`` config entry gives a service. Config in, answer out: nothing loads here."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from unshackle.core import plugins
from unshackle.core.utils.collections import ci_get
from unshackle.core.utils.tag_rules import OPS, ORDERING

SYSTEMS = ("widevine", "playready")
SYSTEM_NAMES = {"wv": "widevine", "widevine": "widevine", "pr": "playready", "playready": "playready"}


def drm_system(name: Any) -> str | None:
    """``widevine`` or ``playready`` for either name or its short form in any case, or a DRM plugin id; else None."""
    if not isinstance(name, str):
        return None
    return SYSTEM_NAMES.get(name.lower()) or (name.lower() if plugins.get(name.lower()) else None)


@dataclass(frozen=True)
class CdmChoice:
    """The device an entry gives, its DRM system config keys in order, and whether it names a device for both."""

    device: Any
    systems: tuple[str, ...]
    both: bool

    @property
    def system(self) -> str | None:
        """The DRM system the entry settles by its keys alone: the only one it names."""
        return self.systems[0] if len(self.systems) == 1 else None

    @property
    def name(self) -> str | None:
        """The device as a device name; None when the entry gives none or an inline mapping."""
        return self.device if isinstance(self.device, str) and self.device else None


def quality_key(entry: dict[Any, Any], quality: int) -> str | None:
    """The quality key of a ``cdm`` entry that covers the height ``quality``; None for no match or an empty value.

    An exact height goes first, then ``>=`` and ``>`` from the highest, then ``<=`` and ``<`` from the lowest.
    Raises a ValueError when a quality key holds no whole number.
    """
    ranks: dict[str, tuple[int, int]] = {}
    for key in entry:
        sign = next((sign for sign in ORDERING if isinstance(key, str) and key.startswith(sign)), "")
        if sign or isinstance(key, str) and key.isdigit():
            height = int(key[len(sign) :])
            if OPS[sign or "=="](quality, height):
                ranks[key] = (1, -height) if ">" in sign else (2, height) if sign else (0, height)
    found = min(ranks, key=ranks.__getitem__, default=None)
    return found if found and entry[found] else None


def choose_cdm(
    cdm: dict[str, Any],
    service: str,
    profile: str | None = None,
    drm: str | None = None,
    *,
    entry: Any = None,
    view: Literal["load", "licence", "stub"] = "load",
) -> CdmChoice:
    """The choice the ``cdm`` mapping makes for ``service`` and the named ``drm`` system, else the first one it lists.

    ``licence`` and ``stub`` read no ``cdm.default`` for a service with no entry. ``licence`` never gives the
    other system's device, only the entry's ``default``. ``stub`` ignores ``drm`` and the profile.
    """
    if entry is None:
        entry = ci_get(cdm, service) if service else None
        if not entry and view == "load":
            entry = ci_get(cdm, "default")
    if not isinstance(entry, dict):
        return CdmChoice(entry, (), False)

    lower = {key.lower(): value for key, value in entry.items()}
    systems = tuple(key for key in lower if key in SYSTEMS or plugins.get(key))
    both = set(SYSTEMS) <= {key.lower() for key, value in entry.items() if value}
    if view == "licence":
        device = (lower.get(drm) if drm in systems else None) or lower.get("default") or ci_get(cdm, "default")
    elif view == "stub" and systems:
        device = next(filter(None, (lower[system] for system in systems)), None)
    elif view == "stub":
        device = entry.get("default") or next(iter(entry.values()), None)
    elif systems:
        device = lower.get(drm_system(drm) or systems[0]) or lower.get("playready")
    else:
        device = entry.get(profile) or entry.get("default") or ci_get(cdm, "default")
    return CdmChoice(device, systems, both)
