"""The key tags and the init segment that apply to each wanted segment, at ``key_spans`` and in ``HLS.download_track``.

python-m3u8 puts an EXT-X-KEY on the next segment only. A ``--sample`` or an OnSegmentFilter that skipped that segment
made a track with a Widevine or PlayReady CDM write AES-128 ciphertext with no error. The downloads here run on real
AES-128 segments from a localhost server and compare the output with the plaintext.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import m3u8
import pytest
import requests

from tests.core.test_clearkey import encrypt as aes_cbc
from tests.core.test_early_key_check import KEY2, KID2, package
from tests.core.test_engine_merge import KEY, KID
from tests.core.test_hls_licence_only_key_rotation import key_tag
from tests.core.test_kid_windows import box, full
from tests.core.test_resume_hls_integration import server as server  # noqa: F401
from tests.core.test_sample_aes_download import id3
from unshackle.core import binaries
from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DOWNLOAD_LICENCE_ONLY
from unshackle.core.downloaders import helper
from unshackle.core.drm import Widevine
from unshackle.core.drm.verify import walk
from unshackle.core.manifests import hls as hls_module
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.hls_keys import key_spans
from unshackle.core.tracks import Audio, Subtitle, Video
from unshackle.core.tracks.track import DownloadContext, Track

PLAIN = [bytes([0x41 + i]) * 752 for i in range(6)]
INIT = b"INIT" * 20
SEQUENCE = 7
KEYS = {"k1": bytes(range(16)), "k2": bytes(range(16, 32))}
K1, K2 = (f'#EXT-X-KEY:METHOD=AES-128,URI="{name}"' for name in KEYS)
NONE = "#EXT-X-KEY:METHOD=NONE"
MAP = '#EXT-X-MAP:URI="init.mp4"'
DISCONTINUITY_SEQUENCE = "#EXT-X-DISCONTINUITY-SEQUENCE:0"
SKD = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://keys.example/a",KEYFORMAT="com.apple.streamingkeydelivery"'
SKD_B = SKD.replace("/a", "/b")
ID_A = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="id-a"'
ID_B = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="id-b",KEYFORMAT="Identity"'
KID_A, KID_B, KID_C = UUID(int=0xA1), UUID(int=0xB2), UUID(int=0xC3)
WV_A, WV_B, WV_C = key_tag(KID_A), key_tag(KID_B), key_tag(KID_C)


def playlist(tags: dict[int, list[str]], ext: str = "ts") -> str:
    """A media playlist of 6 second segments, with `tags` before the segment of each index."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:6", f"#EXT-X-MEDIA-SEQUENCE:{SEQUENCE}"]
    for i in range(len(PLAIN)):
        lines += [*tags.get(i, []), "#EXTINF:6.0,", f"s{i}.{ext}"]
    return "\n".join([*lines, "#EXT-X-ENDLIST", ""])


@pytest.mark.parametrize(
    "tags, wanted, expected",
    [
        pytest.param({}, range(6), [(0, [], None)], id="no-tag"),
        pytest.param({0: [K1]}, range(6), [(0, ["k1"], None)], id="one-key"),
        pytest.param({0: [K1]}, [2, 3], [(0, ["k1"], None)], id="tag-before-the-window"),
        pytest.param({2: [K1]}, range(6), [(0, [], None), (2, ["k1"], None)], id="clear-lead"),
        pytest.param({2: [K1]}, [0, 1], [(0, [], None)], id="tag-after-the-window"),
        pytest.param(
            {0: [K1], 3: [K2]}, [0, 1, 4, 5], [(0, ["k1"], None), (2, ["k2"], None)], id="second-tag-on-a-skipped"
        ),
        pytest.param({0: [K1], 3: [K2]}, [0, 1, 2], [(0, ["k1"], None)], id="second-key-covers-none"),
        pytest.param({0: [K1], 3: [K2]}, [4], [(0, ["k2"], None)], id="first-key-covers-none"),
        pytest.param({0: [K1], 2: [NONE], 4: [K1]}, [0, 1, 4, 5], [(0, ["k1"], None)], id="clear-ad-tagged-again"),
        pytest.param({0: [K1], 2: [K2], 4: [K1]}, [0, 1, 4, 5], [(0, ["k1"], None)], id="keyed-ad-tagged-again"),
        pytest.param({0: [K1], 2: [NONE]}, [0, 1, 4], [(0, ["k1"], None), (2, [None], None)], id="clear-ad-not-tagged"),
        pytest.param({0: [K1], 2: [K1]}, range(6), [(0, ["k1"], None)], id="same-tag-again"),
        pytest.param({0: [SKD, WV_A]}, [3], [(0, ["skd", "data"], None)], id="two-systems"),
        pytest.param(
            {0: [WV_A, SKD], 3: [SKD_B]},
            range(6),
            [(0, ["data", "skd"], None), (3, ["data", "skd"], None)],
            id="other-system-stays-in-force",
        ),
        pytest.param(
            {0: [ID_A, SKD], 3: [ID_B]},
            range(6),
            [(0, ["id-a", "skd"], None), (3, ["id-b", "skd"], None)],
            id="identity-renewed",
        ),
        pytest.param({0: [WV_A, SKD], 3: [WV_A]}, range(6), [(0, ["data", "skd"], None)], id="first-tag-again"),
        pytest.param(
            {0: [ID_A], 1: [SKD]}, range(6), [(0, ["id-a"], None), (1, ["id-a", "skd"], None)], id="tag-on-each"
        ),
        pytest.param(
            {0: [SKD, DISCONTINUITY_SEQUENCE, ID_A], 1: [SKD_B]},
            range(6),
            [(0, ["skd", "id-a"], None), (1, ["skd", "id-a"], None)],
            id="lost-tag-beside-a-tag",
        ),
        pytest.param(
            {0: [SKD], 2: [K1], 4: [SKD_B]},
            range(6),
            [(0, ["skd"], None), (2, ["k1"], None), (4, ["skd"], None)],
            id="other-method",
        ),
        pytest.param(
            {0: [WV_A, SKD], 2: [NONE], 4: [SKD]},
            range(6),
            [(0, ["data", "skd"], None), (2, [None], None), (4, ["skd"], None)],
            id="none-ends-every-system",
        ),
        pytest.param(
            {0: [MAP, K1], 3: [MAP.replace("init", "next")]},
            [1, 4],
            [(0, ["k1"], "init.mp4"), (1, ["k1"], "next.mp4")],
            id="second-init",
        ),
        pytest.param({0: [K1, DISCONTINUITY_SEQUENCE]}, range(6), [(0, ["k1"], None)], id="lost-tag"),
        pytest.param({0: [SKD, K1, DISCONTINUITY_SEQUENCE]}, range(6), [(0, ["skd", "k1"], None)], id="lost-tags"),
        pytest.param({0: [K1, DISCONTINUITY_SEQUENCE]}, [2], [(0, ["k1"], None)], id="lost-tag-before-the-window"),
        pytest.param(
            {0: [K1, DISCONTINUITY_SEQUENCE], 3: [K2]},
            range(6),
            [(0, ["k1"], None), (3, ["k2"], None)],
            id="lost-tag-then-a-key",
        ),
        pytest.param({0: [K1, DISCONTINUITY_SEQUENCE, K2]}, range(6), [(0, ["k2"], None)], id="lost-tag-replaced"),
        pytest.param({0: [K1]}, [], [], id="nothing-wanted"),
    ],
)
def test_key_spans(tags: dict[int, list[str]], wanted: Any, expected: list[Any]) -> None:
    manifest = m3u8.loads(playlist(tags), uri="https://example.test/media.m3u8")

    spans = key_spans(manifest, [manifest.segments[i] for i in wanted])

    found = [
        (s.start, [k.uri and k.uri.split(":")[0] for k in s.keys], s.init_section and s.init_section.uri) for s in spans
    ]
    assert found == expected


