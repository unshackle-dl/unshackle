"""A Smooth Streaming fragment that sets its own KID in the override header of its PIFF sample encryption box.

The media is CENC from Shaka Packager: some fragments of the track take another KID and content key than the rest, and
each test compares the decrypted samples with those of the clip that nothing encrypted.
"""

from __future__ import annotations

import struct
import subprocess
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest
import requests

from tests.core.key_resolver import MemoryVault, StandInCdm, key_table, resolver, vaults_of
from tests.core.test_early_key_check import KEY2, KID2, Media, Run, ism_track, package, samples, server, widevine
from tests.core.test_engine_merge import KEY, KID, SEGMENTS, engine, make_ctx, smooth_fragment, splice
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper
from unshackle.core.drm import CustomDRM, verify
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.drm.custom import PEER_KEYS, decrypt_with_keys
from unshackle.core.import_service import ImportService
from unshackle.core.manifests import ISM, segment_pipeline
from unshackle.core.manifests.ism_init import PIFF_SENC_UUID, piff_senc_to_cenc

__all__ = ["engine", "server"]

KID3 = UUID(int=3)
OWN = (1, 3, 4)

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt and helper.locate()),
    reason="requires ffmpeg, the packagers and boltcutter",
)


def override(fragment: bytes, kid: UUID) -> bytes:
    """A Smooth Streaming fragment whose PIFF box sets AES-CTR, an 8-byte IV and kid for its samples."""
    at = fragment.index(PIFF_SENC_UUID) + 16
    size = struct.unpack_from(">I", fragment, at - 24)[0] + 20
    header = bytes([0, 0, 0, fragment[at + 3] | 1, 0, 0, 1, 8]) + kid.bytes
    return splice(fragment, at - 24, at + 4, struct.pack(">I", size) + b"uuid" + PIFF_SENC_UUID + header)


@pytest.fixture(scope="module")
def clips(tmp_path_factory) -> dict[str, Any]:
    """The clear samples of the clip, the clip with KID, and its fragments where OWN take KID2 in an override."""
    tmp = tmp_path_factory.mktemp("own-kid")
    first, second = package(tmp, KID, KEY), package(tmp, KID2, KEY2)
    subprocess.run(
        [str(binaries.ShakaPackager), f"in={tmp / 'src.mp4'},stream=video,output={tmp / 'clear.mp4'}"]
        + ["--segment_duration", "2", "--fragment_duration", "2"],
        check=True,
        capture_output=True,
    )
    mixed = [
        override(smooth_fragment(second[1][i]), KID2) if i in OWN else smooth_fragment(first[1][i])
        for i in range(SEGMENTS)
    ]
    return {"clear": samples((tmp / "clear.mp4").read_bytes()), "first": first, "mixed": mixed}


def refuse_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """boltcutter refuses each merge, so the track goes to the merge of unshackle."""
    job = segment_pipeline.Engine.job
    monkeypatch.setattr(segment_pipeline.Engine, "job", lambda self, *a: {**job(self, *a), "init": "00" * 16})


def serve(server: Any, clips: dict[str, Any], fragments: list[bytes] | None = None) -> Any:
    """The track, with the fragments served in place of those of the clip with KID."""
    media: Media = clips["first"]
    track = ism_track(server, media, "ism")
    for i, fragment in enumerate(fragments or clips["mixed"]):
        server.routes[f"/ism/{i * 20000000}.m4s"] = fragment
    track.drm = [widevine(KID)]
    return track


def both_keys(drm: Any, **kw: Any) -> None:
    drm.content_keys.update({KID: KEY, KID2: KEY2})


def download(track: Any, tmp_path: Path, licence: Any = None, name: str = "track.mp4") -> bytes:
    ctx = make_ctx(tmp_path, name)
    ctx.license_widevine = licence or both_keys
    ISM.download_track(track, ctx)
    return ctx.save_path.read_bytes()


