"""A DRM plugin licenses the EXT-X-KEY tags whose KEYFORMAT it names, and a service may carry its challenge."""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import re
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import m3u8
import pytest
from rich.console import Console

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_cenc import RouteSession, playready_box
from tests.core.test_hls_service_drm_keys import (
    CLEAR_INIT,
    KID,
    NONE_KEY,
    OTHER_KID,
    WIDEVINE_KEY,
    ZERO_INIT,
    ZERO_KID,
    encrypted_init,
)
from tests.core.test_kid_windows import box
from tests.core.test_rolling_merge_hls_ism import _Handler, base, make_ctx
from tests.drm_plugins import drm_key
from tests.drm_plugins import xor as xor_all
from unshackle.core import binaries, plugins
from unshackle.core.api.server_keys import drm_preference_name
from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import CustomDRM, PlayReady, Widevine, cenc, key_resolution, verify
from unshackle.core.drm.custom import PEER_KEYS
from unshackle.core.drm.discovery import ensure_track_drm
from unshackle.core.manifests import HLS
from unshackle.core.manifests.hls_key_plan import HlsKeyPlan, served_drms, uri_kid
from unshackle.core.plugins import DrmPlugin
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.title_source import KeyArrival, carry_plugin_licence
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import DownloadContext, Track
from unshackle.core.wire import reconstruct_drm, serialize_track_common

pytestmark = pytest.mark.unit

KEY, WRONG = "a5" * 16, "5a" * 16
KEY_BYTES = bytes.fromhex(KEY)
CLAIMED_KEY = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="claimed://asset-1",KEYFORMAT="com.example.claimed"'
NONE_WITH_FORMAT = '#EXT-X-KEY:METHOD=NONE,KEYFORMAT="com.example.claimed"'
OTHER_ASSET = CLAIMED_KEY.replace("asset-1", "asset-2")
INITS = {
    "a.mp4": encrypted_init(KID),
    "b.mp4": encrypted_init(OTHER_KID),
    "zero.mp4": encrypted_init(ZERO_KID),
    "pssh.mp4": ZERO_INIT,
}
STOP = "^The init segment of track vid names no Key ID for its CLAIMED key tag$"


def xor(data: bytes, key: bytes) -> bytes:
    """`data` with the payload of each mdat box XORed, as CENC leaves the box headers readable."""
    out = bytearray(data)
    for kind, body, end in verify.children(data):
        if kind == b"mdat":
            out[body:end] = xor_all(data[body:end], key)
    return bytes(out)


def decrypt(drm: CustomDRM, src: Path, dst: Path) -> None:
    dst.write_bytes(xor(src.read_bytes(), drm_key(drm)))


def carried(drm: CustomDRM, carry: Any) -> None:
    """The CLAIMED licence: the service answers the challenge, which names the tag URI, with the content key."""
    drm.content_keys[drm.kids[0]] = bytes(carry(f"challenge {drm.data['uri']}".encode())).hex()


CLAIMED = DrmPlugin(
    id="claimed",
    label="CLAIMED",
    licensing="service",
    media="cenc",
    mode="track",
    keyformats=("com.example.claimed",),
    decrypt=decrypt,
    licence=carried,
)


def certified(plugin: DrmPlugin, got: list) -> DrmPlugin:
    """``plugin`` with a licence that puts the service certificate on ``got`` before it carries the challenge."""

    def licence(drm: CustomDRM, carry: Any) -> None:
        got.append(carry.certificate())
        carried(drm, carry)

    return dataclasses.replace(plugin, licence=licence)


@pytest.fixture
def claimed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    yield
    DOWNLOAD_CANCELLED.clear()


@pytest.fixture(autouse=True)
def no_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cenc, "ffprobe", lambda data: {})


@pytest.fixture
def zero_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    """ffprobe names the all-zero Key ID, as it does for an init segment with an all-zero tenc box."""
    zero = {"streams": [{"tags": {"enc_key_id": "AAAAAAAAAAAAAAAAAAAAAA=="}}]}
    monkeypatch.setattr(cenc, "ffprobe", lambda data: zero)


def playlist(*blocks: tuple[str, str]) -> str:
    """A playlist with one discontinuity block for each pair of init segment and key lines."""
    body = "#EXT-X-DISCONTINUITY\n".join(
        f'#EXT-X-MAP:URI="{init}"\n{keys}\n#EXTINF:6.0,\n{i}.m4s\n' for i, (init, keys) in enumerate(blocks)
    )
    return f"#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n{body}#EXT-X-ENDLIST\n"


def video(preference: str | None = None) -> Video:
    track = Video(id_="vid", url="https://example.test/v.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    track.drm_preference = preference
    return track


def plan_of(text: str, track: Video, cdm: Any = None, bridge: bool = False, skip: int = 0) -> HlsKeyPlan:
    manifest = m3u8.loads(text, uri="https://example.test/v.m3u8")
    return HlsKeyPlan.build(manifest, manifest.segments[skip:], track, cdm, bridge, lambda s: INITS.get(s.uri), None)


def licences(tmp_path: Path, licensed: list, keys: dict[str, str] | None = None) -> DownloadContext:
    """A context whose licence step records each DRM, and gives it the content key of its tag URI when `keys` names one."""
    step = by_uri(keys) if keys else None
    return DownloadContext(
        save_path=tmp_path / "v.mp4",
        save_dir=tmp_path / "segments",
        progress=lambda **_: None,
        license_widevine=lambda drm, track_kid=None: (
            licensed.append((drm, track_kid)),
            step and step(drm),
        ),
        cdm=None,
    )


def test_a_plugin_names_the_key_formats_it_licenses_and_a_service_licensing() -> None:
    for bad in (
        {"licensing": "held"},
        {"licence": None},
        {"keyformats": ("COM.EXAMPLE.CLAIMED",)},
        {"media": "own"},
        {"drm_type": "Widevine"},
        {"drm_type": "FairPlay", "keyformats": ()},
    ):
        with pytest.raises(ValueError):
            dataclasses.replace(CLAIMED, **bad)


def test_a_claimed_tag_gets_a_plugin_drm_with_the_init_key_id_and_one_licence(claimed: None, tmp_path: Path) -> None:
    track = video()
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY)), track)
    licensed: list = []

    plan.license(licences(tmp_path, licensed))

    [(drm, kid)] = licensed
    assert isinstance(drm, CustomDRM) and drm.plugin is CLAIMED and kid == KID
    assert drm.kids == [KID] and drm.data == {"uri": "claimed://asset-1"} and track.drm == [drm]


@pytest.mark.parametrize(
    ("second", "kids"),
    [
        pytest.param(CLAIMED_KEY, [KID], id="one-tag-uri"),
        pytest.param(OTHER_ASSET, [KID, OTHER_KID], id="two-tag-uris"),
    ],
)
def test_a_licence_only_run_licenses_each_drm_of_a_claimed_tag_that_the_merge_switches_to_once(
    claimed: None, tmp_path: Path, second: str, kids: list[UUID]
) -> None:
    """The merge keeps the DRM of a tag over the next span under the same tag, so that span's Key ID gets no licence."""
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("b.mp4", second), ("a.mp4", CLAIMED_KEY)), video())
    licensed: list = []

    plan.license(licences(tmp_path, licensed))
    plan.license_later(licences(tmp_path, licensed))

    assert [kid for _, kid in licensed] == kids
    assert all(isinstance(drm, CustomDRM) for drm, _ in licensed)


