"""The segment store through its interface: the identity digest, the resume verdict, the sidecar lifecycle,
and a resume across two runs of the HLS and ISM parsers."""

from __future__ import annotations

import importlib
import json
import shutil
from collections import Counter
from pathlib import Path
from uuid import UUID

import pytest
import requests

from tests.core.test_hls_kid_from_init import KEY_LINE, no_kid_pssh
from tests.core.test_kid_windows import box
from tests.core.test_rolling_merge_hls_ism import INIT, PARTS, hls_track, ism_track, make_ctx
from tests.core.test_rolling_merge_hls_ism import no_cancel as no_cancel  # noqa: F401
from tests.core.test_rolling_merge_hls_ism import no_decrypt
from tests.core.test_rolling_merge_hls_ism import no_ffprobe as no_ffprobe  # noqa: F401
from tests.core.test_rolling_merge_hls_ism import server as server  # noqa: F401
from tests.core.test_rolling_merge_hls_ism import widevine
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import ClearKey, ClearKeyCENC
from unshackle.core.drm.verify import CipherKids
from unshackle.core.manifests import HLS, ISM
from unshackle.core.manifests import hls as hls_module
from unshackle.core.temp import RESUME_STASH, task_temp_dir
from unshackle.core.tracks import Video
from unshackle.core.tracks.segment_store import DownloadMode, SegmentStore, fingerprint

MPD = "https://cdn/manifest.mpd"
SEGMENTS = [
    ("https://cdn/media.mp4", "863-1999"),
    ("https://cdn/media.mp4", "2000-3999"),
    ("https://cdn/media.mp4", "4000-5999"),
]
RESUMABLE = DownloadMode()
KID = UUID(int=1)
KEPT = box(b"mdat", b"\xee" * 10)
KEY_ARGS = ["--key", f"{KID.hex}:{'00' * 16}"]


def make_track(descriptor: Video.Descriptor = Video.Descriptor.DASH) -> Video:
    return Video(url=MPD, language="en", descriptor=descriptor)


def make_store(tmp_path: Path, descriptor: Video.Descriptor = Video.Descriptor.DASH) -> SegmentStore:
    return SegmentStore(make_track(descriptor), tmp_path / "Video_x.mp4_segments")


@pytest.fixture
def keep(monkeypatch):
    monkeypatch.setattr(config, "continue_downloads", True)


def test_rotating_query_token_ignored():
    tokenised = [(f"{url}?token=abc123&expires=999", rng) for url, rng in SEGMENTS]
    assert fingerprint(f"{MPD}?auth=xyz", tokenised) == fingerprint(MPD, SEGMENTS)


def test_changed_byte_range_changes_digest():
    changed = [SEGMENTS[0], ("https://cdn/media.mp4", "2000-4000"), SEGMENTS[2]]
    assert fingerprint(MPD, changed) != fingerprint(MPD, SEGMENTS)


def test_query_carried_identity_is_not_collapsed():
    a = [("https://cdn/seg?t=0", None), ("https://cdn/seg?t=100", None)]
    b = [("https://cdn/seg?t=0", None), ("https://cdn/seg?t=200", None)]
    assert fingerprint(MPD, a) != fingerprint(MPD, b)


def test_extra_inputs_change_digest():
    assert fingerprint(MPD, SEGMENTS, extra=["100", "3"]) != fingerprint(MPD, SEGMENTS)


def test_open_keeps_segments_only_for_the_same_identity(tmp_path, keep):
    store = make_store(tmp_path)
    assert store.open(MPD, SEGMENTS, mode=RESUMABLE) is False
    (store.save_dir / "0.mp4").write_bytes(b"segment")

    assert store.open(MPD, SEGMENTS, mode=RESUMABLE) is True
    assert (store.save_dir / "0.mp4").read_bytes() == b"segment"

    assert store.open(MPD, SEGMENTS[:2], mode=RESUMABLE) is False
    assert store.save_dir.is_dir() and not list(store.save_dir.iterdir())