def keys_requested(server: Any) -> list[str]:
    return [path[1:] for path in server.requests if path[1:] in KEYS]


@pytest.fixture(autouse=True)
def clean_run(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No state of an earlier download, and no check of CENC output: those segments are plaintext."""
    monkeypatch.setattr(hls_module, "check_decrypted", lambda *args: None)
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()
    DOWNLOAD_LICENCE_ONLY.clear()


def encrypt(i: int, key: str | None) -> bytes:
    """Segment `i` under `key`, with the media sequence number as its IV."""
    if key is None:
        return PLAIN[i]
    return aes_cbc(PLAIN[i], KEYS[key], (SEQUENCE + i).to_bytes(16, "big"))


def download(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tags: dict[int, list[str]],
    keys: Sequence[str | None] = (None,) * len(PLAIN),
    *,
    cdm: Any,
    sample: tuple[int, int] | None = None,
    drop: tuple[int, ...] = (),
    licence: Any = None,
) -> bytes:
    """Run HLS.download_track on segments encrypted with `keys` and return the output."""
    server.routes |= {"/init.mp4": INIT, **{f"/{name}": key for name, key in KEYS.items()}}
    server.routes["/media.m3u8"] = playlist(tags).encode()
    for i, key in enumerate(keys):
        server.routes[f"/s{i}.ts"] = encrypt(i, key)
    track = Audio(
        url=f"http://127.0.0.1:{server.server_address[1]}/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Audio.Codec.AAC,
    )
    track.OnSegmentFilter = lambda segment: segment.uri in {f"s{i}.ts" for i in drop}
    monkeypatch.setattr(config, "sample", sample)
    ctx = DownloadContext(
        save_path=tmp_path / "audio.ts",
        save_dir=tmp_path / "audio_segments",
        progress=lambda **_: None,
        session=requests.Session(),
        license_widevine=licence or (lambda drm, track_kid=None: pytest.fail("a licence was requested")),
        cdm=cdm,
        max_workers=2,
        fairplay_bridge=True,
    )
    HLS.download_track(track, ctx)
    return ctx.save_path.read_bytes() if ctx.save_path.exists() else b""


ONE_KEY: list[str | None] = ["k1"] * 6
TWO_KEYS: list[str | None] = ["k1"] * 3 + ["k2"] * 3
LEAD: list[str | None] = [None] * 3 + ["k1"] * 3
KEY_NONE_KEY: list[str | None] = ["k1", "k1", None, None, "k1", "k1"]


@pytest.mark.parametrize("cdm", ["widevine", "playready", None])
@pytest.mark.parametrize(
    "tags, keys, sample, drop, wanted, requested",
    [
        pytest.param({0: [K1]}, ONE_KEY, None, (), range(6), ["k1"], id="whole-track"),
        pytest.param({2: [K1]}, [None, None, *ONE_KEY[2:]], None, (), range(6), ["k1"], id="clear-lead"),
        pytest.param({0: [K1]}, ONE_KEY, (12, 24), (), [2, 3], ["k1"], id="sample-past-the-tag"),
        pytest.param({0: [K1]}, ONE_KEY, None, (0,), range(1, 6), ["k1"], id="filter-drops-the-tagged-segment"),
        pytest.param({0: [K1]}, ONE_KEY, (6, 12), (0,), [2], ["k1"], id="filter-and-sample"),
        pytest.param({0: [K1], 3: [K2]}, TWO_KEYS, (24, 30), (), [4], ["k2"], id="sample-in-the-second-key"),
        pytest.param({0: [K1], 3: [K2]}, TWO_KEYS, (0, 18), (), [0, 1, 2], ["k1"], id="sample-in-the-first-key"),
        pytest.param(
            {0: [K1], 3: [K2]}, TWO_KEYS, None, (3,), [0, 1, 2, 4, 5], ["k1", "k2"], id="filter-drops-the-second-tag"
        ),
        pytest.param({0: [K1], 3: [K2]}, TWO_KEYS, None, (0, 1, 2), [3, 4, 5], ["k2"], id="filter-drops-the-first-key"),
        pytest.param(
            {0: [K1], 2: [NONE], 4: [K1]},
            ["k1", "k1", None, None, "k1", "k1"],
            None,
            (2, 3),
            [0, 1, 4, 5],
            ["k1"],
            id="clear-ad-dropped",
        ),
        pytest.param(
            {0: [K1], 2: [K2], 4: [K1]},
            ["k1", "k1", "k2", "k2", "k1", "k1"],
            None,
            (2, 3),
            [0, 1, 4, 5],
            ["k1"],
            id="keyed-ad-dropped",
        ),
        pytest.param(
            {0: [K1], 3: [NONE]},
            ["k1", "k1", "k1", None, None, None],
            None,
            (3,),
            [0, 1, 2, 4, 5],
            ["k1"],
            id="filter-drops-the-none-tag",
        ),
        pytest.param(
            {0: [K1, DISCONTINUITY_SEQUENCE]},
            ONE_KEY,
            None,
            (),
            range(6),
            ["k1"],
            id="tag-before-discontinuity-sequence",
        ),
        pytest.param({3: [K1]}, LEAD, None, (), range(6), ["k1"], id="clear-lead"),
        pytest.param({0: [NONE], 3: [K1]}, LEAD, None, (), range(6), ["k1"], id="clear-lead-under-none"),
        pytest.param({3: [K1]}, LEAD, None, (1,), [0, 2, 3, 4, 5], ["k1"], id="filter-in-the-clear-lead"),
        pytest.param({3: [K1]}, LEAD, (12, 24), (), [2, 3], ["k1"], id="sample-across-the-first-key"),
        pytest.param({0: [K1], 2: [NONE], 4: [K1]}, KEY_NONE_KEY, None, (), range(6), ["k1"], id="key-none-key"),
    ],
)
def test_aes_128_output_is_the_plaintext(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cdm: str | None,
    tags: dict[int, list[str]],
    keys: list[str | None],
    sample: tuple[int, int] | None,
    drop: tuple[int, ...],
    wanted: Any,
    requested: list[str],
) -> None:
    stub = cdm_type_stub(cdm) if cdm else None

    output = download(server, tmp_path, monkeypatch, tags, keys, cdm=stub, sample=sample, drop=drop)

    assert output == b"".join(PLAIN[i] for i in wanted)
    assert keys_requested(server) == requested


def test_aes_128_fmp4_is_decrypted_past_the_tag(server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One init segment and no tag in the window is also the shape that a rolling merge takes."""
    monkeypatch.setattr(config, "merge_segments", True)

    output = download(
        server,
        tmp_path,
        monkeypatch,
        {0: [MAP, K1]},
        ONE_KEY,
        cdm=cdm_type_stub("widevine"),
        sample=(12, 24),
    )

    assert output == INIT + PLAIN[2] + PLAIN[3]


TWO_WV = {0: [WV_A], 3: [WV_B]}


@pytest.mark.parametrize(
    "sample, drop, kids",
    [
        pytest.param(None, (), [KID_A, KID_B], id="whole-track"),
        pytest.param(None, (3,), [KID_A, KID_B], id="filter-drops-the-second-tag"),
        pytest.param((24, 30), (), [KID_B], id="sample-in-the-second-key"),
        pytest.param((0, 18), (), [KID_A], id="sample-in-the-first-key"),
        pytest.param(None, (0, 1, 2), [KID_B], id="filter-drops-the-first-key"),
        pytest.param(None, (3, 4, 5), [KID_A], id="filter-drops-the-second-key"),
    ],
)
@pytest.mark.parametrize("licence_only", [True, False], ids=["licence-only", "download"])
def test_only_the_keys_of_the_wanted_segments_are_licensed_and_applied(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    licence_only: bool,
    sample: tuple[int, int] | None,
    drop: tuple[int, ...],
    kids: list[UUID],
) -> None:
    licensed: list[UUID | None] = []
    decrypted: list[UUID] = []

    def licence(drm: Widevine, track_kid: UUID | None = None) -> None:
        licensed.append(track_kid)
        drm.content_keys.update({kid: "01" * 16 for kid in drm.kids})

    monkeypatch.setattr(
        hls_module, "decrypt_track", lambda drm, path, *args, **kwargs: decrypted.append(next(iter(drm.content_keys)))
    )
    if licence_only:
        DOWNLOAD_LICENCE_ONLY.set()

    download(
        server,
        tmp_path,
        monkeypatch,
        TWO_WV,
        cdm=cdm_type_stub("widevine"),
        sample=sample,
        drop=drop,
        licence=licence,
    )

    assert licensed == kids
    assert decrypted == ([] if licence_only else kids)


@pytest.mark.parametrize("drop", [(), (3,)], ids=["no-filter", "filter-drops-the-second-tag"])
def test_each_key_decrypts_behind_its_own_init_segment(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drop: tuple[int, ...]
) -> None:
    """A dropped EXT-X-DISCONTINUITY starts no new block, so the key change alone separates the two init segments."""
    monkeypatch.setattr(Audio, "get_key_id", lambda self, data: None)
    server.routes |= {"/first.mp4": b"first", "/later.mp4": b"later"}
    first, later = (MAP.replace("init", name) for name in ("first", "later"))
    heads: list[bytes] = []
    monkeypatch.setattr(
        hls_module, "decrypt_track", lambda drm, path, *args, **kwargs: heads.append(path.read_bytes()[:5])
    )
    monkeypatch.setattr(HLS, "merge_segments", lambda segments, save_path, progress: save_path.touch())

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [first, WV_A], 3: ["#EXT-X-DISCONTINUITY", later, WV_B]},
        cdm=cdm_type_stub("widevine"),
        drop=drop,
        licence=lambda drm, track_kid=None: None,
    )

    assert heads == [b"first", b"later"]


