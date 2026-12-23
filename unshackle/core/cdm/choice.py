"""Which device and DRM system a ``cdm`` config entry gives a service. Config in, answer out: nothing loads here."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from unshackle.core import plugins
from unshackle.core.utils.collections import ci_get
from unshackle.core.utils.tag_rules import OPS, ORDERING

log = logging.getLogger("cdm")

SYSTEMS = plugins.DEVICE_SYSTEMS
SYSTEM_NAMES = {"wv": "widevine", "widevine": "widevine", "pr": "playready", "playready": "playready"}


def drm_system(name: Any) -> str | None:
    """``widevine`` or ``playready`` for either name or its short form in any case, or a DRM plugin id; else None."""
    if not isinstance(name, str):
        return None
    return SYSTEM_NAMES.get(name.lower()) or (name.lower() if plugins.get(name.lower()) else None)


def entry_keys(entry: dict[Any, Any]) -> dict[str, Any]:
    """A ``cdm`` entry with its config keys in lower case, a device plugin id as the DRM system of its device files.

    The first of two config keys for one DRM system that names a device wins.
    """
    found: dict[str, Any] = {}
    for key, value in entry.items():
        plugin = plugins.registry().get(str(key).lower())
        name = plugin.system if plugin else str(key).lower()
        found[name] = found.get(name) or value
    return found


def cdm_entry_names_device(entry: Any, profile: str | None = None) -> bool:
    """Whether a per-service ``cdm`` entry names a device when no quality is known.

    An entry that selects only by quality, or by a different profile, names none.
    """
    if not isinstance(entry, dict):
        return bool(entry)
    systems = set(SYSTEMS) & entry_keys(entry).keys()
    return bool(systems or entry.get(profile) or entry.get("default"))


@dataclass(frozen=True)
class CdmChoice:
    """The device an entry gives, its DRM system config keys in order, and whether it names a device for both.

    ``clients`` holds the client kinds of the entry in lower case: its keys that name a device and no DRM system,
    quality or ``default``. An entry with DRM system keys has none.
    """

    device: Any
    systems: tuple[str, ...]
    both: bool
    clients: tuple[str, ...] = ()

    @property
    def system(self) -> str | None:
        """The DRM system the entry settles by its keys alone: the only one it names."""
        return self.systems[0] if len(self.systems) == 1 else None

    @property
    def name(self) -> str | None:
        """The device as a device name; None when the entry gives none or an inline mapping."""
        return self.device if isinstance(self.device, str) and self.device else None


def service_clients(cdm: dict[str, Any], service: str, credentials: dict[str, Any]) -> tuple[str, ...]:
    """The client kinds of the ``cdm`` entry of ``service``, without the profile names of its ``credentials`` entry."""
    profiles = ci_get(credentials, service)
    own = {str(profile).lower() for profile in profiles} if isinstance(profiles, dict) else set()
    return tuple(kind for kind in choose_cdm(cdm, service).clients if kind not in own)


def reported_client(service: Any) -> str | None:
    """``service.cdm_client`` when it is one of ``service.cdm_clients``, else None: a profile or quality key is no kind.

    A quality key, or a kind outside a non-empty ``cdm_clients``, gets one warning per service instance in its ``log``.
    """
    kind = getattr(service, "cdm_client", None)
    if not isinstance(kind, str):
        return None
    kinds = getattr(service, "cdm_clients", ())
    if kind.lower() in kinds:
        return kind.lower()
    quality, warned = is_quality_key(kind), getattr(service, "_warned_cdm_clients", frozenset[str]())
    if (kinds or quality) and kind.lower() not in warned:
        service._warned_cdm_clients = warned | {kind.lower()}
        logger = getattr(service, "log", None) or log
        why = "is a quality key in a cdm entry, not" if quality else "its cdm entry does not list as"
        logger.warning(f"{logger.name} reports CDM client {kind}, which {why} a client kind")
    return None


def is_quality_key(key: Any) -> bool:
    """True for a quality key of a ``cdm`` entry: a height, or a key that starts with ``>=``, ``<=``, ``>`` or ``<``."""
    return isinstance(key, str) and (key.startswith(ORDERING) or key.isdigit())


def quality_key(entry: dict[Any, Any], quality: int) -> str | None:
    """The quality key of a ``cdm`` entry that covers the height ``quality``; None for no match or an empty value.

    An exact height goes first, then ``>=`` and ``>`` from the highest, then ``<=`` and ``<`` from the lowest.
    Raises a ValueError when a quality key holds no whole number.
    """
    ranks: dict[str, tuple[int, int]] = {}
    for key in entry:
        if is_quality_key(key):
            sign = next((sign for sign in ORDERING if key.startswith(sign)), "")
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
    client: str | None = None,
) -> CdmChoice:
    """The choice the ``cdm`` mapping makes for ``service`` and the named ``drm`` system, else the first one it lists.

    ``licence`` and ``stub`` read no ``cdm.default`` for a service with no entry. ``licence`` never gives the
    other system's device, only the entry's ``default``. ``stub`` ignores ``drm``, the profile and ``client``.
    ``client``, the kind the service reports in ``cdm_client``, keys an entry with no DRM system keys after the profile.
    """
    if entry is None:
        entry = ci_get(cdm, service) if service else None
        if not entry and view == "load":
            entry = ci_get(cdm, "default")
    if not isinstance(entry, dict):
        return CdmChoice(entry, (), False)

    lower = entry_keys(entry)
    systems = tuple(key for key in lower if key in SYSTEMS or plugins.get(key))
    both = all(lower.get(system) for system in SYSTEMS)
    clients = () if systems else tuple(k for k, v in lower.items() if v and k != "default" and not is_quality_key(k))
    by_client = lower.get(client.lower()) if isinstance(client, str) and not systems else None
    if view == "licence":
        device = (
            (lower.get(drm) if drm in systems else None) or by_client or lower.get("default") or ci_get(cdm, "default")
        )
    elif view == "stub" and systems:
        device = next(filter(None, (lower[system] for system in systems)), None)
    elif view == "stub":
        device = entry.get("default") or next(iter(entry.values()), None)
    elif systems:
        device = lower.get(drm_system(drm) or systems[0]) or lower.get("playready")
    else:
        device = entry.get(profile) or by_client or entry.get("default") or ci_get(cdm, "default")
    return CdmChoice(device, systems, both, clients)
