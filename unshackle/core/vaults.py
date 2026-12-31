from __future__ import annotations

import inspect
import logging
import time
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from functools import partial
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, Any, Protocol, cast
from uuid import UUID

from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.utilities import get_debug_logger, import_module_by_path
from unshackle.core.vault import UNREACHABLE, RateLimited, Refused, Vault, brief, is_null_key

if TYPE_CHECKING:
    from unshackle.core.constants import AnyTrack
    from unshackle.core.remote_service import ServerVault

log = logging.getLogger(__name__)
load_log = logging.getLogger(f"{__name__}.load")
download_log = logging.getLogger("download")

VAULTS = sorted(
    (path for path in config.directories.vaults.glob("*.py") if path.stem.lower() != "__init__"), key=lambda x: x.stem
)

MODULES = {path.stem: getattr(import_module_by_path(path), path.stem) for path in VAULTS}


def pair_text(kid: UUID | str, key: str) -> str:
    """The ``KID:KEY`` form of a pair for a log line or an error: ``mask_content_keys`` hides a content key only after its KID."""
    return f"{kid}:{key}".replace("-", "")


class KeySource(Protocol):
    """Where a content key came from: a loaded vault, or the server's vaults over --remote."""

    name: str
    local: bool
    report_now: bool

    def flag_bad_key(self, service: str, kid: UUID | str, key: str, source: str) -> None: ...


def source_label(source: KeySource) -> str:
    """The name of the source of a content key in a log line or an error: its ``label`` when it has one, else its ``name``."""
    return getattr(source, "label", source.name)


