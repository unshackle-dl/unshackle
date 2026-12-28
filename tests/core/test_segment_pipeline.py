"""The segment pipeline on its own: no manifest, no HTTP server, a fake downloader that writes the segment files."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import Future
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from tests.core.test_all_drm import playready, widevine
from unshackle.core import plugins, temp
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import ClearKey, ClearKeyCENC, ClearKeyCTR, CustomDRM, verify
from unshackle.core.events import events
from unshackle.core.manifests import segment_pipeline
from unshackle.core.manifests.segment_pipeline import (
    RollingMerge,
    check_merged,
    complete_track,
    fetch_segments,
    license_drm,
    merge_downloaded,
)
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.tracks.segment_store import DownloadMode, SegmentStore
from unshackle.core.tracks.track import DownloadContext, Track

INIT = b"init" * 8
DECRYPTED_INIT = b"clear-init" * 8
PARTS = [bytes([0xA0 + i]) * (40 + 7 * i) for i in range(4)]
ARRIVAL = [2, 0, 3, 1]
ROLLING = DownloadMode(rolling_merge=True)
KID = UUID(hex="11111111111111111111111111111111")
SESSION = SimpleNamespace(headers={"User-Agent": "EXAMPLE"}, cookies={})


@pytest.fixture(autouse=True)
def no_cancel() -> Iterator[None]:
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


@pytest.fixture
def seen() -> Iterator[list[tuple[str, Any]]]:
    """Every pipeline event as (name, detail); a segment event records whether its file still existed."""
    log: list[tuple[str, Any]] = []
    handlers = {
        events.Types.SEGMENT_DOWNLOADED: lambda track, segment: log.append(("segment", segment.exists())),
        events.Types.TRACK_DOWNLOADED: lambda track: log.append(("downloaded", track.path)),
        events.Types.TRACK_DECRYPTED: lambda track, drm, segment: log.append(("decrypted", drm)),
    }
    for kind, handler in handlers.items():
        events.subscribe(kind, handler)
    yield log
    for kind, handler in handlers.items():
        events.unsubscribe(kind, handler)


def make_ctx(tmp_path: Path, **kw: Any) -> DownloadContext:
    statuses: list[str] = []

    def progress(**update: Any) -> None:
        if update.get("downloaded"):
            statuses.append(update["downloaded"])

    ctx = DownloadContext(
        save_path=tmp_path / "track.mp4",
        save_dir=tmp_path / "track.mp4_segments",
        progress=partial(progress),
        proxy="http://proxy.example:8080",
        max_workers=3,
        **kw,
    )
    ctx.statuses = statuses  # type: ignore[attr-defined]
    return ctx


class FakeDownloader:
    """Writes PARTS in ARRIVAL order and reports each file, with one speed update; can fail after some segments."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.fail_after = fail_after
        self.kwargs: dict[str, Any] = {}
        self.closed = False

    def __call__(self, **kwargs: Any) -> Iterator[dict[str, Any]]:
        self.kwargs = kwargs
        try:
            yield {"downloaded": "1.0 MB/s"}
            for n, index in enumerate(ARRIVAL):
                if n == self.fail_after:
                    raise ConnectionError("EXAMPLE segment failed")
                path = kwargs["output_dir"] / f"{index}.mp4"
                path.write_bytes(PARTS[index])
                yield {"file_downloaded": path}
        finally:
            self.closed = True


class FakeDecrypter:
    """Hands each segment back as it is, and records the order of its calls."""

    def __init__(self, calls: list[tuple[str, Any]]) -> None:
        self.calls = calls

    def init_bytes(self) -> bytes:
        return DECRYPTED_INIT

    def submit(self, segment: Path, output: Path) -> Future:
        self.calls.append(("submit", segment.exists()))
        future: Future = Future()
        future.set_result(segment)
        return future

    def finish(self) -> bytes:
        self.calls.append(("finish", None))
        return DECRYPTED_INIT

    def close(self) -> None:
        self.calls.append(("close", None))


class FakeDRM:
    """decrypt_track calls decrypt() when no hook is installed; it marks the file and records the events seen so far."""

    def __init__(self, seen: list[tuple[str, Any]]) -> None:
        self.seen = seen
        self.events_before: list[str] = []

    def decrypt(self, path: Path) -> None:
        self.events_before = [name for name, _ in self.seen]
        path.write_bytes(b"clear:" + path.read_bytes())