@pytest.mark.parametrize(
    "content", ["{not json", json.dumps({"version": 1}), "[]"], ids=["malformed", "no-digest", "list"]
)
def test_a_bad_sidecar_starts_clean(tmp_path, keep, content):
    store = make_store(tmp_path)
    store.save_dir.mkdir()
    (store.save_dir / "0.mp4").write_bytes(b"segment")
    store.sidecar.write_text(content, encoding="utf-8")

    assert store.open(MPD, SEGMENTS, mode=RESUMABLE) is False
    assert not (store.save_dir / "0.mp4").exists()


def test_a_mode_that_cannot_resume_withdraws_the_sidecar(tmp_path, keep):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=RESUMABLE)
    (store.save_dir / "0.mp4").write_bytes(b"decrypted in place")

    assert store.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True, stateful_merge=True)) is False
    assert not store.sidecar.exists()
    assert store.open(MPD, SEGMENTS, mode=RESUMABLE) is False


@pytest.mark.parametrize(
    "descriptor, mode, resumable",
    [
        (Video.Descriptor.DASH, RESUMABLE, True),
        (Video.Descriptor.DASH, DownloadMode(segment_keys=KEY_ARGS), True),
        (Video.Descriptor.DASH, DownloadMode(rolling_merge=True), True),
        (Video.Descriptor.DASH, DownloadMode(rolling_merge=True, stateful_merge=True), False),
        (Video.Descriptor.DASH, DownloadMode(stateful_merge=True), True),
        (Video.Descriptor.DASH, DownloadMode(drm=ClearKeyCENC(kids=[KID])), True),
        (Video.Descriptor.ISM, RESUMABLE, True),
        (Video.Descriptor.ISM, DownloadMode(rolling_merge=True), True),
        (Video.Descriptor.HLS, DownloadMode(segment_keys=KEY_ARGS, rolling_merge=True, drm=widevine()), True),
        (Video.Descriptor.HLS, RESUMABLE, True),
        (Video.Descriptor.HLS, DownloadMode(drm=widevine()), True),
        (Video.Descriptor.HLS, DownloadMode(aes128=True), False),
        (Video.Descriptor.HLS, DownloadMode(drm=ClearKeyCENC(kids=[KID])), False),
        (Video.Descriptor.HLS, DownloadMode(drm=ClearKey(key=bytes(16))), False),
        (Video.Descriptor.HLS, DownloadMode(segment_keys=KEY_ARGS, drm=ClearKey(key=bytes(16))), True),
    ],
    ids=[
        "dash",
        "dash-segment-decrypt",
        "dash-rolling",
        "dash-rolling-stateful",
        "dash-stateful-post-merge",
        "dash-clearkey-cenc",
        "ism",
        "ism-rolling",
        "hls-segment-decrypt-rolling",
        "hls",
        "hls-widevine",
        "hls-aes128",
        "hls-clearkey-cenc",
        "hls-clearkey",
        "hls-segment-decrypt-other-drm",
    ],
)
def test_resume_verdict(tmp_path, keep, descriptor, mode, resumable):
    assert make_store(tmp_path, descriptor).resumable(mode) is resumable


def test_no_resume_with_the_option_off(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "continue_downloads", False)
    store = make_store(tmp_path)
    assert store.resumable(RESUMABLE) is False
    store.open(MPD, SEGMENTS, mode=RESUMABLE)
    assert not store.sidecar.exists()


@pytest.mark.parametrize("rewrites", [False, True], ids=["reads", "rewrites"])
def test_merging_drops_control_files_and_keeps_segments(tmp_path, keep, rewrites):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=DownloadMode(merge_rewrites=rewrites))
    (store.save_dir / "segments").mkdir()
    (store.save_dir / "0.mp4").write_bytes(b"segment")
    (store.save_dir / "0.mp4.h.!dev").write_bytes(b"superseded")
    (store.save_dir / "segments" / "1.ts.!dev").write_bytes(b"superseded")

    store.merging()

    assert (store.save_dir / "0.mp4").exists()
    assert not list(store.save_dir.rglob("*.!dev"))
    assert store.sidecar.exists() is not rewrites


def test_a_file_the_wipe_left_gets_no_sidecar(tmp_path, keep, monkeypatch):
    store = make_store(tmp_path)
    store.save_dir.mkdir()
    (store.save_dir / "0.mp4").write_bytes(b"locked")
    monkeypatch.setattr(shutil, "rmtree", lambda *a, **kw: None)

    assert store.open(MPD, SEGMENTS, mode=RESUMABLE) is False
    assert not store.sidecar.exists()