@pytest.mark.parametrize("mapped", [True, False], ids=["two-keys-one-init", "one-key-no-init"])
def test_a_rotation_or_a_missing_init_segment_keeps_the_post_merge(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapped: bool
) -> None:
    """A rolling merge decrypts the whole file with the content keys of the first licence only."""
    monkeypatch.setattr(config, "merge_segments", True)
    monkeypatch.setattr(Audio, "get_key_id", lambda self, data: None)
    rolling: list[bool] = []
    fetch = hls_module.fetch_segments
    monkeypatch.setattr(
        hls_module,
        "fetch_segments",
        lambda *args, **kwargs: rolling.append(kwargs["rolling"]) or fetch(*args, **kwargs),
    )
    monkeypatch.setattr(hls_module, "decrypt_track", lambda *args, **kwargs: None)

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [MAP, WV_A], 3: [WV_B]} if mapped else {0: [WV_A]},
        cdm=cdm_type_stub("widevine"),
        licence=lambda drm, track_kid=None: None,
    )

    assert rolling == [False]


def test_the_first_key_of_the_wanted_segments_is_licensed_before_a_segment_request(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits: list[list[str]] = []
    monkeypatch.setattr(hls_module, "decrypt_track", lambda *args, **kwargs: None)

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [WV_A]},
        cdm=cdm_type_stub("widevine"),
        sample=(12, 24),
        licence=lambda drm, track_kid=None: hits.append(list(server.requests)),
    )

    assert hits == [["/media.m3u8"]]


@pytest.mark.parametrize(
    "lead, sample, drop",
    [
        pytest.param(WV_A, (24, 30), (), id="sample-in-the-second-key"),
        pytest.param("", None, (), id="clear-lead"),
        pytest.param("", None, (0,), id="filter-in-the-clear-lead"),
    ],
)
def test_the_first_licence_reads_the_init_segment_of_its_own_key(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead: str,
    sample: tuple[int, int] | None,
    drop: tuple[int, ...],
) -> None:
    """The Key ID comes from the init segment of the licensed key, not from the first one of the playlist."""
    DOWNLOAD_LICENCE_ONLY.set()
    monkeypatch.setattr(Audio, "get_key_id", lambda self, data: {b"first": KID_A, b"later": KID_B}[data])
    server.routes |= {"/first.mp4": b"first", "/later.mp4": b"later"}
    first, later = (MAP.replace("init", name) for name in ("first", "later"))
    licensed: list[UUID | None] = []

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [first, lead], 3: [later, WV_B]},
        cdm=cdm_type_stub("widevine"),
        sample=sample,
        drop=drop,
        licence=lambda drm, track_kid=None: licensed.append(track_kid),
    )

    assert licensed == [KID_B]
    assert "/first.mp4" not in server.requests


@pytest.mark.parametrize(
    "tags",
    [
        pytest.param({0: [MAP, SKD]}, id="first-segment"),
        pytest.param({0: [MAP, SKD, DISCONTINUITY_SEQUENCE]}, id="lost"),
        pytest.param({0: [MAP, WV_A], 2: [NONE], 3: [SKD]}, id="second-key"),
    ],
)
@pytest.mark.parametrize("cdm", ["widevine", None])
def test_a_tag_unshackle_cannot_license_is_refused_before_a_segment(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cdm: str | None, tags: dict[int, list[str]]
) -> None:
    with pytest.raises(NotImplementedError, match="None of the key systems are supported"):
        download(
            server,
            tmp_path,
            monkeypatch,
            tags,
            cdm=cdm_type_stub(cdm) if cdm else None,
        )

    assert not segment_requests(server)


def test_a_tag_of_another_keyformat_keeps_the_licensed_tag_in_force(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    DOWNLOAD_LICENCE_ONLY.set()
    monkeypatch.setattr(Audio, "get_key_id", lambda self, data: KID_A)
    licensed: list[UUID | None] = []

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [MAP, WV_A, SKD], 3: [SKD_B]},
        cdm=cdm_type_stub("widevine"),
        licence=lambda drm, track_kid=None: licensed.append(track_kid),
    )

    assert licensed == [KID_A]


