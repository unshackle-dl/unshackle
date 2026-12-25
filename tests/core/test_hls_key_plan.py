"""The key plan of an HLS track, built from the playlist text and the init segment bytes, without a download."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from concurrent.futures import wait
from hashlib import md5
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import m3u8
import pytest
import requests

from tests.core.test_clearkey import encrypt
from tests.core.test_hls_kid_from_init import keyed_segment, no_kid_pssh, playlist
from tests.core.test_hls_service_drm_keys import KID, OTHER_KID, SKD_KEY, encrypted_init
from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import CustomDRM, PlayReady, Widevine, cenc
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.hls_key_plan import HlsKeyPlan, host_down
from unshackle.core.session import MaxRetriesError, RnetSession
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import DownloadContext, Track

FIRST = keyed_segment(no_kid_pssh(b"first"), init="a.mp4")
LATER = keyed_segment(no_kid_pssh(b"later"), init="b.mp4")
CLEAR = "#EXT-X-KEY:METHOD=NONE\n#EXTINF:6.0,\nclear.m4s\n"
INITS = {"a.mp4": encrypted_init(KID), "b.mp4": encrypted_init(OTHER_KID)}


@pytest.fixture(autouse=True)
def no_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cenc, "ffprobe", lambda data: {})


def plan_of(text: str, cdm: Any = None, bridge: bool = False, skip: int = 0) -> tuple[HlsKeyPlan, list[str]]:
    """The plan of `text` without its first `skip` segments, and the init segments it reads, in order of the first read."""
    manifest = m3u8.loads(text, uri="https://example.test/media.m3u8")
    track = Video(
        url="https://example.test/media.m3u8", language="en", descriptor=Track.Descriptor.HLS, codec=Video.Codec.AVC
    )
    reads: list[str] = []

    def read_init(init_section: m3u8.model.InitializationSection) -> bytes | None:
        if init_section.uri not in reads:
            reads.append(init_section.uri)
        return INITS.get(init_section.uri)

    return HlsKeyPlan.build(manifest, manifest.segments[skip:], track, cdm, bridge, read_init, None), reads


def licences(tmp_path: Path, licensed: list[UUID | None]) -> DownloadContext:
    return DownloadContext(
        save_path=tmp_path / "video.mp4",
        save_dir=tmp_path / "segments",
        progress=lambda **_: None,
        license_widevine=lambda drm, track_kid=None: licensed.append(track_kid),
        cdm=None,
    )


def test_each_key_tag_takes_the_key_id_of_the_init_segment_of_its_first_span(tmp_path: Path) -> None:
    plan, reads = plan_of(playlist(FIRST, LATER))
    licensed: list[UUID | None] = []

    plan.license(licences(tmp_path, licensed))

    assert list(plan.keys) == [0, 1]
    assert licensed == [KID] and reads == ["a.mp4"]
    assert isinstance(plan.drm, Widevine) and plan.drm.kids == [KID] and plan.track.drm == [plan.drm]

    plan.license_later(licences(tmp_path, licensed))

    assert licensed == [KID, OTHER_KID] and reads == ["a.mp4", "b.mp4"]


def test_the_check_before_the_download_licenses_each_key_tag_the_merge_switches_to(tmp_path: Path) -> None:
    plan, reads = plan_of(playlist(FIRST, LATER))
    licensed: list[UUID | None] = []
    ctx = licences(tmp_path, licensed)
    plan.license(ctx)

    plan.check_keys(ctx)
    plan.switch(ctx, plan.keys[1], plan.drm, merged(plan, 1))

    assert licensed == [KID, OTHER_KID] and reads == ["a.mp4", "b.mp4"]


def test_a_later_key_id_under_the_same_tag_is_licensed_only_by_a_licence_only_run(tmp_path: Path) -> None:
    """The merge keeps the DRM of a tag that stays in force, so a download licenses the first Key ID only, as before."""
    download, _ = plan_of(playlist(FIRST, FIRST.replace("a.mp4", "b.mp4")))
    licence_only, _ = plan_of(playlist(FIRST, FIRST.replace("a.mp4", "b.mp4")))
    downloaded: list[UUID | None] = []
    licensed: list[UUID | None] = []

    download.license(licences(tmp_path, downloaded))
    download.check_keys(licences(tmp_path, downloaded))
    licence_only.license(licences(tmp_path, licensed))
    licence_only.license_later(licences(tmp_path, licensed))

    assert downloaded == [KID] and licensed == [KID, OTHER_KID]


def test_the_first_licence_skips_the_key_tag_of_a_dropped_segment(tmp_path: Path) -> None:
    plan, reads = plan_of(playlist(FIRST, LATER), skip=1)
    licensed: list[UUID | None] = []

    plan.license(licences(tmp_path, licensed))

    assert list(plan.keys) == [0] and licensed == [OTHER_KID] and reads == ["b.mp4"]


def merged(plan: HlsKeyPlan, start: int) -> tuple[m3u8.model.InitializationSection, bytes]:
    """The init segment and its bytes that the merge loop holds at the span that starts at `start`."""
    init_section = next(span.init_section for span in plan.spans if span.start == start)
    return init_section, INITS[init_section.uri]


def test_a_key_tag_that_comes_back_is_licensed_once_and_holds_the_keys_before_it(tmp_path: Path) -> None:
    plan, _ = plan_of(playlist(FIRST, LATER, FIRST))
    licensed: list[UUID | None] = []
    ctx = licences(tmp_path, licensed)
    plan.license(ctx)
    first = plan.drm
    assert isinstance(first, Widevine)
    first.content_keys[KID] = "a" * 32

    later = plan.switch(ctx, plan.keys[1], first, merged(plan, 1))
    assert isinstance(later, Widevine)
    later.content_keys[OTHER_KID] = "b" * 32
    again = plan.switch(ctx, plan.keys[2], later, merged(plan, 2))

    assert plan.keys[2] == plan.keys[0] and again is first
    assert licensed == [KID, OTHER_KID]
    assert later.content_keys == {KID: "a" * 32, OTHER_KID: "b" * 32} == again.content_keys


def test_a_key_tag_that_comes_back_over_another_key_id_is_licensed_again(tmp_path: Path) -> None:
    plan, reads = plan_of(playlist(FIRST, LATER, FIRST.replace("a.mp4", "b.mp4")))
    licensed: list[UUID | None] = []
    ctx = licences(tmp_path, licensed)
    plan.license(ctx)

    plan.switch(ctx, plan.keys[1], plan.drm, merged(plan, 1))
    again = plan.switch(ctx, plan.keys[2], plan.drm, merged(plan, 2))

    assert plan.keys[2] == plan.keys[0] and again is not plan.drm
    assert isinstance(again, Widevine) and again.kids == [OTHER_KID]
    assert licensed == [KID, OTHER_KID, OTHER_KID] and reads == ["a.mp4"]


def test_a_failed_key_fetch_in_the_merge_cancels_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, _ = plan_of(playlist(FIRST, LATER))
    ctx = licences(tmp_path, [])
    plan.license(ctx)

    def refused(key: Any, session: Any = None, kid: Any = None) -> Any:
        raise ConnectionError("EXAMPLE key server refused")

    monkeypatch.setattr(HLS, "get_drm", refused)
    try:
        with pytest.raises(ConnectionError):
            plan.switch(ctx, plan.keys[1], plan.drm, merged(plan, 1))
        assert DOWNLOAD_CANCELLED.is_set()
    finally:
        DOWNLOAD_CANCELLED.clear()


def test_the_first_licence_takes_the_first_tag_after_a_clear_lead_with_no_cdm(tmp_path: Path) -> None:
    plan, _ = plan_of(playlist(f'#EXT-X-MAP:URI="a.mp4"\n{CLEAR}', FIRST))
    licensed: list[UUID | None] = []

    plan.license(licences(tmp_path, licensed))

    assert list(plan.keys.values()) == [None, plan.first] and licensed == [KID]


def test_a_clear_span_has_no_key_tag() -> None:
    plan, reads = plan_of(playlist(FIRST, f'#EXT-X-MAP:URI="a.mp4"\n{CLEAR}'))

    assert list(plan.keys.values()) == [plan.first, None] and plan.first is not None
    assert not reads


@pytest.mark.parametrize(
    "text, single",
    [
        pytest.param(playlist(FIRST), True, id="one-key-one-init"),
        pytest.param(playlist(FIRST + "#EXTINF:6.0,\nnext.m4s\n"), True, id="two-segments"),
        pytest.param(playlist(FIRST, LATER), False, id="rotation"),
        pytest.param(playlist(FIRST + CLEAR), False, id="clear-tail"),
        pytest.param(playlist(FIRST.split("\n", 1)[1]), False, id="no-init-segment"),
        pytest.param(playlist(FIRST, FIRST), False, id="discontinuity"),
    ],
)
def test_one_init_segment_and_one_key_tag_make_a_single_init_track(text: str, single: bool) -> None:
    plan, _ = plan_of(text)
    manifest = m3u8.loads(text)

    assert plan.single_init(manifest.segments) is single


@pytest.mark.parametrize(
    "text, single",
    [
        pytest.param(playlist("#EXTINF:6.0,\nseg.ts\n"), True, id="no-init-segment"),
        pytest.param(playlist("#EXT-X-KEY:METHOD=NONE\n#EXTINF:6.0,\nseg.ts\n"), True, id="method-none"),
        pytest.param(playlist("#EXTINF:6.0,\nseg.ts\n", "#EXTINF:6.0,\nnext.ts\n"), False, id="discontinuity"),
    ],
)
def test_a_cipher_that_is_not_cenc_needs_no_init_segment_or_key_tag(
    example_plugins: None, text: str, single: bool
) -> None:
    plan, _ = plan_of(text)
    plan.drm = CustomDRM("example")

    assert plan.single_init(m3u8.loads(text).segments) is single


@pytest.mark.parametrize("system, drm_class", [("playready", PlayReady), ("widevine", Widevine)])
def test_a_track_with_only_fairplay_tags_is_bridged_and_keeps_no_tag(system: str, drm_class: type) -> None:
    text = playlist(f'#EXT-X-MAP:URI="a.mp4"\n{SKD_KEY}\n#EXTINF:6.0,\nseg.m4s\n')
    plan, reads = plan_of(text, cdm_type_stub(system), bridge=True)

    assert isinstance(plan.drm, drm_class) and plan.bridged is plan.drm and plan.drm.kids == [KID]
    assert plan.keys == {} and plan.first is None and plan.track.drm == [plan.drm]
    assert reads == ["a.mp4"]


def test_a_key_tag_unshackle_cannot_use_is_refused_when_the_plan_is_built() -> None:
    text = playlist(f'#EXT-X-MAP:URI="a.mp4"\n{SKD_KEY}\n#EXTINF:6.0,\nseg.m4s\n')

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        plan_of(text, cdm_type_stub("playready"))


ROTATIONS = 40


class KeyServer(ThreadingHTTPServer):
    """Serves a different key at each /k<n>, a playlist and its segments, and records the key requests."""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), KeyHandler)
        self.base = f"http://127.0.0.1:{self.server_address[1]}"
        self.lock = threading.Lock()
        self.routes: dict[str, bytes] = {}
        self.refused: dict[str, float] = {}
        self.requested: list[str] = []
        self.running = self.most = self.running_after_first = 0
        self.first_done = False
        self.limit = 8
        self.refusal = 403


class KeyHandler(BaseHTTPRequestHandler):
    server: KeyServer

    def do_GET(self) -> None:
        server, name = self.server, self.path[1:]
        body = server.routes.get(name)
        if name.startswith("k"):
            with server.lock:
                server.requested.append(name)
                server.running += 1
                refused = name in server.refused or server.running > server.limit
                server.most = max(server.most, server.running)
                if len(server.requested) > 1 and not server.first_done:
                    server.running_after_first += 1
            time.sleep(server.refused.get(name, 0.02))
            with server.lock:
                server.running -= 1
                server.first_done = True
            body = None if refused else key_bytes(name)
        self.send_response(200 if body is not None else server.refusal)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def key_server() -> Iterator[KeyServer]:
    server = KeyServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()
    DOWNLOAD_CANCELLED.clear()


def key_bytes(name: str) -> bytes:
    return md5(name.encode(), usedforsecurity=False).digest()


def rotating(names: list[str]) -> str:
    """A playlist with one MPEG-TS segment under the AES-128 key of each of `names`."""
    segments = "".join(
        f'#EXT-X-KEY:METHOD=AES-128,URI="{name}"\n#EXTINF:6.0,\ns{i}.ts\n' for i, name in enumerate(names)
    )
    return f"#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:6\n{segments}#EXT-X-ENDLIST\n"


def rotating_plan(server: KeyServer, names: list[str], session: Any = None) -> HlsKeyPlan:
    url = f"{server.base}/media.m3u8"
    manifest = m3u8.loads(rotating(names), uri=url)
    track = Video(url=url, language="en", descriptor=Track.Descriptor.HLS, codec=Video.Codec.AVC)
    return HlsKeyPlan.build(
        manifest, manifest.segments, track, None, False, lambda _: None, session or requests.Session()
    )


@pytest.mark.parametrize("session", [requests.Session, RnetSession])
@pytest.mark.parametrize("licensed", [True, False], ids=["after-the-licence-step", "alone"])
def test_each_rotating_key_is_fetched_once_after_the_first_and_at_most_eight_at_once(
    key_server: KeyServer, tmp_path: Path, session: Any, licensed: bool
) -> None:
    names = [f"k{i}" for i in range(ROTATIONS)]
    plan = rotating_plan(key_server, [*names, "k0", "k7"], session())
    ctx = licences(tmp_path, [])
    if licensed:
        plan.license(ctx)

    plan.fetch_keys(ctx)

    assert sorted(key_server.requested) == sorted(names) and key_server.requested[0] == "k0"
    assert not key_server.running_after_first and 1 < key_server.most <= 8
    assert [drm.key for drm in switch_all(plan, ctx)] == [key_bytes(name) for name in [*names, "k0", "k7"]]
    assert len(key_server.requested) == ROTATIONS


def test_two_tracks_share_the_limit_of_key_requests(key_server: KeyServer, tmp_path: Path) -> None:
    ctx = licences(tmp_path, [])
    plans = [rotating_plan(key_server, [f"k{track}-{i}" for i in range(ROTATIONS)]) for track in range(2)]
    for plan in plans:
        plan.license(ctx)
    threads = [threading.Thread(target=plan.fetch_keys, args=(ctx,)) for plan in plans]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert [len(plan.drms) for plan in plans] == [ROTATIONS, ROTATIONS]
    assert len(key_server.requested) == 2 * ROTATIONS and key_server.most <= 8


def test_a_refused_first_key_costs_one_request(key_server: KeyServer, tmp_path: Path) -> None:
    key_server.refused["k0"] = 0

    with pytest.raises(requests.HTTPError, match="403.*/k0"):
        rotating_plan(key_server, [f"k{i}" for i in range(ROTATIONS)]).fetch_keys(licences(tmp_path, []))

    assert key_server.requested == ["k0"] and DOWNLOAD_CANCELLED.is_set()


def switch_all(plan: HlsKeyPlan, ctx: DownloadContext) -> list[Any]:
    return [plan.switch(ctx, key, None, None) for key in plan.keys.values() if key]


def test_a_refused_later_key_stops_the_queue_and_the_switch_raises_the_error_of_the_serial_fetch(
    key_server: KeyServer, tmp_path: Path
) -> None:
    """k5 fails before k3 does, and the error is still the one of k3."""
    key_server.refused |= {"k3": 0.1, "k5": 0}
    names = [f"k{i}" for i in range(ROTATIONS)]
    ctx = licences(tmp_path, [])
    serial, parallel = rotating_plan(key_server, names), rotating_plan(key_server, names)
    with pytest.raises(requests.HTTPError) as expected:
        switch_all(serial, ctx)
    key_server.requested.clear()
    DOWNLOAD_CANCELLED.clear()

    parallel.fetch_keys(ctx)

    assert len(key_server.requested) < ROTATIONS and not DOWNLOAD_CANCELLED.is_set()
    with pytest.raises(requests.HTTPError) as raised:
        switch_all(parallel, ctx)
    assert str(raised.value) == str(expected.value) and "/k3" in str(raised.value)
    assert DOWNLOAD_CANCELLED.is_set()


def test_no_key_request_starts_after_one_has_failed(
    key_server: KeyServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread that cancels the queue wakes too late here, so only the pool threads can stop it."""
    monkeypatch.setattr("unshackle.core.manifests.hls_key_plan.wait", lambda fetches, **_: wait(fetches))
    names = [f"k{i}" for i in range(ROTATIONS)]
    key_server.refused |= dict.fromkeys(names[3:], 0.0)

    rotating_plan(key_server, names).fetch_keys(licences(tmp_path, []))

    assert len(key_server.requested) <= 3 + 8


