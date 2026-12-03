"""The CDM catalogue: what a device name in config is, and how to build it.

A device is a ``remote_cdm`` entry or a local .prd or .wvd file. :func:`find_device` reads its DRM
system from config without loading it, and :func:`load_cdm` builds it. Which name a service uses
is the caller's choice (see ``choice.py``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("cdm")


def system_of(device_type: Any, device_name: Any = None) -> str:
    """``playready`` for a PLAYREADY device type or a PlayReady level name (SL2, SL3000); else ``widevine``."""
    playready = str(device_type or "").upper() == "PLAYREADY" or str(device_name or "").upper().startswith("SL")
    return "playready" if playready else "widevine"


def entry_system(entry: dict) -> str:
    """The DRM system of a ``remote_cdm`` entry, read from the keys its CDM class reads.

    A serve entry names no level, so only its device type counts.
    """
    if entry.get("type") == "custom_api":
        device = entry.get("device") or {}
        return system_of(device.get("type"), device.get("name"))
    if entry.get("type") == "decrypt_labs":
        return system_of(entry.get("device_type"), entry.get("device_name"))
    return system_of(entry.get("Device Type", entry.get("device_type")))


@dataclass(frozen=True, eq=False)
class Device:
    """A device config names: its DRM system, and its ``remote_cdm`` entry or its local file."""

    system: str
    source: dict[str, Any] | Path


def find_device(name: str, app_config: Any = None) -> Device | None:
    """The device ``name`` names in ``remote_cdm`` or the device folders; None when there is none.

    ``app_config`` is an API key's view of the config; None reads the config itself.
    """
    if app_config is None:
        from unshackle.core.config import config

        app_config = config
    entry = next((e for e in getattr(app_config, "remote_cdm", None) or [] if e.get("name") == name), None)
    if entry:
        return Device(entry_system(entry), entry)
    directories = app_config.directories
    for path in (directories.prds / f"{name}.prd", directories.wvds / f"{name}.prd"):
        if path.is_file():
            return Device("playready", path)
    path = directories.wvds / f"{name}.wvd"
    return Device("widevine", path) if path.is_file() else None


def device_system(name: str, app_config: Any = None) -> str | None:
    """``widevine`` or ``playready`` for the device ``name`` names, without loading it; None when there is none."""
    device = find_device(name, app_config)
    return device.system if device else None


def load_cdm(
    cdm_name: str,
    *,
    service_name: str = "",
    vaults: Any | None = None,
) -> Any:
    """Build the CDM a device name names: a remote CDM for a ``remote_cdm`` entry, else the local device.

    Raises ValueError if the device cannot be found or loaded.
    """
    device = find_device(cdm_name)
    if device is None:
        raise ValueError(f"{cdm_name} does not exist or is not a file")
    if isinstance(device.source, dict):
        return load_remote_cdm(cdm_name, device.source, device.system, service_name, vaults)
    return load_local_cdm(cdm_name, device.system, device.source)


def load_remote_cdm(name: str, entry: dict[str, Any], system: str, service_name: str, vaults: Any | None) -> Any:
    """Build a remote CDM from its ``remote_cdm`` entry."""
    from unshackle.core.config import config

    cdm_api: Any = dict(entry)
    cdm_type = cdm_api.pop("type", None)
    cdm_api.pop("name", None)

    if cdm_type == "decrypt_labs":
        from unshackle.core.cdm.decrypt_labs_remote_cdm import DecryptLabsRemoteCDM

        if not cdm_api.get("secret"):
            if config.decrypt_labs_api_key:
                cdm_api["secret"] = config.decrypt_labs_api_key
            else:
                raise ValueError(
                    f"No secret provided for DecryptLabs CDM '{name}' and no global decrypt_labs_api_key configured"
                )
        return DecryptLabsRemoteCDM(service_name=service_name, vaults=vaults, **cdm_api)

    if cdm_type == "custom_api":
        from unshackle.core.cdm.custom_remote_cdm import CustomRemoteCDM

        return CustomRemoteCDM(service_name=service_name, vaults=vaults, **cdm_api)

    from unshackle.core.cdm.unprobed_remote_cdm import UnprobedPlayReadyRemoteCdm, UnprobedWidevineRemoteCdm

    security_level = cdm_api.get("Security Level", cdm_api.get("security_level", 3000))
    host = cdm_api.get("Host", cdm_api.get("host"))
    secret = cdm_api.get("Secret", cdm_api.get("secret"))
    device_name = cdm_api.get("Device Name", cdm_api.get("device_name"))
    if system == "playready":
        return UnprobedPlayReadyRemoteCdm(security_level, host, secret, device_name)
    return UnprobedWidevineRemoteCdm(
        device_type=cdm_api.get("Device Type", cdm_api.get("device_type", "")),
        system_id=cdm_api.get("System ID", cdm_api.get("system_id", "")),
        security_level=security_level,
        host=host,
        secret=secret,
        device_name=device_name,
    )


def load_local_cdm(name: str, system: str, path: Path) -> Any:
    """Build a local CDM from its .prd or .wvd file."""
    if system == "playready":
        from pyplayready.cdm import Cdm as PlayReadyCdm
        from pyplayready.device import Device as PlayReadyDevice

        return PlayReadyCdm.from_device(PlayReadyDevice.load(path))

    from construct import ConstError
    from pywidevine.cdm import Cdm as WidevineCdm
    from pywidevine.device import Device as WidevineDevice

    try:
        wvd = WidevineDevice.load(path)
    except ConstError as e:
        if "expected 2 but parsed 1" in str(e):
            raise ValueError(
                f"{name}.wvd seems to be a v1 WVD file, use `pywidevine migrate --help` to migrate it to v2."
            ) from None
        raise ValueError(f"{name}.wvd is an invalid or corrupt Widevine Device file, {e}") from e

    return WidevineCdm.from_device(wvd)


def resolve_custom_device_path(
    service: str,
    cdm_override: str | None = None,
    *,
    default_path: Path | None = None,
    extension: str | None = None,
    app_config: Any = None,
) -> Path | None:
    """Resolve a user-configured or overridden custom CDM device file, falling back to `default_path`."""
    if app_config is None:
        from unshackle.core.config import config

        app_config = config

    from unshackle.core.config import resolve_cdm_name

    entry = resolve_cdm_name(getattr(app_config, "cdm", None) or {}, service, cdm_override)
    if isinstance(entry, str) and entry:
        explicit = Path(entry)
        if explicit.is_file():
            return explicit
        if extension and not entry.endswith(extension):
            explicit_ext = Path(f"{entry}{extension}")
            if explicit_ext.is_file():
                return explicit_ext

        directories = getattr(app_config, "directories", None)
        if directories is not None:
            filename = f"{entry}{extension}" if (extension and not entry.endswith(extension)) else entry
            for attr in ("cdms", "wvds", "prds"):
                base_dir = getattr(directories, attr, None)
                if isinstance(base_dir, Path):
                    candidate = base_dir / filename
                    if candidate.is_file():
                        return candidate

    return default_path


@dataclass
class CustomCDM:
    """Loaded service-defined custom CDM or stub."""

    drm_type: str
    device: str
    device_path: Path | None = None
    instance: Any = None
    security_level: int | None = None
    is_custom_cdm: bool = True
    is_remote_cdm: bool = False

    def __getattr__(self, name: str) -> Any:
        if self.instance is not None:
            return getattr(self.instance, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")


def get_service_custom_cdm(service_cls: Any) -> dict[str, Any] | None:
    """Return the custom CDM specification declared on ``service_cls``, or None."""
    if service_cls is None:
        return None
    getter = getattr(service_cls, "get_custom_cdm", None)
    if callable(getter):
        spec = getter()
        if isinstance(spec, dict):
            return spec
    spec = getattr(service_cls, "CUSTOM_CDM", None)
    return spec if isinstance(spec, dict) else None


def load_custom_cdm(
    service_cls: Any,
    service_name: str,
    cdm_override: str | None = None,
    *,
    app_config: Any = None,
) -> CustomCDM | None:
    """Load a service-declared custom CDM using ``resolve_custom_device_path`` and its loader."""
    spec = get_service_custom_cdm(service_cls)
    if not spec:
        return None

    drm_type = str(spec.get("drm_type") or "Custom")
    extension = spec.get("extension")
    default_path = spec.get("default_path")
    required = bool(spec.get("required", False))
    loader_fn = spec.get("loader")

    device_path = resolve_custom_device_path(
        service_name,
        cdm_override,
        default_path=default_path,
        extension=extension,
        app_config=app_config,
    )
    if device_path is None or not Path(device_path).is_file():
        if required:
            raise ValueError(f"Custom CDM device for {service_name} not found")
        return CustomCDM(
            drm_type=drm_type,
            device="None",
            device_path=None,
            security_level=spec.get("security_level"),
        )

    resolved_path = Path(device_path)
    instance = loader_fn(resolved_path) if callable(loader_fn) else None
    device_name = str(getattr(instance, "device", None) or resolved_path.name)
    security_level = getattr(instance, "security_level", spec.get("security_level"))
    return CustomCDM(
        drm_type=drm_type,
        device=device_name,
        device_path=resolved_path,
        instance=instance,
        security_level=security_level,
    )
