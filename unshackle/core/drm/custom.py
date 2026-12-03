from __future__ import annotations

import contextlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import UUID

import click

from unshackle.core import plugins
from unshackle.core.plugins import DrmPlugin
from unshackle.core.remote_protocol import APIErrorCode, coded


class CustomDRM:
    """The DRM of a track whose system a plugin adds: plain data that can cross the wire and the export.

    It holds the plugin id, its label, KIDs, a display id, the content keys and the plugin's own JSON
    ``data``; never a callable or a path. A plugin id that no loaded plugin has stops the track. With no ``kids``
    given, the plugin reads them from ``data``.
    """

    class Exceptions:
        class CEKNotFound(click.ClickException):
            error_code = APIErrorCode.DRM_ERROR

        class EmptyLicense(click.ClickException):
            error_code = APIErrorCode.DRM_ERROR

    def __init__(
        self,
        plugin: str,
        *,
        kids: Iterable[UUID | str] = (),
        label: str | None = None,
        display_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        found = plugins.get(plugin)
        if found is None:
            raise coded(click.ClickException(f"No DRM plugin {plugin!r} is installed"), APIErrorCode.DRM_ERROR)
        self.plugin: DrmPlugin = found
        self.label: str = label or found.label
        self.kids: list[UUID] = [kid if isinstance(kid, UUID) else UUID(hex=str(kid)) for kid in kids]
        self.display_id: str | None = display_id
        self.data: dict[str, Any] = data or {}
        self.content_keys: dict[UUID, str] = {}
        if not self.kids and found.kids is not None:
            self.kids = list(found.kids(self))

    @property
    def plugin_id(self) -> str:
        return self.plugin.id

    @property
    def kid(self) -> UUID | None:
        """The first KID, which names the track's own content key."""
        return self.kids[0] if self.kids else None

    @property
    def key(self) -> str | None:
        """The content key of ``kid`` as hex."""
        return self.content_keys.get(self.kid) if self.kid else None

    def license(self, cdm: Any) -> None:
        """Fill ``kids`` and ``content_keys`` through the plugin's licence with ``cdm``, a device of the plugin."""
        if self.plugin.licence is None:
            raise coded(click.ClickException(f"The {self.label} plugin has no licence"), APIErrorCode.DRM_ERROR)
        self.plugin.licence(self, cdm)

    def wire_data(self) -> dict[str, Any]:
        """The part of ``data`` that the plugin lets a peer and an export carry."""
        return {name: self.data[name] for name in self.plugin.wire_data if name in self.data}

    def decrypt(self, path: Path) -> None:
        """Decrypt ``path`` with the plugin into a new file that then replaces it; a failure keeps ``path``."""
        if not path.exists():
            raise ValueError(f"Target file does not exist: {path}")
        output = path.with_name(f"{path.stem}.decrypted{path.suffix}")
        try:
            self.decrypt_to(path, output)
            output.replace(path)
        finally:
            with contextlib.suppress(OSError):
                output.unlink(missing_ok=True)

    def decrypt_to(self, path: Path, output: Path) -> None:
        """Decrypt ``path`` with the plugin into ``output``."""
        self.plugin.decrypt(self, path, output)
        if not output.is_file():
            raise ValueError(f"The {self.label} decrypter wrote no output for {path.name}")

    def finish(self, path: Path, track: Any) -> bool:
        """Run the plugin's fix of a merged file that the plugin decrypted per segment; False when it proves no content key."""
        return self.plugin.finish(self, path, track) if self.plugin.finish is not None else True

    def to_dict(self) -> dict[str, Any]:
        """This DRM in the export form; see ``wire.drm_to_dict``."""
        from unshackle.core.wire import drm_to_dict

        return drm_to_dict(self)


def custom_drm(track: Any) -> CustomDRM | None:
    """The plugin DRM of a track, with or without a content key."""
    return next((d for d in getattr(track, "drm", None) or [] if isinstance(d, CustomDRM)), None)


__all__ = ("CustomDRM", "custom_drm")
