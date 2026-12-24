from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import UUID

import click

from unshackle.core import plugins
from unshackle.core.drm.clearkey_ctr import ClearKeyCTR
from unshackle.core.plugins import DrmPlugin
from unshackle.core.remote_protocol import APIErrorCode, coded


class CustomDRM:
    """The DRM of a track whose system a plugin adds: plain data that can cross the wire and the export.

    It holds the plugin id, its label, KIDs, a display id, the content keys and the plugin's own JSON
    ``data``; never a callable or a path. A plugin id that no loaded plugin has stops the track, with the reason when
    that plugin failed to load. With no ``kids`` given, the plugin reads them from ``data``. ``vaulted`` is false when
    the KID only stands in for a key URI, so no vault looks up or stores its content key. ``PEER_KEYS`` is the
    built-in keys-only DRM that a remote client and an import get for a DRM that only the service licenses;
    ``drm_type`` keeps the DRM type it shows.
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
        vaulted: bool = True,
        drm_type: str | None = None,
    ) -> None:
        found = PEER_KEYS if plugin == PEER_KEYS.id else plugins.get(plugin)
        if found is None:
            reason = plugins.failures().get(str(plugin))
            line = (
                f"DRM plugin {plugin!r} failed to load: {reason}"
                if reason
                else f"No DRM plugin {plugin!r} is installed"
            )
            raise coded(click.ClickException(line), APIErrorCode.DRM_ERROR)
        self.plugin: DrmPlugin = found
        peer_type = drm_type if found is PEER_KEYS and drm_type in plugins.DRM_TYPES else None
        self.drm_type: str | None = found.drm_type or peer_type
        self.label: str = self.drm_type or label or found.label
        self.kids: list[UUID] = [kid if isinstance(kid, UUID) else UUID(hex=str(kid)) for kid in kids]
        self.display_id: str | None = display_id
        self.data: dict[str, Any] = data or {}
        self.content_keys: dict[UUID, str] = {}
        self.fragment_kids: set[UUID] = set()
        self.vaulted = vaulted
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

    def clear_cipher(self) -> ClearKeyCTR | None:
        """The core whole-file cipher equal to this DRM, with the content key it holds; None for a plugin without one."""
        return self.plugin.clear_cipher(self) if self.plugin.clear_cipher is not None else None

    @property
    def served_only(self) -> bool:
        """Whether only the peer that runs the service licenses this DRM, so another peer needs no plugin for it."""
        plugin = self.plugin
        return (
            plugin is not PEER_KEYS
            and plugin.licensing == "service"
            and (plugin.media == "cenc" or plugin.clear_cipher is not None)
        )

    def keys_only(self) -> CustomDRM | ClearKeyCTR:
        """This DRM as a peer that does not run the service gets it: a CENC DRM that the service licenses becomes a
        keys-only DRM with its KIDs, label and DRM type, and a DRM with a clear cipher becomes that cipher with no content key;
        any other stays as it is."""
        if (cipher := self.clear_cipher()) is not None:
            return ClearKeyCTR(None, cipher.iv, cipher.magic, cipher.skip)
        if not self.served_only:
            return self
        return CustomDRM(
            PEER_KEYS.id,
            kids=self.kids,
            label=self.label,
            display_id=self.display_id,
            vaulted=self.vaulted,
            drm_type=self.drm_type,
        )

    def wire_data(self) -> dict[str, Any]:
        """The part of ``data`` that the plugin lets a peer and an export carry."""
        return {name: self.data[name] for name in self.plugin.wire_data if name in self.data}

    def decrypt(self, path: Path) -> None:
        """Decrypt ``path`` with the plugin into a new file that then replaces it; a failure keeps ``path``."""
        if (cipher := self.clear_cipher()) is not None:
            cipher.decrypt(path)
            return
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
        assert self.plugin.decrypt is not None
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


def decrypt_with_keys(drm: CustomDRM, src: Path, dst: Path) -> None:
    """Decrypt the CENC file ``src`` into ``dst`` with the shared decrypter and the content keys of ``drm``."""
    from unshackle.core.drm import decrypters
    from unshackle.core.drm.cenc import drm_stub

    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)
    cenc = drm_stub("widevine", [kid.hex for kid in drm.kids or drm.content_keys])
    cenc.content_keys.update(drm.content_keys)
    cenc.fragment_kids.update(drm.fragment_kids)
    decrypters.decrypt_cenc(cenc, dst, drm.label)


def licensed_by_the_server(drm: CustomDRM, carry: Any) -> None:
    """A keys-only DRM gets its content keys from the peer that runs the service, never from a licence here."""
    raise coded(
        click.ClickException(f"Only the peer that runs the service licenses the {drm.label} DRM"),
        APIErrorCode.DRM_ERROR,
    )


PEER_KEYS = DrmPlugin(
    id="cenckeys",
    label="CENC",
    licensing="service",
    media="cenc",
    mode="track",
    decrypt=decrypt_with_keys,
    licence=licensed_by_the_server,
)


def not_over_remote(label: str, track_id: Any) -> click.ClickException:
    """The coded stop of a DRM that only the machine running the service licenses, over --remote or in an import."""
    return coded(
        click.ClickException(f"Cannot license the {label} DRM of track {track_id} over --remote or an import"),
        APIErrorCode.DRM_ERROR,
    )


def wrong_key(name: str, kid: UUID, track_id: Any) -> click.ClickException:
    """The coded stop of a track that the `name` content key of `kid` does not decrypt."""
    return coded(
        click.ClickException(f"The {name} content key of KID {kid.hex} does not decrypt track {track_id}"),
        APIErrorCode.DRM_ERROR,
    )


def custom_drm(track: Any) -> CustomDRM | None:
    """The plugin DRM of a track, with or without a content key."""
    return next((d for d in getattr(track, "drm", None) or [] if isinstance(d, CustomDRM)), None)


__all__ = ("PEER_KEYS", "CustomDRM", "custom_drm", "not_over_remote")