def test_the_store_never_removes_a_directory_it_does_not_own(tmp_path, keep):
    store = SegmentStore(make_track(Video.Descriptor.URL), tmp_path, tmp_path / "Video_x.mp4")
    assert store.resumable(RESUMABLE) is False
    (tmp_path / "other.mp4").write_bytes(b"other")

    for clean_up in (store.complete, store.restore, store.abandon):
        store.output.write_bytes(b"output")
        clean_up()
        assert store.output.exists() is (clean_up == store.complete)

    assert (tmp_path / "other.mp4").exists()


def test_complete_removes_the_directory_and_sidecar(tmp_path, keep):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=RESUMABLE)
    (store.save_dir / "stray.mp4.!dev").write_bytes(b"late hedge")

    store.complete()

    assert not store.save_dir.exists()
    assert not store.sidecar.exists()
    store.complete()


def test_open_keeps_decrypted_segments_only_for_the_same_keys(tmp_path, keep):
    keys = DownloadMode(segment_keys=KEY_ARGS)
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=keys)
    (store.save_dir / "0.clear").write_bytes(b"decrypted")
    (store.save_dir / "0.mp4").write_bytes(b"left by a stopped decrypt")
    (store.save_dir / "1.mp4").write_bytes(b"downloaded")

    again = make_store(tmp_path)
    assert again.open(MPD, SEGMENTS, mode=keys) is True
    assert again.clear == {0: store.save_dir / "0.clear"} and again.skip == {0}
    again.merging()
    assert sorted(p.name for p in store.save_dir.iterdir()) == ["0.clear", "1.mp4"]

    (store.save_dir / "0.mp4").write_bytes(b"left by a stopped decrypt")
    other = make_store(tmp_path)
    assert other.open(MPD, SEGMENTS, mode=DownloadMode(segment_keys=["--key", "other"])) is True
    assert other.clear == {} and other.skip == frozenset()
    assert sorted(p.name for p in store.save_dir.iterdir()) == ["0.mp4", "1.mp4"]


@pytest.mark.parametrize(
    "mode, output, cursor",
    [
        (DownloadMode(rolling_merge=True), b"x" * 50, 2),
        (DownloadMode(rolling_merge=True), b"x" * 49, 0),
        (DownloadMode(), b"x" * 50, 0),
        (DownloadMode(rolling_merge=True, segment_keys=KEY_ARGS), b"x" * 50, 0),
    ],
    ids=["kept", "short-output", "no-rolling-merge", "other-keys"],
)
def test_a_checkpoint_counts_only_for_its_merge(tmp_path, keep, mode, output, cursor):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True))
    for i in range(3):
        (store.save_dir / f"{i}.mp4").write_bytes(b"segment")
    (tmp_path / "Video_x.mp4").write_bytes(output)
    assert store.checkpoint(2, 50)

    again = make_store(tmp_path)
    assert again.open(MPD, SEGMENTS, mode=mode) is True
    assert (again.cursor, again.skip) == (cursor, frozenset(range(cursor)))
    assert json.loads(again.sidecar.read_text()).get("merge") == ([2, 50] if cursor else None)
    assert sorted(p.name for p in store.save_dir.iterdir()) == [f"{i}.mp4" for i in range(cursor, 3)]


def kid_mode(*known: int, rolling: bool = True) -> DownloadMode:
    """A mode that decrypts segments and maps their KIDs, with the KIDs that this run read for the segments ``known``."""
    kids = CipherKids(b"")
    for index in known:
        kids.add(index, [[KID.hex], []])
    return DownloadMode(segment_keys=KEY_ARGS, kids=kids, rolling_merge=rolling)


def kids_of(mode: DownloadMode) -> dict[int, list[set[UUID]]]:
    assert mode.kids is not None
    return mode.kids.segments