class Vaults:
    """The key vaults of a run, and its key ledger: where each content key in use came from, and what follows.

    A source gives a content key (``get_key``, ``supplied``, ``offer``). A decode proves it (``proven``) or
    proves it wrong (``flag_bad_key``), a licence returns keys (``licensed``) or a key for a dropped pair
    (``relicensed``). The ledger decides which vault hears of each, and writes in order on one class-level vault
    writer thread; ``wait_writes`` waits for them.
    """

    WRITER = ThreadPoolExecutor(1, thread_name_prefix="vault-writer")
    LOOKUPS = 8
    """The lookups at one time to one remote vault that takes one KID per request."""

    def __init__(self, service: str | None = None) -> None:
        self.service = service or ""
        self._vaults: list[Vault] = []
        self.loaded = Event()
        self.loaded.set()
        self.setup_over = False
        """Set when the dl set-up output ends; a load that ends later holds its Loaded line in ``held``."""
        self.held: str | None = None
        """The Loaded line of a late load, which the first reader after the load logs."""
        self.sources: dict[UUID | str, tuple[str, KeySource]] = {}
        self.flagged: set[tuple[UUID | str, str]] = set()
        self.candidates: dict[UUID | str, list[tuple[str, KeySource]]] = {}
        self.missed: dict[UUID | str, bool] = {}
        """The KIDs that no remote vault holds, as each one answered; False for a KID pushed in this run."""
        self.warned: set[tuple[str, UUID | str, str]] = set()
        self.failed: set[tuple[str, str]] = set()
        self.unreachable: set[Vault] = set()
        self.turns: dict[Vault, Lock] = {}
        """The lock of each remote vault that was still rate limited, held for one lookup."""
        self.unreported: dict[tuple[UUID | str, str], KeySource] = {}
        self.tally: tuple[set[UUID], int] | None = None
        self.lock = Lock()

    def wait_loaded(self, cancellable: bool = False) -> None:
        """Block until a background load has ended, or with ``cancellable`` raise DownloadCancelled on a cancel.

        The first caller after a late load logs its held Loaded line. A menu that reads the terminal in raw mode
        calls it first, because the log line of the load breaks its screen. The wait has a timeout because Windows
        holds Ctrl+C back during a wait with none.
        """
        while not self.loaded.wait(0.5):
            if cancellable and DOWNLOAD_CANCELLED.is_set():
                raise DownloadCancelled()
        if self.held is None:
            return
        with self.lock:
            line, self.held = self.held, None
        if line:
            load_log.info(line)

    @property
    def vaults(self) -> list[Vault]:
        """The vaults in config order, once a background load has ended."""
        self.wait_loaded()
        return self._vaults

    @vaults.setter
    def vaults(self, vaults: list[Vault]) -> None:
        self._vaults = vaults

    def __iter__(self) -> Iterator[Vault]:
        return iter(self.vaults)

    def __len__(self) -> int:
        return len(self.vaults)

    def settle(self, loads: Iterable[tuple[str, Vault | BaseException]]) -> dict[str, BaseException]:
        """Take the loaded vaults of ``loads``, and return the ones that failed by name with their error."""
        failed: dict[str, BaseException] = {}
        for name, load in loads:
            if isinstance(load, BaseException):
                failed[name] = load
            else:
                self._vaults.append(load)
        return failed

    def get_key(self, kid: UUID | str) -> tuple[str | None, KeySource | None]:
        """The content key of one KID and its source, or None for both, as ``find_keys`` finds it."""
        return self.find_keys([kid]).get(kid, (None, None))

    def find_keys(self, kids: Iterable[UUID | str]) -> dict[UUID | str, tuple[str, KeySource]]:
        """The content key and source of each of ``kids`` that a vault holds.

        Local vaults go first, then a remote answer kept from an earlier call, then all remote vaults at the same time,
        where the first content key of a KID wins. A KID that every remote vault answered with no content key is not
        sent again in this run. A cancel ends the wait for a background load.
        """
        kids = list(dict.fromkeys(kids))
        if not kids:
            return {}
        self.wait_loaded(cancellable=True)
        found = {kid: held for kid in kids if (held := self._at_hand(kid))}
        with self.lock:
            ask = [kid for kid in kids if kid not in found and not self.missed.get(kid)]
        remote = [v for v in self._live() if not v.local]
        if not ask or not remote:
            return found
        no_key: Counter[UUID | str] = Counter()
        pools = {vault: ThreadPoolExecutor(self.LOOKUPS) for vault in remote}
        try:
            futures = {
                pool.submit(self._query_remote, vault, part, found): vault
                for vault, pool in pools.items()
                for part in ([ask] if vault.batch_lookup else [[kid] for kid in ask])
            }
            for future in as_completed(futures):
                for kid, key in future.result().items():
                    if key is None:
                        no_key[kid] += 1
                    elif kid not in found:
                        found[kid] = self.supplied(kid, key, futures[future])
                if found.keys() >= set(ask):
                    break
        finally:
            # a slow vault must not hold up a content key another vault already returned; the
            # ones already running still finish and land in candidates
            for pool in pools.values():
                pool.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            for kid, answers in no_key.items():
                if answers == len(remote):
                    self.missed.setdefault(kid, True)
        return found

    def _at_hand(self, kid: UUID | str) -> tuple[str, KeySource] | None:
        """The content key of ``kid`` and its source without a request: from a local vault, else a kept answer."""
        for vault in self.vaults:
            if vault.local and (key := self._query_vault(vault, [kid]).get(kid)):
                return self.supplied(kid, key, vault)
        with self.lock:
            candidates = list(self.candidates.get(kid, []))
        for key, source in candidates:
            if not self.is_flagged(kid, key):
                return self.supplied(kid, key, source)
        return None

    def _query_remote(
        self, vault: Vault, kids: list[UUID | str], found: dict[UUID | str, Any]
    ) -> dict[UUID | str, str | None]:
        """Ask one remote vault that is still in use, and keep each content key it gives for a later retry.

        A vault that is still rate limited takes one lookup at a time from then on, and the run skips it only when it
        refuses such a lookup too. A lookup that has not started when ``found`` holds each of its KIDs does not run.
        """

        def needed() -> bool:
            return vault not in self.unreachable and not found.keys() >= set(kids)

        answers: dict[UUID | str, str | None] = {}
        turn = self.turns.get(vault)
        if turn is None and needed():
            try:
                answers = self._query_vault(vault, kids, alone=False)
            except RateLimited:
                with self.lock:
                    turn = self.turns.setdefault(vault, Lock())
        if turn is not None:
            with turn:
                if needed() and not DOWNLOAD_CANCELLED.is_set():
                    answers = self._query_vault(vault, kids)
        for kid, key in answers.items():
            if key:
                self.offer(kid, key, vault)
        return answers

    def offer(self, kid: UUID | str, key: str, source: KeySource) -> None:
        """Keep a content key ``source`` offered for ``kid``; ``get_key`` gives it after the local vaults miss."""
        with self.lock:
            offered = self.candidates.setdefault(kid, [])
            if (key, source) not in offered:
                offered.append((key, source))

    def supplied(self, kid: UUID | str, key: str, source: KeySource) -> tuple[str, KeySource]:
        """Record that the content key in use for ``kid`` came from ``source``, which a failed decode then tells."""
        with self.lock:
            self.sources[kid] = (key, source)
        return key, source

    def source_of(self, kid: UUID | str, key: str) -> KeySource | None:
        """The source that supplied ``key`` for ``kid``, or None when no vault or server vault did."""
        with self.lock:
            source = self.sources.get(kid)
        return source[1] if source and source[0] == key else None

    def proved_wrong(self, kid: UUID | str, key: str) -> bool:
        """True when a decode in this run proved the pair wrong and no licence has confirmed it since."""
        with self.lock:
            return (kid, key) in self.flagged

    def is_flagged(self, kid: UUID | str, key: str) -> bool:
        """True when a local vault has flagged the KID:KEY as wrong."""
        return any(v.is_bad_key(kid, key) for v in self.vaults if v.local)

    def _query_vault(self, vault: Vault, kids: list[UUID | str], alone: bool = True) -> dict[UUID | str, str | None]:
        """Ask one vault for content keys: each KID it answered, with None for no content key.

        A failure logs a warning and answers no KID, but a refused query counts as no content key. A flagged pair
        answers none, so no vault can serve one again and its KID does not count as a miss. A lookup that does not
        run ``alone`` raises RateLimited.
        """
        dl = get_debug_logger()
        start = time.monotonic()
        try:
            keys = vault.find_keys(kids, self.service)
        except (PermissionError, NotImplementedError):
            return {}
        except Exception as e:
            if isinstance(e, RateLimited) and not alone:
                raise
            self.warn_failure(vault, "get key from", e)
            self.mark_unreachable(vault, e)
            if dl:
                for kid in kids:
                    dl.log_vault_query(
                        vault.name,
                        "get_key",
                        kid=str(kid),
                        reachable=False,
                        error=e,
                        duration_ms=round((time.monotonic() - start) * 1000, 1),
                    )
            return dict.fromkeys(kids) if isinstance(e, Refused) else {}
        duration = round((time.monotonic() - start) * 1000, 1)
        answers: dict[UUID | str, str | None] = {}
        for kid in kids:
            key = keys.get(kid)
            if is_null_key(key):
                answers[kid] = None
            elif key and not self.is_flagged(kid, key):
                answers[kid] = key
            elif key and self.first((vault.name, kid, key), self.warned):
                log.warning(f"{pair_text(kid, key)} from {vault.name} is flagged bad, skipping")
            if dl:
                dl.log_vault_query(
                    vault.name,
                    "get_key",
                    kid=str(kid),
                    key_found=bool(answers.get(kid)),
                    reachable=True,
                    duration_ms=duration,
                )
        return answers

    def flag_bad_key(self, kid: UUID | str, key: str, licence: bool = False) -> None:
        """Flag a KID:KEY in every local vault. A failed decode is no proof, so the remote vault that
        served it hears of it from ``proven``, once another key replaced the pair, or at once when it sets ``report_now``.

        The flag of a ``licence`` content key goes through the vault writer, after the licence's own write of the pair.
        """
        if licence:
            self._write(partial(self.flag_bad_key, kid, key))
            return
        with self.lock:
            self.flagged.add((kid, key))
            source = self.sources.pop(kid, None)
            remote = source[1] if source and not source[1].local else None
            if remote and not remote.report_now:
                self.unreported[kid, key] = remote
        name = source[1].name if source else "unknown"
        for vault in self._live():
            if vault.local:
                self._tell(vault, kid, key, name)
        if remote and remote.report_now:
            self._tell(remote, kid, key, name)

    def proven(
        self,
        content_keys: dict[UUID, str],
        checked: dict[UUID, KeySource | None],
        track: AnyTrack | None = None,
        server_vault: ServerVault | None = None,
    ) -> None:
        """``track`` decrypted with ``content_keys`` and proved the content key of each KID in ``checked``, with its vault or None for a licence.

        Each proven vault key goes to the other vaults, unless a decode proved it wrong since, and each remote
        vault whose flagged pair ``content_keys`` replaced with another key hears of it. With a ``track``, the
        ``server_vault`` gets every proven key that is not null.
        """
        vault_keys = {kid: source for kid, source in checked.items() if source is not None}
        self._write(partial(self._proven, cast(dict[UUID | str, str], dict(content_keys)), vault_keys))
        if track is not None and server_vault is not None:
            if sent := {kid: key for kid, key in content_keys.items() if kid in checked and not is_null_key(key)}:
                self._send(sent, track, server_vault)

    def _proven(self, content_keys: dict[UUID | str, str], checked: dict[UUID, KeySource]) -> None:
        for proven_kid, source in checked.items():
            if not self.proved_wrong(proven_kid, content_keys[proven_kid]):
                self.add_key(proven_kid, content_keys[proven_kid], excluding=source)
        live = self._live()
        with self.lock:
            due = [
                (kid, key, vault)
                for (kid, key), vault in self.unreported.items()
                if content_keys.get(kid) not in (None, key)
            ]
            for kid, key, _ in due:
                del self.unreported[kid, key]
        for kid, key, vault in due:
            if vault in live:
                self._tell(vault, kid, key, vault.name)

    def _tell(self, vault: KeySource, kid: UUID | str, key: str, source: str) -> None:
        """Flag one pair in one vault; a failure is only a debug line."""
        try:
            vault.flag_bad_key(self.service, kid, key, source)
        except Exception as e:
            log.debug(f"Could not flag {pair_text(kid, key)} as bad in Vault '{vault.name}': {brief(e)}")

    def clear_licensed_flags(self, content_keys: dict[UUID, str]) -> list[UUID]:
        """Unflag each pair a licence returned, since the decode check was wrong. Returns their KIDs."""
        cleared = [kid for kid, key in content_keys.items() if self.proved_wrong(kid, key) or self.is_flagged(kid, key)]
        for kid in cleared:
            self.unflag_bad_key(kid, content_keys[kid])
        return cleared

    def licensed(
        self, content_keys: dict[UUID, str], track: AnyTrack | None = None, server_vault: ServerVault | None = None
    ) -> None:
        """A licence returned ``content_keys``: unflag each flagged pair, then store them all; with a ``track``, the ``server_vault`` gets them too."""
        content_keys = dict(content_keys)
        self._write(partial(self._store, content_keys))
        self._send(content_keys, track, server_vault)

    def _send(self, content_keys: dict[UUID, str], track: AnyTrack | None, server_vault: ServerVault | None) -> None:
        """Queue the push of the content keys of ``track`` to the server's vaults over --remote."""
        if track is not None and server_vault is not None:
            self._write(partial(server_vault.add_keys, self.service, cast(dict[UUID | str, str], content_keys), track))

    def _store(self, content_keys: dict[UUID, str]) -> None:
        """Clear the flags on the pairs of a licence, store its content keys in every vault and count them for ``wait_writes``."""
        if not content_keys or not self.vaults:
            return
        self.clear_licensed_flags(content_keys)
        stored = self.add_keys(cast(dict[UUID | str, str], content_keys))
        kids, least = self.tally or (set(), stored)
        self.tally = (kids | content_keys.keys(), min(least, stored))

    def relicensed(
        self, dropped: dict[UUID, str], content_keys: dict[UUID, str], sources: dict[UUID, KeySource]
    ) -> None:
        """A licence ran again for the ``dropped`` pairs and gave ``content_keys``; settle each dropped pair against its new key.

        The same key with no vault on record proves the decode check wrong: warn once, unflag and store it again.
        A new content key that no local vault holds goes to the vaults. The same key again from its vault in ``sources`` raises ValueError.
        """
        for kid, key in dropped.items():
            new = content_keys.get(kid)
            if new is None:
                continue
            source = self.source_of(kid, new)
            if source is None:
                if new == key:
                    if self.first(("licence", kid, key), self.warned):
                        download_log.warning(f"Licence returned the same content key for KID {kid.hex}, keeping it")
                    self.unflag_bad_key(kid, key)
                if new == key or not self.held_locally(kid, new):
                    self.licensed({kid: new})
            elif new == key and source is sources.get(kid):
                raise ValueError(
                    f"{pair_text(kid, key)} from {source_label(source)} was bad and no other source has the key"
                )

    def _write(self, write: Any) -> None:
        """Queue a vault write on the one writer thread, so a track does not wait on it and writes keep their order."""
        self.WRITER.submit(write).add_done_callback(self._report_write)

    @staticmethod
    def _report_write(future: Future) -> None:
        if exc := future.exception():
            download_log.error(f"Vault write failed: {exc!r}")

    def _take_tally(self) -> tuple[set[UUID], int] | None:
        tally, self.tally = self.tally, None
        return tally

    def wait_writes(self) -> None:
        """Block until every queued vault write has run, then log the stored tally once."""
        tally = self.WRITER.submit(self._take_tally).result()
        if tally and tally[0]:
            kids, stored = tally
            count = len(kids)
            download_log.info(f"Cached {count} Key{'' if count == 1 else 's'} to {stored}/{len(self.vaults)} Vaults")

    def unflag_bad_key(self, kid: UUID | str, key: str) -> None:
        """Remove a flag from every Vault."""
        with self.lock:
            self.flagged.discard((kid, key))
            self.unreported.pop((kid, key), None)
        for vault in self._live():
            try:
                vault.unflag_bad_key(kid, key)
            except Exception as e:
                log.debug(f"Could not unflag {pair_text(kid, key)} in Vault '{vault.name}': {brief(e)}")

    def _ask_again(self, kids: Iterable[UUID | str]) -> None:
        """Keep the KIDs of a push out of the misses, also the miss of a lookup that still runs."""
        with self.lock:
            self.missed.update(dict.fromkeys(kids, False))

    def add_key(self, kid: UUID | str, key: str, excluding: KeySource | None = None) -> int:
        """Add a KID:KEY to all Vaults, optionally with an exclusion.

        This method pushes to all Vaults at the same time, so one unreachable Vault costs only its
        own timeout and does not delay the others.
        """
        vaults = [v for v in self._live() if v != excluding and not v.no_push]
        if not vaults:
            return 0
        self._ask_again([kid])
        with ThreadPoolExecutor(len(vaults), thread_name_prefix="vault-push") as pool:
            return sum(pool.map(lambda vault: self.push_key(vault, kid, key), vaults))

    def push_key(self, vault: Vault, kid: UUID | str, key: str) -> int:
        """Push one Content Key to one Vault. Returns 1 if the Vault stored it, 0 otherwise."""
        dl = get_debug_logger()
        try:
            added = vault.add_key(self.service, kid, key)
            if dl:
                dl.log_vault_query(vault.name, "add_key", kid=str(kid), success=bool(added))
            return int(added)
        except (PermissionError, NotImplementedError):
            return 0
        except Exception as e:
            self.warn_failure(vault, "add key to", e)
            self.mark_unreachable(vault, e)
            if dl:
                dl.log_vault_query(vault.name, "add_key", kid=str(kid), success=False, error=e)
            return 0

    def add_keys(self, kid_keys: dict[UUID | str, str], local: bool | None = None) -> int:
        """
        Add multiple KID:KEYs to all Vaults, or with ``local`` only to the local or only to the remote ones.
        The Vaults skip duplicate Content Keys.
        This method absorbs and ignores the PermissionError a Vault raises when it cannot make Tables.
        This method also skips Vaults with no_push=True.

        This method pushes to all Vaults at the same time, so one unreachable Vault costs only its
        own timeout and does not delay the others. This method drops null keys, because a Vault
        rejects the whole batch when it contains one.
        """
        kid_keys = {kid: key for kid, key in kid_keys.items() if not is_null_key(key)}
        vaults = [vault for vault in self._live() if not vault.no_push and local in (None, vault.local)]
        if not vaults or not kid_keys:
            return 0
        self._ask_again(kid_keys)
        with ThreadPoolExecutor(len(vaults), thread_name_prefix="vault-push") as pool:
            return sum(pool.map(lambda vault: self._push_keys(vault, kid_keys), vaults))

    def _push_keys(self, vault: Vault, kid_keys: dict[UUID | str, str]) -> int:
        """Push Content Keys to one Vault. Returns 1 if the Vault accepted them, 0 on any failure."""
        try:
            vault.add_keys(self.service, kid_keys)
            return 1
        except (PermissionError, NotImplementedError):
            return 0
        except Exception as e:
            self.warn_failure(vault, "add keys to", e)
            self.mark_unreachable(vault, e)
            return 0

    def _live(self) -> list[Vault]:
        """The vaults this run still uses."""
        return [vault for vault in self.vaults if vault not in self.unreachable]

    def held_locally(self, kid: UUID | str, key: str) -> bool:
        """True when a local vault already holds this KID:KEY."""
        return any(self._query_vault(vault, [kid]).get(kid) == key for vault in self.vaults if vault.local)

    def holds(self, kid: UUID | str) -> bool:
        """True when a local vault holds a content key for ``kid`` or cannot answer; a vault with no read access holds none.

        A client may add a missing content key but never replace one, so a vault that cannot answer is not taken as empty.
        """
        for vault in (v for v in self.vaults if v.local):
            try:
                if vault.get_key(kid, self.service):
                    return True
            except (PermissionError, NotImplementedError):
                continue
            except Exception:
                return True
        return False

    def stored_everywhere(self, stored: int) -> bool:
        """True when ``stored``, a count from ``add_keys``, is every vault that takes a push, unreachable ones included."""
        return stored == sum(not vault.no_push for vault in self.vaults)

    def flag_served(self, kid: UUID | str, key: str, source: str) -> None:
        """Flag a served KID:KEY a client proved wrong in every local vault and in ``source``, the vault that served it."""
        for vault in self._live():
            if vault.local or vault.name == source:
                self._tell(vault, kid, key, source)

    def probe(self, kid: UUID | str) -> str:
        """Ask each vault for ``kid`` and raise its failure; a vault that refuses the query answered, so it passes."""
        for vault in self.vaults:
            try:
                vault.get_key(kid, self.service)
            except Refused:
                pass
        return ", ".join(map(str, self.vaults))

    def warn_failure(self, vault: Vault, action: str, error: Exception) -> None:
        """Warn once per vault for each distinct failure; a repeat goes to the debug log."""
        text = brief(error)
        message = f"Failed to {action} Vault '{vault.name}': {text}"
        if self.first((vault.name, text), self.failed):
            log.warning(message)
        else:
            log.debug(message)

    def mark_unreachable(self, vault: Vault, error: Exception) -> None:
        """Skip a vault that is down or still rate limited for the rest of the run, so it costs one
        timeout, not one per KID."""
        if isinstance(error, (RateLimited, *UNREACHABLE)) and self.first(vault, self.unreachable):
            log.warning(f"Skipping Vault '{vault.name}' for the rest of this run")

    def first(self, item: Any, seen: set) -> bool:
        """Add ``item`` to ``seen``; True only for the thread that added it first."""
        with self.lock:
            if item in seen:
                return False
            seen.add(item)
            return True