def store_of(ctx: DownloadContext) -> SegmentStore:
    return SegmentStore(SimpleNamespace(descriptor=DASH_, Descriptor=Track.Descriptor), ctx.save_dir)  # type: ignore[arg-type]


def fetch(ctx: DownloadContext, downloader: FakeDownloader, **kw: Any) -> tuple[RollingMerge | None, bytes | None]:
    ctx.save_dir.mkdir(parents=True, exist_ok=True)
    track = SimpleNamespace(id="EXAMPLE", downloader=downloader)
    urls = [{"url": f"https://cdn.example/{i}.m4s"} for i in range(len(PARTS))]
    store = SegmentStore(track, ctx.save_dir)  # type: ignore[arg-type]
    return fetch_segments(  # type: ignore[arg-type]
        track, ctx, SESSION, "EXAMPLE", urls, ctx.save_dir, "{i}.mp4", store, **kw
    )


def test_rolling_merge_writes_the_init_then_the_segments_in_order(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    downloader = FakeDownloader()
    merger, head_init = fetch(ctx, downloader, rolling=True, init=INIT)

    assert merger is not None and merger.merged == len(PARTS) and head_init == INIT
    assert ctx.save_path.read_bytes() == INIT + b"".join(PARTS)
    assert not list(ctx.save_dir.iterdir())
    # listeners get each segment while it still exists; the merge unlinks it afterwards
    assert seen == [("segment", True)] * len(PARTS)
    assert ctx.statuses == ["EXAMPLE 1.0 MB/s"]
    assert downloader.closed
    assert downloader.kwargs["proxy"] == ctx.proxy and downloader.kwargs["max_workers"] == ctx.max_workers
    assert downloader.kwargs["headers"] is SESSION.headers and downloader.kwargs["filename"] == "{i}.mp4"


def test_without_rolling_merge_the_segments_stay_for_the_manifest_merge(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    merger, _ = fetch(ctx, FakeDownloader())

    assert merger is None
    assert not ctx.save_path.exists()
    assert sorted(p.name for p in ctx.save_dir.iterdir()) == [f"{i}.mp4" for i in range(len(PARTS))]
    assert len(seen) == len(PARTS)


def test_each_segment_gets_its_event_before_the_decrypter_and_the_decrypted_init_heads_the_output(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    merger, decrypted_init = fetch(ctx, FakeDownloader(), rolling=True, init=INIT, decrypter=FakeDecrypter(seen))

    assert decrypted_init == DECRYPTED_INIT
    assert ctx.save_path.read_bytes() == DECRYPTED_INIT + b"".join(PARTS)
    assert seen == [("segment", True), ("submit", True)] * len(PARTS) + [("finish", None)]


def test_a_failure_closes_the_decrypter_and_removes_the_output(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    calls: list[tuple[str, Any]] = []
    downloader = FakeDownloader(fail_after=2)
    with pytest.raises(ConnectionError, match="EXAMPLE segment failed"):
        fetch(ctx, downloader, rolling=True, init=INIT, decrypter=FakeDecrypter(calls))

    assert downloader.closed
    assert calls[-1] == ("close", None) and ("finish", None) not in calls
    assert not ctx.save_path.exists()


def test_a_failed_rolling_merge_reads_the_free_space_before_it_removes_the_output(tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path)
    present: list[bool] = []

    def usage(path: Any) -> Any:
        present.append(ctx.save_path.exists())
        return SimpleNamespace(free=38_000_000)

    monkeypatch.setattr(temp.shutil, "disk_usage", usage)
    with pytest.raises(ConnectionError) as raised:
        fetch(ctx, FakeDownloader(fail_after=2), rolling=True, init=INIT)

    assert present == [True] and not ctx.save_path.exists()
    assert temp.low_free_space(raised.value).startswith(", 38.0 MB free on ")


def test_a_merge_of_unshackle_tells_on_merge_that_boltcutter_does_not_merge(tmp_path, seen, monkeypatch):
    for name, value in (("merge_segments", True), ("decrypt_segments", True), ("decryption", "boltcutter")):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "decryption_map", {})
    heard: list[Any] = []
    ctx = make_ctx(tmp_path, on_merge=lambda track, path, done: heard.append(done))
    fetch(ctx, FakeDownloader(), rolling=True, init=INIT)

    assert heard == [False]


def test_a_short_rolling_merge_raises_and_removes_the_output(tmp_path):
    ctx = make_ctx(tmp_path)
    ctx.save_path.write_bytes(INIT)
    merger = RollingMerge(open(ctx.save_path, "ab"))
    merger.dst.close()

    with pytest.raises(FileNotFoundError, match=f"Rolling merge appended 0 of {len(PARTS)} segments"):
        check_merged(merger, len(PARTS), SimpleNamespace(id="EXAMPLE"), "EXAMPLE", store_of(ctx))  # type: ignore[arg-type]
    assert not ctx.save_path.exists()
    check_merged(merger, 0, SimpleNamespace(id="EXAMPLE"), "EXAMPLE", store_of(ctx))  # type: ignore[arg-type]


WV, PR, CKC, AES, CTR = "Widevine", "PlayReady", "ClearKeyCENC", "ClearKey", "ClearKeyCTR"
LOCAL, HELD = "example", "other"
PSSH_KID = UUID(hex="22222222222222222222222222222222")
PROBED_KID = UUID(hex="33333333333333333333333333333333")
URL, DASH_, HLS_, ISM_ = (Track.Descriptor.URL, Track.Descriptor.DASH, Track.Descriptor.HLS, Track.Descriptor.ISM)


def make_drm(system: str) -> Any:
    """One DRM of each system; every one that names a KID names PSSH_KID."""
    if system == WV:
        return widevine(PSSH_KID)
    if system == PR:
        return playready(PSSH_KID)
    if system == CKC:
        return ClearKeyCENC(kids=[PSSH_KID])
    if system in (LOCAL, HELD):
        return CustomDRM(system, data={"key": bytes(16).hex()})
    if system == CTR:
        return ClearKeyCTR(None, bytes(16), b"OggS")
    return ClearKey(key=bytes(16))


def licence_calls(tmp_path: Path) -> tuple[DownloadContext, list[tuple[Any, Any]]]:
    calls: list[tuple[Any, Any]] = []
    return make_ctx(tmp_path, license_widevine=lambda drm, track_kid: calls.append((drm, track_kid))), calls


LICENSED = {URL: {WV, PR, CKC, CTR, LOCAL}, DASH_: {WV, PR, CKC, LOCAL}, HLS_: {WV, PR, LOCAL}, ISM_: {WV, PR, LOCAL}}


@pytest.mark.parametrize("descriptor", list(LICENSED), ids=lambda d: d.name)
@pytest.mark.parametrize("system", [WV, PR, CKC, LOCAL, HELD, AES, CTR])
def test_the_licence_step_licenses_the_systems_each_manifest_kind_licensed(
    tmp_path, example_plugins, descriptor, system
):
    ctx, calls = licence_calls(tmp_path)
    drm = make_drm(system)

    license_drm(SimpleNamespace(descriptor=descriptor, id="EXAMPLE"), drm, ctx)  # type: ignore[arg-type]

    licensed = system in LICENSED[descriptor]
    assert [c[0] for c in calls] == ([drm] if licensed else [])
    assert ctx.statuses == (["LICENSING", "[yellow]LICENSED"] if licensed else [])  # type: ignore[attr-defined]


def test_the_licence_step_skips_a_track_with_no_drm(tmp_path):
    ctx, calls = licence_calls(tmp_path)
    license_drm(SimpleNamespace(descriptor=DASH_, id="EXAMPLE"), None, ctx)  # type: ignore[arg-type]
    assert calls == [] and ctx.statuses == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "descriptor, system, kid, probed, expected",
    [
        (DASH_, WV, KID, None, KID),
        (DASH_, WV, None, PROBED_KID, PROBED_KID),
        (DASH_, WV, None, None, None),
        (URL, CKC, None, "no probe", None),
        (HLS_, WV, KID, "no probe", KID),
        (HLS_, PR, None, "no probe", PSSH_KID),
        (HLS_, WV, None, None, PSSH_KID),
        (HLS_, LOCAL, KID, PROBED_KID, None),
        (ISM_, PR, None, "no probe", PSSH_KID),
    ],
    ids=[
        "dash-init-kid",
        "dash-probed",
        "dash-never-the-pssh-kid",
        "url-never-the-drm-kid",
        "hls-init-kid",
        "hls-drm-kid",
        "hls-probe-misses",
        "plugin-own-media-no-kid",
        "ism-drm-kid",
    ],
)
def test_the_licence_step_finds_the_track_kid(tmp_path, example_plugins, descriptor, system, kid, probed, expected):
    ctx, calls = licence_calls(tmp_path)
    probes: list[bool] = []

    def probe() -> Any:
        probes.append(True)
        return probed

    track = SimpleNamespace(descriptor=descriptor, id="EXAMPLE")
    license_drm(track, make_drm(system), ctx, kid, None if probed == "no probe" else probe)  # type: ignore[arg-type]

    assert [c[1] for c in calls] == [expected]
    assert not (kid and probes), "a KID the caller holds needs no probe"


@pytest.mark.parametrize(
    "descriptor, probe, expected",
    [(DASH_, lambda: PROBED_KID, PROBED_KID), (ISM_, None, PSSH_KID)],
    ids=["dash-probed", "ism-drm-kid"],
)
def test_the_licence_step_finds_the_kid_of_a_cenc_plugin(tmp_path, monkeypatch, descriptor, probe, expected):
    from tests.core.test_claimed_key_tag import CLAIMED

    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    ctx, calls = licence_calls(tmp_path)

    drm = CustomDRM(CLAIMED.id, kids=[PSSH_KID])
    license_drm(SimpleNamespace(descriptor=descriptor, id="EXAMPLE"), drm, ctx, None, probe)  # type: ignore[arg-type]

    assert calls == [(drm, expected)]


def test_a_licence_failure_cancels_the_other_tracks_and_shows_failed(tmp_path):
    def refuse(drm: Any, **kw: Any) -> None:
        raise PermissionError("EXAMPLE licence refused")

    ctx = make_ctx(tmp_path, license_widevine=refuse)
    with pytest.raises(PermissionError, match="EXAMPLE licence refused"):
        license_drm(SimpleNamespace(descriptor=DASH_, id="EXAMPLE"), widevine(KID), ctx)  # type: ignore[arg-type]

    assert ctx.statuses == ["LICENSING", "[red]FAILED"]  # type: ignore[attr-defined]
    assert DOWNLOAD_CANCELLED.is_set()


def test_a_failed_kid_probe_leaves_the_cancel_to_the_pool(tmp_path):
    def probe() -> Any:
        raise ConnectionError("EXAMPLE init unreachable")

    ctx, calls = licence_calls(tmp_path)
    with pytest.raises(ConnectionError):
        license_drm(SimpleNamespace(descriptor=DASH_, id="EXAMPLE"), widevine(KID), ctx, probe=probe)  # type: ignore[arg-type]
    assert calls == [] and ctx.statuses == []  # type: ignore[attr-defined]
    assert not DOWNLOAD_CANCELLED.is_set()


def test_the_licence_step_without_a_callback_raises_a_drm_error(tmp_path):
    ctx = make_ctx(tmp_path)
    with pytest.raises(ValueError, match="No licence callback for the Widevine DRM of track EXAMPLE") as raised:
        license_drm(SimpleNamespace(descriptor=DASH_, id="EXAMPLE"), widevine(KID), ctx)  # type: ignore[arg-type]
    assert raised.value.error_code == APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
    assert ctx.statuses == ["[red]FAILED"]  # type: ignore[attr-defined]


def test_complete_track_decrypts_then_cleans_up(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    ctx.save_dir.mkdir()
    ctx.save_path.write_bytes(b"merged")
    drm = FakeDRM(seen)
    track = SimpleNamespace(path=None, drm=[drm])

    complete_track(track, ctx, drm, store_of(ctx))  # type: ignore[arg-type]

    assert drm.events_before == []
    assert seen == [("decrypted", drm)]
    assert ctx.save_path.read_bytes() == b"clear:merged"
    assert track.path == ctx.save_path and track.drm is None
    assert ctx.statuses == ["Decrypting", "Decrypted", "Downloaded"]
    assert not ctx.save_dir.exists()


def test_complete_track_after_segment_decryption_only_checks(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    ctx.save_path.write_bytes(b"merged")
    drm = FakeDRM(seen)

    complete_track(SimpleNamespace(path=None, drm=[drm]), ctx, drm, store_of(ctx), decrypt=False)  # type: ignore[arg-type]

    assert ctx.save_path.read_bytes() == b"merged"
    assert [name for name, _ in seen] == ["decrypted"]


def test_complete_track_passes_the_track_kid_and_flags_a_repack(tmp_path, seen, monkeypatch):
    kids: list[UUID | None] = []
    monkeypatch.setattr(
        verify, "DECRYPT_HOOK", lambda drm, path, licence, kid, decrypt, track, cipher_map: kids.append(kid)
    )
    monkeypatch.setattr(segment_pipeline, "has_encrypted_sample_entry", lambda path: True)
    ctx = make_ctx(tmp_path)
    ctx.save_path.write_bytes(b"merged")
    drm = FakeDRM(seen)
    track = SimpleNamespace(path=None, drm=[drm], needs_repack=False)

    complete_track(track, ctx, drm, store_of(ctx), kid=KID)  # type: ignore[arg-type]

    assert kids == [KID]
    assert track.needs_repack


def test_complete_track_without_drm_skips_the_decryption(tmp_path, seen):
    ctx = make_ctx(tmp_path)
    ctx.save_path.write_bytes(b"merged")

    track = SimpleNamespace(path=None, drm=None)

    complete_track(track, ctx, None, store_of(ctx))  # type: ignore[arg-type]

    assert seen == []
    assert track.path == ctx.save_path
    assert ctx.statuses == ["Downloaded"]


@pytest.mark.parametrize(
    "drm, decrypt, kept",
    [
        (widevine(KID), True, False),
        (widevine(KID), False, True),
        (SimpleNamespace(plugin=SimpleNamespace(finish=True)), False, False),
        (SimpleNamespace(plugin=SimpleNamespace(finish=None)), False, True),
    ],
    ids=["whole-file", "segments", "plugin-finish", "plugin-no-finish"],
)
def test_complete_track_withdraws_the_checkpoint_before_a_step_that_rewrites_the_output(
    tmp_path, monkeypatch, drm, decrypt, kept
):
    monkeypatch.setattr(config, "continue_downloads", True)
    if isinstance(drm, SimpleNamespace):
        monkeypatch.setattr(segment_pipeline, "CustomDRM", SimpleNamespace)
    ctx = make_ctx(tmp_path)
    store = store_of(ctx)
    store.open("https://cdn.example/m.mpd", [("https://cdn.example/0.m4s", None)], mode=ROLLING)
    ctx.save_path.write_bytes(b"merged")
    assert store.checkpoint(1, 6)
    seen: list[bool] = []

    def fail(*args: Any) -> None:
        seen.append(store.sidecar.exists())
        raise ValueError("EXAMPLE decrypt failed")

    monkeypatch.setattr(segment_pipeline, "decrypt_output", fail)
    with pytest.raises(ValueError, match="EXAMPLE decrypt failed"):
        complete_track(SimpleNamespace(path=None), ctx, drm, store, decrypt)  # type: ignore[arg-type]
    assert seen == [kept]


class FakeStore:
    """Records when the merge ends the download phase."""

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def merging(self) -> None:
        self.calls.append("merging")


def segment_dir(ctx: DownloadContext, parts: list[bytes]) -> list[Path]:
    ctx.save_dir.mkdir()
    files = [ctx.save_dir / f"{i}.mp4" for i in range(len(parts))]
    for path, data in zip(files, parts, strict=True):
        path.write_bytes(data)
    return files


def test_merge_downloaded_writes_the_init_then_each_segment_and_removes_it(tmp_path):
    ctx = make_ctx(tmp_path)
    files = segment_dir(ctx, PARTS[:3])
    calls: list[str] = []

    def append(dst, path):
        calls.append(path.name)
        dst.write(path.read_bytes())

    merge_downloaded(
        SimpleNamespace(id="EXAMPLE"),  # type: ignore[arg-type]
        ctx,
        "DASH",
        FakeStore(calls),  # type: ignore[arg-type]
        INIT,
        append,
        prepare=lambda segment_files: calls.append(f"prepare {len(segment_files)}"),
    )

    assert ctx.save_path.read_bytes() == INIT + b"".join(PARTS[:3])
    assert calls == ["merging", "prepare 3", "0.mp4", "1.mp4", "2.mp4"]
    assert not any(path.exists() for path in files)
    assert ctx.statuses == ["Merging"]  # type: ignore[attr-defined]


def test_merge_downloaded_without_segments_raises(tmp_path):
    ctx = make_ctx(tmp_path)
    calls: list[str] = []
    track = SimpleNamespace(id="EXAMPLE")
    store = FakeStore(calls)

    with pytest.raises(FileNotFoundError, match="Output directory does not exist"):
        merge_downloaded(track, ctx, "ISM", store, None, pytest.fail)  # type: ignore[arg-type]
    assert calls == []

    ctx.save_dir.mkdir()
    with pytest.raises(FileNotFoundError, match="No segment files found"):
        merge_downloaded(track, ctx, "ISM", store, None, pytest.fail)  # type: ignore[arg-type]
    assert calls == ["merging"]
    assert not ctx.save_path.exists()