def test_a_resumed_run_gets_the_kids_of_the_decrypted_segments_on_disk(tmp_path, keep):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=kid_mode(0, 1, 2, 4, 5))
    store.output.write_bytes(b"x" * 50)
    (store.save_dir / "4.clear").write_bytes(b"decrypted")
    (store.save_dir / "5.mp4").write_bytes(b"ciphertext")
    assert store.checkpoint(2, 50)
    trafs = [[KID.hex], []]
    assert json.loads(store.sidecar.read_text())["kids"] == [[0, 1, trafs], [4, 4, trafs]]

    mode = kid_mode()
    again = make_store(tmp_path)
    again.open(MPD, SEGMENTS, mode=mode)
    assert again.skip == {0, 1, 4}
    assert kids_of(mode) == {index: [{KID}, set()] for index in (0, 1, 4)}
    assert json.loads(again.sidecar.read_text())["kids"] == [[0, 1, trafs], [4, 4, trafs]]


@pytest.mark.parametrize(
    "kids, clear",
    [
        (None, set()),
        ("torn", set()),
        ([[0, 4, [["not hex"]]]], set()),
        ([[0, 4, [[7]]]], set()),
        ([[1, 4, [[KID.hex]]]], {4}),
    ],
    ids=["old-sidecar", "no-runs", "no-kid", "number", "gap-in-the-output"],
)
def test_a_decrypted_segment_with_no_kid_record_goes_and_ciphertext_stays(tmp_path, keep, kids, clear):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=kid_mode(0, 1, 4))
    store.output.write_bytes(b"x" * 50)
    (store.save_dir / "4.clear").write_bytes(b"decrypted")
    (store.save_dir / "5.mp4").write_bytes(b"ciphertext")
    assert store.checkpoint(2, 50)
    record = json.loads(store.sidecar.read_text())
    store.sidecar.write_text(json.dumps({**record, "kids": kids}))

    mode = kid_mode()
    again = make_store(tmp_path)
    assert again.open(MPD, SEGMENTS, mode=mode) is True
    assert (again.cursor, again.skip, set(kids_of(mode))) == (0, clear, clear)
    assert (store.save_dir / "4.clear").exists() is bool(clear) and (store.save_dir / "5.mp4").exists()


@pytest.mark.parametrize("write", [SegmentStore.record_kids, SegmentStore.merging])
def test_the_kids_of_decrypted_files_are_recorded_during_the_download_and_before_the_merge(tmp_path, keep, write):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=kid_mode(0, rolling=False))
    (store.save_dir / "0.clear").write_bytes(b"decrypted")
    store.record_kids(every=60)
    assert json.loads(store.sidecar.read_text())["kids"] == []
    write(store)
    assert json.loads(store.sidecar.read_text())["kids"] == [[0, 0, [[KID.hex], []]]]


@pytest.mark.parametrize(
    "kid, kept", [(KID, {0}), (UUID(bytes_le=KID.bytes), {0}), (UUID(int=0), {0}), (UUID(int=2), set())]
)
def test_a_decrypted_segment_stays_only_when_the_key_digest_covers_its_kids(tmp_path, keep, kid, kept):
    mode = kid_mode(rolling=False)
    mode.kids.add(0, [[kid.hex]])
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=mode)
    (store.save_dir / "0.clear").write_bytes(b"decrypted")
    store.record_kids()
    again = make_store(tmp_path)
    again.open(MPD, SEGMENTS, mode=kid_mode(rolling=False))
    assert again.skip == kept


def test_a_refused_merge_drops_the_kid_record_with_the_decrypted_data(tmp_path, keep):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=kid_mode(0, 1))
    store.output.write_bytes(b"x" * 50)
    assert store.checkpoint(1, 50)
    store.merge_refused()
    store.record_kids()
    assert not {"kids", "merge"} & json.loads(store.sidecar.read_text()).keys()


def test_no_record_comes_back_after_a_rewrite_withdrew_the_sidecar(tmp_path, keep):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=kid_mode(0, 1))
    store.output.write_bytes(b"x" * 50)
    store.rewriting()
    store.record_kids()
    store.merge_failed(OSError("EXAMPLE"), 2, 50)
    assert not store.sidecar.exists() and not store.output.exists()


def test_cut_back_leaves_the_checkpoint_or_no_output(tmp_path, keep):
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True))
    store.output.write_bytes(b"x" * 80)
    assert store.checkpoint(2, 50)

    again = make_store(tmp_path)
    again.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True))
    again.cut_back()
    assert store.output.stat().st_size == 50

    again.merge_refused()
    assert not store.output.exists()
    again.cut_back()