@pytest.mark.parametrize("decryption", ["boltcutter", "mp4decrypt", "shaka"])
@pytest.mark.parametrize("rolling", [False, True], ids=["post-merge", "rolling"])
def test_a_fragment_with_its_own_kid_decrypts_with_the_content_key_of_that_kid(
    server, clips, tmp_path, monkeypatch, rolling, decryption
):
    monkeypatch.setattr(config, "merge_segments", rolling)
    monkeypatch.setattr(config, "decryption", decryption)
    refuse_engine(monkeypatch)
    assert samples(download(serve(server, clips), tmp_path)) == clips["clear"]


def test_the_merge_of_boltcutter_decrypts_a_fragment_with_the_content_key_of_its_own_kid(server, clips, tmp_path):
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = both_keys
    ISM.download_track(serve(server, clips), ctx)
    assert samples(ctx.save_path.read_bytes()) == clips["clear"]
    assert "Decrypting" not in ctx.statuses


@pytest.mark.parametrize("decryption", ["boltcutter", "mp4decrypt"])
def test_an_override_that_names_the_kid_of_the_track_changes_no_byte(server, clips, tmp_path, monkeypatch, decryption):
    monkeypatch.setattr(config, "merge_segments", False)
    monkeypatch.setattr(config, "decryption", decryption)
    plain = [smooth_fragment(segment) for segment in clips["first"][1]]
    named = [override(fragment, KID) for fragment in plain]
    for fragment in (*plain, *named):
        assert piff_senc_to_cenc(fragment, 8, KID) == piff_senc_to_cenc(fragment, 8) != fragment
    outputs = [
        download(serve(server, clips, fragments), tmp_path, name=f"{i}.mp4")
        for i, fragments in enumerate((plain, named))
    ]
    assert samples(outputs[0]) == samples(outputs[1]) == clips["clear"]


@pytest.mark.parametrize("decryption", ["boltcutter", "mp4decrypt"])
@pytest.mark.parametrize("rolling", [False, True], ids=["post-merge", "rolling"])
def test_a_kid_with_no_content_key_stops_the_track_with_one_line(
    server, clips, tmp_path, monkeypatch, rolling, decryption
):
    monkeypatch.setattr(config, "merge_segments", rolling)
    monkeypatch.setattr(config, "decryption", decryption)
    with pytest.raises(click.ClickException) as raised:
        download(serve(server, clips), tmp_path, lambda drm, **kw: drm.content_keys.update({KID: KEY}))
    assert str(raised.value) == f"No content key for KID {KID2.hex} of track.mp4"


def test_no_boltcutter_for_a_fragment_with_its_own_kid_stops_the_track_with_one_line(
    server, clips, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "merge_segments", False)
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    monkeypatch.setattr(segment_pipeline, "decrypt_track", lambda drm, path, *a, **kw: whole_file(drm, path))

    def whole_file(drm: Any, path: Path) -> None:
        monkeypatch.setattr(helper, "locate", lambda: None)
        drm.decrypt(path)

    with pytest.raises(click.ClickException) as raised:
        download(serve(server, clips), tmp_path)
    assert str(raised.value) == (
        f"Only boltcutter decrypts the fragments of KID {KID2.hex} in track.mp4: no boltcutter binary"
    )


def test_the_whole_file_decrypt_licenses_the_kid_that_a_fragment_sets(server, clips, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "merge_segments", False)
    keys = resolver(vaults_of(MemoryVault({KID: KEY})))
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    asked: list[UUID | None] = []

    def licence(drm: Any, track_kid: UUID | None = None, **kw: Any) -> None:
        asked.append(track_kid)
        drm.content_keys.update({KID: KEY} if track_kid == KID else {KID2: KEY2})

    assert samples(download(serve(server, clips), tmp_path, licence)) == clips["clear"]
    assert asked == [KID, KID2]