__all__ = ("KeySource", "Vaults", "flag_stores", "load_config_vaults", "load_run_vaults", "pair_text")


def flag_stores(configs: Iterable[dict[str, Any]]) -> list[str]:
    """The names of the vault configs whose vault type stores bad-key flags, read from the class without a load."""
    return [
        str(cfg.get("name") or cfg.get("type"))
        for cfg in configs
        if getattr(MODULES.get(str(cfg.get("type"))), "stores_flags", False)
    ]


def build_vault(type_: str, **kwargs: Any) -> Vault:
    """Build one vault, or raise when it cannot be built."""
    module = MODULES.get(type_)
    if not module:
        raise ValueError(f"Unable to find vault command by the name '{type_}'.")
    # only pass the global default to vaults that declare a timeout param (per-vault config still wins)
    if "timeout" not in kwargs and "timeout" in inspect.signature(module).parameters:
        kwargs["timeout"] = config.vault_timeout
    return module(**kwargs)


def load_vault(vault_config: dict[str, Any]) -> tuple[str, Vault | BaseException]:
    """The name of one vault config with its vault, or with the error that stopped it.

    A DecryptLabs API vault with no token of its own takes the global ``decrypt_labs_api_key``.
    """
    cfg = dict(vault_config)
    type_ = str(cfg.pop("type", ""))
    name = str(cfg.get("name") or type_)
    if type_.lower() == "api" and "decrypt_labs" in name.lower() and not cfg.get("token"):
        if config.decrypt_labs_api_key:
            cfg["token"] = config.decrypt_labs_api_key
        else:
            load_log.warning(f"No token for DecryptLabs vault '{name}' and no global decrypt_labs_api_key")
    try:
        vault = build_vault(type_, **cfg)
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        log.debug(f"Failed to load vault: {name} ({type_}): {brief(e)}")
        return name, e
    return name, vault


