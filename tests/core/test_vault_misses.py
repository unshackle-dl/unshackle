"""One lookup asks the vaults for every missing KID, and a KID that no vault holds is not asked again in the run."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from typing import Any
from uuid import UUID

import pytest
import requests

from tests.core.key_resolver import BrokenVault, MemoryVault, fake_response, key_table, resolver, vaults_of
from tests.core.test_key_origin_labels import key_lines, video
from tests.core.test_licence_turns import widevine
from tests.remote.key_source import MemoryKeySource, one_title
from tests.remote.sessions import in_thread
from tests.remote.unit.test_tunnel import wait_until
from unshackle.core.drm import Widevine
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.title_source import HeldKeys, KeyBatch
from unshackle.core.vault import RateLimited, Vault
from unshackle.core.vaults import Vaults
from unshackle.vaults.API import Exceptions
from unshackle.vaults.HTTP import HTTP

pytestmark = pytest.mark.unit

KIDS = [UUID(int=0x1000 + i) for i in range(8)]
KID, OTHER = KIDS[:2]
KEYS = {kid: f"{i + 1:032x}" for i, kid in enumerate(KIDS)}
KEY = KEYS[KID]
DEADLINE = 10


class Together(MemoryVault):
    """A remote vault that answers no lookup before one lookup for each of ``KIDS`` has reached it."""

    def __init__(self, keys: dict[UUID, str] | None = None) -> None:
        super().__init__(keys, local=False)
        self.all_here = threading.Barrier(len(KIDS))

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        self.all_here.wait(DEADLINE)
        return super().get_key(kid, service)


class Held(MemoryVault):
    """A remote vault that holds each answer back until ``release``; ``reached`` is set when a lookup arrives."""

    def __init__(self, keys: dict[UUID, str] | None = None) -> None:
        super().__init__(keys, local=False, name="held")
        self.reached, self.release = threading.Event(), threading.Event()

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        key = super().get_key(kid, service)
        self.reached.set()
        assert self.release.wait(DEADLINE)
        return key


class After(MemoryVault):
    """A remote vault that answers once a lookup has reached ``slow``."""

    def __init__(self, slow: Held, keys: dict[UUID, str]) -> None:
        super().__init__(keys, local=False)
        self.slow = slow

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        assert self.slow.reached.wait(DEADLINE)
        return super().get_key(kid, service)


class Batch(MemoryVault):
    """A remote vault that takes every KID in one request."""

    batch_lookup = True

    def __init__(self, keys: dict[UUID, str] | None = None) -> None:
        super().__init__(keys, local=False)
        self.requests: list[list[UUID | str]] = []

    def find_keys(self, kids: Iterable[UUID | str], service: str) -> dict[UUID | str, str | None]:
        self.requests.append(list(kids))
        return super().find_keys(self.requests[-1], service)


def license_tracks(keys: ContentKeyResolver, count: int) -> list[str]:
    """License ``count`` tracks that share one PSSH, each with the first KID; the lines of the key tree."""
    table = key_table()
    for _ in range(count):
        track = video(widevine(*KIDS))
        keys.licence_for(track, one_title(track), table)(track.drm[0], track_kid=KID)
    keys.wait_vault_writes()
    return key_lines(table)


@pytest.fixture
def licence(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Make each Widevine licence return the content keys of the first KIDs only."""

    def returns(count: int) -> None:
        def get_content_keys(self: Any, **_: Any) -> None:
            self.content_keys.update({kid: KEYS[kid] for kid in KIDS[:count]})

        monkeypatch.setattr(Widevine, "get_content_keys", get_content_keys)

    return returns


@pytest.mark.parametrize("granted", [3, 8])
@pytest.mark.parametrize("vault_type", [Together, Batch])
def test_tracks_that_share_a_pssh_ask_a_remote_vault_once_for_each_kid(
    licence: Callable[[int], None], vault_type: type[Together | Batch], granted: int
) -> None:
    licence(granted)
    remote = vault_type()

    lines = license_tracks(resolver(vaults_of(remote)), 4)

    assert sorted(remote.asked, key=str) == KIDS
    assert not isinstance(remote, Batch) or remote.requests == [KIDS]
    assert lines == [f"{kid.hex}:{KEYS[kid]}{'*' if kid == KID else ''} from CDM" for kid in KIDS[:granted]]