def test_the_early_test_and_the_end_check_pass_the_right_vault_keys(server, clips, tmp_path, monkeypatch):
    refuse_engine(monkeypatch)
    vault = MemoryVault({KID: KEY, KID2: KEY2})
    run = Run(monkeypatch, vault)
    track = serve(server, clips)
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = run.keys.licence_for(track, None, key_table())
    ISM.download_track(track, ctx)
    run.vaults.wait_writes()
    assert run.early
    assert not vault.told and not run.cdm.calls
    assert samples(ctx.save_path.read_bytes()) == clips["clear"]


def test_a_peer_with_the_content_keys_only_decrypts_the_fragment_of_another_kid(clips, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    source, target = tmp_path / "enc.mp4", tmp_path / "dec.mp4"
    source.write_bytes(clips["first"][0] + b"".join(clips["mixed"]))
    drm = CustomDRM(PEER_KEYS.id, kids=[KID])
    drm.content_keys.update({KID: KEY, KID2: KEY2})
    drm.fragment_kids.add(KID2)
    decrypt_with_keys(drm, source, target)
    assert samples(target.read_bytes()) == clips["clear"]


class OneLicence(StandInCdm):
    """A CDM whose licence carries the content keys of KID and KID2; it counts its challenges."""

    def __init__(self) -> None:
        self.challenges = 0

    def get_license_challenge(self, session_id: bytes, pssh: Any) -> bytes:
        self.challenges += 1
        return b"challenge"

    def parse_license(self, session_id: bytes, licence: Any) -> None:
        pass

    def get_keys(self, session_id: bytes, type_: Any = None) -> list:
        return [SimpleNamespace(kid=kid, key=bytes.fromhex(key)) for kid, key in ((KID, KEY), (KID2, KEY2))]


@pytest.mark.parametrize("system", ["widevine", "playready"])
def test_a_licence_runs_for_a_fragment_kid_when_the_track_has_its_content_key(system):
    drm, cdm = drm_stub(system, [KID.hex]), OneLicence()
    drm.content_keys[KID] = KEY
    drm.fragment_kids.add(KID2)
    for _ in range(2):
        drm.get_content_keys(cdm, certificate=lambda **_: None, licence=lambda **_: "<License>")
    assert drm.content_keys == {KID: KEY, KID2: KEY2}
    assert cdm.challenges == 1


def test_an_import_gives_a_fragment_kid_its_exported_content_key(monkeypatch):
    service, drm = object.__new__(ImportService), widevine(KID)
    monkeypatch.setattr(service, "key_pool", lambda: {KID2: KEY2}, raising=False)
    drm.content_keys[KID] = KEY
    drm.fragment_kids.update({KID2, KID3})
    track = SimpleNamespace(id="video", drm=[drm])
    held = service.license_track(track, drm, KID2)
    assert held is not None and held.keys == {KID2: KEY2}
    drm.content_keys.update(held.keys)
    with pytest.raises(click.ClickException, match=f"KID {KID3.hex},"):
        service.license_track(track, drm, KID3)


def test_a_resumed_merge_keeps_the_kid_of_a_fragment_from_the_run_before(server, clips, tmp_path, monkeypatch):
    """The kept output can hold bytes past its checkpoint."""
    monkeypatch.setattr(import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(config, "decryption", "mp4decrypt")
    fragments = [clips["mixed"][i] if i in (1, 4) else smooth_fragment(clips["first"][1][i]) for i in range(SEGMENTS)]
    track = serve(server, clips, fragments)
    body = server.routes.pop("/ism/60000000.m4s")
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.max_workers = 1
    ctx.license_widevine = both_keys
    with pytest.raises(requests.HTTPError):
        ISM.download_track(track, ctx)
    DOWNLOAD_CANCELLED.clear()
    server.routes["/ism/60000000.m4s"] = body
    server.hits.clear()
    with ctx.save_path.open("ab") as output:
        output.write(struct.pack(">I4s", 1 << 20, b"moof"))
    ISM.download_track(serve(server, clips, fragments), ctx)
    assert not server.hits["/ism/20000000.m4s"]
    assert samples(ctx.save_path.read_bytes()) == clips["clear"]