def test_a_lost_tag_is_bridged_with_the_first_init_segment(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Audio, "get_key_id", lambda self, data: {INIT: KID_A, b"later": KID_B}[data])
    server.routes["/later.mp4"] = b"later"
    DOWNLOAD_LICENCE_ONLY.set()
    licensed: list[UUID | None] = []

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [MAP, SKD, DISCONTINUITY_SEQUENCE], 3: ["#EXT-X-DISCONTINUITY", MAP.replace("init", "later")]},
        cdm=cdm_type_stub("widevine"),
        licence=lambda drm, track_kid=None: licensed.append(track_kid),
    )

    assert licensed == [KID_A, KID_B]


def segment_requests(server: Any) -> list[str]:
    return [path for path in server.requests if path.endswith(".ts")]


@pytest.fixture
def post_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """The decrypt after the download, as for a track whose EXT-X-KEY changes; the plaintext segments need none."""
    monkeypatch.setattr(config, "merge_segments", False)
    monkeypatch.setattr(config, "decrypt_segments", False)
    monkeypatch.setattr(config, "continue_downloads", False)
    monkeypatch.setattr(hls_module, "decrypt_track", lambda *args, **kwargs: None)


THREE_WV = {0: [WV_A], 2: [WV_B], 4: [WV_C]}


@pytest.mark.parametrize(
    "tags, sample, kids, wanted",
    [
        pytest.param(THREE_WV, None, [KID_A, KID_B, KID_C], range(6), id="three-keys"),
        pytest.param({0: [WV_A], 2: [WV_B], 4: [WV_A]}, None, [KID_A, KID_B], range(6), id="a-key-that-comes-back"),
        pytest.param({0: [WV_A], 2: [NONE], 4: [WV_B]}, None, [KID_A, KID_B], range(6), id="method-none-between"),
        pytest.param(THREE_WV, (0, 6), [KID_A], [0], id="sample-in-the-first-key"),
    ],
)
@pytest.mark.usefixtures("post_merge")
def test_each_key_is_licensed_once_before_a_segment_request(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tags: dict[int, list[str]],
    sample: tuple[int, int] | None,
    kids: list[UUID],
    wanted: Any,
) -> None:
    licensed: list[tuple[UUID | None, list[str]]] = []

    output = download(
        server,
        tmp_path,
        monkeypatch,
        tags,
        cdm=cdm_type_stub("widevine"),
        sample=sample,
        licence=lambda drm, track_kid=None: licensed.append((track_kid, segment_requests(server))),
    )

    assert licensed == [(kid, []) for kid in kids]
    assert output == b"".join(PLAIN[i] for i in wanted)


