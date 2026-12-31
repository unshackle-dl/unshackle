"""The plugin registry: each DRM system, and each device file format, that is not built into core comes from a plugin in
``directories.plugins``.

A plugin is a zip file or a folder that holds one Python package. Its ``__init__.py`` sets ``PLUGIN`` to a
:class:`DrmPlugin` or a :class:`DevicePlugin`. The registry loads the plugins on the first lookup, with the standard library only, and
never from a peer or a URL.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.util
import json
import logging
import os
import platform
import re
import sys
import threading
import types
import zipimport
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable
    from uuid import UUID

    from unshackle.core.drm.clearkey_ctr import ClearKeyCTR
    from unshackle.core.drm.custom import CustomDRM

log = logging.getLogger("plugins")

PACKAGE = "unshackle_drm_plugins"
BUILT_IN = ("widevine", "playready", "clearkey", "clearkeycenc", "clearkeyctr", "cenckeys")
DEVICE_SYSTEMS = ("widevine", "playready")
DRM_TYPES = ("FairPlay",)
ID = re.compile(r"[a-z][a-z0-9_]*")
FLAG = re.compile(r"[a-z][a-z0-9-]*")
BUNDLE_PLATFORMS = {
    ("linux", "x86_64"): "linux-x86_64",
    ("linux", "aarch64"): "linux-aarch64",
    ("linux", "arm64"): "linux-aarch64",
    ("darwin", "arm64"): "macos-arm64",
    ("win32", "amd64"): "windows-x86_64",
    ("win32", "x86_64"): "windows-x86_64",
}
BUNDLE_LOCK = threading.Lock()


@dataclass(frozen=True)
class DrmPlugin:
    """The facts and hooks of a DRM system that a plugin adds; core reads these in place of a class check.

    ``id`` names the system on the wire, in an export and in the CDM catalogue. ``licensing`` is "held" when
    the DRM holds its content key from the start, "local" when a plugin device licenses it, or "service" when the service
    carries its challenge: ``licence`` then gets a ``ServiceCarry``, a callable that sends a challenge to the
    service callback ``get_<id>_license`` and returns its answer; its ``certificate()`` returns the answer of the
    optional service callback ``get_<id>_service_certificate``, or None. ``keyformats`` names the HLS EXT-X-KEY
    KEYFORMAT values, in lower case, that the plugin licenses: such a tag of an fMP4 track gets a DRM of this plugin
    with the init segment's KID. A SAMPLE-AES tag on MPEG-TS or packed audio gets a stand-in KID from its key URI instead, and core decrypts it with the
    content key, not with ``decrypt``.
    ``drm_type``, one of ``DRM_TYPES``, is the DRM type such a DRM shows in logs, the content-key tree and the REST track list;
    it changes no licence or decryption. ``media`` "own" is a
    cipher that is not CENC: no KID to probe and no fragment to check. ``mode`` "segment" decrypts each
    segment as it lands, several at once, then calls ``finish`` on the merged file; "track" decrypts the merged file once.
    ``decrypt`` writes only its destination path, whatever its name.
    ``clear_cipher``, for a plugin whose cipher is AES-128-CTR over the whole file of a URL track (media "own", licensing
    "service", mode "track"; one 128-bit big-endian counter from the IV, from byte 0), takes the place of ``decrypt``: it returns the core ``ClearKeyCTR`` equal to the DRM, with the content
    key that the licence left on the DRM, or with no content key before the licence. A remote client gets that cipher
    with no content key and the server sends the content key as a whole-file key; an export holds the cipher with its
    content key. Neither needs the plugin.
    ``wire_data`` names the keys of ``CustomDRM.data`` that a peer and an export may carry: licence data, never a
    server secret. ``kids`` reads the KIDs from that data before any licence, so a vault can answer first, and may
    set the ``display_id`` of the DRM; ``licence`` runs at the licence step of a download with a device of this
    plugin. ``finish`` returns False for a track that the cipher leaves clear: its merged file proves no content key,
    so it gets no decode check.
    The CDM that ``load_device`` builds may carry a ``device_name`` for the load log.
    ``devices`` gives the plugin's own folder of device files (``importlib.resources``, so a zip works too), searched
    after the operator's device folders; a call per lookup keeps a zip plugin closed. ``default_device`` names the
    device a service gets when its config names none of this system.
    ``version`` goes to a remote server with the id. ``device_facts`` names the device attributes a service may read
    to pick streams; a remote client sends their values, never a path or a device file, so that a server whose session
    the client's device licenses gives the service a stand-in with them.
    ``dl_flag`` is the word of the ``dl --<word>`` flag that makes a run license with this plugin, with
    ``dl_flag_help`` as its help text; dl has the flag and its ``--no-<word>`` switch only while the registry holds
    the plugin.
    """

    id: str
    label: str
    licensing: Literal["held", "local", "service"]
    media: Literal["cenc", "own"]
    mode: Literal["segment", "track"]
    decrypt: Callable[[CustomDRM, Path, Path], None] | None = None
    wire_data: tuple[str, ...] = ()
    device_suffix: str | None = None
    load_device: Callable[[Traversable], Any] | None = None
    devices: Callable[[], Traversable] | None = None
    default_device: str | None = None
    licence: Callable[[CustomDRM, Any], None] | None = None
    kids: Callable[[CustomDRM], list[UUID]] | None = None
    finish: Callable[[CustomDRM, Path, Any], bool] | None = None
    version: str = ""
    device_facts: tuple[str, ...] = ()
    keyformats: tuple[str, ...] = ()
    drm_type: str | None = None
    clear_cipher: Callable[[CustomDRM], ClearKeyCTR] | None = None
    dl_flag: str | None = None
    dl_flag_help: str = ""

    def __post_init__(self) -> None:
        if not ID.fullmatch(self.id):
            raise ValueError(f"Bad DRM plugin id {self.id!r}")
        if self.dl_flag is not None and not FLAG.fullmatch(self.dl_flag):
            raise ValueError(f"Bad dl flag {self.dl_flag!r} of DRM plugin {self.id!r}")
        if self.licensing not in ("held", "local", "service") or self.media not in ("cenc", "own"):
            raise ValueError(f"Bad licensing or media of DRM plugin {self.id!r}")
        if self.mode not in ("segment", "track"):
            raise ValueError(f"Bad mode of DRM plugin {self.id!r}")
        if bool(self.device_suffix) != (self.load_device is not None):
            raise ValueError(f"DRM plugin {self.id!r} needs both device_suffix and load_device, or neither")
        if (self.devices is not None or self.default_device or self.device_facts) and not self.device_suffix:
            raise ValueError(f"DRM plugin {self.id!r} has devices but no device_suffix")
        if self.licensing == "service" and self.licence is None:
            raise ValueError(f"DRM plugin {self.id!r} licenses through the service but has no licence")
        if self.keyformats and (self.licensing == "held" or self.media != "cenc"):
            raise ValueError(f"DRM plugin {self.id!r} names key formats but holds its key or has no CENC media")
        if any(not k or k != k.lower() or k == "identity" for k in self.keyformats):
            raise ValueError(f"Bad key formats of DRM plugin {self.id!r}")
        if self.drm_type is not None and (self.drm_type not in DRM_TYPES or not self.keyformats):
            raise ValueError(f"Bad DRM type of DRM plugin {self.id!r}")
        if (self.decrypt is None) == (self.clear_cipher is None):
            raise ValueError(f"DRM plugin {self.id!r} needs one of decrypt and clear_cipher")
        if self.clear_cipher is not None and (self.licensing, self.media, self.mode) != ("service", "own", "track"):
            raise ValueError(
                f"DRM plugin {self.id!r} has a clear_cipher but not service licensing of its own track cipher"
            )

    @property
    def system(self) -> str:
        """The DRM system of its device files: its own."""
        return self.id


@dataclass(frozen=True)
class DevicePlugin:
    """A device file format that a plugin adds for a built-in DRM system; it adds no DRM, so no track names it.

    ``system``, one of ``DEVICE_SYSTEMS``, is the DRM system of its device files. ``device_suffix``, ``load_device`` and
    ``devices`` are those of :class:`DrmPlugin`, and the CDM that ``load_device`` builds reads as ``system``.
    """

    id: str
    system: Literal["widevine", "playready"]
    device_suffix: str
    load_device: Callable[[Traversable], Any]
    devices: Callable[[], Traversable] | None = None

    def __post_init__(self) -> None:
        if not ID.fullmatch(self.id):
            raise ValueError(f"Bad device plugin id {self.id!r}")
        if self.system not in DEVICE_SYSTEMS:
            raise ValueError(f"Bad DRM system {self.system!r} of device plugin {self.id!r}")
        if not self.device_suffix or not callable(self.load_device):
            raise ValueError(f"Device plugin {self.id!r} needs both device_suffix and load_device")


PLUGINS: dict[str, DrmPlugin | DevicePlugin] | None = None
FAILURES: dict[str, str] = {}
LOADING = False
LOCK = threading.RLock()


def registry() -> dict[str, DrmPlugin | DevicePlugin]:
    """Every loaded plugin by id, of both kinds; the first call loads the plugin folder.

    A plugin that looks up the registry while it loads finds it empty; any other thread waits for the end of the load.
    """
    global PLUGINS, LOADING
    if PLUGINS is not None:
        return PLUGINS
    with LOCK:
        if PLUGINS is None:
            if LOADING:
                return {}
            from unshackle.core.config import config

            LOADING = True
            try:
                PLUGINS = load_folder(config.directories.plugins)
            finally:
                LOADING = False
        return PLUGINS


def failures() -> dict[str, str]:
    """Why each plugin of the folder that is not in the registry did not load, by the name of its folder or zip file.

    A reason holds no path, so it may go to a remote client.
    """
    registry()
    return FAILURES


def plugins() -> dict[str, DrmPlugin]:
    """The loaded plugins that add a DRM system, by id."""
    return {plugin.id: plugin for plugin in registry().values() if isinstance(plugin, DrmPlugin)}


def get(plugin_id: Any) -> DrmPlugin | None:
    """The plugin that adds the DRM system ``plugin_id``, or None."""
    return plugins().get(plugin_id) if isinstance(plugin_id, str) else None


def flagged(plugin_id: Any) -> DrmPlugin | None:
    """The loaded plugin that adds the DRM system ``plugin_id`` when it has a dl flag, else None."""
    plugin = get(plugin_id)
    return plugin if plugin and plugin.dl_flag else None


def claiming(keyformat: str | None) -> DrmPlugin | None:
    """The loaded plugin that licenses the EXT-X-KEY KEYFORMAT ``keyformat``, or None."""
    wanted = (keyformat or "").lower()
    return next((plugin for plugin in plugins().values() if wanted in plugin.keyformats), None) if wanted else None


def load_folder(folder: Path) -> dict[str, DrmPlugin | DevicePlugin]:
    """The plugins in ``folder`` by id.

    A plugin that fails to load, or repeats an id, logs one warning and goes to ``failures``. So does a folder that
    cannot be read.
    """
    found: dict[str, DrmPlugin | DevicePlugin] = {}
    FAILURES.clear()
    try:
        paths = sorted(folder.iterdir()) if folder.is_dir() else []
    except OSError as e:
        log.warning(f"Plugin folder {folder} failed to load: {e!r}")
        FAILURES[folder.name] = load_reason(e)
        return found
    for path in paths:
        try:
            if not (path.suffix == ".zip" or (path / "__init__.py").is_file()):
                continue
            plugin = load_plugin(path)
            if isinstance(plugin, DrmPlugin) and plugin.dl_flag:
                if clash := sorted(flag_words(plugin.dl_flag) & dl_words(found)):
                    raise ValueError(f"dl already has the option --{clash[0]}")
        except (Exception, SystemExit) as e:
            log.warning(f"DRM plugin {path.name} failed to load: {e!r}")
            FAILURES[path.stem] = load_reason(e)
            continue
        if plugin.id in found:
            log.warning(f"DRM plugin {path.name} repeats the id {plugin.id!r}, skipped")
            FAILURES[path.stem] = f"repeats the id {plugin.id!r}"
            continue
        found[plugin.id] = plugin
    return found


def dl_words(found: dict[str, DrmPlugin | DevicePlugin]) -> set[str]:
    """The words of the long dl options, with the flag words of the plugins in ``found``."""
    from unshackle.commands.dl import dl

    options = {opt for param in dl.cli.params for opt in (*param.opts, *param.secondary_opts)}
    return (
        {"help"}
        | {opt[2:] for opt in options if opt.startswith("--")}
        | {
            word
            for plugin in found.values()
            if isinstance(plugin, DrmPlugin) and plugin.dl_flag
            for word in flag_words(plugin.dl_flag)
        }
    )


def flag_words(dl_flag: str) -> set[str]:
    """The dl option words of a plugin flag: the flag, and the ``no-`` switch that turns its config default off."""
    return {dl_flag, f"no-{dl_flag}"}


def load_reason(error: BaseException) -> str:
    """The type and text of a load error on one line with no path separator, so no path can go to a remote client.

    The text ends before its first path; a text that starts with a path gives the part after the last separator.
    """
    parts = re.split(r"[\\/]", " ".join(str(error).split()))
    text = parts[0] if len(parts) == 1 else parts[0].rpartition(" ")[0] or parts[-1]
    return f"{type(error).__name__}: {text[:200]}".rstrip(" :")


def load_plugin(path: Path) -> DrmPlugin | DevicePlugin:
    """Import the plugin package of the zip file or folder ``path`` and return its ``PLUGIN``.

    The package imports as ``unshackle_drm_plugins.<stem>``, so it never shadows an installed package.
    """
    name = f"{PACKAGE}.{path.stem}"
    if not ID.fullmatch(path.stem):
        raise ValueError(f"Bad plugin name {path.stem!r}")
    if path.suffix == ".zip":
        loader = zipimport.zipimporter(str(path))
        spec = importlib.util.spec_from_loader(name, loader, origin=str(path), is_package=True)
        if spec is not None:
            spec.submodule_search_locations = [str(path / path.stem)]
    else:
        spec = importlib.util.spec_from_file_location(
            name, path / "__init__.py", submodule_search_locations=[str(path)]
        )
    if spec is None or spec.loader is None:
        raise ImportError(f"No package in {path.name}")
    sys.modules.setdefault(PACKAGE, types.ModuleType(PACKAGE))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        plugin = getattr(module, "PLUGIN", None)
        if not isinstance(plugin, (DrmPlugin, DevicePlugin)):
            raise TypeError(f"{path.name} sets no PLUGIN of type DrmPlugin or DevicePlugin")
        if plugin.id in BUILT_IN:
            raise ValueError(f"Bad DRM plugin id {plugin.id!r}")
    except BaseException:
        for loaded in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
            del sys.modules[loaded]
        raise
    return plugin


def bundle_platform() -> str | None:
    """The ``bin/`` folder of a plugin for this OS and CPU, or None when no plugin bundles a binary for it."""
    return BUNDLE_PLATFORMS.get((sys.platform, platform.machine().lower()))


@functools.cache
def bundled_tool(package: str, name: str) -> Path | None:
    """The binary ``name`` that the plugin package ``package`` holds for this machine, looked up once in a process.

    The member is ``bin/<platform>/<name>`` and ``binaries.json`` pins its SHA-256. A folder plugin runs it in place, a
    zip plugin extracts it to the cache folder, again when the cached copy differs. A binary that does not match its pin
    never runs: the result is None.
    """
    plat = bundle_platform()
    exe = f"{name}.exe" if plat and plat.startswith("windows") else name
    with BUNDLE_LOCK:
        try:
            root = resources.files(package)
            member = root / "bin" / str(plat) / exe
            if plat is None or not member.is_file():
                log.debug(f"No bundled {name} for {sys.platform} {platform.machine()}")
                return None
            pin: str = json.loads((root / "binaries.json").read_text(encoding="utf-8"))["platforms"][plat]["sha256"]
            data = member.read_bytes()
            if hashlib.sha256(data).hexdigest() != pin:
                log.warning(f"Bundled {name} {member} does not match its SHA-256, skipped")
                return None
            if isinstance(member, Path):
                path = member
            else:
                from unshackle.core.config import config

                path = config.directories.cache / package.rpartition(".")[2] / pin[:16] / exe
                if not (path.is_file() and path.read_bytes() == data):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    part = path.with_name(f"{exe}.{os.getpid()}.part")
                    part.write_bytes(data)
                    try:
                        part.replace(path)
                    except OSError:
                        # Windows refuses to replace a file that another process runs: use the copy that process wrote
                        part.unlink(missing_ok=True)
                        if not (path.is_file() and path.read_bytes() == data):
                            raise
            if not os.access(path, os.X_OK):
                path.chmod(path.stat().st_mode | 0o111)
        except (OSError, ValueError, KeyError) as e:
            log.debug(f"Cannot use the bundled {name}: {e!r}")
            return None
    return path


__all__ = (
    "DRM_TYPES",
    "DevicePlugin",
    "DrmPlugin",
    "bundle_platform",
    "bundled_tool",
    "claiming",
    "failures",
    "flagged",
    "get",
    "load_folder",
    "load_plugin",
    "plugins",
    "registry",
)
