"""Content-key resolution: how a track's content keys are found, checked and stored."""

from __future__ import annotations

import logging
import os
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

import click
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from unshackle.core import binaries, plugins
from unshackle.core.cdm.choice import SYSTEMS
from unshackle.core.cdm.detect import cdm_system, is_playready_cdm, plugin_device
from unshackle.core.console import console
from unshackle.core.constants import DOWNLOAD_CANCELLED, AnyTrack, DownloadCancelled
from unshackle.core.downloaders.requests import retries_exhausted
from unshackle.core.drm import (
    DRM_T,
    ClearKey,
    ClearKeyCENC,
    ClearKeyCTR,
    CustomDRM,
    PlayReady,
    Widevine,
    custom_drm,
    drm_type_name,
    drop_null_keys,
    is_null_key,
    plugin_licensed,
    real_kids,
    vaulted_drms,
    verify,
    whole_file_cipher,
)
from unshackle.core.drm.cenc import CencDrm, drm_stub
from unshackle.core.drm.custom import PEER_KEYS, not_over_remote, wrong_key
from unshackle.core.drm.decrypters import NoContentKey
from unshackle.core.manifests import HLS
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.title_source import (
    HeldKeys,
    KeyArrival,
    KeyBatch,
    TitleSource,
    carry_plugin_licence,
    service_licence,
)
from unshackle.core.titles import Title_T
from unshackle.core.tracks import Track, Video
from unshackle.core.tracks.track import DRM_PREFERENCE_TYPES
from unshackle.core.utilities import log_event
from unshackle.core.utils.redact import redact_secrets
from unshackle.core.utils.subprocess import ffmpeg_decodes
from unshackle.core.vaults import KeySource, Vaults, pair_text, source_label

if TYPE_CHECKING:
    from unshackle.core.remote_service import ServerVault
    from unshackle.core.title_source import ServerKeySource
    from unshackle.core.utilities import DebugLogger


RUN_AGAIN = "The content key from the vault did not decrypt the track; run again"
WINDOW_CHECKS = ThreadPoolExecutor(6, thread_name_prefix="window-check")
"""Runs the FFmpeg decodes of the windows of every key check of the run, so tracks that end together share it."""


def decode_checked(drm: Any) -> bool:
    """True for a DRM whose licence content keys get a decode check too: a bridged track or a plugin DRM a licence fills."""
    return bool(getattr(drm, "bridged", False)) or plugin_licensed(drm)


def no_cdm_source(tracks: list[AnyTrack], server_types: Any = None) -> str | None:
    """Where the server content keys of ``tracks`` come from when no CDM licenses them; None when a CDM licenses one
    of them or none is encrypted.

    An HLS track whose ``drm_preference`` names a plugin that claims EXT-X-KEY tags counts as that plugin, before
    those tags give it a DRM object. A plugin this client has not loaded (the server's) counts by the DRM type that
    ``server_types`` (the ``plugin_drm_types`` of the server's service entry) gives its id, else by its id. A
    whole-file cipher and a plugin that holds its content key give no label.
    """
    labels: set[str | None] = set()
    for track in tracks:
        preference = track._drm_preference if track.descriptor is Track.Descriptor.HLS else None
        if preference and preference not in DRM_PREFERENCE_TYPES:
            plugin = plugins.get(preference)
            if plugin is None or plugin.keyformats:
                served = server_types.get(preference) if isinstance(server_types, dict) else None
                unloaded = served if served in plugins.DRM_TYPES else preference
                labels.add((plugin.drm_type or plugin.label) if plugin else unloaded)
                continue
        for drm in track.drm or []:
            if not isinstance(drm, (ClearKeyCTR, CustomDRM)):
                return None
            labels.add(drm.label if plugin_licensed(drm) else None)
    if not labels:
        return None
    label = labels.pop() if len(labels) == 1 else None
    return f"server {label} licensing" if label else "keys from the server"


def truncate_pssh_for_display(pssh_string: str, drm_type: str) -> str:
    """Truncate PSSH string for display when not in debug mode."""
    if logging.root.level == logging.DEBUG or not pssh_string:
        return pssh_string

    max_width = max(console.width - len(drm_type) - 12, 3)
    if len(pssh_string) <= max_width:
        return pssh_string

    return pssh_string[: max_width - 3] + "..."


class CdmChooser(Protocol):
    """The CDM a run licenses with, which resolution can switch, the client kind that picked it, and a chooser for one
    DRM system."""

    cdm: Any

    @property
    def cdm_client(self) -> str | None: ...

    def cdm_for(self, system: str, quality: int | None = None) -> object | None: ...