def test_the_key_tree_keeps_the_kid_order_when_the_answers_come_in_another_order() -> None:
    turns = {kid: threading.Event() for kid in KIDS}
    turns[KIDS[-1]].set()

    class Backwards(MemoryVault):
        def get_key(self, kid: UUID | str, service: str) -> str | None:
            assert isinstance(kid, UUID) and turns[kid].wait(DEADLINE)
            key = super().get_key(kid, service)
            if kid != KID:
                turns[KIDS[KIDS.index(kid) - 1]].set()
            return key

    remote = Backwards(KEYS, local=False, name="remote")
    vaults = vaults_of(remote)

    lines = license_tracks(resolver(vaults), 1)

    assert remote.asked == KIDS[::-1]
    assert [line.split(":")[0] for line in lines] == [kid.hex for kid in KIDS]
    assert all(vaults.source_of(kid, KEYS[kid]) is remote for kid in KIDS)


def test_a_key_that_enters_the_run_cache_during_the_lookup_goes_before_the_vault_key() -> None:
    class Licensed(MemoryVault):
        def get_key(self, kid: UUID | str, service: str) -> str | None:
            ContentKeyResolver.LICENSE_KEY_CACHE[KID] = "f" * 32
            return super().get_key(kid, service)

    lines = license_tracks(resolver(vaults_of(Licensed(KEYS))), 1)

    assert lines[0] == f"{KID.hex}:{'f' * 32}* from cache"
    assert ContentKeyResolver.LICENSE_KEY_CACHE[KID] == "f" * 32


def test_a_kid_in_the_run_cache_goes_to_no_vault() -> None:
    remote = MemoryVault(KEYS, local=False)
    keys = resolver(vaults_of(remote))
    ContentKeyResolver.LICENSE_KEY_CACHE[OTHER] = KEYS[OTHER]

    license_tracks(keys, 1)

    assert set(remote.asked) == {*KIDS} - {OTHER}


def test_a_key_that_leaves_the_run_cache_during_the_lookup_is_looked_up_too() -> None:
    class Dropping(MemoryVault):
        def get_key(self, kid: UUID | str, service: str) -> str | None:
            ContentKeyResolver.LICENSE_KEY_CACHE.pop(KIDS[-1], None)
            return super().get_key(kid, service)

    keys = resolver(vaults_of(Dropping(KEYS)))
    ContentKeyResolver.LICENSE_KEY_CACHE[KIDS[-1]] = "f" * 32

    lines = license_tracks(keys, 1)

    assert [line.split(" ")[0].rstrip("*") for line in lines] == [f"{kid.hex}:{KEYS[kid]}" for kid in KIDS]


def test_the_client_vaults_get_every_kid_of_a_server_batch_in_one_lookup() -> None:
    remote = Together(KEYS)
    server_keys = dict.fromkeys(KIDS, "f" * 32)
    source = MemoryKeySource(batch=KeyBatch({"vid": HeldKeys(server_keys, kids=tuple(KIDS))}))
    track = video(widevine(*KIDS))

    resolver(vaults_of(remote), source=source).take_server_keys(one_title(track))

    assert track.drm[0].content_keys == KEYS
    assert sorted(remote.asked, key=str) == KIDS


def test_a_local_hit_sends_no_remote_request_and_the_other_kids_do() -> None:
    local, remote = MemoryVault({KID: KEY}), MemoryVault({OTHER: KEYS[OTHER]}, local=False)

    found = vaults_of(remote, local).find_keys([KID, OTHER, OTHER])

    assert found == {KID: (KEY, local), OTHER: (KEYS[OTHER], remote)}
    assert remote.asked == [OTHER]


def test_no_kid_waits_for_no_vault() -> None:
    vaults = Vaults("TEST")
    vaults.loaded.clear()
    assert vaults.find_keys([]) == {}


def test_a_slow_vault_does_not_hold_up_a_key_and_its_late_answer_is_kept() -> None:
    slow = Held({KID: "e" * 32})
    fast = After(slow, KEYS)
    vaults = vaults_of(slow, fast)

    assert vaults.find_keys([KID]) == {KID: (KEY, fast)}
    slow.release.set()
    assert wait_until(lambda: ("e" * 32, slow) in vaults.candidates[KID], DEADLINE)