def load_config_vaults(
    service: str | None = None,
    configs: Iterable[dict[str, Any]] | None = None,
) -> tuple[Vaults, dict[str, BaseException]]:
    """Load vault configs (the config's ``key_vaults`` by default) into one Vaults for a service.

    A vault that fails to load is left out and returned by name with its error.
    """
    vaults = Vaults(service)
    failed = vaults.settle(load_vault(cfg) for cfg in (config.key_vaults if configs is None else configs))
    return vaults, failed


def load_run_vaults(service: str, critical: Collection[str]) -> Vaults:
    """The config's vaults for a dl run, which waits only for a vault whose lower-case type is in ``critical``.

    A critical vault that fails to load raises. Each other vault loads on its own daemon thread, so a dead one never
    holds the exit. A reader of the vaults waits for the whole load. Its result goes to the log when it ends, but
    once ``setup_over`` is set the Loaded line waits for the first reader (``Vaults.wait_loaded``).
    """
    vaults = Vaults(service)
    configs = list(config.key_vaults)
    loads: dict[int, tuple[str, Vault | BaseException]] = {}
    for i, cfg in enumerate(configs):
        if str(cfg.get("type", "")).lower() in critical:
            name, vault = loads[i] = load_vault(cfg)
            if isinstance(vault, BaseException):
                log.error(f"vault failure: {name} ({cfg['type']}) - {brief(vault)}")
                raise vault

    def load(i: int) -> None:
        loads[i] = load_vault(configs[i])

    threads = [
        Thread(target=load, args=(i,), name="vault-load", daemon=True) for i in range(len(configs)) if i not in loads
    ]

    def finish() -> None:
        try:
            for thread in threads:
                thread.join()
            failed = vaults.settle(loads[i] for i in range(len(configs)))
            if failed:
                load_log.warning(f"Failed to load {len(failed)} vault(s): {', '.join(failed)}")
            names = f": {', '.join(vault.name for vault in vaults._vaults)}" if vaults._vaults else ""
            line = f"Loaded {len(vaults._vaults)}/{len(configs)} Vaults{names}"
            with vaults.lock:
                if vaults.setup_over:
                    vaults.held = line
                else:
                    load_log.info(line)
        finally:
            vaults.loaded.set()

    if threads:
        vaults.loaded.clear()
        for thread in threads:
            thread.start()
        Thread(target=finish, name="vault-load", daemon=True).start()
    else:
        finish()
    return vaults
