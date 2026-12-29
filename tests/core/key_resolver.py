"""A ContentKeyResolver with stand-ins for the run it serves, for tests of content-key resolution."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import requests
from rich.table import Table

from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.drm import key_resolution
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.vault import Vault
from unshackle.core.vaults import Vaults

PARKED_PAGE = b"<!DOCTYPE html><html><body>This domain may be for sale.</body></html>"


def fake_response(
    status: int = 200, body: bytes = PARKED_PAGE, content_type: str = "text/html; charset=utf-8"
) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.headers["Content-Type"] = content_type
    r._content = body
    return r


class MemoryVault(Vault):
    """A key vault in memory that records each lookup in ``asked``, each push in ``pushes`` and ``added``, and each flag in ``told``."""

    def __init__(
        self, keys: dict[UUID, str] | None = None, local: bool = True, name: str = "memory", no_push: bool = False
    ) -> None:
        super().__init__(name, no_push)
        self.local = local
        self.keys: dict[UUID | str, str] = dict(keys or {})
        self.asked: list[UUID | str] = []
        self.pushes: list[dict[UUID | str, str]] = []
        self.added: dict[UUID | str, str] = {}
        self.told: list[tuple[UUID | str, str]] = []

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        self.asked.append(kid)
        return self.keys.get(kid)

    def get_keys(self, service: str) -> Iterator[tuple[str, str]]:
        return iter((str(kid), key) for kid, key in self.keys.items())

    def add_key(self, service: str, kid: UUID | str, key: str) -> bool:
        return bool(self.add_keys(service, {kid: key}))

    def add_keys(self, service: str, kid_keys: dict[UUID | str, str]) -> int:
        self.pushes.append(dict(kid_keys))
        self.added.update(kid_keys)
        self.keys.update(kid_keys)
        return len(kid_keys)

    def get_services(self) -> Iterator[str]:
        return iter(())

    def flag_bad_key(self, service: str, kid: UUID | str, key: str, source: str) -> None:
        self.told.append((kid, key))


class BrokenVault(MemoryVault):
    """A memory vault whose every lookup, push and flag raises ``error``, after it records a lookup or a push."""

    def __init__(self, error: Exception, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.error = error

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        self.asked.append(kid)
        raise self.error

    def add_keys(self, service: str, kid_keys: dict[UUID | str, str]) -> int:
        self.pushes.append(dict(kid_keys))
        raise self.error

    def flag_bad_key(self, service: str, kid: UUID | str, key: str, source: str) -> None:
        raise self.error


def vaults_of(*loaded: Vault, service: str = "TEST") -> Vaults:
    """A Vaults over ``loaded``, with no config."""
    vaults = Vaults(service)
    vaults.vaults = list(loaded)
    return vaults


def stand_in_service() -> SimpleNamespace:
    """A service whose licence functions return nothing."""
    return SimpleNamespace(
        get_widevine_license=lambda **_: None,
        get_playready_license=lambda **_: None,
        get_widevine_service_certificate=lambda **_: None,
        get_clearkey_license=lambda **_: None,
        fairplay_bridge=lambda: None,
        session=None,
    )


WIDEVINE = cdm_type_stub("widevine")


def resolver(
    vaults: Any = None,
    cdm: Any = WIDEVINE,
    cdm_for: Callable[..., Any] | None = None,
    tag: str = "TEST",
    **flags: Any,
) -> ContentKeyResolver:
    """A ContentKeyResolver over ``vaults`` (no vault by default) and a Widevine CDM, with an empty run key cache."""
    ContentKeyResolver.LICENSE_KEY_CACHE.clear()
    ContentKeyResolver.DRM_LOCKS.clear()
    cdms = SimpleNamespace(
        cdm=cdm,
        cdm_client=None,
        cdm_for=cdm_for or (lambda system, quality=None: cdm_type_stub(system)),
    )
    return ContentKeyResolver(vaults_of() if vaults is None else vaults, cdms, stand_in_service(), tag, **flags)


def decrypt_with_a_bad_vault_key(monkeypatch: pytest.MonkeyPatch, path: Path, kid: UUID, key: str) -> None:
    """Decrypt ``path`` with the wrong content key of the one vault that answers; raises the ValueError of the ledger."""
    monkeypatch.setattr(key_resolution.binaries, "FFMPEG", "ffmpeg")
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda *a, **k: False)
    path.write_bytes(b"cipher")
    vaults = vaults_of(MemoryVault({kid: key}, local=False))

    def licence(drm: Any, track_kid: UUID) -> None:
        drm.content_keys[kid] = vaults.get_key(kid)[0]

    drm: Any = SimpleNamespace(content_keys={}, decrypt=lambda path: None)
    licence(drm, kid)
    resolver(vaults).decrypt_verified(drm, path, licence, kid)


def install_batch(source: Any, title: Any) -> None:
    """Put the key batch of ``source`` for ``title`` on its tracks, as ``take_server_keys`` does first."""
    resolver().install_keys(source.batch_keys(title), title)


def key_table() -> Table:
    """A download table that holds the selected tracks row, as dl builds it."""
    table = Table.grid()
    table.add_row("")
    return table


class StandInCdm:
    """A Widevine CDM that cannot parse the service's stand-in licence, like pywidevine or decrypt-labs."""

    is_playready = False
    service_certificate_challenge = b"cert"

    def open(self) -> bytes:
        return b"sid"

    def close(self, session_id: bytes) -> None:
        pass

    def get_license_challenge(self, session_id: bytes, pssh: Any) -> bytes:
        return b"challenge"

    def parse_license(self, session_id: bytes, licence: Any) -> None:
        raise ValueError(f"not a licence: {licence!r}")

    def get_keys(self, session_id: bytes, type_: Any = None) -> list:
        return []
