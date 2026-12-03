"""Keys the server CDM returns must land in the local vaults.

The server-CDM branch of content-key resolution reads the local vaults but used to return before
the vault writes, so a remote run never kept the keys it paid for. Keys that came from a
vault in the first place must not be pushed back.
"""

import threading
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.remote.key_source import CAPPED, PR_DEVICE, MemoryKeySource, one_title, remote_keys, remote_session
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.title_source import HeldKeys, KeyBatch

pytestmark = pytest.mark.unit

NEW = UUID("161219ec3df64e0eadbb3827c0ccc46d")
CACHED = UUID("75982fac2cd8412a990a59c0ef2d4bb1")


class FakeWidevine:
    def __init__(self, kids):
        self.kids = list(kids)
        self.content_keys: dict = {}


def memory_vaults(held=None):
    """A Vaults over one local MemoryVault that holds ``held``."""
    return vaults_of(MemoryVault(held))


def make_resolver(vaults, source=None, **flags):
    return resolver(vaults, source=source or MemoryKeySource(), **flags)


def prepare(keys, drm, track_kid, track=None):
    track = track or SimpleNamespace(id="vid", drm=[drm])
    keys.licence_for(track, None, key_table())(drm, track_kid=track_kid)


def run_prepare(vaults, kids, licence_keys, track_kid):
    drm = FakeWidevine(kids)
    keys = make_resolver(vaults, MemoryKeySource(licence_keys))
    prepare(keys, drm, track_kid)
    keys.wait_vault_writes()
    return drm


def batch(keys, title):
    """Run the batch step for ``title`` with the KeyBatch of the resolver's source."""
    keys.take_server_keys(title)
    keys.wait_vault_writes()


def test_server_cdm_keys_are_cached_to_local_vaults():
    vaults = memory_vaults()
    run_prepare(vaults, [NEW], {NEW: "k_new"}, track_kid=NEW)
    assert vaults.vaults[0].added == {NEW: "k_new"}


def test_keys_read_from_a_vault_are_not_pushed_back():
    vaults = memory_vaults({CACHED: "k_cached"})
    run_prepare(vaults, [CACHED, NEW], {NEW: "k_new"}, track_kid=NEW)
    assert vaults.vaults[0].added == {NEW: "k_new"}


def capped_run(vaults):
    """A batch licence refuses the track for a local PlayReady device, then dl prepares its Widevine DRM."""
    svc = remote_session(PR_DEVICE, CAPPED)
    drm = type("Widevine", (FakeWidevine,), {})([CACHED])
    track = SimpleNamespace(id="vid", height=2160, drm=[drm], drm_preference=None)
    keys = make_resolver(vaults, svc)
    svc.batch_keys(one_title(track))

    prepare(keys, drm, CACHED, track)
    return drm


def test_a_drm_the_track_does_not_hold_gets_the_server_keys():
    """A key a playlist names part-way is a DRM outside track.drm: the server licenses its header and the keys reach it."""
    svc = remote_session(PR_DEVICE, {})
    svc.client.post = lambda endpoint, payload, expect=(): {
        "keys": {NEW.hex: "k_new"} if payload["pssh"] == "LATER" else {}
    }
    header = type("Widevine", (FakeWidevine,), {})
    manifest_drm, later_drm = header([CACHED]), header([NEW])
    manifest_drm.pssh, later_drm.pssh = SimpleNamespace(dumps=lambda: "OLD"), SimpleNamespace(dumps=lambda: "LATER")
    track = SimpleNamespace(id="vid", drm=[manifest_drm])

    prepare(make_resolver(memory_vaults(), svc), later_drm, NEW, track)

    assert later_drm.content_keys == {NEW: "k_new"}


def test_a_capped_track_takes_a_local_vault_key_before_the_refusal():
    assert capped_run(memory_vaults({CACHED: "k_cached"})).content_keys == {CACHED: "k_cached"}


def test_a_capped_track_no_vault_holds_raises_the_refusal():
    import click

    with pytest.raises(click.ClickException, match="only Widevine DRM, which your local PlayReady CDM cannot license"):
        capped_run(memory_vaults())


def test_batch_resolved_keys_are_cached_before_download():
    """The batch licence fills track.drm before prepare_drm, so dl caches it at the call site."""
    vaults = memory_vaults()
    keys = make_resolver(vaults, MemoryKeySource(batch=KeyBatch({"vid": HeldKeys({NEW: "k_new"}, kids=(NEW,))})))
    title = SimpleNamespace(tracks=[SimpleNamespace(id="vid", drm=None), SimpleNamespace(id="aud", drm=None)])

    batch(keys, title)

    assert vaults.vaults[0].added == {NEW: "k_new"}


def test_vault_hits_wait_for_the_decrypt_before_replicating():
    """A vault hit reaches the other vaults only after decrypt_verified proves it, never from prepare_drm."""
    vaults = memory_vaults({CACHED: "k_cached"})
    run_prepare(vaults, [CACHED], {}, track_kid=CACHED)
    assert vaults.vaults[0].added == {}


def test_server_vault_keys_are_held_back_until_verified():
    """A key the server took from its vault is sourced like a local vault hit and not pushed yet."""
    vaults = memory_vaults()
    remote = MemoryKeySource({CACHED: "k_cached", NEW: "k_new"}, vault_kids=[CACHED])
    stub = object()
    remote.server_vault = stub

    drm = FakeWidevine([CACHED, NEW])
    keys = make_resolver(vaults, remote)

    prepare(keys, drm, NEW)
    keys.wait_vault_writes()

    assert vaults.vaults[0].added == {NEW: "k_new"}
    assert vaults.source_of(CACHED, "k_cached") is stub