@pytest.mark.parametrize(
    ("preference", "wanted"), [(None, Widevine), ("widevine", Widevine), ("claimed", CustomDRM)], ids=str
)
def test_a_preference_that_names_the_plugin_picks_its_tag_over_a_widevine_tag(
    claimed: None, tmp_path: Path, preference: str | None, wanted: type
) -> None:
    plan = plan_of(playlist(("a.mp4", f"{CLAIMED_KEY}\n{WIDEVINE_KEY}")), video(preference), cdm_type_stub("widevine"))
    licensed: list = []

    plan.license(licences(tmp_path, licensed))

    assert [type(drm) for drm, _ in licensed] == [wanted]


def test_a_preference_that_names_the_plugin_never_reaches_the_bridge(claimed: None, tmp_path: Path) -> None:
    text = playlist(("a.mp4", CLAIMED_KEY))
    bridged = plan_of(text, video(), cdm_type_stub("widevine"), bridge=True)
    plan = plan_of(text, video("claimed"), cdm_type_stub("widevine"), bridge=True)
    licensed: list = []

    plan.license(licences(tmp_path, licensed))

    assert bridged.bridged is not None
    assert plan.bridged is None and isinstance(licensed[0][0], CustomDRM)


@pytest.mark.parametrize(
    "init",
    [
        pytest.param(encrypted_init(ZERO_KID), id="no-pssh"),
        pytest.param(encrypted_init(ZERO_KID, KID, OTHER_KID), id="two-pssh-kids"),
        pytest.param(encrypted_init(UUID("00010203-0405-0607-0809-0a0b0c0d0e0f"), KID), id="other-placeholder"),
    ],
)
def test_an_init_segment_with_no_real_key_id_stops_the_track_with_one_line(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, init: bytes
) -> None:
    """A placeholder other than all zeros keeps the stop too: the decrypter has a fallback key for all zeros only."""
    monkeypatch.setitem(INITS, "zero.mp4", init)
    plan = plan_of(playlist(("zero.mp4", CLAIMED_KEY)), video())

    with pytest.raises(click.ClickException, match=STOP):
        plan.license(licences(tmp_path, []))


@pytest.mark.parametrize(
    ("name", "init"),
    [
        pytest.param("pssh.mp4", ZERO_INIT, id="all-zero-tenc"),
        pytest.param("both.mp4", encrypted_init(KID, OTHER_KID), id="tenc-before-pssh"),
    ],
)
def test_a_claimed_tag_takes_the_key_id_of_the_tenc_box_then_that_of_the_pssh_boxes(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, init: bytes
) -> None:
    monkeypatch.setitem(INITS, name, init)
    plan = plan_of(playlist((name, CLAIMED_KEY)), video())
    licensed: list = []

    plan.license(licences(tmp_path, licensed))

    [(drm, kid)] = licensed
    assert isinstance(drm, CustomDRM) and drm.kids == [KID] and kid == KID and drm.vaulted
    assert drm.data == {"uri": "claimed://asset-1"}


@pytest.mark.parametrize(
    ("blocks", "skip", "held"),
    [
        pytest.param(
            [("lead.mp4", CLAIMED_KEY), ("pssh.mp4", CLAIMED_KEY), ("b.mp4", CLAIMED_KEY), ("pssh.mp4", CLAIMED_KEY)],
            1,
            {"claimed://asset-1": ["pssh.mp4", "b.mp4"]},
            id="wanted-spans-once-each",
        ),
        pytest.param(
            [("a.mp4", CLAIMED_KEY), ("clear.mp4", NONE_KEY), ("a.mp4", CLAIMED_KEY)],
            0,
            {"claimed://asset-1": ["a.mp4"]},
            id="method-none-span",
        ),
        pytest.param(
            [("pssh.mp4", CLAIMED_KEY), ("clear.mp4", NONE_WITH_FORMAT)],
            0,
            {"claimed://asset-1": ["pssh.mp4"]},
            id="method-none-tag-of-the-plugin",
        ),
        pytest.param(
            [("a.mp4", CLAIMED_KEY), ("b.mp4", CLAIMED_KEY.replace("asset-1", "asset-2"))],
            0,
            {"claimed://asset-1": ["a.mp4"], "claimed://asset-2": ["b.mp4"]},
            id="two-tags-of-the-plugin",
        ),
    ],
)
def test_the_init_segments_of_the_wanted_spans_under_each_tag_of_a_plugin_are_named_once_each(
    claimed: None, blocks: list[tuple[str, str]], skip: int, held: dict[str, list[str]]
) -> None:
    from unshackle.core.manifests.hls_key_plan import claimed_tags

    manifest = m3u8.loads(playlist(*blocks), uri="https://example.test/v.m3u8")

    found = claimed_tags(manifest, manifest.segments[skip:])

    assert {uri: [init.uri for init in tag.inits] for uri, tag in found.items()} == held
    assert all(tag.lone == (len(found) == 1) for tag in found.values())


@pytest.mark.parametrize(
    ("inits", "one_key", "kids"),
    [
        pytest.param([encrypted_init(KID)], False, [KID], id="tenc"),
        pytest.param([ZERO_INIT], True, [KID], id="pssh-of-one-key"),
        pytest.param([ZERO_INIT], False, [], id="no-pssh-with-several-keys"),
        pytest.param([CLEAR_INIT, ZERO_INIT], True, [KID], id="clear-init"),
        pytest.param([ZERO_INIT, encrypted_init(KID)], True, [KID], id="tenc-of-the-same-key-id"),
        pytest.param([ZERO_INIT, encrypted_init(ZERO_KID, OTHER_KID)], True, [], id="pssh-of-another-key-id"),
        pytest.param([encrypted_init(KID), ZERO_INIT], False, [KID], id="later-placeholder"),
        pytest.param([encrypted_init(KID), encrypted_init(OTHER_KID)], False, [KID, OTHER_KID], id="later-tenc"),
        pytest.param([None], True, [], id="unreadable"),
    ],
)
def test_the_init_segments_of_one_tag_name_the_tenc_key_ids_then_with_one_key_the_pssh_key_id(
    inits: list, one_key: bool, kids: list
) -> None:
    """An all-zero tenc takes any content key, so its pssh boxes name a key only in a playlist with one key URI."""
    files = {str(i): data for i, data in enumerate(inits)}
    sections = [m3u8.model.InitializationSection(None, name) for name in files]

    assert HLS.tag_kids(sections, video(), lambda at: files[at.uri], one_key) == kids