def test_a_key_server_that_refuses_parallel_requests_still_gives_each_key(
    key_server: KeyServer, tmp_path: Path
) -> None:
    key_server.limit = 2
    names = [f"k{i}" for i in range(ROTATIONS)]
    plan = rotating_plan(key_server, names)
    ctx = licences(tmp_path, [])

    plan.fetch_keys(ctx)

    assert len(plan.drms) < ROTATIONS
    assert [drm.key for drm in switch_all(plan, ctx)] == [key_bytes(name) for name in names]


@pytest.mark.parametrize("session", [requests.Session, RnetSession])
def test_a_key_server_that_goes_down_fails_the_track_without_a_second_round_of_requests(
    key_server: KeyServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: Any
) -> None:
    monkeypatch.setattr("unshackle.core.session.time.sleep", lambda seconds: None)
    names = [f"k{i}" for i in range(ROTATIONS)]
    key_server.refused |= dict.fromkeys(names[3:], 0.0)
    key_server.refusal = 503

    with pytest.raises(Exception, match="503"):
        rotating_plan(key_server, names, session()).fetch_keys(licences(tmp_path, []))

    assert DOWNLOAD_CANCELLED.is_set() and key_server.requested.count("k39") == 0


@pytest.mark.parametrize(
    ("error", "down"),
    [
        (requests.exceptions.RetryError("too many 503 error responses"), True),
        (requests.exceptions.RetryError("too many 429 error responses"), False),
        (requests.ConnectionError("refused"), True),
        (MaxRetriesError("failed", requests.ConnectionError("refused")), True),
        (EOFError("Unexpected Length of Key"), False),
        (RuntimeError("an adapter that no thread can share"), False),
    ],
    ids=lambda value: value if isinstance(value, bool) else str(value)[:20],
)
def test_only_a_server_or_network_error_means_that_the_host_is_down(error: Exception, down: bool) -> None:
    assert host_down(error) is down