@pytest.mark.parametrize(
    "error",
    [
        ValueError("refused"),
        RateLimited(),
        requests.ConnectTimeout("no answer"),
        PermissionError(),
        NotImplementedError(),
    ],
    ids=["error", "rate-limit", "timeout", "permission", "not-implemented"],
)
def test_a_vault_that_fails_makes_no_miss(error: Exception) -> None:
    empty, broken = MemoryVault(local=False), BrokenVault(error, local=False, name="broken")
    vaults = vaults_of(empty, broken)

    assert vaults.get_key(KID) == (None, None)
    empty.keys[KID] = KEY

    assert vaults.get_key(KID) == (KEY, empty)


@pytest.mark.parametrize("refusal", [Exceptions.ServiceTagInvalid, Exceptions.KeyIdInvalid])
def test_a_refused_query_counts_as_no_key(caplog: pytest.LogCaptureFixture, refusal: type[Exception]) -> None:
    empty, refusing = MemoryVault(local=False), BrokenVault(refusal("unknown"), local=False, name="refusing")
    vaults = vaults_of(empty, refusing)

    for _ in range(2):
        assert vaults.find_keys([KID, OTHER]) == {}

    assert sorted(empty.asked, key=str) == sorted(refusing.asked, key=str) == [KID, OTHER]
    assert [r.getMessage() for r in caplog.records] == ["Failed to get key from Vault 'refusing': unknown"]

    vaults.add_key(KID, KEY)
    assert vaults.get_key(KID) == (KEY, empty)


def test_a_vault_that_is_skipped_no_longer_stops_a_miss() -> None:
    empty, down = MemoryVault(local=False), BrokenVault(ConnectionError("down"), local=False, name="down")
    vaults = vaults_of(empty, down)

    for _ in range(3):
        assert vaults.get_key(KID) == (None, None)

    assert empty.asked == [KID, KID]


def test_a_dead_vault_gets_no_request_after_the_first_failure() -> None:
    asked: list[UUID | str] = []

    class Down(MemoryVault):
        def get_key(self, kid: UUID | str, service: str) -> str | None:
            asked.append(kid)
            raise ConnectionError("down")

    vaults = vaults_of(Down(local=False))

    assert vaults.find_keys(UUID(int=i) for i in range(100)) == {}
    assert len(asked) <= Vaults.LOOKUPS


class Limited(Together):
    """Refuses the first ``refusals`` lookups of each KID, the first ones all at the same time, and records an overlap."""

    def __init__(self, refusals: int = 1) -> None:
        super().__init__(KEYS)
        self.refusals, self.running, self.overlap = refusals, 0, threading.Event()

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        self.asked.append(kid)
        if len(self.asked) <= len(KIDS):
            self.all_here.wait(DEADLINE)
            raise RateLimited()
        self.running += 1
        if self.running > 1:
            self.overlap.set()
        self.overlap.wait(0.02)
        self.running -= 1
        if self.asked.count(kid) <= self.refusals:
            raise RateLimited()
        return self.keys.get(kid)


def test_a_vault_that_limits_parallel_lookups_gets_one_at_a_time_and_is_kept() -> None:
    remote = Limited()
    vaults = vaults_of(remote)

    assert vaults.find_keys(KIDS) == {kid: (KEYS[kid], remote) for kid in KIDS}
    assert vaults.unreachable == set()

    remote.refusals = 0
    assert vaults.find_keys(UUID(int=i) for i in range(8)) == {}
    assert not remote.overlap.is_set()


def test_a_vault_that_limits_a_lookup_on_its_own_turn_gets_no_more() -> None:
    remote = Limited(refusals=2)
    vaults = vaults_of(remote)

    assert vaults.find_keys(KIDS) == {}
    assert vaults.unreachable == {remote}
    assert len(remote.asked) == len(KIDS) + 1


def test_lookups_that_wait_for_their_turn_end_when_another_vault_answered() -> None:
    slow = Held()
    vaults = vaults_of(slow, After(slow, KEYS))
    vaults.turns[slow] = threading.Lock()
    before = set(threading.enumerate())

    assert vaults.find_keys(KIDS).keys() == set(KIDS)
    slow.release.set()
    for thread in set(threading.enumerate()) - before:
        thread.join(DEADLINE)

    assert len(slow.asked) == 1


def test_the_first_vault_wins_over_a_later_batch_answer() -> None:
    class Later(Batch):
        def find_keys(self, kids: Iterable[UUID | str], service: str) -> dict[UUID | str, str | None]:
            assert wait_until(lambda: KID in vaults.sources, DEADLINE)
            return super().find_keys(kids, service)

    fast, later = MemoryVault({KID: KEY}, local=False), Later(dict.fromkeys(KIDS, "e" * 32))
    vaults = vaults_of(later, fast)

    assert vaults.find_keys([KID, OTHER]) == {KID: (KEY, fast), OTHER: ("e" * 32, later)}
    assert vaults.source_of(KID, KEY) is fast


