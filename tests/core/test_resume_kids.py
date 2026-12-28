"""A resumed track checks the content keys of the segments that an earlier run decrypted.

Run 1 fails before a check of the content key of KID2, and its decrypted output names no KID. Run 2 must know which
segments took KID2, flag the wrong vault key and license it again. The media is CENC from Shaka Packager.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import wait
from importlib import import_module
from typing import Any

import pytest
import requests

from tests.core import test_early_key_check as early
from tests.core.test_early_key_check import (
    KEY2,
    KID2,
    UNUSED,
    UNUSED_KEY,
    Cdm,
    Run,
    Vault,
    clear_output,
    clips,
    rows,
    samples,
    server,
)
from tests.core.test_engine_merge import KEY, KID, SEGMENTS, WRONG_KEY, engine
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm.segment_decrypt import SegmentDecrypter, SegmentPool
from unshackle.core.drm.verify import CipherKids
from unshackle.core.manifests import segment_pipeline
from unshackle.core.tracks.segment_store import CLEAR, SIDECAR, SegmentStore

__all__ = ["clips", "engine", "server"]

DEADLINE = 30

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt), reason="requires ffmpeg and the packagers"
)


class Licence(Cdm):
    """The CDM, which also records the segment requests before its first licence."""

    def __init__(self, hits: Any) -> None:
        super().__init__({KID: KEY, KID2: KEY2})
        self.hits, self.before = hits, []

    def __call__(self, drm: Any, **kw: Any) -> None:
        self.before = self.before or self.hits()
        super().__call__(drm, **kw)


class Resumed:
    """A track whose segments ``own`` take KID2. Run 1 fails on segment ``missing`` once it holds segment ``last``."""

    def __init__(
        self, monkeypatch, server, clips, tmp_path, kind, mode, own, missing, last, key2=WRONG_KEY, named=(KID, KID2)
    ) -> None:
        self.named = named
        early.set_mode(monkeypatch, "engine" if mode == "engine" else "pool")
        monkeypatch.setattr(config, "merge_segments", mode != "files")
        monkeypatch.setattr(config, "continue_downloads", True)
        monkeypatch.setattr(import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
        self.monkeypatch, self.server, self.tmp_path, self.kind = monkeypatch, server, tmp_path, kind
        self.paths = [f"/x/{i * 20000000}.m4s" if kind == "ism" else f"/x/seg{i}.m4s" for i in range(SEGMENTS)]
        init, plain = clips["cenc"]
        self.media = init, [clips["rotated"][1][i] if i in own else plain[i] for i in range(SEGMENTS)]
        self.sidecar = tmp_path / f"x.mp4_segments{SIDECAR}"

        held = threading.Event()
        parser, build = early.BUILD[kind]

        def without(srv: Any, media: Any, at: str) -> Any:
            track = build(srv, media, at)
            srv.routes.pop(self.paths[missing])
            return track

        def spy(real: Any) -> Any:
            def known(kids: CipherKids, index: int, *args: Any) -> Any:
                result = real(kids, index, *args)
                if index == last:
                    held.set()
                return result

            return known

        server.gates[self.paths[missing]] = lambda: held.wait(DEADLINE)
        with monkeypatch.context() as patch:
            patch.setitem(early.BUILD, kind, (parser, without))
            patch.setattr(CipherKids, "add", spy(CipherKids.add))
            patch.setattr(CipherKids, "read", spy(CipherKids.read))
            with pytest.raises(requests.HTTPError):
                self.download(Vault(tmp_path / "v.db", {KID: KEY, KID2: key2}))
        assert held.is_set() and self.flags == []
        server.gates.clear()
        server.hits.clear()
        DOWNLOAD_CANCELLED.clear()

    def download(self, vault: Vault, cdm: Cdm | None = None) -> bytes:
        run = Run(self.monkeypatch, vault, cdm=cdm)
        return run.download(self.kind, self.server, self.media, self.tmp_path, "x", *self.named, workers=2).read_bytes()

    @property
    def flags(self) -> list[tuple]:
        return rows(self.tmp_path / "v.db")["flags"]

    @property
    def decrypted(self) -> set[int]:
        """The segments that run 1 left decrypted: in its output or in a .clear file."""
        merged = json.loads(self.sidecar.read_text()).get("merge", (0, 0))[0]
        return {*range(merged), *(int(path.stem) for path in self.tmp_path.rglob(f"*{CLEAR}"))}

    def hits(self) -> list[int]:
        return [self.server.hits[path] for path in self.paths]

    def finish(self) -> tuple[bytes, Licence]:
        cdm = Licence(self.hits)
        return self.download(Vault(self.tmp_path / "v.db", {}), cdm), cdm


CASES = [
    *[pytest.param(*p, (3, 4), 5, 4, id="-".join(p) + "-merged") for p in [("hls", "engine"), ("hls", "pool")]],
    pytest.param("ism", "engine", (3, 4), 5, 4, id="ism-engine-merged"),
    pytest.param("hls", "files", (3, 4), 5, 4, id="hls-files"),
    *[
        pytest.param(kind, mode, (5,), 4, 5, id=f"{kind}-{mode}-kept-file")
        for kind, mode in [("dash", "engine"), ("dash", "pool"), ("dash", "files"), ("hls", "engine"), ("hls", "pool")]
    ],
]


@pytest.mark.parametrize("kind, mode, own, missing, last", CASES)
def test_a_wrong_key_of_a_segment_from_the_run_before_is_flagged_and_licensed(
    server, clips, tmp_path, monkeypatch, kind, mode, own, missing, last
):
    track = Resumed(monkeypatch, server, clips, tmp_path, kind, mode, own, missing, last)
    assert set(own) <= track.decrypted
    output, cdm = track.finish()
    assert track.flags == [("TEST", KID2.hex, WRONG_KEY, "local")]
    assert cdm.calls == [KID2]
    assert [cdm.before[i] for i in (*own, missing)] == [0] * len(own) + [1]
    assert samples(output) == samples(clear_output(clips["cenc"], tmp_path))


@pytest.mark.parametrize("kind, mode, own, missing, last", CASES)
def test_right_keys_resume_with_no_request_for_a_decrypted_segment(
    server, clips, tmp_path, monkeypatch, kind, mode, own, missing, last
):
    track = Resumed(monkeypatch, server, clips, tmp_path, kind, mode, own, missing, last, key2=KEY2)
    output, cdm = track.finish()
    assert track.flags == [] and cdm.calls == []
    assert [track.hits()[i] for i in (*own, missing)] == [0] * len(own) + [1]
    assert samples(output) == samples(clear_output(clips["cenc"], tmp_path))


@pytest.mark.parametrize("named", [(KID,), (KID, UNUSED)], ids=["", "unused-kid"])
@pytest.mark.parametrize("mode", ["pool", "files"])
@pytest.mark.parametrize("kind, own, missing, last", [("hls", (3, 4), 5, 4), ("dash", (5,), 4, 5)], ids=["hls", "dash"])
def test_a_segment_with_a_kid_that_only_its_fragment_names_downloads_again(
    server, clips, tmp_path, monkeypatch, kind, own, missing, last, mode, named
):
    """Run 2 has no content key for that KID until a segment asks for it, so it cannot check the decrypted one."""
    Vault(tmp_path / "v.db", {UNUSED: UNUSED_KEY})
    track = Resumed(monkeypatch, server, clips, tmp_path, kind, mode, own, missing, last, named=named)
    assert set(own) <= track.decrypted
    output, cdm = track.finish()
    assert track.flags == [("TEST", KID2.hex, WRONG_KEY, "local")]
    assert cdm.calls == [KID2]
    assert [cdm.before[i] for i in (*own, missing)] == [1] * (len(own) + 1)
    assert samples(output) == samples(clear_output(clips["cenc"], tmp_path))


def test_the_kid_of_the_init_counts_as_a_kid_of_the_track(clips, tmp_path):
    """The digest of the content keys covers it, although the PSSH names another KID."""
    drm = early.widevine(UNUSED)
    drm.content_keys = {KID: KEY, KID2: KEY2}
    pool = SegmentDecrypter(drm, clips["cenc"][0], tmp_path)
    pool.close()
    assert pool.track_keys == [f"{KID.hex}:{KEY}"]


@pytest.mark.parametrize("mode", ["engine", "pool", "files"])
def test_decrypted_segments_of_a_sidecar_with_no_kids_download_again(server, clips, tmp_path, monkeypatch, mode):
    track = Resumed(monkeypatch, server, clips, tmp_path, "hls", mode, (3, 4), 5, 4)
    record = json.loads(track.sidecar.read_text())
    del record["kids"]
    track.sidecar.write_text(json.dumps(record))
    output, cdm = track.finish()
    assert track.flags == [("TEST", KID2.hex, WRONG_KEY, "local")] and cdm.calls == [KID2]
    assert cdm.before == [1] * SEGMENTS
    assert samples(output) == samples(clear_output(clips["cenc"], tmp_path))


def test_a_killed_download_keeps_the_kids_of_its_decrypted_files(server, clips, tmp_path, monkeypatch):
    """A kill runs no cleanup, so only the records of the download loop count."""
    record, submit = SegmentStore.record_kids, SegmentPool.submit

    def decrypt_now(self, *args):
        wait([future := submit(self, *args)])
        return future

    monkeypatch.setattr(segment_pipeline, "KIDS_EVERY", 0.0)
    with monkeypatch.context() as patch:
        patch.setattr(SegmentPool, "submit", decrypt_now)
        patch.setattr(SegmentStore, "record_kids", lambda self, every=None: every is None or record(self, every))
        track = Resumed(monkeypatch, server, clips, tmp_path, "hls", "files", (3, 4), 5, 4)
    output, cdm = track.finish()
    assert cdm.before[2:] == [0, 0, 0, 1] and cdm.calls == [KID2]
    assert samples(output) == samples(clear_output(clips["cenc"], tmp_path))