@pytest.mark.usefixtures("post_merge")
def test_a_refused_later_licence_stops_the_track_before_a_segment_request(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def licence(drm: Widevine, track_kid: UUID | None = None) -> None:
        if track_kid == KID_C:
            raise PermissionError("EXAMPLE licence refused")

    with pytest.raises(PermissionError, match="EXAMPLE licence refused"):
        download(server, tmp_path, monkeypatch, THREE_WV, cdm=cdm_type_stub("widevine"), licence=licence)

    assert segment_requests(server) == []
    assert DOWNLOAD_CANCELLED.is_set()


@pytest.mark.usefixtures("post_merge")
def test_the_merge_reuses_each_init_segment_read_for_its_key_id(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Audio, "get_key_id", lambda self, data: {b"first": KID_A, b"later": KID_B}[data])
    monkeypatch.setattr(HLS, "merge_segments", lambda segments, save_path, progress: save_path.touch())
    server.routes |= {"/first.mp4": b"first", "/later.mp4": b"later"}
    first, later = (MAP.replace("init", name) for name in ("first", "later"))
    licensed: list[UUID | None] = []

    download(
        server,
        tmp_path,
        monkeypatch,
        {0: [first, WV_A], 3: ["#EXT-X-DISCONTINUITY", later, WV_B]},
        cdm=cdm_type_stub("widevine"),
        licence=lambda drm, track_kid=None: licensed.append(track_kid),
    )

    assert licensed == [KID_A, KID_B]
    assert [path for path in server.requests if path.endswith(".mp4")] == ["/first.mp4", "/later.mp4"]


FRAMES_PER_SEGMENT = 48
FIRST_MAP, LATER_MAP = (MAP.replace("init", name) for name in ("first", "later"))
DISCONTINUITY = "#EXT-X-DISCONTINUITY"
W1, W2 = key_tag(KID), key_tag(KID2)
DECRYPTER_BINARIES = {"shaka": lambda: binaries.ShakaPackager, "mp4decrypt": lambda: binaries.Mp4decrypt}


def decoded(path: Path, *filters: str, stream: str = "v") -> list[str]:
    """The MD5 of each decoded frame of the first `stream` of `path`, after `filters`, one per frame of the file."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFMPEG), "-v", "error", "-i", str(path), "-map", f"0:{stream}", "-fps_mode", "passthrough"]
        + (["-filter", ",".join(filters)] if filters else [])
        + ["-f", "framemd5", "-"],
        capture_output=True,
        check=True,
    )
    return [line.rsplit(",", 1)[-1].strip() for line in run.stdout.decode().splitlines() if not line.startswith("#")]


def frames_of(source: list[str], drop: tuple[int, ...]) -> list[str]:
    """The decoded frames of `source` without those of the segments of `drop`."""
    return [frame for i, frame in enumerate(source) if i // FRAMES_PER_SEGMENT not in drop]


def joined_blocks(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """The merge blocks that a later download hands to the FFmpeg join; none when it merges into one block."""
    blocks: list[bytes] = []
    join = HLS.merge_segments

    def merge_segments(segments: list[Path], save_path: Path, progress: Any = None) -> Any:
        blocks.extend(path.read_bytes() for path in segments)
        return join(segments, save_path, progress)

    monkeypatch.setattr(HLS, "merge_segments", merge_segments)
    return blocks


@pytest.fixture(scope="module")
def cenc_media(tmp_path_factory: pytest.TempPathFactory) -> tuple[list[str], dict[str, bytes]]:
    """The decoded frames of a 12 s clip, and its routes: three segments under KID behind first.mp4, then three
    under KID2 behind later.mp4, on one timeline."""
    if not (binaries.FFMPEG and binaries.ShakaPackager):
        pytest.skip("requires ffmpeg and shaka-packager")
    tmp = tmp_path_factory.mktemp("hls-cenc")
    (first_init, first), (later_init, later) = package(tmp, KID, KEY), package(tmp, KID2, KEY2)
    routes = {"/first.mp4": first_init, "/later.mp4": later_init}
    routes |= {f"/s{i}.m4s": segment for i, segment in enumerate(first[:3] + later[3:])}
    return decoded(tmp / "src.mp4"), routes


def video_download(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tags: dict[int, list[str]],
    decryption: str,
    merge: bool,
    drop: tuple[int, ...] = (),
    kind: type[Video] | type[Audio] | type[Subtitle] = Video,
    asked: list[UUID | None] | None = None,
) -> Path:
    """Run HLS.download_track on a track of `tags` over m4s segments, without the segments of `drop`, and return the output path.

    `asked` takes the Key ID of each licence.
    """
    if not (DECRYPTER_BINARIES[decryption]() if decryption in DECRYPTER_BINARIES else helper.locate()):
        pytest.skip(f"requires {decryption}")
    for name, value in (("decryption", decryption), ("merge_segments", merge), ("decrypt_segments", merge)):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "decryption_map", {})
    monkeypatch.setattr(config, "continue_downloads", False)
    monkeypatch.setattr(config, "sample", None)
    server.routes |= {**{f"/{name}": key for name, key in KEYS.items()}, "/media.m3u8": playlist(tags, "m4s").encode()}
    codec = {Video: Video.Codec.AVC, Audio: Audio.Codec.AAC, Subtitle: Subtitle.Codec.fVTT}[kind]
    url = f"http://127.0.0.1:{server.server_address[1]}/media.m3u8"
    track = kind(url=url, language="en", descriptor=Track.Descriptor.HLS, codec=codec)
    track.OnSegmentFilter = lambda segment: segment.uri in {f"s{i}.m4s" for i in drop}

    def licence(drm: Widevine, track_kid: UUID | None = None) -> None:
        if asked is not None:
            asked.append(track_kid)
        drm.content_keys.update({kid: key for kid, key in ((KID, KEY), (KID2, KEY2)) if kid in {track_kid, *drm.kids}})

    ctx = DownloadContext(
        save_path=tmp_path / "track.mp4",
        save_dir=tmp_path / "track_segments",
        progress=lambda **_: None,
        session=requests.Session(),
        license_widevine=licence,
        cdm=cdm_type_stub("widevine"),
        max_workers=2,
    )
    HLS.download_track(track, ctx)
    return ctx.save_path


@pytest.mark.parametrize(
    "tags, drop",
    [
        pytest.param({0: [FIRST_MAP, key_tag(KID)], 3: [LATER_MAP, key_tag(KID2)]}, (), id="no-discontinuity"),
        pytest.param(
            {0: [FIRST_MAP, key_tag(KID)], 3: [LATER_MAP, key_tag(KID2)]},
            (3,),
            id="filter-drops-the-first-segment-of-the-second-key",
        ),
        pytest.param(
            {0: [FIRST_MAP, key_tag(KID)], 3: [LATER_MAP, key_tag(KID2)]},
            (2, 3),
            id="filter-drops-both-sides-of-the-change",
        ),
        pytest.param(
            {0: [FIRST_MAP, key_tag(KID)], 3: ["#EXT-X-DISCONTINUITY", LATER_MAP, key_tag(KID2)]},
            (),
            id="discontinuity",
        ),
    ],
)
@pytest.mark.parametrize("merge", [True, False], ids=["merge-segments", "post-merge"])
@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_key_and_init_change_decrypts_each_span_behind_its_own_init(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cenc_media: tuple[list[str], dict[str, bytes]],
    decryption: str,
    merge: bool,
    tags: dict[int, list[str]],
    drop: tuple[int, ...],
) -> None:
    """Each span of a key decrypts once with its own init in front, with or without an EXT-X-DISCONTINUITY."""
    source, routes = cenc_media
    server.routes |= routes
    spans: list[str] = []
    decrypt = hls_module.decrypt_track
    monkeypatch.setattr(
        hls_module,
        "decrypt_track",
        lambda drm, path, *args, **kwargs: spans.append(path.name) or decrypt(drm, path, *args, **kwargs),
    )
    output = video_download(server, tmp_path, monkeypatch, tags, decryption, merge, drop)

    wanted = [i for i in range(len(PLAIN)) if i not in drop]
    first = sum(i < 3 for i in wanted)
    assert spans == [f"0-{first - 1}.m4s", f"{first}-{len(wanted) - 1}.m4s"]
    assert decoded(output) == frames_of(source, drop)


def padded(segment: bytes) -> bytes:
    """`segment` with a free box that makes its length a multiple of 16, so the clear checks of ClearKey pass it on."""
    return segment + box(b"free", bytes(-(len(segment) + 8) % 16))


@pytest.fixture(scope="module")
def lead_media(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]]:
    """The decoded frames of the 12 s clip; its clear init and segments, padded to 16 bytes; its init and segments
    under KID with the first three segments clear; and its init and segments with every segment under KID."""
    if not (binaries.FFMPEG and binaries.ShakaPackager):
        pytest.skip("requires ffmpeg and shaka-packager")
    tmp = tmp_path_factory.mktemp("hls-lead")
    lead_init, lead = package(tmp, KID, KEY, lead=6)
    out = tmp / "clear"
    out.mkdir()
    stream = (
        f"in={tmp / 'src.mp4'},stream=video,init_segment={out / 'init.mp4'},segment_template={out / 's$Number$.m4s'}"
    )
    subprocess.run(  # nosec B603
        [str(binaries.ShakaPackager), stream, "--segment_duration", "2", "--fragment_duration", "2"],
        check=True,
        capture_output=True,
    )
    clear = {"/first.mp4": (out / "init.mp4").read_bytes()}
    clear |= {f"/s{i}.m4s": padded((out / f"s{i + 1}.m4s").read_bytes()) for i in range(len(PLAIN))}
    cenc = {"/first.mp4": lead_init, **{f"/s{i}.m4s": segment for i, segment in enumerate(lead)}}
    whole_init, whole = package(tmp, KID, KEY)
    encrypted = {"/first.mp4": whole_init, **{f"/s{i}.m4s": segment for i, segment in enumerate(whole)}}
    return decoded(tmp / "src.mp4"), clear, cenc, encrypted


@pytest.mark.parametrize(
    "tags, keys, remuxed",
    [
        pytest.param({0: [FIRST_MAP], 3: [K1]}, LEAD, False, id="clear-lead"),
        pytest.param({0: [FIRST_MAP, NONE], 3: [K1]}, LEAD, False, id="clear-lead-under-none"),
        pytest.param(
            {0: [FIRST_MAP], 3: ["#EXT-X-DISCONTINUITY", K1]}, LEAD, True, id="discontinuity-after-the-clear-lead"
        ),
        pytest.param({0: [FIRST_MAP, K1], 2: [NONE], 4: [K1]}, KEY_NONE_KEY, False, id="key-none-key"),
        pytest.param(
            {0: [FIRST_MAP, K1], 3: [DISCONTINUITY, NONE], 5: [K1]},
            ["k1", "k1", "k1", None, None, "k1"],
            True,
            id="a-later-block-starts-clear",
        ),
    ],
)
@pytest.mark.parametrize("merge", [True, False], ids=["merge-segments", "post-merge"])
@pytest.mark.parametrize("decryption", ["shaka", "boltcutter"])
def test_aes_128_fmp4_keeps_its_clear_segments_behind_the_init(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]],
    decryption: str,
    merge: bool,
    tags: dict[int, list[str]],
    keys: list[str | None],
    remuxed: bool,
) -> None:
    """A clear fMP4 segment of a length the clear checks of ClearKey pass on stays clear, after the init segment, which
    each merge block holds once at its head.

    FFmpeg joins the files of two discontinuity blocks into a new file, so only the frames of that output are compared.
    """
    source, clear, *_ = lead_media
    server.routes |= clear | {
        f"/s{i}.m4s": aes_cbc(clear[f"/s{i}.m4s"], KEYS[key], (SEQUENCE + i).to_bytes(16, "big"))
        for i, key in enumerate(keys)
        if key
    }
    blocks = joined_blocks(monkeypatch)

    output = video_download(server, tmp_path, monkeypatch, tags, decryption, merge)

    assert decoded(output) == source
    for block in blocks or [output.read_bytes()]:
        assert block.startswith(clear["/first.mp4"]) and block.count(b"moov") == 1
    assert remuxed or output.read_bytes().startswith(clear["/first.mp4"])


@pytest.mark.parametrize("lead", [[], [NONE]], ids=["untagged", "under-none"])
@pytest.mark.parametrize("merge", [True, False], ids=["merge-segments", "post-merge"])
@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_cenc_clear_lead_under_the_same_init_decrypts_to_the_source(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]],
    decryption: str,
    merge: bool,
    lead: list[str],
) -> None:
    source, _, cenc, _ = lead_media
    server.routes |= cenc

    output = video_download(
        server, tmp_path, monkeypatch, {0: [FIRST_MAP, *lead], 3: [key_tag(KID)]}, decryption, merge
    )

    assert decoded(output) == source


@pytest.mark.parametrize(
    "tags, clear_at, drop",
    [
        pytest.param({0: [FIRST_MAP, W1], 2: [NONE], 4: [W1]}, (2, 3), (), id="key-none-key"),
        pytest.param({0: [FIRST_MAP, W1], 4: [NONE]}, (4, 5), (), id="none-tail"),
        pytest.param({0: [FIRST_MAP], 3: [W1]}, (0, 1, 2), (), id="untagged-lead"),
        pytest.param({0: [FIRST_MAP, NONE], 3: [W1]}, (0, 1, 2), (), id="lead-under-none"),
        pytest.param({0: [FIRST_MAP], 3: [DISCONTINUITY, W1]}, (0, 1, 2), (), id="untagged-lead-block"),
        pytest.param({0: [FIRST_MAP], 3: [W1]}, (), (), id="untagged-lead-that-is-encrypted"),
        pytest.param(
            {0: [FIRST_MAP, W1], 3: [DISCONTINUITY, NONE], 5: [W1]}, (3, 4), (), id="a-later-block-starts-clear"
        ),
        pytest.param({0: [FIRST_MAP, W1], 3: [DISCONTINUITY, NONE], 5: [W1]}, (3, 4), (3,), id="the-none-tag-dropped"),
        pytest.param(
            {0: [FIRST_MAP, W1], 2: [DISCONTINUITY, NONE], 4: [DISCONTINUITY, W1]}, (2, 3), (), id="a-clear-block"
        ),
    ],
)
@pytest.mark.parametrize("merge", [True, False], ids=["merge-segments", "post-merge"])
@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_clear_span_under_an_encrypted_init_stays_out_of_the_cenc_decrypter(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]],
    decryption: str,
    merge: bool,
    tags: dict[int, list[str]],
    clear_at: tuple[int, ...],
    drop: tuple[int, ...],
) -> None:
    """A clear span under an init with only an encrypted sample entry has no senc box for a CENC decrypter. Each merge
    block holds its init segment once, at its head."""
    source, clear, _, encrypted = lead_media
    server.routes |= encrypted | {f"/s{i}.m4s": clear[f"/s{i}.m4s"] for i in clear_at}
    blocks = joined_blocks(monkeypatch)

    output = video_download(server, tmp_path, monkeypatch, tags, decryption, merge, drop)

    assert decoded(output) == frames_of(source, drop)
    for block in blocks or [output.read_bytes()]:
        assert block[4:8] == b"ftyp" and block.count(b"moov") == 1 and b"encv" not in block


@pytest.mark.parametrize(
    "tags",
    [
        pytest.param({3: [DISCONTINUITY, LATER_MAP, NONE], 5: [W2]}, id="init-at-the-block"),
        pytest.param({3: [DISCONTINUITY, NONE], 5: [LATER_MAP, W2]}, id="init-at-the-key"),
    ],
)
@pytest.mark.parametrize("merge", [True, False], ids=["merge-segments", "post-merge"])
@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_later_block_that_starts_clear_takes_the_next_key(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cenc_media: tuple[list[str], dict[str, bytes]],
    lead_media: tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]],
    decryption: str,
    merge: bool,
    tags: dict[int, list[str]],
) -> None:
    source, routes = cenc_media
    server.routes |= routes | {f"/s{i}.m4s": lead_media[1][f"/s{i}.m4s"] for i in (3, 4)}

    output = video_download(server, tmp_path, monkeypatch, {0: [FIRST_MAP, W1], **tags}, decryption, merge)

    assert decoded(output) == source


@pytest.mark.parametrize("whole", [True, False], ids=["each-segment", "the-first-of-each-key"])
@pytest.mark.parametrize("decryption", ["shaka", "boltcutter"])
def test_a_segment_that_holds_its_own_header_keeps_it(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cenc_media: tuple[list[str], dict[str, bytes]],
    decryption: str,
    whole: bool,
) -> None:
    """With no EXT-X-MAP the header of a run is in its segments, so the merge takes none out."""
    source, routes = cenc_media
    server.routes |= routes
    for i in range(len(PLAIN)):
        if whole or i in (0, 3):
            server.routes[f"/s{i}.m4s"] = routes["/first.mp4" if i < 3 else "/later.mp4"] + routes[f"/s{i}.m4s"]

    output = video_download(server, tmp_path, monkeypatch, {0: [W1], 3: [W2]}, decryption, False)

    assert decoded(output) == source


@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_lead_under_another_init_than_its_key_asks_no_licence_of_its_own(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]],
    decryption: str,
) -> None:
    """The clear block before the lead ends the DRM in force, so the merge picks the DRM of the key tag again."""
    source, _, cenc, _ = lead_media
    later_init, later = package(tmp_path, KID2, KEY2, lead=6)
    server.routes |= cenc | {"/later.mp4": later_init, **{f"/s{i}.m4s": later[i] for i in (3, 4, 5)}}
    tags = {0: [FIRST_MAP, NONE], 1: [DISCONTINUITY], 3: [LATER_MAP, W2]}
    asked: list[UUID | None] = []

    output = video_download(server, tmp_path, monkeypatch, tags, decryption, False, asked=asked)

    assert decoded(output) == source
    assert asked == [KID2]


@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_clear_span_between_two_keyed_spans_keeps_its_own_sample_entry(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead_media: tuple[list[str], dict[str, bytes], dict[str, bytes], dict[str, bytes]],
    decryption: str,
) -> None:
    """The init has an encrypted and a clear sample entry, and the timeline stays that of the source."""
    source, clear, cenc, encrypted = lead_media
    server.routes |= encrypted | {name: cenc[name] for name in ("/first.mp4", "/s2.m4s")}
    tags = {0: [FIRST_MAP, W1], 2: [NONE], 3: [W1]}

    output = video_download(server, tmp_path, monkeypatch, tags, decryption, False)

    assert decoded(output) == source
    (tmp_path / "source.mp4").write_bytes(b"".join(clear.values()))
    assert timeline(output, "v") == timeline(tmp_path / "source.mp4", "v")


Media = tuple[bytes, list[bytes]]


def retrack(media: Media, track_id: int) -> Media:
    """`media` with `track_id` in each tkhd, trex and tfhd box."""

    def put(data: bytes) -> bytes:
        out = bytearray(data)
        for kind, body, _ in walk(data):
            at = {b"tkhd": 20 if data[body] == 1 else 12, b"trex": 4, b"tfhd": 4}.get(kind)
            if at is not None:
                out[body + at : body + at + 4] = track_id.to_bytes(4, "big")
        return bytes(out)

    return put(media[0]), [put(segment) for segment in media[1]]


def samples(segment: bytes) -> int:
    """The number of samples in the trun boxes of a segment."""
    return sum(
        int.from_bytes(segment[body + 4 : body + 8], "big") for kind, body, _ in walk(segment) if kind == b"trun"
    )


AUDIO = ("low", "high")


def timeline(path: Path, stream: str) -> list[tuple[int, int]]:
    """The presentation and decode time of each packet of the first `stream` of `path`."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts,dts"]
        + ["-of", "csv=p=0", str(path)],
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return [(int(pts), int(dts)) for pts, dts, *_ in (line.split(",") for line in run.stdout.split())]


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Media], dict[str, list[str]]]:
    """The init and six 2 s segments of each clip, and the decoded frames of each source.

    Video A is 640x360 and B 320x180, clear, under KID (A1, B1) or under KID2 (A2, B2); the frames of B are scaled
    to 640x360, as FFmpeg scales a stream whose size changes. AAC audio low and high are two tones, high under track
    ID 2, clear or under KID (high1).
    """
    if not (binaries.FFMPEG and binaries.ShakaPackager):
        pytest.skip("requires ffmpeg and shaka-packager")
    tmp = tmp_path_factory.mktemp("hls-init-change")
    sources = {
        "A": ["testsrc2=size=640x360:rate=24:duration=12", "-c:v", "libx264", "-preset", "veryfast"],
        "B": ["testsrc2=size=320x180:rate=24:duration=12", "-c:v", "libx264", "-preset", "veryfast"],
        "low": ["aevalsrc=sin(2*PI*(300+40*t)*t)|sin(2*PI*(500+30*t)*t):s=48000:d=12", "-c:a", "aac", "-aac_pns", "0"],
        "high": ["aevalsrc=sin(2*PI*(700+20*t)*t)|sin(2*PI*(900+10*t)*t):s=48000:d=12", "-c:a", "aac", "-aac_pns", "0"],
    }
    video = ["-pix_fmt", "yuv420p", "-x264-params", "keyint=48:min-keyint=48:scenecut=0"]
    for name, args in sources.items():
        subprocess.run(  # nosec B603
            [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-f", "lavfi", "-i", *args]
            + ([] if name in AUDIO else video)
            + [str(tmp / f"{name}.mp4")],
            check=True,
        )

    def pack(name: str, kid: UUID | None = None, key: str | None = None) -> Media:
        out = tmp / f"{name}-{kid}"
        out.mkdir()
        stream = "audio" if name in AUDIO else "video"
        spec = (
            f"in={tmp / name}.mp4,stream={stream},init_segment={out / 'i.mp4'},segment_template={out / 's$Number$.m4s'}"
        )
        encrypt = ["--enable_raw_key_encryption", "--protection_scheme", "cenc", "--keys"] if kid else []
        encrypt += (
            [f"label=:key_id={kid.hex}:key={key}", "--iv", "0123456789abcdef", "--clear_lead", "0"] if kid else []
        )
        subprocess.run(  # nosec B603
            [str(binaries.ShakaPackager), spec, "--segment_duration", "2", "--fragment_duration", "2", *encrypt],
            check=True,
            capture_output=True,
        )
        return (out / "i.mp4").read_bytes(), [(out / f"s{i}.m4s").read_bytes() for i in range(1, len(PLAIN) + 1)]

    media = {"A": pack("A"), "B": pack("B"), "low": pack("low"), "high": retrack(pack("high"), 2)}
    media |= {
        "A1": pack("A", KID, KEY),
        "B1": pack("B", KID, KEY),
        "A2": pack("A", KID2, KEY2),
        "B2": pack("B", KID2, KEY2),
        "high1": retrack(pack("high", KID, KEY), 2),
    }
    frames = {
        "A": decoded(tmp / "A.mp4"),
        "B": decoded(tmp / "B.mp4", "scale=640:360"),
        "low": decoded(tmp / "low.mp4", stream="a"),
        "high": decoded(tmp / "high.mp4", stream="a"),
    }
    return media, frames


def changing_inits(
    server: Any, media: dict[str, Media], layout: list[str], tags: dict[int, list[str]], aes: range, urls: bool
) -> dict[int, list[str]]:
    """Serve segment `i` of clip `layout[i]`, under k1 for each `i` of `aes`, and return `tags` with an EXT-X-MAP
    where the clip changes, or on every segment with `urls`, each at a URL of its own."""
    tags = {i: list(lines) for i, lines in tags.items()}
    for i, name in enumerate(layout):
        segment = media[name][1][i]
        server.routes[f"/s{i}.m4s"] = (
            aes_cbc(segment, KEYS["k1"], (SEQUENCE + i).to_bytes(16, "big")) if i in aes else segment
        )
        if urls or not i or name != layout[i - 1]:
            path = f"{name}-{i}.mp4" if urls else f"{name}.mp4"
            server.routes[f"/{path}"] = media[name][0]
            tags.setdefault(i, []).insert(0, f'#EXT-X-MAP:URI="{path}"')
    return tags


NO_AES = range(0)


@pytest.mark.parametrize(
    "layout, tags, aes, drop, urls, blocks",
    [
        pytest.param("A A A B B B", {}, NO_AES, (), False, 2, id="clear"),
        pytest.param("A1 A1 A1 B1 B1 B1", {0: [W1]}, NO_AES, (), False, 2, id="same-key"),
        pytest.param("A1 A1 A1 B2 B2 B2", {0: [W1], 3: [W2]}, NO_AES, (), False, 2, id="new-key"),
        pytest.param("A1 A1 A1 B B B", {0: [W1], 3: [NONE]}, NO_AES, (), False, 2, id="key-none"),
        pytest.param("A A A B B B", {0: [K1]}, range(6), (), False, 2, id="aes"),
        pytest.param("A A A B B B", {3: [K1]}, range(3, 6), (), False, 2, id="aes-lead"),
        pytest.param("A A A B1 B1 B1", {3: [W1]}, NO_AES, (), False, 2, id="clear-key"),
        pytest.param("A A A B1 B1 B1", {0: [NONE], 3: [W1]}, NO_AES, (), False, 2, id="none-key"),
        pytest.param("A A A A1 A1 A1", {3: [W1]}, NO_AES, (), False, 2, id="cfg-clear-key"),
        pytest.param("A1 A1 A1 A2 A2 A2", {0: [W1], 3: [W2]}, NO_AES, (), False, 1, id="cfg-new-key"),
        pytest.param("A1 A1 A1 A A A", {0: [W1], 3: [NONE]}, NO_AES, (), False, 1, id="cfg-key-none"),
        pytest.param("A1 A1 A1 A A A", {0: [W1]}, NO_AES, (), False, 2, id="cfg-key-clear"),
        pytest.param("A1 A1 A A A1 A1", {0: [W1]}, NO_AES, (), False, 3, id="cfg-key-clear-key"),
        pytest.param("A1 A1 B1 B1 A1 A1", {0: [W1]}, NO_AES, (), False, 3, id="back"),
        pytest.param("A A A A B B", {2: ["#EXT-X-DISCONTINUITY"]}, NO_AES, (), False, 3, id="discontinuity"),
        pytest.param("A A A B B B", {}, NO_AES, (3,), False, 2, id="drop"),
        pytest.param("A A A A A A", {}, NO_AES, (), True, 1, id="urls"),
        pytest.param("A1 A1 A1 A1 A1 A1", {0: [W1]}, NO_AES, (), True, 1, id="urls-key"),
    ],
)
@pytest.mark.parametrize("decryption", ["shaka", "boltcutter"])
def test_each_init_segment_is_read_with_its_own_header(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clips: tuple[dict[str, Media], dict[str, list[str]]],
    decryption: str,
    layout: str,
    tags: dict[int, list[str]],
    aes: range,
    drop: tuple[int, ...],
    urls: bool,
    blocks: int,
) -> None:
    """An EXT-X-MAP that changes with no EXT-X-DISCONTINUITY starts a block when its header differs from the one
    before it, and the same init at another URL, or one that differs only in its encryption, starts none."""
    media, frames = clips
    names = layout.split()
    joined = joined_blocks(monkeypatch)

    output = video_download(
        server, tmp_path, monkeypatch, changing_inits(server, media, names, tags, aes, urls), decryption, True, drop
    )

    wanted = [i for i in range(len(PLAIN)) if i not in drop]
    assert decoded(output) == [
        frame for i in wanted for frame in frames[names[i][0]][i * FRAMES_PER_SEGMENT : (i + 1) * FRAMES_PER_SEGMENT]
    ]
    source = tmp_path / "source.mp4"
    source.write_bytes(media["A"][0] + b"".join(media["A"][1]))
    times = [dts for _, dts in timeline(output, "v")]
    assert times == [dts for _, dts in timeline(source, "v")][: len(times)]
    assert (len(joined) or 1) == blocks
    inits = [path for path in server.requests if path.endswith(".mp4")]
    assert len(inits) == len(set(inits))


def test_an_audio_init_change_reads_each_segment_with_its_own_header(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clips: tuple[dict[str, Media], dict[str, list[str]]],
) -> None:
    """Under the first header the fragments of another track ID are lost. A decoded AAC frame also depends on the
    frame before it, so each run leaves out its edges."""
    media, frames = clips
    names = ["low"] * 3 + ["high"] * 3

    output = video_download(
        server,
        tmp_path,
        monkeypatch,
        changing_inits(server, media, names, {}, NO_AES, False),
        "shaka",
        True,
        kind=Audio,
    )

    got = decoded(output, stream="a")
    first, before = (sum(samples(segment) for segment in media[name][1][:3]) for name in ("low", "high"))
    later = sum(samples(segment) for segment in media["high"][1][3:])
    runs = [frames["low"][1 : first - 1], frames["high"][before + 1 : before + later - 2]]
    at = [next((i for i in range(len(got)) if got[i : i + len(run)] == run), -1) for run in runs]
    assert -1 < at[0] < at[1]


@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_clear_span_of_audio_keeps_every_frame_at_its_time(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clips: tuple[dict[str, Media], dict[str, list[str]]],
    decryption: str,
) -> None:
    """shaka-packager moves the timeline of the AAC audio it decrypts and puts it under track ID 1."""
    media, _ = clips
    clear_init, clear = media["high"]
    names = ["high" if i in (2, 3) else "high1" for i in range(len(PLAIN))]
    server.routes |= {"/first.mp4": media["high1"][0], **{f"/s{i}.m4s": media[n][1][i] for i, n in enumerate(names)}}
    tags = {0: [FIRST_MAP, W1], 2: [NONE], 4: [W1]}

    output = video_download(server, tmp_path, monkeypatch, tags, decryption, False, kind=Audio)

    source = tmp_path / "source.mp4"
    source.write_bytes(clear_init + b"".join(clear))
    assert decoded(output, stream="a") == decoded(source, stream="a")
    assert timeline(output, "a") == timeline(source, "a")


@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt", "boltcutter"])
def test_a_clear_block_of_audio_is_no_change_of_the_codec_config(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    clips: tuple[dict[str, Media], dict[str, list[str]]],
    decryption: str,
) -> None:
    media, _ = clips
    init, encrypted = media["high1"]
    server.routes |= {"/first.mp4": init, **{f"/s{i}.m4s": segment for i, segment in enumerate(encrypted)}}
    server.routes |= {f"/s{i}.m4s": media["high"][1][i] for i in (3, 4, 5)}
    tags = {0: [FIRST_MAP, W1], 3: [DISCONTINUITY, NONE]}

    video_download(server, tmp_path, monkeypatch, tags, decryption, False, kind=Audio)

    assert "Audio codec config changes" not in caplog.text


def test_a_whole_span_decrypter_reads_packed_audio_with_its_id3_tags(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.routes |= {f"/s{i}.m4s": id3() + plain for i, plain in enumerate(PLAIN)}
    read: list[bytes] = []
    monkeypatch.setattr(hls_module, "decrypt_track", lambda drm, path, *args, **kwargs: read.append(path.read_bytes()))

    video_download(server, tmp_path, monkeypatch, {0: [W1]}, "shaka", False, kind=Audio)

    assert read == [b"".join(id3() + plain for plain in PLAIN)]


def fvtt_init(timescale: int, config: bytes) -> bytes:
    """A WebVTT-in-MP4 init segment with `timescale` and a vttC box of `config`."""
    entry = box(b"wvtt", bytes(6), (1).to_bytes(2, "big"), box(b"vttC", config))
    stsd = full(b"stsd", (1).to_bytes(4, "big") + entry)
    mdhd = full(b"mdhd", bytes(8) + timescale.to_bytes(4, "big") + bytes(8))
    tkhd = full(b"tkhd", bytes(8) + (1).to_bytes(4, "big") + bytes(8))
    trak = box(b"trak", tkhd, box(b"mdia", mdhd, box(b"minf", box(b"stbl", stsd))))
    return box(b"moov", trak, box(b"mvex", full(b"trex", (1).to_bytes(4, "big") + bytes(16))))


@pytest.mark.parametrize(
    "tags, times, heads",
    [
        pytest.param({3: ['#EXT-X-MAP:URI="later.mp4"']}, [0, 6, 12, 18, 24, 30], 2, id="init"),
        pytest.param(
            {2: ["#EXT-X-DISCONTINUITY"], 4: ['#EXT-X-MAP:URI="later.mp4"']},
            [0, 6, 0, 6, 12, 18],
            3,
            id="discontinuity",
        ),
    ],
)
def test_an_fvtt_block_of_an_init_change_keeps_its_cue_times(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tags: dict[int, list[str]],
    times: list[int],
    heads: int,
) -> None:
    """An init change is no timeline reset: the block it starts keeps the shift of the block before it."""
    server.routes |= {"/first.mp4": fvtt_init(1, b"WEBVTT"), "/later.mp4": fvtt_init(1, b"WEBVTT\n\nSTYLE")}
    for i, time in enumerate(times):
        tfdt = box(b"moof", box(b"traf", full(b"tfdt", time.to_bytes(4, "big"))))
        server.routes[f"/s{i}.m4s"] = tfdt + box(b"mdat", b"x")

    output = video_download(
        server, tmp_path, monkeypatch, {0: [FIRST_MAP]} | tags, "shaka", True, kind=Subtitle
    ).read_bytes()
    assert [
        int.from_bytes(output[body + 4 : body + 8], "big") for kind, body, _ in walk(output) if kind == b"tfdt"
    ] == [0, 6, 12, 18, 24, 30]
    assert output.count(b"moov") == heads