def test_a_kid_that_another_vault_answered_leaves_the_queue_of_a_slow_vault() -> None:
    kids = [UUID(int=i) for i in range(Vaults.LOOKUPS * 3)]
    held, last = kids[:-1], kids[-1]
    slow, fast = Held(), MemoryVault(dict.fromkeys(held, KEY), local=False)
    vaults = vaults_of(slow, fast)
    lookup = in_thread(lambda: vaults.find_keys(kids))

    assert wait_until(lambda: vaults.sources.keys() == set(held), DEADLINE)
    slow.release.set()
    lookup()

    assert slow.asked[Vaults.LOOKUPS :] == [last]


@pytest.mark.parametrize("arrival", ["local", "licence", "add_key", "server"])
def test_a_key_that_comes_after_a_miss_is_found(arrival: str) -> None:
    local, remote = MemoryVault(), MemoryVault(local=False)
    server: Any = MemoryVault(local=False, name="server")
    vaults = vaults_of(remote) if arrival in ("licence", "add_key") else vaults_of(local, remote)
    assert vaults.get_key(KID) == (None, None)
    assert vaults.get_key(KID) == (None, None)
    assert remote.asked == [KID]

    if arrival == "local":
        local.keys[KID] = KEY
    elif arrival == "server":
        vaults.offer(KID, KEY, server)
    elif arrival == "licence":
        vaults.licensed({KID: KEY})
        vaults.wait_writes()
    else:
        vaults.add_key(KID, KEY)

    assert vaults.get_key(KID) == (KEY, {"local": local, "server": server}.get(arrival, remote))


def test_a_key_stored_while_a_lookup_misses_it_is_found_later() -> None:
    remote = Held()
    vaults = vaults_of(remote)
    lookup = in_thread(lambda: vaults.get_key(KID))
    assert remote.reached.wait(DEADLINE)

    vaults.add_keys({KID: KEY})
    remote.release.set()
    lookup()

    assert vaults.get_key(KID) == (KEY, remote)


def test_a_flagged_pair_is_no_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    local, remote = MemoryVault(), MemoryVault({KID: KEY}, local=False)
    flagged = {(KID, KEY)}
    monkeypatch.setattr(local, "is_bad_key", lambda kid, key: (kid, key) in flagged)
    vaults = vaults_of(local, remote)
    assert vaults.get_key(KID) == (None, None)

    flagged.clear()

    assert vaults.get_key(KID) == (KEY, remote)


def http_vault(monkeypatch: pytest.MonkeyPatch, mode: str, answers: list[requests.Response]) -> Vault:
    vault = HTTP("EXAMPLE", "https://vault.example/", password="tok", api_mode=mode, username="user")
    monkeypatch.setattr(vault.session, "get" if mode == "query" else "post", lambda *a, **kw: answers.pop(0))
    return vault


FOUND = {
    "query": b'{"status_code": 200, "keys": [{"key": "%s"}]}' % KEY.encode(),
    "decrypt_labs": b'{"message": "success", "cached_keys": {"%s": "%s"}}' % (KID.hex.encode(), KEY.encode()),
}


@pytest.mark.parametrize(
    "mode, status, body, miss",
    [
        ("query", 200, b'{"status_code": 200, "keys": []}', True),
        ("query", 404, b'{"status_code": 404}', True),
        ("query", 503, b"{}", True),
        ("query", 200, b'{"status_code": 500, "message": "database is down"}', True),
        ("decrypt_labs", 200, b'{"message": "none"}', True),
        ("decrypt_labs", 404, b"{}", True),
        ("decrypt_labs", 502, b"{}", False),
        ("decrypt_labs", 403, b"{}", False),
    ],
)
def test_an_error_status_is_a_failure_in_decrypt_labs_mode_only(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: int, body: bytes, miss: bool
) -> None:
    json_type = "application/json"
    answers = [fake_response(status, body, json_type), fake_response(200, FOUND[mode], json_type)]
    vault = http_vault(monkeypatch, mode, answers)
    vaults = vaults_of(vault)

    assert vaults.get_key(KID) == (None, None)
    assert vaults.get_key(KID) == ((None, None) if miss else (KEY, vault))
    assert vaults.unreachable == set()