def test_a_batch_server_vault_key_is_held_back_until_verified():
    """The batch path caches at its own call site and must hold a server vault key back the same way."""
    vaults = memory_vaults()
    held = HeldKeys({CACHED: "k_cached", NEW: "k_new"}, frozenset({CACHED}), kids=(CACHED, NEW))
    remote = MemoryKeySource(batch=KeyBatch({"vid": held}))
    stub = object()
    remote.server_vault = stub
    keys = make_resolver(vaults, remote)

    batch(keys, SimpleNamespace(tracks=[SimpleNamespace(id="vid", drm=None)]))

    assert vaults.vaults[0].added == {NEW: "k_new"}
    assert vaults.source_of(CACHED, "k_cached") is stub


def test_a_local_vault_key_goes_before_a_batch_server_vault_key():
    """The server vault key waits as an offer, and the local key is what the track decrypts with first."""
    vaults = memory_vaults({CACHED: "k_local"})
    remote = MemoryKeySource(
        batch=KeyBatch({"vid": HeldKeys({CACHED: "k_cached"}, frozenset({CACHED}), kids=(CACHED,))})
    )
    remote.server_vault = object()
    track = SimpleNamespace(id="vid", drm=None)

    batch(make_resolver(vaults, remote), SimpleNamespace(tracks=[track]))

    assert (track.drm[0].content_keys, vaults.source_of(CACHED, "k_cached"), vaults.vaults[0].added) == (
        {CACHED: "k_local"},
        None,
        {},
    )


def test_tracks_sharing_one_drm_licence_and_push_once():
    """Two tracks on the same DRM run at the same time; the second must find the first one's keys."""
    vaults = memory_vaults()
    drm = FakeWidevine([NEW])
    source = MemoryKeySource({NEW: "k_new"})
    keys = make_resolver(vaults, source)
    both_started = threading.Barrier(2)

    def track():
        both_started.wait(10)
        prepare(keys, drm, NEW)

    threads = [threading.Thread(target=track) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    keys.wait_vault_writes()

    assert len(source.asked) == 1
    assert vaults.vaults[0].pushes == [{NEW: "k_new"}]


def test_cdm_only_still_reuses_keys_from_the_run_cache():
    """--cdm-only skips the vaults, not LICENSE_KEY_CACHE, so a second track with the same KID does not licence twice."""
    vaults = memory_vaults()
    source = MemoryKeySource({NEW: "k_new"})
    keys = make_resolver(vaults, source, cdm_only=True)
    for drm in [FakeWidevine([NEW]) for _ in range(2)]:
        prepare(keys, drm, NEW)
    keys.wait_vault_writes()

    assert len(source.asked) == 1
    assert vaults.vaults[0].pushes == [{NEW: "k_new"}]


def test_a_forced_licence_trusts_server_vault_keys():
    """A forced licence (cdm_only=True, as --all-drm passes) does not name the server vault as a source, so no decode check."""
    vaults = memory_vaults()
    remote = MemoryKeySource({CACHED: "k_cached"}, vault_kids=[CACHED])
    remote.server_vault = object()

    drm = FakeWidevine([CACHED])
    keys = make_resolver(vaults, remote, cdm_only=True)
    prepare(keys, drm, CACHED)
    keys.wait_vault_writes()

    assert vaults.source_of(CACHED, "k_cached") is None
    assert ContentKeyResolver.LICENSE_KEY_CACHE == {CACHED: "k_cached"}


@pytest.mark.parametrize("system", ["widevine", "playready"])
def test_no_cdm_and_no_server_cdm_names_the_missing_cdm(system):
    """The server does not license this service for the API key, and the client has no CDM for it."""
    import click

    from unshackle.core.drm import PlayReady, Widevine

    keys = resolver(
        memory_vaults(), cdm=None, cdm_for=lambda system, quality=None: None, source=remote_keys(server_cdm=False)
    )
    drm_class = PlayReady if system == "playready" else Widevine
    drm = drm_class.__new__(drm_class)
    drm.content_keys = {}
    with pytest.raises(click.ClickException, match="No CDM configured for TEST"):
        prepare(keys, drm, NEW)


NULL = UUID("0b3e2d1c4a5f46e7b8c9d0e1f2a3b4c5")


def test_a_null_key_from_the_server_licence_is_dropped():
    vaults = memory_vaults()
    drm = run_prepare(vaults, [NEW], {NEW: "k_new", NULL: "0" * 32}, track_kid=NEW)
    assert drm.content_keys == {NEW: "k_new"}
    assert vaults.vaults[0].added == {NEW: "k_new"}
    assert NULL not in ContentKeyResolver.LICENSE_KEY_CACHE


def test_a_null_key_from_the_batch_licence_is_dropped():
    vaults = memory_vaults()
    held = HeldKeys({NEW: "k_new", NULL: "0" * 32}, kids=(NEW,))
    keys = make_resolver(vaults, MemoryKeySource(batch=KeyBatch({"vid": held})))
    track = SimpleNamespace(id="vid", drm=None)

    batch(keys, SimpleNamespace(tracks=[track]))

    assert track.drm[0].content_keys == {NEW: "k_new"}
    assert vaults.vaults[0].added == {NEW: "k_new"}
    assert NULL not in ContentKeyResolver.LICENSE_KEY_CACHE