@pytest.mark.parametrize("resume", [True, False], ids=["kept", "removed"])
def test_a_failed_merge_keeps_only_an_output_with_a_checkpoint(tmp_path, monkeypatch, resume):
    monkeypatch.setattr(config, "continue_downloads", resume)
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True))
    store.output.write_bytes(b"x" * 50)

    store.merge_failed(OSError("EXAMPLE"), 2, 50)

    assert store.output.exists() is store.sidecar.exists() is resume


def test_a_locked_output_never_replaces_the_error_of_the_download(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "continue_downloads", False)
    store = make_store(tmp_path)

    def locked(self, missing_ok=False):
        raise PermissionError(32, "being used by another process", str(self))

    monkeypatch.setattr(Path, "unlink", locked)
    store.merge_failed(OSError("EXAMPLE"), 1, 10)


def test_a_refused_merge_keeps_the_segment_files_in_a_folder_not_named_after_the_output(tmp_path):
    store = SegmentStore(make_track(Video.Descriptor.URL), tmp_path / "segments")
    store.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True, segment_keys=("k",)))
    (store.save_dir / "0.mp4").write_bytes(b"segment")
    (store.save_dir / "1.clear").write_bytes(b"clear")
    store.merge_refused()
    assert sorted(p.name for p in store.save_dir.iterdir()) == ["0.mp4"]


def test_a_store_that_keeps_nothing_records_no_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "continue_downloads", False)
    store = make_store(tmp_path)
    store.open(MPD, SEGMENTS, mode=DownloadMode(rolling_merge=True))
    assert store.checkpoint(1, 10) is False
    assert not store.sidecar.exists()


@pytest.fixture
def one_attempt(monkeypatch, keep):
    monkeypatch.setattr(config, "merge_segments", False)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)


def two_runs(server, ctx, parser, make, missing: str, segment: Path) -> bytes:
    """Fail the first run on a missing segment, mark a kept segment, and return the output of the second run."""
    route = server.routes.pop(missing)
    with pytest.raises(requests.HTTPError):
        parser.download_track(make(), ctx)
    assert SegmentStore(make(), ctx.save_dir).sidecar.exists()

    segment.write_bytes(KEPT)
    server.routes[missing] = route
    DOWNLOAD_CANCELLED.clear()
    parser.download_track(make(), ctx)
    assert not ctx.save_dir.exists()
    assert not SegmentStore(make(), ctx.save_dir).sidecar.exists()
    return ctx.save_path.read_bytes()


def test_ism_resumes_from_the_kept_segments(server, tmp_path, one_attempt):
    ctx = make_ctx(tmp_path, "ism.mp4")
    ctx.max_workers = 1

    output = two_runs(server, ctx, ISM, lambda: ism_track(server), "/x.ism/part3.m4s", ctx.save_dir / "1.mp4")

    assert KEPT in output
    assert PARTS[1] not in output
    assert output.endswith(PARTS[2] + PARTS[3] + PARTS[4])


def test_hls_resumes_when_the_init_turns_segment_decryption_off(server, tmp_path, monkeypatch, one_attempt):
    monkeypatch.setattr(hls_module, "can_use", lambda drm, decryption, init=None, engine=False: init is None)
    no_decrypt(monkeypatch)

    def make():
        track = hls_track(server, False)
        track.drm = [widevine()]
        return track

    ctx = make_ctx(tmp_path, "hls.mp4")
    ctx.max_workers = 1
    ctx.license_widevine = lambda *a, **kw: None

    output = two_runs(server, ctx, HLS, make, "/part3.m4s", ctx.save_dir / "segments" / "1.m4s")

    assert output == INIT + PARTS[0] + KEPT + b"".join(PARTS[2:])


class Routes(dict):
    """Server routes that count the requests for each path and fail them from a given request on."""

    def __init__(self, routes: dict[str, bytes]) -> None:
        super().__init__(routes)
        self.hits: Counter[str] = Counter()
        self.fail_from: dict[str, int] = {}

    def get(self, path, default=None):
        self.hits[path] += 1
        if path in self.fail_from and self.hits[path] >= self.fail_from[path]:
            return default
        return super().get(path, default)