@pytest.mark.parametrize(
    ("others", "stops"),
    [
        pytest.param({"again.mp4": ZERO_INIT}, False, id="same-key-id"),
        pytest.param({"again.mp4": CLEAR_INIT, "last.mp4": ZERO_INIT}, False, id="clear-one"),
        pytest.param({"again.mp4": encrypted_init(ZERO_KID, OTHER_KID)}, True, id="other-key-id"),
        pytest.param({"again.mp4": None}, True, id="unreadable"),
    ],
)
def test_each_init_segment_under_the_one_claimed_tag_names_the_same_key_id(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, others: dict, stops: bool
) -> None:
    for name, init in others.items():
        monkeypatch.setitem(INITS, name, init)
    plan = plan_of(playlist(*[(name, CLAIMED_KEY) for name in ("pssh.mp4", *others)]), video())
    licensed: list = []
    ctx = licences(tmp_path, licensed)

    if stops:
        with pytest.raises(click.ClickException, match=STOP):
            plan.license(ctx)
        return

    plan.license(ctx)
    plan.license_later(ctx)

    assert [(drm.kids, kid) for drm, kid in licensed] == [([KID], KID)]


def one_init(*tags: str) -> str:
    """A playlist with no discontinuity: one init segment, then one segment under each key tag of ``tags``."""
    body = "".join(f"{tag}\n#EXTINF:2.0,\n{i}.m4s\n" for i, tag in enumerate(tags))
    return f'#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:2\n#EXT-X-MAP:URI="zero.mp4"\n{body}#EXT-X-ENDLIST\n'


TWO_TAGS = one_init(CLAIMED_KEY, OTHER_ASSET)
STAND_INS = [uri_kid(key) for key in m3u8.loads(TWO_TAGS, uri="https://example.test/v.m3u8").keys]


@pytest.mark.parametrize("pssh_kid", [None, KID], ids=["no-pssh-key-id", "pssh-names-a-key-id"])
def test_two_claimed_tags_over_a_placeholder_init_key_id_get_one_licence_each_under_two_stand_in_key_ids(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pssh_kid
) -> None:
    """Both spans share one init segment whose Key ID is all zeros, so each tag takes the stand-in Key ID of its URI.

    The same init segment under the other tag is no Key ID of another tag, whatever Key ID its pssh boxes name.
    """
    monkeypatch.setitem(INITS, "zero.mp4", encrypted_init(ZERO_KID, pssh_kid) if pssh_kid else encrypted_init(ZERO_KID))
    plan = plan_of(TWO_TAGS, video())
    assert not any(tag.lone for tag in plan.claimed.values()) and STAND_INS[0] != STAND_INS[1]
    licenced: list = []
    step = by_uri({"claimed://asset-1": KEY, "claimed://asset-2": WRONG})
    ctx = licences(tmp_path, [])
    ctx.license_widevine = lambda drm, track_kid=None: (licenced.append((drm, track_kid)), step(drm))

    plan.license(ctx)
    plan.license_later(ctx)
    plan.check_keys(ctx)

    assert [(drm.kids[0], kid, drm.vaulted) for drm, kid in licenced] == [
        (STAND_INS[0], STAND_INS[0], False),
        (STAND_INS[1], STAND_INS[1], False),
    ]


def test_a_real_init_key_id_keeps_its_key_id_beside_a_tag_that_takes_the_stand_in(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(INITS, "other.mp4", encrypted_init(ZERO_KID, OTHER_KID))
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("other.mp4", OTHER_ASSET)), video())
    licenced: list = []
    step = by_uri({"claimed://asset-1": KEY, "claimed://asset-2": WRONG})
    ctx = licences(tmp_path, [])
    ctx.license_widevine = lambda drm, track_kid=None: (licenced.append((drm, track_kid)), step(drm))

    plan.license(ctx)
    plan.license_later(ctx)
    plan.check_keys(ctx)

    assert [(drm.kids[0], kid, drm.vaulted) for drm, kid in licenced] == [
        (KID, KID, True),
        (STAND_INS[1], STAND_INS[1], False),
    ]


@pytest.mark.parametrize("tag", [OTHER_ASSET, ""], ids=["tag-repeated", "tag-in-force"])
def test_a_clear_init_segment_under_a_tag_in_force_takes_no_stand_in_and_needs_no_licence(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    """A clear init segment that follows a key block is not encrypted, so two or more tags give it no stand-in."""
    monkeypatch.setitem(INITS, "clear.mp4", CLEAR_INIT)
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("b.mp4", OTHER_ASSET), ("clear.mp4", tag)), video())
    licenced: list = []

    plan.license(licences(tmp_path, licenced, TWO_KEYS))
    plan.check_keys(licences(tmp_path, licenced, TWO_KEYS))

    assert [(drm.kids[0], kid) for drm, kid in licenced] == [(KID, KID), (OTHER_KID, OTHER_KID)]


def test_an_init_segment_that_cannot_be_read_under_two_tags_keeps_the_stop(claimed: None, tmp_path: Path) -> None:
    """Nothing says whether the init segment is encrypted or names a Key ID, so the run stops as with one tag."""
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("gone.mp4", OTHER_ASSET)), video())

    with pytest.raises(click.ClickException, match=STOP):
        plan.check_keys(licences(tmp_path, []))


def test_the_server_licenses_each_tag_of_a_clear_tail(claimed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A clear init segment under the tag in force needs no licence on the server, as in a local run."""
    monkeypatch.setitem(INITS, "clear.mp4", CLEAR_INIT)
    manifest = m3u8.loads(
        playlist(("a.mp4", CLAIMED_KEY), ("b.mp4", OTHER_ASSET), ("clear.mp4", "")), uri="https://example.test/v.m3u8"
    )

    served = served_drms(manifest, manifest.segments, video("claimed"), CLAIMED, lambda s: INITS.get(s.uri))

    assert [(drm.kids[0], drm.vaulted) for drm in served] == [(KID, True), (OTHER_KID, True)]


def test_a_placeholder_init_whose_pssh_boxes_name_the_key_id_of_another_tag_keeps_the_stop(
    claimed: None, tmp_path: Path
) -> None:
    """The pssh boxes of the init segment name the key of the first tag, so the second tag is not its key."""
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("pssh.mp4", OTHER_ASSET)), video())

    with pytest.raises(click.ClickException, match=STOP):
        plan.check_keys(licences(tmp_path, [], TWO_KEYS))


def test_a_placeholder_init_whose_pssh_boxes_name_a_key_id_of_no_other_tag_takes_the_stand_in(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two tags over two placeholder init segments: the pssh boxes of each name a Key ID that only its own tag holds."""
    monkeypatch.setitem(INITS, "other.mp4", encrypted_init(ZERO_KID, OTHER_KID))
    plan = plan_of(playlist(("pssh.mp4", CLAIMED_KEY), ("other.mp4", OTHER_ASSET)), video())
    licenced: list = []

    plan.license(licences(tmp_path, licenced, TWO_KEYS))
    plan.check_keys(licences(tmp_path, licenced, TWO_KEYS))

    assert [(drm.kids[0], kid) for drm, kid in licenced] == list(zip(STAND_INS, STAND_INS, strict=True))


def test_a_run_that_drops_the_span_of_one_tag_keys_the_other_by_its_stand_in(claimed: None, tmp_path: Path) -> None:
    """A sample window or a filter leaves one span under the second tag: it takes the stand-in Key ID of that tag."""
    plan = plan_of(TWO_TAGS, video(), skip=1)
    licenced: list = []

    plan.license(licences(tmp_path, licenced))
    plan.license_later(licences(tmp_path, licenced))

    assert [kid for _, kid in licenced] == [STAND_INS[1]]


def test_a_stand_in_the_server_served_never_replaces_a_real_init_key_id(claimed: None) -> None:
    """A client that holds a stand-in the server licensed for a tag keeps the real Key ID of an init segment under it."""
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("pssh.mp4", OTHER_ASSET)), video())
    served = {kid: CustomDRM(PEER_KEYS.id, kids=[kid], vaulted=False) for kid in STAND_INS}
    plan.served = served

    assert [(plan.kid(plan.keys[span.start], span.init_section), span.init_section.uri) for span in plan.spans] == [
        (KID, "a.mp4"),
        (STAND_INS[1], "pssh.mp4"),
    ]