def test_only_aes_128_keys_with_a_url_are_fetched_ahead(key_server: KeyServer, tmp_path: Path) -> None:
    plan = rotating_plan(key_server, ["k0", "data:;base64,AAAAAAAAAAAAAAAAAAAAAA==", "k1", "k2"])
    key = plan.keys[2]
    assert key
    key.method = "SAMPLE-AES"

    plan.fetch_keys(licences(tmp_path, []))

    assert key_server.requested == ["k0", "k2"] and len(plan.drms) == 2


def test_a_download_with_rotating_keys_gives_the_plaintext(
    key_server: KeyServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in (("merge_segments", True), ("decrypt_segments", True), ("decryption", "boltcutter")):
        monkeypatch.setattr(config, name, value)
    names = [f"k{i}" for i in range(ROTATIONS)]
    plain = [bytes([i]) * (700 + i) for i in range(ROTATIONS)]
    key_server.routes["media.m3u8"] = rotating(names).encode()
    for i, name in enumerate(names):
        key_server.routes[f"s{i}.ts"] = encrypt(plain[i], key_bytes(name), i.to_bytes(16, "big"))
    track = Video(
        url=f"{key_server.base}/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Video.Codec.AVC,
    )
    ctx = licences(tmp_path, [])

    HLS.download_track(track, ctx)

    assert ctx.save_path.read_bytes() == b"".join(plain)
    assert sorted(key_server.requested) == sorted(names) and 1 < key_server.most <= 8