class ContentKeyResolver:
    """Content-key resolution for one dl run.

    The order of key sources is: the keys a server key source gave, the keys this run already
    holds, the key vaults, then a licence from the CDM. The interface is ``take_server_keys``,
    ``licence_for``, ``decrypt_verified`` and ``wait_vault_writes``. The locks and LICENSE_KEY_CACHE are
    class-level, so every run in one process shares them; the ledger in ``Vaults`` does every vault write.
    """

    DRM_LOCKS: dict[str, Lock] = {}
    DRM_LOCKS_GUARD = Lock()
    LICENCE_LOCK = Lock()
    LICENSE_KEY_CACHE: dict[UUID, str] = {}
    ALL_DRM_LOCK = Lock()

    def __init__(
        self,
        vaults: Vaults,
        cdms: CdmChooser,
        service: TitleSource,
        tag: str,
        source: ServerKeySource | None = None,
        cdm_only: bool = False,
        vaults_only: bool = False,
        best_available: bool = False,
        export: Callable[[Title_T, AnyTrack, Any], None] | None = None,
        debug_logger: DebugLogger | None = None,
    ) -> None:
        self.log = logging.getLogger("download")
        self.vaults = vaults
        self.cdms = cdms
        self.service = service
        self.tag = tag
        self.source = source
        self.cdm_only = cdm_only
        self.vaults_only = vaults_only
        self.best_available = best_available
        self.export = export
        self.debug_logger = debug_logger
        self.all_drm_attempted: defaultdict[type, set[UUID]] = defaultdict(set)
        self.all_drm_warned: set[str] = set()
        self.key_origins: dict[tuple[UUID, str], str] = {}
        self.tried: set[tuple[UUID, str]] = set()
        """The vault pairs that no track tests on its first segments again in this run: a decode check passed them, or
        the first segments of a track could not judge them."""
        self.kid_locks: dict[UUID, Lock] = {}
        self.kid_locks_guard = Lock()
        self.first_windows: dict[tuple[int, UUID, str], tuple[AnyTrack, tuple[float, float]]] = {}
        """The first window of a (track, KID, content key) that the test on the first segments decoded, keyed by the
        identity of the track object, which the value keeps alive: two tracks can share an id."""

    @property
    def server_vault(self) -> ServerVault | None:
        """The server key source's vault, which gets the proven content keys over --remote."""
        return self.source.server_vault if self.source else None

    def licence_for(self, track: AnyTrack, title: Title_T, table: Table, all_drm: bool = False) -> partial:
        """The licence callback for ``track``: call it as ``fn(drm, track_kid=None)``.

        It gives the DRM its content keys and adds the key tree to ``table``. With ``all_drm`` it
        licenses each DRM system the track offers.
        """
        prepare = partial(self._prepare_drm, track=track, title=title, table=table, cdm_only=self.cdm_only)
        if all_drm:
            return partial(self._licence_all_drm, prepare, track, self.best_available, force=self.cdm_only)
        return prepare

    def decrypt_verified(
        self,
        drm: DRM_T,
        path: Path,
        licence: Callable | None = None,
        track_kid: UUID | None = None,
        decrypt: bool = True,
        track: AnyTrack | None = None,
        cipher_map: verify.KidMap | None = None,
        early: bool = False,
    ) -> None:
        """Decrypt the file, and when a vault supplied a content key, prove the output decodes.

        A poisoned vault returns the right KID with a wrong content key, and the decrypters
        accept it without complaint. A content key from a vault is therefore trusted, and only
        then copied to the other vaults, once FFmpeg can decode the result. Without FFmpeg
        neither happens. For a fragmented MP4, ``verify.kid_windows`` reads from the ciphertext
        which fragments each KID encrypts, and FFmpeg decodes windows inside each KID's
        fragments, so only a KID that fails is flagged. A complete map does not judge a KID it does
        not hold, so a clear file judges and copies no KID. A KID that is not in an incomplete map,
        and every KID of any other file, gets a start and end check of the whole file, and a
        failure there flags each of those KIDs. On failure the pair is flagged in the local
        vaults, the ciphertext is restored, and the licence runs again; ``Vaults`` tells the
        vault that served it. Every vault skips a flagged pair, so each pass burns at most one
        vault; when the vaults run out the CDM answers, and a CDM key is not checked, except that of a
        bridged FairPlay-only track or a track of a DRM plugin that a device or the service licenses: one that does not
        decode stops the track. A CDM
        that returns the flagged key clears the flag and stores the content key again, because
        then the decode check was wrong.

        With ``decrypt=False`` the downloader already decrypted the segments in place, and ``cipher_map`` maps the KIDs of
        its ciphertext. A failure flags the pair, licenses again and raises DownloadAgain, so the track downloads again
        with the new key; a licensed plugin track loses its output and stops.
        ``early`` tests the vault keys on the first segments (``prove_first``): it judges only the untested KIDs the file
        maps, one window each, and a pass copies no content key to another vault. The check after the download of that track then
        decodes only the other windows of a pair it passed, when its first window is the same one.
        A DRM that is not ``vaulted`` has a stand-in KID: its content key reaches no ledger entry and no vault, whatever the decode says.

        After a decrypt that passes, the ledger gets the proven KIDs of ``track``: each licence key, and each
        vault key the decode check passed. A bridged track gives only the licence keys that the decode check decoded.

        Before the decrypt, each KID the DRM names without a content key is licensed when the file
        uses it, or when the file cannot be mapped, because ``_prepare_drm`` licensed only for the track's KID. A KID
        that only a fragment names is licensed when the decrypt stops for it, and the decrypt starts over.
        """
        keys: Any = getattr(drm, "content_keys", None)
        if keys is None or (isinstance(drm, CustomDRM) and drm.plugin.clear_cipher is not None):
            if decrypt:
                drm.decrypt(path)
            return

        by_plugin = plugin_licensed(drm)
        key_checked = decode_checked(drm)

        def refuse(kid: UUID) -> None:
            """Delete the output and stop the track for the content key of ``kid``."""
            path.unlink(missing_ok=True)
            name = drm.label if isinstance(drm, CustomDRM) else "licence"
            raise wrong_key(name, kid, getattr(track, "id", path.name))

        def relicense(bad: dict[UUID, str], kids: dict[UUID, KeySource]) -> None:
            """Get a licence again for ``bad``. Over a server key source, a decode-checked track stops with ``refuse`` when
            no other source has a content key: the ledger gets the same bad pair again, or the server cannot license."""
            nonlocal keys
            try:
                keys = self._relicense(drm, keys, bad, kids, licence, track_kid)
            except (click.ClickException, ValueError) as e:
                if not (key_checked and self.source is not None):
                    raise
                self.log.debug(f"No other content key for {path.name}: {e!r}")
                refuse(min(bad))

        # a decrypted file holds the output of a wrong key of a KID it uses, which the stale pass below downloads again
        used = set() if decrypt else set(cipher_map.windows) if cipher_map else set(keys)
        if licence and (known_bad := [kid for kid in self._flagged(keys) if kid not in used]):
            relicense({kid: self._drop(keys, kid) for kid in known_bad}, {})

        named = [*(getattr(drm, "kids", None) or []), *getattr(drm, "fragment_kids", ())]
        unkeyed = [kid for kid in dict.fromkeys(named) if kid not in keys]
        mapped = bool(unkeyed and decrypt and licence)
        kid_map = verify.kid_windows(path) if mapped else None
        if mapped and licence:
            for kid in unkeyed:
                if kid_map is None or kid in kid_map.windows:
                    licence(drm, track_kid=kid)
            keys = getattr(drm, "content_keys", keys)

        def vault_kids() -> dict[UUID, KeySource]:
            """The KIDs whose key on the track came from a vault, with that vault."""
            found = {kid: self.vaults.source_of(kid, key) for kid, key in keys.items()}
            return {kid: source for kid, source in found.items() if source is not None}

        vaulted = getattr(drm, "vaulted", True)
        backup = path.with_name(path.name + ".enc")
        backup.unlink(missing_ok=True)  # a killed run leaves one behind; its bytes may not match
        checking = bool((vault_kids() or key_checked) and decrypt and binaries.FFMPEG)
        if checking:
            try:
                os.link(path, backup)
            except OSError as e:
                self.log.debug(f"Cannot keep the ciphertext for a decrypt retry: {e!r}")
        if not mapped:
            kid_map = verify.kid_windows(path) if checking else cipher_map
        windows = kid_map.windows if kid_map else {}
        video = kid_map.video if kid_map else None

        def proven_kids(passed: dict[UUID, KeySource], decoded: set[UUID]) -> dict[UUID, KeySource | None]:
            """The vault KIDs in ``passed`` with their vault, and the licence KIDs with None; a flagged pair never gets here.

            A bridged DRM's licence key counts only when its KID is in ``decoded``.
            """
            sourced = vault_kids()
            licence_kids = (kid for kid in keys if (kid in decoded if key_checked else kid not in sourced))
            return {**dict.fromkeys(licence_kids), **passed}

        def window_decodes(start: float, end: float) -> bool:
            return ffmpeg_decodes(path, start=start, seconds=end - start if end > start else 0.5, video=video)

        def at_origin(window: tuple[float, float]) -> tuple[float, float]:
            """The window in the decode time of the media, which a file that starts later does not share."""
            origin = kid_map.origin if kid_map else 0.0
            return round(window[0] + origin, 3), round(window[1] + origin, 3)

        def to_decode(kid: UUID) -> list[tuple[float, float]]:
            """The windows of ``kid`` to decode: the first in the test on the first segments, after it the others."""
            if early:
                return windows[kid][:1]
            tested = self.first_windows.get((id(track), kid, keys[kid]))
            skip = tested is not None and tested[1] == at_origin(windows[kid][0]) and len(windows[kid]) > 1
            return windows[kid][1:] if skip else windows[kid]

        def judged_kids(kids: dict[UUID, Any] | None = None) -> dict[UUID, Any]:
            """The vault KIDs, or ``kids``, this file can judge. A map whose KIDs all have keys skips the KIDs it lacks."""
            kids = vault_kids() if kids is None else kids
            if early:
                return {
                    kid: vault for kid, vault in kids.items() if kid in windows and (kid, keys[kid]) not in self.tried
                }
            if kid_map is not None and all(kid in keys for kid in windows):
                return {kid: vault for kid, vault in kids.items() if kid in windows}
            return kids

        def refuse_bad_licence_keys() -> set[UUID]:
            """Stop a bridged or licensed plugin track whose licence key does not decode; flag the pair.

            A multi-DRM licence server can issue a PlayReady or Widevine content key that is not the FairPlay one,
            and a plugin decrypter can report no error for a wrong key. Returns the KIDs that the check decoded.
            """
            if not (key_checked and binaries.FFMPEG and path.exists()):
                return set()
            sourced = vault_kids()
            licensed = judged_kids({kid: None for kid in real_kids(drm) if kid in keys and kid not in sourced})
            if bad := failed_kids(licensed):
                if vaulted:
                    for kid in bad:
                        self.vaults.flag_bad_key(kid, self._drop(keys, kid), licence=True)
                refuse(next(kid for kid in licensed if kid in bad))
            return set(licensed)

        def failed_kids(kids: dict[UUID, Any]) -> set[UUID]:
            """The vault KIDs whose content key did not decode.

            A KID in the KID map fails when one of its windows fails. The KIDs that are not in the
            map share the verdict of one start and end check of the whole file, taken only when
            every mapped KID passed: a wrong mapped key fails that check too and would flag them
            for noise that is not theirs. The retry judges them again with the replaced key.
            """
            checks = [
                (kid, WINDOW_CHECKS.submit(window_decodes, *window))
                for kid in kids
                if kid in windows
                for window in to_decode(kid)
            ]
            try:
                failed = {kid for kid, check in checks if not check.result()}
            except BaseException:
                for _, check in checks:
                    check.cancel()
                wait([check for _, check in checks])
                raise
            absent = {kid for kid in kids if kid not in windows}
            if absent and not failed and not ffmpeg_decodes(path, video=video):
                failed |= absent
            self.log.debug(
                f"Key check on {path.name}: {len(kids) - len(absent)} KID(s) by fragment window, "
                f"{len(absent)} by whole-file check, failed {sorted(k.hex for k in failed)}"
            )
            return failed

        def passes_left(done: int) -> bool:
            """One pass per source that can still answer: every loaded vault, the server's vaults as
            one source that walks them itself over --remote, and one for the CDM."""
            remote = 1 if self.source and self.source.key_arrival.needs_no_cdm else 0
            return done < len(self.vaults) + remote + 1

        try:
            done = 0
            while passes_left(done):
                done += 1
                if decrypt and kid_map and isinstance(drm, (CencDrm, ClearKeyCENC)):
                    drm.decrypt(path, kid_map.own)
                elif decrypt:
                    drm.decrypt(path)
                kids = judged_kids()
                stale = self._flagged(keys)
                failed: set[UUID] = set()
                if not stale:
                    checked = bool(kids and binaries.FFMPEG and path.exists())
                    failed = failed_kids(kids) if checked else set()
                    if not failed:
                        passed = kids if checked else {}
                        self.tried |= {(kid, keys[kid]) for kid in passed}
                        if early:
                            if track is not None and kid_map is not None and kid_map.exact:
                                self.first_windows |= {
                                    (id(track), kid, keys[kid]): (track, at_origin(windows[kid][0])) for kid in passed
                                }
                            return
                        decoded = refuse_bad_licence_keys()
                        if vaulted:
                            self.vaults.proven(keys, proven_kids(passed, decoded), track, self.server_vault)
                        return
                bad = {kid: self._drop(keys, kid) for kid in {*failed, *stale}}
                again = not decrypt and bool(licence) and not by_plugin
                retry = again or (backup.exists() and licence)
                for kid, key in bad.items():
                    if kid not in kids:
                        continue
                    bad_pair = f"{pair_text(kid, key)} from {source_label(kids[kid])} was bad"
                    if retry:
                        self.log.warning(f"{bad_pair}, trying other vaults")
                    else:
                        self.log.debug(bad_pair)
                    self.vaults.flag_bad_key(kid, key)
                if not retry:
                    if by_plugin:
                        refuse(min(bad))
                    raise ValueError(RUN_AGAIN)
                if again:
                    relicense(bad, kids)
                    if all(keys.get(kid) == key for kid, key in bad.items()):
                        continue
                    if bad.keys() - keys.keys():
                        raise ValueError(RUN_AGAIN)
                    path.unlink(missing_ok=True)
                    raise verify.DownloadAgain(
                        f"Another content key replaced {len(bad)} that did not decode {path.name}"
                    )
                if key_checked and not passes_left(done):
                    refuse(min(bad))
                path.unlink()
                os.link(backup, path)
                relicense(bad, kids)
            raise ValueError("No vault or CDM produced a content key that decrypts the track")
        except NoContentKey as e:
            if not licence or isinstance(drm, ClearKey):
                raise
            for kid in e.kids:
                drm.fragment_kids.add(kid)
                licence(drm, track_kid=kid)
            if not drm.content_keys.keys() >= set(e.kids):
                raise
            self.decrypt_verified(drm, path, licence, track_kid, track=track, early=early)
        finally:
            backup.unlink(missing_ok=True)

    def _flagged(self, keys: dict[UUID, str]) -> list[UUID]:
        """The KIDs of ``keys`` whose content key a track proved wrong in this run."""
        return [kid for kid, key in keys.items() if self.vaults.proved_wrong(kid, key)]

    def _drop(self, keys: dict[UUID, str], kid: UUID) -> str:
        """Remove the content key of ``kid`` from ``keys`` and from the run cache; the key."""
        key = keys.pop(kid)
        if self.LICENSE_KEY_CACHE.get(kid) == key:
            self.LICENSE_KEY_CACHE.pop(kid)
        return key

    def _relicense(
        self,
        drm: DRM_T,
        keys: dict[UUID, str],
        bad: dict[UUID, str],
        kids: dict[UUID, KeySource],
        licence: Callable | None,
        track_kid: UUID | None,
    ) -> dict[UUID, str]:
        """Licence again for each dropped KID, then let the ledger settle each dropped pair against the new key.

        _prepare_drm licenses only for a KID it is told to need, so without the second call a
        track that still holds other content keys would decrypt without the dropped one. A
        licence can replace the DRM's dict, so the keys are read from the DRM again afterwards; returns them.
        """
        if not licence:
            return keys
        licence(drm, track_kid=track_kid)
        for kid in sorted(bad):
            if kid != track_kid and kid not in getattr(drm, "content_keys", {}):
                licence(drm, track_kid=kid)
        keys = getattr(drm, "content_keys", keys)
        self.vaults.relicensed(bad, keys, kids)
        return keys

    def _replace_wrong(
        self, drm: DRM_T, keys: dict[UUID, str], licence: Callable | None, track_kid: UUID | None
    ) -> dict[UUID, str]:
        """Drop each content key that another track proved wrong in this run and license again for it; the keys."""
        known_bad = self._flagged(keys)
        if not (known_bad and licence):
            return keys
        return self._relicense(drm, keys, {kid: self._drop(keys, kid) for kid in known_bad}, {}, licence, track_kid)

    def prove_first(
        self,
        drm: DRM_T,
        stage: Callable[[], Path],
        licence: Callable | None = None,
        track_kid: UUID | None = None,
        track: AnyTrack | None = None,
        kids: set[UUID] | None = None,
    ) -> None:
        """Test the vault content keys of ``drm`` on the ciphertext file of the first segments, before the rest download.

        Only a vault pair of the KIDs the track names (``kids`` and ``track_kid``, else every KID of the DRM) with no
        verdict in this run is tested: ``stage`` downloads the file only then, and
        ``decrypt_verified`` flags a wrong pair, asks the next vault and then the CDM. The tracks that share a KID take
        turns, so the second one finds the verdict, or the replaced key in the run cache, and tests nothing.
        """
        keys = getattr(drm, "content_keys", None)
        if not keys or not binaries.FFMPEG or decode_checked(drm):
            return

        named = (kids | {track_kid}) - {None} if kids else set()

        def untested() -> list[UUID]:
            return sorted(
                kid
                for kid, key in getattr(drm, "content_keys", {}).items()
                if (not named or kid in named)
                and (
                    self.vaults.proved_wrong(kid, key)
                    or ((kid, key) not in self.tried and self.vaults.source_of(kid, key) is not None)
                )
            )

        with ExitStack() as turn:
            for kid in untested():
                with self.kid_locks_guard:
                    lock = self.kid_locks.setdefault(kid, Lock())
                turn.enter_context(lock)
            self._replace_wrong(drm, keys, licence, track_kid)
            if untested():
                self.decrypt_verified(drm, stage(), licence, track_kid, track=track, early=True)
                # a pair the first segments cannot judge waits for the end check, not for the test of each track
                held = getattr(drm, "content_keys", {})
                self.tried |= {(kid, held[kid]) for kid in untested() if not self.vaults.proved_wrong(kid, held[kid])}

    def wait_vault_writes(self) -> None:
        """Block until every queued vault write has run, then log the stored tally once."""
        self.vaults.wait_writes()

    def take_server_keys(self, title: Title_T) -> None:
        """Put the KeyBatch of the server key source on the tracks of ``title``, drop the null keys, then cache the rest.

        ``--cdm-only`` trusts a server vault key, but a DRM whose licence keys get a decode check keeps the server vault
        as its source, so a content key that fails the check goes back to the server and a new one replaces it.
        """
        source = self.source
        if source is None:
            return
        batch = source.batch_keys(title)
        self.install_keys(batch, title)
        imported = source.key_arrival is KeyArrival.EXPORT
        for track in title.tracks:
            entry = batch.tracks.get(str(track.id), HeldKeys())
            for drm in track.drm or []:
                drop_null_keys(drm)
                for kid, key in getattr(drm, "content_keys", {}).items():
                    if imported or entry.keys.get(kid) == key:
                        self.key_origins[(kid, key)] = self._server_origin(drm, kid in entry.vault_kids)
        server_vault = source.server_vault
        vault_keys = (
            set()
            if server_vault is None
            else {
                (kid, key)
                for entry in batch.tracks.values()
                for kid, key in entry.keys.items()
                if kid in entry.vault_kids
            }
        )
        if not self.cdm_only:
            self._prefer_vault_keys(server_vault, title, vault_keys)
        if server_vault is not None:
            for drm in (drm for track in title.tracks for drm in track.drm or []):
                if self.cdm_only and not decode_checked(drm):
                    continue
                for kid, key in getattr(drm, "content_keys", {}).items():
                    if (kid, key) in vault_keys:
                        self.vaults.supplied(kid, key, server_vault)
        self._cache_resolved_keys(title, vault_keys)

    def install_keys(self, batch: KeyBatch, title: Title_T) -> None:
        """Put the content keys of ``batch`` on the DRM of each track of ``title``.

        This is the one place that picks the DRM a server or export key goes on: the track's plugin DRM, its
        whole-file cipher, else a stub of the batch entry, a keys-only DRM for an entry of a plugin DRM type, or the
        track's own DRM when the entry keeps it. Each stand-in KID of the entry gets its own keys-only DRM that is not
        vaulted, with the IV of its licence in its data; a plugin DRM of the track stays for its other keys.
        """
        for track in title.tracks:
            track_id = str(track.id)
            entry = batch.tracks.get(track_id, HeldKeys())
            if (custom := custom_drm(track)) is not None:
                custom.content_keys.update({kid: key for kid, key in entry.keys.items() if kid not in entry.ivs})
                if not entry.ivs:
                    continue
            if (cipher := whole_file_cipher(track)) is not None:
                if entry.file_key is not None:
                    try:
                        cipher.take_key(entry.file_key)
                    except ValueError as e:
                        self.log.warning("Failed to resolve server CDM keys: %s", e)
                continue
            if not entry.keys and not entry.own_drm:
                if track_id in batch.unanswered:
                    from unshackle.core.api.progress import track_log_label

                    self.log.debug("Server CDM returned no content keys for track %s", track_log_label(track))
                continue
            if entry.ivs:
                track.drm = [custom] if custom is not None else []
                for kid, iv in entry.ivs.items():
                    stand_in = CustomDRM(
                        PEER_KEYS.id,
                        kids=[kid],
                        label=entry.system,
                        data={"iv": iv} if iv else None,
                        vaulted=False,
                        drm_type=entry.system,
                    )
                    stand_in.content_keys[kid] = entry.keys[kid]
                    track.drm.append(stand_in)
                self.log.debug(f"Track {track.id}: set DRM to {entry.system} with {len(entry.ivs)} stand-in key(s)")
                continue
            drm: Any
            if entry.own_drm and track.drm:
                drm = next(iter(track.drm))
            elif entry.system not in SYSTEMS:
                drm = CustomDRM(PEER_KEYS.id, kids=entry.kids, label=entry.system, drm_type=entry.system)
            elif entry.bridged:
                drm = HLS.bridge_stub(entry.system, list(entry.kids))
            else:
                drm = drm_stub(entry.system, [kid.hex for kid in entry.kids])
            drm.content_keys.update(entry.keys)
            track.drm = [drm]
            self.log.debug(f"Track {track.id}: set DRM to {drm_type_name(drm)} with {len(entry.keys)} key(s)")

    def _prefer_vault_keys(
        self, server_vault: ServerVault | None, title: Title_T, vault_keys: set[tuple[UUID, str]]
    ) -> None:
        """Let the client vaults answer before a content key the server batch licence returned.

        The client only learns the KIDs from the batch response, so the server has already
        answered. A vault key still goes first, so ``decrypt_verified`` proves it and flags a
        poisoned row; the server key waits as the next candidate. A server CDM key is trusted
        like a local CDM key: it goes to the run cache and the vaults, and a retry after a
        flagged vault key takes it before any vault. A server vault key is unproven, so
        ``Vaults`` holds it as an offer and it gets the same check when its turn comes. Only the KIDs
        the DRM names are looked up, each once, so sibling keys add no remote vault requests.
        The key tree names the client vault of a content key it holds, also when the server sent the same content key.
        """
        drms = [drm for track in title.tracks for drm in vaulted_drms(track)]

        def named_keys(drm: Any) -> dict[UUID, str]:
            content_keys = getattr(drm, "content_keys", {})
            named = set(real_kids(drm) or content_keys)
            return {kid: key for kid, key in content_keys.items() if kid in named}

        found = self.vaults.find_keys(kid for drm in drms for kid in named_keys(drm))
        for drm in drms:
            for kid, server_key in named_keys(drm).items():
                if kid not in found:
                    continue
                vault_key, vault = found[kid]
                self.key_origins[(kid, vault_key)] = self._vault_origin(vault)
                if vault_key == server_key:
                    continue
                drm.content_keys[kid] = vault_key
                if server_vault is not None and (kid, server_key) in vault_keys:
                    self.vaults.offer(kid, server_key, server_vault)
                elif kid not in self.LICENSE_KEY_CACHE:
                    self.LICENSE_KEY_CACHE[kid] = server_key
                    self.vaults.licensed({kid: server_key})

    def _cache_resolved_keys(self, title: Title_T, vault_keys: set[tuple[UUID, str]]) -> None:
        """Cache the keys a batch licence or an import put on the tracks.

        Both fill track.drm before any _prepare_drm call, so this is the only point where those
        keys can still reach the local vaults. A content key a local vault already holds is not pushed again.
        """
        resolved = {
            kid: key
            for track in title.tracks
            for drm in vaulted_drms(track)
            for kid, key in getattr(drm, "content_keys", {}).items()
            if kid not in self.LICENSE_KEY_CACHE
            and (kid, key) not in vault_keys
            and self.vaults.source_of(kid, key) is None
        }
        keys = {kid: key for kid, key in resolved.items() if not self.vaults.held_locally(kid, key)}
        if keys:
            self.LICENSE_KEY_CACHE.update(keys)
            self.vaults.licensed(keys)

    @classmethod
    def drm_lock(cls, drm: DRM_T) -> Lock:
        """Return the lock for one DRM's set of content keys.

        Tracks that share KIDs still take turns, so the second one finds the content keys in
        LICENSE_KEY_CACHE and skips the challenge. Tracks with different KIDs query the key vaults
        at the same time; their licences take turns under ``_take_licence_turn``.

        Callers take the lock after get_drm_for_cdm(), which folds a track's sibling PlayReady
        objects into the returned one, so the KID set is complete for that track's DRM list
        before the lock is chosen. This holds because every manifest parser gives the tracks
        that share a PlayReady object the same DRM list (ISM attaches one list to all tracks;
        DASH and HLS build a list per track). Two tracks that share one object but list
        different siblings would get different locks.
        """
        kids = getattr(drm, "kids", None) or []
        key = ",".join(sorted(getattr(k, "hex", str(k)) for k in kids)) or getattr(drm, "content_id", None)
        with cls.DRM_LOCKS_GUARD:
            return cls.DRM_LOCKS.setdefault(key or type(drm).__name__, Lock())

    def _take_licence_turn(
        self,
        turn: ExitStack,
        drm: ClearKeyCENC | Widevine | PlayReady | CustomDRM,
        kids: list[UUID],
        track: AnyTrack,
        track_kid: UUID | None,
        cek_tree: Tree | None,
    ) -> None:
        """Hold LICENCE_LOCK until ``turn`` closes, then take the content keys of ``kids`` an earlier licence cached.

        One licence can carry the keys of a DRM with other KIDs, so licences take turns. The caller
        holds its ``drm_lock`` first, so the vault lookups before this still run at the same time.
        """
        turn.enter_context(self.LICENCE_LOCK)
        if DOWNLOAD_CANCELLED.is_set():
            raise DownloadCancelled()
        for kid in kids:
            if kid not in drm.content_keys:
                self._take_cached_key(drm, kid, track, track_kid, cek_tree)

    def _take_cached_key(
        self,
        drm: ClearKeyCENC | Widevine | PlayReady | CustomDRM,
        kid: UUID,
        track: AnyTrack,
        track_kid: UUID | None,
        cek_tree: Tree | None,
    ) -> bool:
        """Give the DRM the content key LICENSE_KEY_CACHE holds for ``kid``, and return whether it held one."""
        key = self.LICENSE_KEY_CACHE.get(kid)
        if not key:
            return False
        drm.content_keys[kid] = key
        self.key_origins.setdefault((kid, key), "cache")
        if cek_tree is not None:
            self._add_key_label(cek_tree, kid, key, track_kid, "cache")
        log_event(
            "license_cache_hit",
            level="INFO",
            service=self.tag,
            context={"kid": kid.hex, "content_key": key, "track": str(track), "drm_type": drm_type_name(drm)},
        )
        return True

    def _take_vault_key(
        self,
        drm: ClearKeyCENC | Widevine | PlayReady | CustomDRM,
        kid: UUID,
        key: str,
        vault: KeySource,
        track: AnyTrack,
        track_kid: UUID | None,
        cek_tree: Tree | None,
    ) -> None:
        """Give the DRM the content key that ``vault`` holds for ``kid``, and cache it for the run."""
        drm.content_keys[kid] = key
        self.LICENSE_KEY_CACHE[kid] = key
        self.key_origins[(kid, key)] = self._vault_origin(vault)
        if cek_tree is not None:
            self._add_key_label(cek_tree, kid, key, track_kid)
        if self.debug_logger:
            self.debug_logger.log_vault_query(
                vault_name=str(vault),
                operation="get_key_success",
                service=self.tag,
                context={
                    "kid": kid.hex,
                    "content_key": key,
                    "track": str(track),
                    "from_cache": True,
                    "drm_type": drm_type_name(drm),
                },
            )

    @staticmethod
    def _with_track_kid(drm: Any, track_kid: UUID | None) -> list[UUID]:
        """Return the KIDs the DRM names, plus the track's own KID when the DRM leaves it out."""
        kids = list(getattr(drm, "kids", None) or [])
        if track_kid and track_kid not in kids:
            kids.append(track_kid)
        return kids

    def _take_known_keys(
        self,
        drm: ClearKeyCENC | Widevine | PlayReady | CustomDRM,
        kids: list[UUID],
        track: AnyTrack,
        track_kid: UUID | None,
        cek_tree: Tree | None,
        use_cache: bool = True,
        use_vaults: bool = True,
        stop_at_miss: bool = False,
    ) -> list[UUID]:
        """Give the DRM the content keys of ``kids`` the run cache or a key vault holds, and return the KIDs still missing.

        One lookup asks the vaults for every KID that the DRM and the run cache lack. ``stop_at_miss`` returns at the
        first miss, as that run fails anyway.
        """
        asked = [
            kid
            for kid in kids
            if use_vaults and kid not in drm.content_keys and not (use_cache and self.LICENSE_KEY_CACHE.get(kid))
        ]
        found = self.vaults.find_keys(asked)
        missing = []
        for kid in kids:
            if kid in drm.content_keys:
                if cek_tree is not None:
                    self._add_key_label(cek_tree, kid, drm.content_keys[kid], track_kid)
                continue
            if use_cache and self._take_cached_key(drm, kid, track, track_kid, cek_tree):
                continue
            if use_vaults and kid not in asked:
                found.update(self.vaults.find_keys([kid]))
            if kid in found:
                self._take_vault_key(drm, kid, *found[kid], track, track_kid, cek_tree)
            else:
                missing.append(kid)
                if stop_at_miss:
                    break
        return missing

    def _license_drm(
        self,
        drm: ClearKeyCENC | Widevine | PlayReady | CustomDRM,
        get_keys: Callable[[], None],
        track: AnyTrack,
        title: Title_T,
        track_kid: UUID | None,
        table: Table,
        cdm_only: bool,
        force: bool,
    ) -> None:
        """Give a Widevine, PlayReady, ClearKey or plugin DRM its content keys: run cache, then key vaults, then ``get_keys``.

        A held key for ``track_kid`` skips the licence, as the file is encrypted with that KID;
        ``decrypt_verified`` licenses any other KID the file turns out to use.
        ``force`` skips the run cache, so the licence runs again for each KID no vault answers.
        A licence can answer a KID with a blank or null key; a vault key for that KID wins.
        A licence that fails passes when the DRM holds the content key of ``track_kid``. With no ``track_kid`` any key
        passes a local run, and a run with a server key source needs the key of each KID, as a service can write them.
        Every content key of the licence goes to the vaults and to the server key source's vault at once; for a
        bridged DRM or a plugin DRM, the server key source's vault gets them only once ``decrypt_verified`` passes the track.
        A plugin DRM that is not ``vaulted`` skips the run cache and the vaults: its KID comes from an EXT-X-KEY URI.
        """
        pssh: str | None = None
        if isinstance(drm, ClearKeyCENC):
            name = "ClearKey"
        elif isinstance(drm, CustomDRM):
            name, pssh = drm.label, drm.display_id
        else:
            name = type(drm).__name__
            pssh = drm.pssh.dumps() if isinstance(drm, Widevine) else drm.pssh_b64 or ""
        if pssh is not None and self.debug_logger:
            self.debug_logger.log_drm_operation(
                drm_type=name,
                operation="prepare_drm",
                service=self.tag,
                context={
                    "track": str(track),
                    "title": str(title),
                    "pssh": pssh,
                    "kids": [k.hex for k in drm.kids],
                    "track_kid": track_kid.hex if track_kid else None,
                },
            )
        with self.drm_lock(drm), ExitStack() as licence_turn:
            label = [(f"({truncate_pssh_for_display(pssh, name)})", "text")] if pssh is not None else []
            cek_tree = Tree(Text.assemble((name, "cyan"), *label, overflow="fold"))
            pre_existing_tree = next(
                (x for x in table.columns[0].cells if isinstance(x, Tree) and x.label == cek_tree.label), None
            )
            if pre_existing_tree:
                cek_tree = pre_existing_tree

            def show_error(msg: str) -> None:
                cek_tree.add(f"[logging.level.error]{msg}")
                if not pre_existing_tree:
                    table.add_row(cek_tree)

            all_kids = self._with_track_kid(drm, track_kid)
            stop_at_miss = self.vaults_only and not cdm_only
            vaulted = getattr(drm, "vaulted", True)
            missing = self._take_known_keys(
                drm, all_kids, track, track_kid, cek_tree, not force, vaulted and not cdm_only, stop_at_miss
            )
            if missing and stop_at_miss:
                msg = f"No Vault has a Key for {missing[0].hex} and --vaults-only was used"
                log_event(
                    "vault_key_not_found",
                    level="ERROR",
                    service=self.tag,
                    message=msg,
                    context={"kid": missing[0].hex, "track": str(track), "drm_type": drm_type_name(drm)},
                )
                show_error(msg)
                raise drm.Exceptions.CEKNotFound(msg)

            need_license = bool(missing) and (force or not track_kid or track_kid not in drm.content_keys)
            if need_license:
                # force licenses again, so the turn takes no cached keys
                self._take_licence_turn(licence_turn, drm, [] if force else all_kids, track, track_kid, cek_tree)
                need_license = not all(kid in drm.content_keys for kid in all_kids)

            if need_license and not self.vaults_only:
                from_vaults = drm.content_keys.copy()
                log_event(
                    "get_license",
                    level="INFO",
                    service=self.tag,
                    message=f"Requesting {name} license from service",
                    context={
                        "track": str(track),
                        "drm_type": drm_type_name(drm),
                        "kids_needed": [k.hex for k in all_kids if k not in drm.content_keys],
                    },
                )
                try:
                    get_keys()
                except DownloadCancelled:
                    raise
                except Exception as e:
                    needed = [track_kid] if track_kid else [] if self.source is None else all_kids
                    if drm.content_keys and all(kid in drm.content_keys for kid in needed):
                        self.log.warning(
                            f"Licence failed, using the {len(drm.content_keys)} known key(s): {redact_secrets(str(e))}"
                        )
                    else:
                        if isinstance(e, click.ClickException):
                            msg = str(e)
                        else:
                            msg = f"{self.tag} {name} license failed: {type(e).__name__}: {redact_secrets(str(e))}"
                        if self.debug_logger:
                            self.debug_logger.log_error(
                                "get_license" if name == "Widevine" else f"get_license_{name.lower()}",
                                e,
                                service=self.tag,
                                context={
                                    "track": str(track),
                                    "exception_type": type(e).__name__,
                                    "drm_type": drm_type_name(drm),
                                },
                            )
                        self.log.debug(msg, exc_info=e)
                        show_error(msg)
                        if isinstance(e, click.ClickException) or retries_exhausted(e):
                            raise
                        named = (getattr(c, "error_code", None) for c in (e, e.__cause__))
                        code = next((c for c in named if isinstance(c, APIErrorCode)), APIErrorCode.DRM_ERROR)
                        raise coded(click.ClickException(msg), code) from e
                else:
                    log_event(
                        "license_keys_retrieved",
                        level="INFO",
                        service=self.tag,
                        context={
                            "track": str(track),
                            "drm_type": drm_type_name(drm),
                            "keys_count": len(drm.content_keys),
                            "kids": [k.hex for k in drm.content_keys.keys()],
                        },
                    )

                origin = self._licence_origin(drm)
                for kid, key in drm.content_keys.items():
                    if from_vaults.get(kid) != key:
                        self.key_origins[(kid, key)] = origin
                    self._add_key_label(cek_tree, kid, key, track_kid)
                drop_null_keys(drm)
                drm.content_keys.update(from_vaults)
                licensed = {k: v for k, v in drm.content_keys.items() if k not in from_vaults}
                if vaulted:
                    self.LICENSE_KEY_CACHE.update(drm.content_keys)
                    self.vaults.licensed(licensed, track, None if decode_checked(drm) else self.server_vault)

            if track_kid and track_kid not in drm.content_keys:
                msg = f"No Content Key for KID {track_kid.hex} was returned in the License"
                show_error(msg)
                raise drm.Exceptions.CEKNotFound(msg)

            if cek_tree.children and not pre_existing_tree:
                table.add_row()
                table.add_row(cek_tree)

    def _add_key_label(
        self, tree: Tree, kid: UUID, key: str, track_kid: UUID | None = None, origin: str | None = None
    ) -> None:
        """Add ``kid:key`` to a content key tree once, with ``*`` on the track's own KID and the origin of the content key.

        Without ``origin`` the line takes the origin recorded where the content key entered the run.
        """
        line = f"{kid.hex}:{f'[red]{key}[/]' if is_null_key(key) else key}"
        if any(line in str(x.label) for x in tree.children):
            return
        label = f"[text2]{line}"
        if kid == track_kid:
            label += "*"
        if origin := origin or self.key_origins.get((kid, key)):
            label += f" from {escape(origin)}"
        tree.add(label)

    def _vault_origin(self, vault: KeySource | None) -> str:
        """The name of a vault for the content key tree; the server's vaults are never named."""
        return "server vault" if vault is not None and vault is self.server_vault else str(vault)

    @staticmethod
    def _licence_origin(drm: Any) -> str:
        """Where a licence that this machine asked for got its content keys."""
        if isinstance(drm, ClearKeyCENC):
            return "licence server"
        return f"{drm.label} plugin" if isinstance(drm, CustomDRM) else "CDM"

    def _server_origin(self, drm: Any, from_vault: bool) -> str:
        """Where a content key that the server key source sent came from."""
        if self.source is not None and self.source.key_arrival is KeyArrival.EXPORT:
            return "import"
        if from_vault:
            return "server vault"
        return f"server {drm.label} plugin" if isinstance(drm, CustomDRM) else "server CDM"

    def _plugin_licence(self, drm: CustomDRM, track: AnyTrack, title: Title_T) -> None:
        """License a plugin DRM with this machine's device of its plugin, which loads only when no content-key source answered.

        The device is the one a service reads with no quality while it lists, as the plugin data can be bound to it.
        A plugin that licenses through the service gets a callable that carries its challenge to the service callback,
        which only a local service has.
        """
        if drm.plugin.licensing == "service":
            if self.source is not None:
                raise not_over_remote(drm.label, track.id)
            if not carry_plugin_licence(self.service, drm, title, track):
                raise coded(
                    click.ClickException(f"{self.tag} has no get_{drm.plugin_id}_license to license track {track.id}"),
                    APIErrorCode.DRM_ERROR,
                )
            return
        cdm = plugin_device(self.cdms.cdm_for, drm.plugin_id)
        if cdm is None:
            raise coded(
                click.ClickException(f"No {drm.label} device to license track {track.id}"), APIErrorCode.DRM_ERROR
            )
        drm.license(cdm)

    def _service_licence(self, drm_system: str | None = None, **kwargs: Any) -> Any:
        """Call the service's licence function, or its FairPlay bridge hook, for the track's DRM system (``service_licence``).

        _prepare_drm passes drm_system so the choice follows the track, not the loaded CDM:
        a track downloading at the same time can swap self.cdms.cdm.
        """
        if drm_system is None:
            drm_system = cdm_system(self.cdms.cdm) or "widevine"
        return service_licence(self.service, drm_system, **kwargs)

    def _licence_one_drm(self, prepare: Callable, drm: Widevine | PlayReady, track_kid: UUID | None) -> None:
        """Send one challenge for the KIDs of this DRM, also when the DRM or a vault has the content keys.

        This is the ``--cdm-only`` path. The challenge goes out the first time a run sees the KIDs
        for the DRM system.

        _prepare_drm asks the CDM only for a KID with no content key, so the content keys the DRM
        holds are removed for the call and put back after it.
        """
        kids = {*drm.kids, *([track_kid] if track_kid else [])}
        attempted = self.all_drm_attempted[type(drm)]
        if kids <= attempted:
            prepare(drm, track_kid=track_kid)
            return
        with self.drm_lock(drm):
            held = dict(drm.content_keys)
            drm.content_keys.clear()
        try:
            prepare(drm, track_kid=track_kid, cdm_only=True, force=True)
        finally:
            attempted |= kids
            with self.drm_lock(drm):
                for held_kid, key in held.items():
                    drm.content_keys.setdefault(held_kid, key)

    def _licence_all_drm(
        self,
        prepare: Callable,
        track: AnyTrack,
        tolerate: bool,
        drm: DRM_T,
        track_kid: UUID | None = None,
        force: bool = False,
    ) -> None:
        """License the track with each DRM system it offers, not only the one the downloader selected.

        A DRM system sends a challenge only for a KID that no vault and no earlier track gave a
        content key for. With ``force``, each DRM system sends one challenge for a set of KIDs in
        a run. A DRM system that fails stops the title. With ``tolerate`` it is a warning, if the
        other DRM system gave the content key of the track.
        """
        if not isinstance(drm, (Widevine, PlayReady)):
            prepare(drm, track_kid=track_kid)
            return

        other_type = PlayReady if type(drm) is Widevine else Widevine
        others = [d for d in track.drm or [] if isinstance(d, (Widevine, PlayReady)) and type(d) is other_type]
        if other_type is PlayReady and len(others) > 1:
            playready = [d for d in others if isinstance(d, PlayReady)]
            playready[0].absorb(*playready[1:])
        if not others and other_type.__name__ not in self.all_drm_warned:
            self.all_drm_warned.add(other_type.__name__)
            self.log.warning(
                f"Track {track} has no {other_type.__name__} DRM, licensing with {type(drm).__name__} only"
            )

        targets = [drm, *others[:1]]
        error: Exception | None = None
        with self.ALL_DRM_LOCK:
            loaded_cdm = self.cdms.cdm
            try:
                for target in targets:
                    kid = track_kid if target is drm or track_kid in target.kids else None
                    try:
                        if force:
                            self._licence_one_drm(prepare, target, kid)
                        else:
                            prepare(target, track_kid=kid)
                    except DownloadCancelled:
                        raise
                    except Exception as e:
                        if not tolerate:
                            raise
                        self.log.warning(f"{type(target).__name__} licence failed for {track}: {e}")
                        error = error or e

                keys = {kid: key for target in targets for kid, key in target.content_keys.items()}
                for target in targets:
                    with self.drm_lock(target):
                        for kid, key in keys.items():
                            target.content_keys.setdefault(kid, key)
            finally:
                self.cdms.cdm = loaded_cdm

        track_keys = getattr(drm, "content_keys", {})
        if error and (not track_keys or (track_kid and track_kid not in track_keys)):
            raise error

    def _prepare_drm(
        self,
        drm: ClearKeyCENC | Widevine | PlayReady | CustomDRM,
        track: AnyTrack,
        title: Title_T,
        table: Table,
        track_kid: UUID | None = None,
        cdm_only: bool = False,
        force: bool = False,
    ) -> None:
        """
        Prepare the DRM by getting decryption data like KIDs, Keys, and such.
        The DRM object should be ready for decryption once this function ends. A plugin DRM with a clear cipher
        licenses as a whole-file cipher does: once, with no KID, vault or key tree line.
        ``force`` skips the content keys of earlier tracks in this run. The CDM then licenses
        again for each KID the DRM holds no content key for.
        """
        if isinstance(drm, ClearKeyCTR):
            if drm.key is None:
                with self.LICENCE_LOCK:
                    if DOWNLOAD_CANCELLED.is_set():
                        raise DownloadCancelled()
                    if self.source is None:
                        drm.content_key()
                    else:
                        drm.take_key(self.source.license_file(track))
            if self.export:
                self.export(title, track, drm)
            return
        if isinstance(drm, CustomDRM) and (cipher := drm.clear_cipher()) is not None:
            if cipher.key is None:
                with self.LICENCE_LOCK:
                    if DOWNLOAD_CANCELLED.is_set():
                        raise DownloadCancelled()
                    if (cipher := drm.clear_cipher() or cipher).key is None:
                        self._plugin_licence(drm, track, title)
                        cipher = drm.clear_cipher() or cipher
                if cipher.key is None:
                    raise drm.Exceptions.EmptyLicense(
                        f"The {drm.label} licence gave no content key for track {track.id}"
                    )
            if self.export:
                self.export(title, track, drm)
            return
        if not drm:
            return
        remote = self.source
        server_cdm = bool(remote and remote.key_arrival.needs_no_cdm) and getattr(drm, "vaulted", True)
        licensed_locally = bool(remote and remote.licenses_locally(track))

        if server_cdm and not licensed_locally:
            assert remote is not None
            with self.drm_lock(drm), ExitStack() as licence_turn:
                vault_kids = self._with_track_kid(drm, track_kid)
                self._take_known_keys(drm, vault_kids, track, track_kid, None, use_vaults=not cdm_only)

                def missing_track_key() -> bool:
                    return not drm.content_keys or bool(track_kid and track_kid not in drm.content_keys)

                if missing_track_key():
                    self._take_licence_turn(licence_turn, drm, vault_kids, track, track_kid, None)
                known_keys = set(drm.content_keys)

                answer = HeldKeys()
                if missing_track_key():
                    server_keys = remote.license_track(track, drm, track_kid)
                    if server_keys is None:
                        licensed_locally = True
                    else:
                        answer = server_keys
                        drm.content_keys.update(answer.keys)
                        for kid, key in answer.keys.items():
                            self.key_origins[(kid, key)] = self._server_origin(drm, kid in answer.vault_kids)
                drop_null_keys(drm)

                server_vault = remote.server_vault
                new_keys = {}
                for kid, key in drm.content_keys.items():
                    if (
                        server_vault is not None
                        and (not cdm_only or decode_checked(drm))
                        and kid in answer.vault_kids
                        and answer.keys[kid] == key
                    ):
                        self.vaults.supplied(kid, key, server_vault)
                    elif kid not in known_keys:
                        new_keys[kid] = key
                if new_keys:
                    self.LICENSE_KEY_CACHE.update(new_keys)
                    self.vaults.licensed(new_keys)

        if server_cdm and not licensed_locally:
            assert remote is not None
            server_drm_type = remote.server_cdm_type
            drm_name = (
                drm.label
                if isinstance(drm, CustomDRM)
                else {"widevine": "Widevine", "playready": "PlayReady"}.get(server_drm_type, drm.__class__.__name__)
            )
            if not drm.content_keys:
                raise coded(
                    click.ClickException(f"The server sent no {drm_name} content key for track {track.id}"),
                    APIErrorCode.DRM_ERROR,
                )
            if track_kid and track_kid not in drm.content_keys:
                msg = f"No Content Key for KID {track_kid.hex} was returned by the server CDM"
                if isinstance(drm, PlayReady):
                    raise PlayReady.Exceptions.CEKNotFound(msg)
                raise Widevine.Exceptions.CEKNotFound(msg)
            log_event(
                "drm_content_keys",
                level="INFO",
                message=f"Got {len(drm.content_keys)} {drm_name} content key(s) from the {remote.key_arrival.value}",
                service=self.tag,
                drm_type=drm_name,
                key_count=len(drm.content_keys),
                keys=[{"kid": k.hex, "key": v} for k, v in drm.content_keys.items()],
                remote=True,
            )
            with self.drm_lock(drm):
                pssh_str = ""
                expected_class = "PlayReady" if server_drm_type == "playready" else "Widevine"
                matching_drm = next(
                    (d for d in (track.drm or []) if d.__class__.__name__ == expected_class),
                    drm,
                )
                if hasattr(matching_drm, "pssh") and matching_drm.pssh:
                    if hasattr(matching_drm.pssh, "dumps"):
                        pssh_str = truncate_pssh_for_display(matching_drm.pssh.dumps(), drm_name)
                    elif hasattr(matching_drm, "data") and matching_drm.data.get("pssh_b64"):
                        pssh_str = truncate_pssh_for_display(matching_drm.data["pssh_b64"], drm_name)
                if pssh_str:
                    cek_tree = Tree(Text.assemble((drm_name, "cyan"), (f"({pssh_str})", "text"), overflow="fold"))
                else:
                    cek_tree = Tree(Text.assemble((drm_name, "cyan"), overflow="fold"))
                shown = next(
                    (x for x in table.columns[0].cells if isinstance(x, Tree) and x.label == cek_tree.label), None
                )
                cek_tree = shown or cek_tree
                all_kids = self._with_track_kid(drm, track_kid)
                for kid in all_kids:
                    if kid in drm.content_keys:
                        self._add_key_label(cek_tree, kid, drm.content_keys[kid], track_kid)
                for kid, key in drm.content_keys.items():
                    if kid not in all_kids:
                        self._add_key_label(cek_tree, kid, key)
                if shown is None:
                    table.add_row(cek_tree)
            if self.export:
                self.export(title, track, drm)
            return

        track_quality = None
        if isinstance(track, Video) and track.height:
            track_quality = track.height
        elif title is not None:
            track_quality = max((v.height for v in title.tracks.videos if v.height), default=None)

        track_cdm = self.cdms.cdm
        if licensed_locally:
            assert remote is not None
            track_cdm = remote.local_cdm
            local_drm = track.get_drm_for_cdm(track_cdm)
            if isinstance(local_drm, (Widevine, PlayReady)) and isinstance(local_drm, PlayReady) != is_playready_cdm(
                track_cdm
            ):
                track_cdm = self.cdms.cdm_for(
                    "playready" if isinstance(local_drm, PlayReady) else "widevine", track_quality
                )
            if local_drm is not None and local_drm is not drm:
                assert not isinstance(local_drm, ClearKey)
                # a mid-download handover leaves drm on the server's DRM system, and the caller decrypts with it
                self._prepare_drm(local_drm, track, title, table, track_kid, cdm_only)
                with self.drm_lock(drm):
                    drm.content_keys.update(local_drm.content_keys)
                return

        drm_system = "playready" if isinstance(drm, PlayReady) else "widevine"
        licence = partial(self._service_licence, title=title, track=track, drm_system=drm_system)

        if not server_cdm and isinstance(drm, (Widevine, PlayReady)):
            if cdm_system(self.cdms.cdm) != drm_system:
                name, other = ("PlayReady", "Widevine") if drm_system == "playready" else ("Widevine", "PlayReady")
                system_cdm = self.cdms.cdm_for(drm_system, track_quality)
                if cdm_system(system_cdm) == drm_system:
                    self.log.info(f"Switching to the {name} CDM")
                    self.cdms.cdm = system_cdm
                    track_cdm = system_cdm
                elif self.cdms.cdm is None:
                    kind = f" client {client}" if (client := self.cdms.cdm_client) else ""
                    raise click.ClickException(f"No CDM configured for {self.tag}{kind} and no default CDM")
                else:
                    raise ValueError(f"Title needs a {name} CDM but {self.tag} is configured with {other}.")

        if isinstance(drm, (Widevine, PlayReady, ClearKeyCENC, CustomDRM)):
            if isinstance(drm, ClearKeyCENC):
                clearkey_licence = partial(self.service.get_clearkey_license, title=title, track=track)
                get_keys = partial(drm.get_content_keys, licence=clearkey_licence, session=self.service.session)
            elif isinstance(drm, CustomDRM):
                if not drm.kids:
                    raise coded(
                        click.ClickException(f"The {drm.label} DRM of track {track.id} names no KID"),
                        APIErrorCode.DRM_ERROR,
                    )
                get_keys = partial(self._plugin_licence, drm, track, title)
                track_kid = track_kid or drm.kid
            else:
                certificate = partial(self.service.get_widevine_service_certificate, title=title, track=track)
                get_keys = partial(drm.get_content_keys, cdm=track_cdm, licence=licence, certificate=certificate)
            self._license_drm(drm, get_keys, track, title, track_kid, table, cdm_only, force)
            if self.export:
                self.export(title, track, drm)