def test_a_method_none_tag_with_the_key_format_of_the_plugin_is_no_second_key_tag(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(INITS, "clear.mp4", CLEAR_INIT)
    plan = plan_of(playlist(("pssh.mp4", CLAIMED_KEY), ("clear.mp4", NONE_WITH_FORMAT)), video())
    licensed: list = []

    plan.license(licences(tmp_path, licensed))

    assert [kid for _, kid in licensed] == [KID]


def test_a_later_init_segment_whose_pssh_boxes_name_another_key_id_keeps_the_stop(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first init segment names its Key ID in its tenc box, so the tag names that one."""
    monkeypatch.setitem(INITS, "later.mp4", encrypted_init(ZERO_KID, OTHER_KID))
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("later.mp4", CLAIMED_KEY)), video())
    ctx = licences(tmp_path, [])

    with pytest.raises(click.ClickException, match=STOP):
        plan.license(ctx)
        plan.license_later(ctx)


def test_a_later_init_segment_that_names_no_key_id_takes_the_first_key_id_of_the_tag(
    claimed: None, tmp_path: Path
) -> None:
    plan = plan_of(playlist(("a.mp4", CLAIMED_KEY), ("zero.mp4", CLAIMED_KEY)), video())
    licensed: list = []

    plan.license(licences(tmp_path, licensed))
    plan.license_later(licences(tmp_path, licensed))

    assert [kid for _, kid in licensed] == [KID]


@pytest.mark.parametrize("others", [{}, {"again.mp4": ZERO_INIT}], ids=["one-init-segment", "two-init-segments"])
def test_a_key_change_to_the_claimed_tag_in_the_merge_reads_the_key_id_of_the_pssh_boxes(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, others: dict
) -> None:
    """The merge holds the current init segment, which the plan cannot read itself: it reads each other one."""
    monkeypatch.setitem(INITS, "pssh.mp4", None)
    for name, init in others.items():
        monkeypatch.setitem(INITS, name, init)
    monkeypatch.setitem(INITS, "clear.mp4", CLEAR_INIT)
    plan = plan_of(playlist(("clear.mp4", NONE_KEY), *((name, CLAIMED_KEY) for name in ("pssh.mp4", *others))), video())
    assert plan.first is not None
    init_section = plan.spans[1].init_section
    assert init_section is not None
    reads: list[str] = []
    plan.read_init = lambda at: reads.append(at.uri) or INITS.get(at.uri)
    licensed: list = []
    try:
        drm = plan.switch(licences(tmp_path, licensed), plan.first, None, (init_section, ZERO_INIT))
    finally:
        DOWNLOAD_CANCELLED.clear()

    assert isinstance(drm, CustomDRM) and drm.kids == [KID] and licensed == [(drm, KID)]
    assert reads == list(others)


@pytest.mark.parametrize(
    ("loaded", "keys"),
    [pytest.param(False, CLAIMED_KEY, id="tag-dropped"), pytest.param(True, NONE_KEY, id="no-tag")],
)
def test_a_keys_only_track_is_licensed_under_the_key_id_of_its_drm(
    claimed: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zero_ffprobe: None, loaded: bool, keys: str
) -> None:
    """The server read the Key ID of the track: the all-zero tenc Key ID that ffprobe names is no source."""
    if not loaded:
        monkeypatch.setattr(plugins, "PLUGINS", {})
    track = video()
    track.drm = [CustomDRM(PEER_KEYS.id, kids=[KID], drm_type="FairPlay")]
    licensed: list = []

    plan_of(playlist(("pssh.mp4", keys)), track).license(licences(tmp_path, licensed))

    assert licensed == [(track.drm[0], KID)]


@pytest.mark.parametrize(
    ("blocks", "skip", "kid"),
    [
        pytest.param([("lead.mp4", CLAIMED_KEY), ("pssh.mp4", CLAIMED_KEY)], 1, KID, id="pssh"),
        pytest.param([("lead.mp4", CLAIMED_KEY), ("a.mp4", CLAIMED_KEY)], 1, KID, id="tenc"),
        pytest.param([("pssh.mp4", CLAIMED_KEY), ("again.mp4", CLAIMED_KEY)], 0, None, id="another-key-id-later"),
        pytest.param([("clear.mp4", NONE_KEY), ("pssh.mp4", CLAIMED_KEY)], 0, None, id="init-of-no-claimed-tag"),
    ],
)
def test_a_track_drm_that_a_service_set_reads_its_first_key_id_from_the_first_wanted_init_segment(
    claimed: None, monkeypatch: pytest.MonkeyPatch, blocks: list[tuple[str, str]], skip: int, kid: UUID | None
) -> None:
    """Each key tag of the playlist is dropped. A lead that the run drops, and the init of a clear span, are no claimed inits."""
    monkeypatch.setitem(INITS, "lead.mp4", encrypted_init(OTHER_KID))
    monkeypatch.setitem(INITS, "again.mp4", encrypted_init(ZERO_KID, OTHER_KID))
    monkeypatch.setitem(INITS, "clear.mp4", CLEAR_INIT)
    track = video()
    track.drm = [Widevine.from_init_data(encrypted_init(KID, KID))]
    plan = plan_of(playlist(*blocks), track, skip=skip)

    assert plan.first_kid() == kid


def test_without_the_plugin_a_claimed_tag_stays_unsupported() -> None:
    with pytest.raises(NotImplementedError):
        plan_of(playlist(("a.mp4", CLAIMED_KEY)), video())


def test_a_preference_may_name_a_plugin_that_is_not_loaded_and_reads_as_none_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})
    track = video("claimed")
    track.drm = [Widevine.from_init_data(encrypted_init(KID, KID))]

    assert track.drm_preference is None
    assert track.get_drm_for_cdm(cdm_type_stub("widevine")) is track.drm[0]

    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})

    assert track.drm_preference == "claimed" and not track.prefers_playready(None)
    with pytest.raises(ValueError):
        video("not a plugin id")


def licence_of(
    answer: bytes | None = None, vault: MemoryVault | None = None, certificate: Any = None, **flags: Any
) -> tuple[CustomDRM, list]:
    """Run the licence step of a claimed track; the list holds the calls of the service callbacks."""
    calls: list = []
    keys = resolver(vaults_of(vault or MemoryVault()), **flags)
    if answer is not None:
        keys.service.get_claimed_license = lambda **kw: calls.append(kw) or answer
    if certificate is not None:
        keys.service.get_claimed_service_certificate = lambda **kw: calls.append(kw) or certificate
    track = video()
    drm = CustomDRM("claimed", kids=[KID], data={"uri": "claimed://asset-1"})
    track.drm = [drm]
    keys.licence_for(track, SimpleNamespace(tracks=SimpleNamespace(videos=[track])), key_table())(drm, track_kid=KID)
    keys.wait_vault_writes()
    return drm, calls


def test_the_service_carries_the_challenge_with_the_title_and_track(claimed: None) -> None:
    drm, [call] = licence_of(bytes.fromhex(KEY))

    assert drm.content_keys == {KID: KEY}
    assert call["challenge"] == b"challenge claimed://asset-1" and sorted(call) == ["challenge", "title", "track"]


@pytest.mark.parametrize(
    ("certificate", "asked"),
    [
        (b"service certificate", [["title", "track"], ["challenge", "title", "track"]]),
        (None, [["challenge", "title", "track"]]),
    ],
    ids=["service", "none"],
)
def test_the_plugin_gets_the_service_certificate_of_the_title_and_track(
    monkeypatch: pytest.MonkeyPatch, certificate: bytes | None, asked: list
) -> None:
    got: list = []
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: certified(CLAIMED, got)})
    drm, calls = licence_of(bytes.fromhex(KEY), certificate=certificate)

    assert got == [certificate] and drm.content_keys == {KID: KEY}
    assert [sorted(call) for call in calls] == asked


@pytest.mark.parametrize(
    "callback",
    [
        pytest.param(
            lambda challenge, title, track, **rest: (challenge, title, track, sorted(rest)), id="any-keywords"
        ),
        pytest.param(lambda challenge, title, track: (challenge, title, track, []), id="three-arguments"),
    ],
)
def test_a_service_callback_that_does_not_declare_the_uri_gets_what_it_got(claimed: None, callback: Any) -> None:
    got: list = []
    service = SimpleNamespace(get_claimed_license=lambda **kw: got.append(callback(**kw)) or bytes.fromhex(KEY))
    drm = CustomDRM("claimed", kids=[KID], data={"uri": "claimed://asset-1"})

    assert carry_plugin_licence(service, drm, "the title", "the track") and drm.content_keys == {KID: KEY}
    assert got == [(b"challenge claimed://asset-1", "the title", "the track", [])]


def test_a_service_callback_that_declares_the_uri_gets_the_uri_of_the_key_tag(claimed: None) -> None:
    got: list = []
    service = SimpleNamespace(get_claimed_license=lambda challenge, title, track, uri: got.append(uri) or KEY_BYTES)
    drm = CustomDRM("claimed", kids=[KID], data={"uri": "claimed://asset-1"})

    assert carry_plugin_licence(service, drm, "the title", "the track") and drm.content_keys == {KID: KEY}
    assert got == ["claimed://asset-1"]


def test_a_vault_key_comes_before_the_service(claimed: None) -> None:
    drm, calls = licence_of(bytes.fromhex(WRONG), MemoryVault({KID: KEY}), certificate=b"service certificate")

    assert drm.content_keys == {KID: KEY} and calls == []


def test_a_service_without_the_callback_stops_the_track_with_one_line(claimed: None) -> None:
    with pytest.raises(click.ClickException, match="^TEST has no get_claimed_license to license track vid$") as e:
        licence_of()
    assert getattr(e.value, "error_code", None) == APIErrorCode.DRM_ERROR


def missing(track: Any, drm: Any, kid: Any = None) -> None:
    raise click.ClickException(f"No content key for {track.id}")


IMPORT = SimpleNamespace(
    key_arrival=KeyArrival.EXPORT,
    server_vault=None,
    server_cdm_type="widevine",
    licenses_locally=lambda track: False,
    license_track=missing,
)


def test_a_remote_or_import_run_asks_its_key_source_and_never_the_service(claimed: None) -> None:
    with pytest.raises(click.ClickException, match="^No content key for vid$"):
        licence_of(bytes.fromhex(KEY), source=IMPORT)


def test_a_remote_or_import_run_still_takes_a_known_key(claimed: None) -> None:
    drm, calls = licence_of(bytes.fromhex(WRONG), MemoryVault({KID: KEY}), source=IMPORT)

    assert drm.content_keys == {KID: KEY} and calls == []


def test_the_server_reads_a_plugin_preference_as_no_drm_system(claimed: None) -> None:
    assert drm_preference_name(video("claimed")) is None and drm_preference_name(video("pr")) == "playready"


PLAIN = [box(b"mdat", b"CLAIMED clear segment %d. " % i * 8) for i in range(3)]
DECRYPTED = xor(INITS["a.mp4"] + b"".join(xor(s, bytes.fromhex(KEY)) for s in PLAIN), bytes.fromhex(KEY))


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, claimed: None) -> Iterator[ThreadingHTTPServer]:
    """An fMP4 playlist under a claimed tag; ffmpeg "decodes" only the right plaintext."""
    monkeypatch.setattr(binaries, "FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(verify, "kid_windows", lambda path: None)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == DECRYPTED)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.routes = {"/a.mp4": INITS["a.mp4"]}  # type: ignore[attr-defined]
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:2", '#EXT-X-MAP:URI="a.mp4"', CLAIMED_KEY]
    for i, segment in enumerate(PLAIN):
        srv.routes[f"/{i}.m4s"] = xor(segment, bytes.fromhex(KEY))  # type: ignore[attr-defined]
        lines += ["#EXTINF:2.0,", f"{i}.m4s"]
    srv.routes["/v.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


def download(
    server: ThreadingHTTPServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> tuple[Video, MemoryVault]:
    vault = MemoryVault()
    keys = resolver(vaults_of(vault))
    keys.service.get_claimed_license = lambda **kw: bytes.fromhex(key)
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    track = Video(id_="vid", url=f"{base(server)}v.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = keys.licence_for(track, SimpleNamespace(tracks=SimpleNamespace(videos=[track])), key_table())
    try:
        HLS.download_track(track, ctx)
    finally:
        keys.wait_vault_writes()
    return track, vault


def test_a_claimed_track_downloads_licenses_through_the_service_and_decrypts(server, tmp_path, monkeypatch) -> None:
    track, vault = download(server, tmp_path, monkeypatch, KEY)

    assert track.path.read_bytes() == xor(
        INITS["a.mp4"] + b"".join(xor(s, bytes.fromhex(KEY)) for s in PLAIN), bytes.fromhex(KEY)
    )
    assert vault.added == {KID: KEY}


def test_a_claimed_track_whose_init_names_its_key_id_in_its_pssh_boxes_only_downloads_and_decrypts(
    server, tmp_path, monkeypatch
) -> None:
    """The licence runs through the service callback under the Key ID of the pssh boxes, and stores that key."""
    server.routes["/a.mp4"] = ZERO_INIT
    plain = xor(ZERO_INIT, bytes.fromhex(KEY)) + b"".join(PLAIN)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == plain)

    track, vault = download(server, tmp_path, monkeypatch, KEY)

    assert track.path.read_bytes() == plain and vault.added == {KID: KEY}


def test_a_service_licence_key_that_does_not_decode_stops_the_track(server, tmp_path, monkeypatch) -> None:
    with pytest.raises(
        click.ClickException, match=f"^The CLAIMED content key of KID {KID.hex} does not decrypt track vid$"
    ):
        download(server, tmp_path, monkeypatch, WRONG)
    assert not (tmp_path / "claimed.mp4").exists()


def test_a_plugin_drm_the_service_set_decrypts_the_untagged_span_before_a_method_none_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = dataclasses.replace(CLAIMED, licensing="held", keyformats=(), licence=None)
    monkeypatch.setattr(plugins, "PLUGINS", {held.id: held})
    monkeypatch.setattr(binaries, "FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(verify, "kid_windows", lambda path: None)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.routes = {"/0.ts": xor(PLAIN[0], bytes.fromhex(KEY)), "/1.ts": PLAIN[1]}  # type: ignore[attr-defined]
    srv.routes["/v.m3u8"] = (  # type: ignore[attr-defined]
        b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n0.ts\n#EXT-X-KEY:METHOD=NONE\n#EXTINF:2.0,\n1.ts\n#EXT-X-ENDLIST\n"
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        keys = resolver(vaults_of(MemoryVault()))
        monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
        drm = CustomDRM("claimed", kids=[KID])
        drm.content_keys[KID] = KEY
        track = Video(id_="vid", url=f"{base(srv)}v.m3u8", language="en", descriptor=Track.Descriptor.HLS)
        track.drm = [drm]
        ctx = make_ctx(tmp_path, "held.ts")
        ctx.license_widevine = lambda *a, **kw: None
        HLS.download_track(track, ctx)
    finally:
        srv.shutdown()
        thread.join(timeout=5)

    assert track.path.read_bytes().startswith(PLAIN[0])


def test_a_plugin_drm_type_shows_in_the_key_tree_the_licence_log_and_the_rest_track_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shown = dataclasses.replace(CLAIMED, drm_type="FairPlay")
    monkeypatch.setattr(plugins, "PLUGINS", {shown.id: shown})
    keys = resolver(vaults_of(MemoryVault()))
    keys.service.get_claimed_license = lambda **kw: bytes.fromhex(KEY)
    track, table = video(), key_table()
    title = SimpleNamespace(tracks=SimpleNamespace(videos=[track]))
    ctx = licences(tmp_path, [])
    ctx.license_widevine = keys.licence_for(track, title, table)

    logged: list = []
    monkeypatch.setattr(key_resolution, "log_event", lambda operation, **kw: logged.append(kw))
    plan_of(playlist(("a.mp4", CLAIMED_KEY)), track, cdm_type_stub("widevine")).license(ctx)
    keys.wait_vault_writes()
    console = Console(record=True, width=200, file=io.StringIO())
    console.print(table)
    listed = serialize_track_common(track)["drm"]
    tree = console.export_text()
    shown_text = tree + json.dumps(logged, default=str) + json.dumps(listed)

    assert re.search(f"FairPlay *\n└── {KID.hex}:{KEY}", tree) and "Requesting FairPlay license" in json.dumps(logged)
    assert listed == [{"type": "cenckeys", "kids": [KID.hex], "label": "FairPlay", "drm_type": "FairPlay"}]
    assert logged and all(
        kw["context"]["drm_type"] == "FairPlay" for kw in logged if "drm_type" in kw.get("context", {})
    )
    assert sum("drm_type" in kw.get("context", {}) for kw in logged) >= 2
    assert not re.search("widevine|playready", shown_text, re.IGNORECASE)
    [rebuilt] = reconstruct_drm(listed)
    assert isinstance(rebuilt, CustomDRM) and rebuilt.plugin is PEER_KEYS and rebuilt.label == "FairPlay"
    [relabelled] = reconstruct_drm([{**listed[0], "label": "Widevine"}])
    assert relabelled.label == "FairPlay"


class Recorded(_Handler):
    def do_GET(self) -> None:
        self.server.paths.append(self.path)  # type: ignore[attr-defined]
        super().do_GET()


@pytest.fixture
def media(claimed: None) -> Iterator[ThreadingHTTPServer]:
    """A server of the init segments of INITS and of the segments that `serve` puts on it."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Recorded)
    srv.routes = {f"/{name}": data for name, data in INITS.items() if data}  # type: ignore[attr-defined]
    srv.paths = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


def serve(srv: ThreadingHTTPServer, blocks: list[tuple[str, str]], keys: tuple[str, ...] = (KEY, KEY)) -> Video:
    """Put the playlist of `blocks` on `srv`, the segment of each block encrypted with its key of `keys`."""
    srv.routes["/v.m3u8"] = playlist(*blocks).encode()  # type: ignore[attr-defined]
    for i, (_, key) in enumerate(zip(blocks, keys, strict=True)):
        srv.routes[f"/{i}.m4s"] = xor(PLAIN[i], bytes.fromhex(key))  # type: ignore[attr-defined]
    return Video(id_="vid", url=f"{base(srv)}v.m3u8", language="en", descriptor=Track.Descriptor.HLS)


def by_uri(keys: dict[str, str]) -> Any:
    """A licence step with no run cache: the CLAIMED service answers each tag URI with its key of `keys`."""

    def license_widevine(drm: CustomDRM, track_kid: UUID | None = None) -> None:
        CLAIMED.licence(drm, lambda challenge: bytes.fromhex(keys[challenge.decode().split()[-1]]))

    return license_widevine


def no_segment_requested(srv: ThreadingHTTPServer) -> bool:
    return not any(path.endswith(".m4s") for path in srv.paths)  # type: ignore[attr-defined]


def test_two_claimed_tags_that_give_one_init_key_id_two_content_keys_stop_before_the_download(
    media: ThreadingHTTPServer, tmp_path: Path
) -> None:
    """Both spans are encrypted under the Key ID of their one init segment, so the second tag's key cannot decrypt."""
    track = serve(media, [("a.mp4", CLAIMED_KEY), ("a.mp4", OTHER_ASSET)])
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = by_uri({"claimed://asset-1": KEY, "claimed://asset-2": WRONG})

    with pytest.raises(
        click.ClickException, match=f"^The CLAIMED content key of KID {KID.hex} does not decrypt track vid$"
    ) as e:
        HLS.download_track(track, ctx)

    assert getattr(e.value, "error_code", None) == APIErrorCode.DRM_ERROR
    assert no_segment_requested(media) and not ctx.save_path.exists()


def test_a_claimed_licence_key_that_does_not_decode_a_span_stops_the_track_and_deletes_the_output(
    media: ThreadingHTTPServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decode check of each merged span stays the safety net: the run cache gives the second tag the same key."""
    good = {xor(INITS["a.mp4"] + xor(PLAIN[i], bytes.fromhex(KEY)), bytes.fromhex(KEY)) for i in range(2)}
    monkeypatch.setattr(binaries, "FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(verify, "kid_windows", lambda path: None)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() in good)
    track = serve(media, [("a.mp4", OTHER_ASSET), ("a.mp4", CLAIMED_KEY)])
    keys = resolver(vaults_of(MemoryVault()))
    answers = {b"challenge claimed://asset-1": KEY, b"challenge claimed://asset-2": WRONG}
    keys.service.get_claimed_license = lambda challenge, **kw: bytes.fromhex(answers[challenge])
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = keys.licence_for(track, SimpleNamespace(tracks=SimpleNamespace(videos=[track])), key_table())

    try:
        with pytest.raises(
            click.ClickException, match=f"^The CLAIMED content key of KID {KID.hex} does not decrypt track vid$"
        ):
            HLS.download_track(track, ctx)
    finally:
        keys.wait_vault_writes()

    assert not ctx.save_path.exists()


def serve_two_tags(srv, keys: tuple[str, ...]) -> Video:
    """One init segment with a placeholder Key ID and a claimed tag per key of ``keys`` on ``srv``; each segment is XORed with its key."""
    srv.routes.update({"/zero.mp4": INITS["zero.mp4"], "/v.m3u8": TWO_TAGS.encode()})
    for i, key in enumerate(keys):
        srv.routes[f"/{i}.m4s"] = xor(PLAIN[i], bytes.fromhex(key))
    return Video(id_="vid", url=f"{base(srv)}v.m3u8", language="en", descriptor=Track.Descriptor.HLS)


CHALLENGES = [b"challenge claimed://asset-1", b"challenge claimed://asset-2"]
TWO_KEYS = {"claimed://asset-1": KEY, "claimed://asset-2": WRONG}


@pytest.mark.parametrize(
    ("served", "truth"),
    [
        pytest.param((KEY, WRONG), (KEY, WRONG), id="two-keys"),
        pytest.param((KEY, KEY), (KEY, KEY), id="one-key"),
        pytest.param((KEY, WRONG), (KEY, KEY), id="wrong-key"),
    ],
)
def test_each_span_over_a_placeholder_init_decrypts_with_the_key_of_its_own_tag(
    server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: tuple, truth: tuple
) -> None:
    """The decode check accepts each span only as the key of its own tag decrypts it, so one key for the whole file fails."""
    track = serve_two_tags(server, truth)
    plain = [xor(INITS["zero.mp4"], bytes.fromhex(key)) + PLAIN[i] for i, key in enumerate(truth)]
    monkeypatch.setattr(binaries, "FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(verify, "kid_windows", lambda path: None)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() in plain)
    answers = dict(zip(CHALLENGES, served, strict=True))
    calls: list = []
    keys = resolver(vaults_of(vault := MemoryVault()))
    keys.service.get_claimed_license = lambda challenge, **kw: (
        calls.append(challenge) or bytes.fromhex(answers[challenge])
    )
    monkeypatch.setattr(verify, "DECRYPT_HOOK", keys.decrypt_verified)
    pushed: list = []
    monkeypatch.setattr(
        type(keys),
        "server_vault",
        property(lambda self: SimpleNamespace(add_keys=lambda *args: pushed.append(args[1]))),
    )
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = keys.licence_for(track, SimpleNamespace(tracks=SimpleNamespace(videos=[track])), key_table())

    try:
        if served != truth:
            with pytest.raises(
                click.ClickException,
                match=f"^The CLAIMED content key of KID {STAND_INS[1].hex} does not decrypt track vid$",
            ):
                HLS.download_track(track, ctx)
            assert not ctx.save_path.exists()
        else:
            HLS.download_track(track, ctx)
            assert track.path.read_bytes() == b"".join(plain)
    finally:
        keys.wait_vault_writes()

    assert calls == CHALLENGES
    assert vault.asked == [] and vault.added == {} and vault.told == [] and pushed == []
    assert not any(kid in keys.LICENSE_KEY_CACHE for kid in STAND_INS)


def test_a_claimed_tag_of_a_segment_plugin_leaves_the_clear_segments_as_they_are(
    media: ThreadingHTTPServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    segment = dataclasses.replace(CLAIMED, mode="segment", finish=lambda drm, path, track: True)
    monkeypatch.setattr(plugins, "PLUGINS", {segment.id: segment})
    monkeypatch.setattr(binaries, "FFMPEG", None)
    media.routes["/clear.mp4"] = CLEAR_INIT  # type: ignore[attr-defined]
    none = "#EXT-X-KEY:METHOD=NONE"
    track = serve(media, [("clear.mp4", none), ("a.mp4", CLAIMED_KEY), ("clear.mp4", none)], ("00", KEY, "00"))
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = by_uri({"claimed://asset-1": KEY})

    HLS.download_track(track, ctx)

    assert [track.path.read_bytes().count(part) for part in PLAIN] == [1] * len(PLAIN)


def test_a_claimed_rotation_licenses_each_tag_once_before_the_download_and_downloads(
    media: ThreadingHTTPServer, tmp_path: Path
) -> None:
    track = serve(media, [("a.mp4", CLAIMED_KEY), ("b.mp4", OTHER_ASSET)], (KEY, WRONG))
    licensed: list = []
    ctx = make_ctx(tmp_path, "claimed.mp4")
    licence = by_uri({"claimed://asset-1": KEY, "claimed://asset-2": WRONG})
    ctx.license_widevine = lambda drm, track_kid=None: (
        licence(drm),
        licensed.append((track_kid, no_segment_requested(media))),
    )

    HLS.download_track(track, ctx)

    assert licensed == [(KID, True), (OTHER_KID, True)]
    assert track.path.exists() and not no_segment_requested(media)


def test_a_later_claimed_tag_over_an_init_that_names_no_key_id_downloads_by_its_stand_in(
    media: ThreadingHTTPServer, tmp_path: Path
) -> None:
    track = serve(media, [("a.mp4", CLAIMED_KEY), ("zero.mp4", OTHER_ASSET)], (KEY, WRONG))
    licensed: list = []
    licence = by_uri({"claimed://asset-1": KEY, "claimed://asset-2": WRONG})
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = lambda drm, track_kid=None: (
        licence(drm),
        licensed.append((track_kid, no_segment_requested(media))),
    )

    HLS.download_track(track, ctx)

    assert licensed == [(KID, True), (STAND_INS[1], True)]
    assert track.path.read_bytes() == b"".join(
        xor(INITS[name], bytes.fromhex(key)) + PLAIN[i]
        for i, (name, key) in enumerate([("a.mp4", KEY), ("zero.mp4", WRONG)])
    )


def test_an_init_key_id_that_the_drm_of_its_claimed_tag_does_not_hold_stops_before_the_download(
    media: ThreadingHTTPServer, tmp_path: Path
) -> None:
    """The merge keeps the DRM of a tag over the next span under the same tag: its licence keys only the first Key ID."""
    track = serve(media, [("a.mp4", CLAIMED_KEY), ("b.mp4", CLAIMED_KEY)])
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = by_uri({"claimed://asset-1": KEY})

    with pytest.raises(
        CustomDRM.Exceptions.CEKNotFound, match=f"^No content key for KID {OTHER_KID.hex} of track vid$"
    ):
        HLS.download_track(track, ctx)

    assert no_segment_requested(media) and not ctx.save_path.exists()


def test_a_method_none_span_under_the_init_segment_of_a_claimed_span_keeps_the_refusal(
    media: ThreadingHTTPServer, tmp_path: Path
) -> None:
    """A decrypter reads the clear samples as encrypted from the tenc box of the init segment they share."""
    track = serve(media, [("a.mp4", CLAIMED_KEY), ("a.mp4", NONE_KEY)])
    media.routes["/1.m4s"] = PLAIN[1]  # type: ignore[attr-defined]
    ctx = make_ctx(tmp_path, "claimed.mp4")
    ctx.license_widevine = by_uri({"claimed://asset-1": KEY})

    with pytest.raises(
        NotImplementedError,
        match="^The METHOD=NONE segments of track vid share the init segment of its CLAIMED key tag$",
    ):
        HLS.download_track(track, ctx)

    assert no_segment_requested(media) and not ctx.save_path.exists()


def no_init(method: str) -> m3u8.M3U8:
    """A claimed tag of ``method`` over one MPEG-TS segment, with no init segment and no IV."""
    key = CLAIMED_KEY.replace("METHOD=SAMPLE-AES", f"METHOD={method}")
    text = f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:5\n{key}\n#EXTINF:6.0,\n5.ts\n#EXT-X-ENDLIST\n"
    return m3u8.loads(text, uri="https://example.test/v.m3u8")


def test_the_server_gives_a_claimed_sample_aes_tag_with_no_init_segment_the_stand_in_drm_of_its_uri(
    claimed: None,
) -> None:
    manifest = no_init("SAMPLE-AES")

    [drm] = served_drms(manifest, manifest.segments, video("claimed"), CLAIMED, lambda s: None)

    assert isinstance(drm, CustomDRM) and drm.plugin is CLAIMED and drm.vaulted is False
    assert drm.kids == [uri_kid(manifest.keys[0])] and drm.data == {"uri": "claimed://asset-1"}


def test_the_server_refuses_another_claimed_method_with_no_init_segment(claimed: None) -> None:
    manifest = no_init("SAMPLE-AES-CTR")

    with pytest.raises(
        click.ClickException, match="^Cannot license the CLAIMED DRM of track vid over --remote or an import$"
    ):
        served_drms(manifest, manifest.segments, video("claimed"), CLAIMED, lambda s: None)


def test_the_server_keys_a_claimed_fmp4_span_by_its_init_key_id_as_before(claimed: None) -> None:
    manifest = m3u8.loads(playlist(("a.mp4", CLAIMED_KEY)), uri="https://example.test/v.m3u8")

    [drm] = served_drms(manifest, manifest.segments, video("claimed"), CLAIMED, lambda s: INITS.get(s.uri))

    assert isinstance(drm, CustomDRM) and drm.kids == [KID] and drm.vaulted is True


PLAYREADY_KEY = (
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;base64,'
    f'{base64.b64encode(playready_box(KID)).decode()}",'
    'KEYFORMAT="com.microsoft.playready",KEYFORMATVERSIONS="1"'
)


def prefetched(preference: str | None) -> Video:
    """A track whose first segment carries a Widevine, a PlayReady and a claimed tag, as a prefetch segment does."""
    track = video(preference)
    track.data["hls"] = {"playlist_text": playlist(("a.mp4", f"{WIDEVINE_KEY}\n{PLAYREADY_KEY}\n{CLAIMED_KEY}"))}
    track.session = RouteSession({"a.mp4": INITS["a.mp4"]})
    return track


def test_a_preference_that_names_the_plugin_of_a_claimed_tag_skips_the_widevine_and_playready_tags(
    claimed: None,
) -> None:
    track = prefetched("claimed")

    assert track.load_drm_from_playlist(claims={"com.example.claimed"}) is True

    assert track.drm is not None
    assert [type(drm) for drm in track.drm] == [CustomDRM]
    assert track.drm[0].kids == [KID]


@pytest.mark.parametrize("preference", [None, "playready"])
def test_without_a_preference_for_the_plugin_the_widevine_and_playready_tags_give_the_drm(
    claimed: None, preference: str | None
) -> None:
    track = prefetched(preference)

    assert track.load_drm_from_playlist(claims={"com.example.claimed"}) is True

    assert track.drm is not None
    assert [type(drm) for drm in track.drm] == [Widevine, PlayReady]


@pytest.mark.parametrize(
    ("claims", "drm_types"), [({"com.example.claimed"}, [CustomDRM]), (set(), [Widevine, PlayReady])]
)
def test_on_the_server_a_preference_for_the_plugin_replaces_the_widevine_drm_of_the_master_playlist(
    claimed: None, claims: set[str], drm_types: list[type]
) -> None:
    track = prefetched(None)
    assert track.load_drm_from_playlist(claims={"com.example.claimed"}) is True
    track.drm_preference = "claimed"

    ensure_track_drm(track, claims=claims)

    assert [type(drm) for drm in track.drm or []] == drm_types


def held_widevine(track: Video) -> list[Any]:
    """The Widevine and PlayReady DRM that the master playlist gives the track, with the plugin preferred after."""
    assert track.load_drm_from_playlist(claims={"com.example.claimed"}) is True
    track.drm_preference = "claimed"
    assert track.drm is not None
    return track.drm


def test_on_the_server_a_track_keeps_its_drm_when_the_reread_fails_or_gives_no_plugin_drm(
    claimed: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    track = prefetched(None)
    held = held_widevine(track)

    monkeypatch.setattr(
        Video, "load_drm_from_playlist", lambda *a, **k: (_ for _ in ()).throw(click.ClickException("x"))
    )
    with pytest.raises(click.ClickException):
        ensure_track_drm(track, claims={"com.example.claimed"})
    assert track.drm is held

    monkeypatch.setattr(Video, "load_drm_from_playlist", lambda self, *a, **k: setattr(self, "drm", [Widevine]) or True)
    ensure_track_drm(track, claims={"com.example.claimed"})
    assert track.drm is held


@pytest.mark.parametrize("change", ["custom", "dash"])
def test_on_the_server_a_track_with_a_plugin_drm_or_of_dash_is_not_read_again(claimed: None, change: str) -> None:
    track = prefetched(None)
    held = held_widevine(track)
    if change == "custom":
        held.append(CustomDRM("claimed", kids=[KID]))
    else:
        track.descriptor = Track.Descriptor.DASH
    track.data["hls"] = {}

    ensure_track_drm(track, claims={"com.example.claimed"})

    assert track.drm is held