@pytest.mark.parametrize("encrypted", [False, True], ids=["clear", "widevine"])
def test_hls_resumes_after_a_failure_in_the_merge(server, tmp_path, monkeypatch, one_attempt, encrypted):
    """The init fetch of the merge fails after every segment landed: the next run reuses all of them."""
    no_decrypt(monkeypatch)

    def make():
        track = hls_track(server, False)
        track.drm = [widevine()] if encrypted else []
        return track

    ctx = make_ctx(tmp_path, "hls.mp4")
    ctx.license_widevine = lambda *a, **kw: None

    output = two_runs(server, ctx, HLS, make, "/init.mp4", ctx.save_dir / "segments" / "1.m4s")

    assert output == INIT + PARTS[0] + KEPT + b"".join(PARTS[2:])


def test_hls_never_reuses_segments_after_the_merge_rewrote_them(server, tmp_path, monkeypatch, one_attempt):
    """A failure after the first discontinuity merge leaves no sidecar, so the next run downloads every segment."""
    server.routes = Routes(server.routes)
    ctx = make_ctx(tmp_path, "hls.mp4")
    append = hls_module.append_segment

    def second_block_fails(dst, path, *args, **kwargs):
        if path.stem == "2":
            raise PermissionError("EXAMPLE append failed")
        append(dst, path, *args, **kwargs)

    monkeypatch.setattr(hls_module, "append_segment", second_block_fails)
    with pytest.raises(PermissionError):
        HLS.download_track(hls_track(server, True), ctx)
    assert not SegmentStore(hls_track(server, True), ctx.save_dir).sidecar.exists()

    monkeypatch.setattr(hls_module, "append_segment", append)
    server.routes.hits.clear()
    DOWNLOAD_CANCELLED.clear()
    HLS.download_track(hls_track(server, True), ctx)

    assert ctx.save_path.read_bytes().endswith(INIT + b"".join(PARTS[2:]))
    assert all(server.routes.hits[f"/part{i}.m4s"] == 1 for i in range(len(PARTS)))


def test_hls_never_reuses_segments_after_a_key_change_merged_them(server, tmp_path, monkeypatch, one_attempt):
    """The decrypt of the first key range fails after the merge joined it: the next run starts clean."""
    no_decrypt(monkeypatch)
    decrypt = hls_module.decrypt_track
    server.routes = Routes(server.routes)

    def make():
        track = hls_track(server, False)
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:4", '#EXT-X-MAP:URI="init.mp4"']
        for i in range(len(PARTS)):
            if i in (0, 2):
                lines.append(KEY_LINE.format(pssh=no_kid_pssh(bytes([i]))))
            lines += ["#EXTINF:4.0,", f"part{i}.m4s"]
        server.routes["/media.m3u8"] = "\n".join(lines + ["#EXT-X-ENDLIST"]).encode()
        monkeypatch.setattr(type(track), "get_key_id", lambda self, *a, **kw: KID)
        return track

    def first_range_fails(*args, **kwargs):
        raise PermissionError("EXAMPLE decrypt failed")

    monkeypatch.setattr(hls_module, "decrypt_track", first_range_fails)
    ctx = make_ctx(tmp_path, "hls.mp4")
    ctx.license_widevine = lambda *a, **kw: None
    with pytest.raises(PermissionError):
        HLS.download_track(make(), ctx)
    assert all(server.routes.hits[f"/part{i}.m4s"] == 1 for i in range(len(PARTS)))
    assert not SegmentStore(make(), ctx.save_dir).sidecar.exists()

    monkeypatch.setattr(hls_module, "decrypt_track", decrypt)
    server.routes.hits.clear()
    DOWNLOAD_CANCELLED.clear()
    HLS.download_track(make(), ctx)

    assert all(server.routes.hits[f"/part{i}.m4s"] == 1 for i in range(len(PARTS)))


def test_abandon_drops_a_directory_without_a_sidecar(tmp_path, keep, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    with task_temp_dir() as task_dir:
        store = SegmentStore(make_track(), task_dir / "Video_x.mp4_segments")
        store.save_dir.mkdir()
        (store.save_dir / "0.mp4").write_bytes(b"segment")

        store.abandon()

        assert not store.save_dir.exists()
    assert not (tmp_path / RESUME_STASH).exists()
