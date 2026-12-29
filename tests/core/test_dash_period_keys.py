"""A DASH track whose periods have their own content keys: each key span licenses once and decrypts on its own.

The media is CENC from Shaka Packager, one packaging per period so each period has its own init and starts at tfdt 0.
A run is judged against the same periods packaged clear, so a wrong key in any period shows as other sample bytes.
"""

from __future__ import annotations

import importlib
import os
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import click
import pytest
import requests
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, key_table
from tests.core.test_all_drm import playready_object
from tests.core.test_early_key_check import Cdm, Run, Vault, rows, samples, server
from tests.core.test_engine_merge import WRONG_KEY, base, engine, make_ctx
from unshackle.core import binaries
from unshackle.core.api.errors import APIError
from unshackle.core.api.server_keys import client_track_kid, require_track_pssh
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DOWNLOAD_LICENCE_ONLY
from unshackle.core.drm import Widevine
from unshackle.core.drm.cenc import PLAYREADY_ID
from unshackle.core.drm.verify import walk
from unshackle.core.import_service import ImportService
from unshackle.core.manifests import DASH, dash
from unshackle.core.tracks.segment_store import segment_index

__all__ = ["engine", "server"]

A = (UUID(hex="11" * 16), "a1" * 16)
B = (UUID(hex="22" * 16), "b2" * 16)
C = (UUID(hex="33" * 16), "c3" * 16)
SEGMENTS = 3
UNKNOWN_SYSTEM = "urn:uuid:94ce86fb-07ff-4f43-adb8-93d2fa968ca2"
KEPT = 10**18

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt), reason="requires ffmpeg and the packagers"
)

Media = tuple[bytes, list[bytes]]


def package(tmp: Path, kind: str, key: tuple[UUID, str] | None) -> Media:
    """The init and the segments of a 6 s clip of `kind`, CENC-encrypted with `key` or clear."""
    src = tmp / f"{kind}.mp4"
    if not src.exists():
        source = (
            ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=6", "-c:v", "libx264", "-preset", "veryfast"]
            + ["-pix_fmt", "yuv420p", "-x264-params", "keyint=48:min-keyint=48:scenecut=0"]
            if kind == "video"
            else ["-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-c:a", "aac", "-b:a", "128k"]
        )
        subprocess.run([str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", *source, str(src)], check=True)
    out = tmp / f"{kind}-{key[0].hex if key else 'clear'}"
    out.mkdir()
    stream = f"in={src},stream={kind},init_segment={out / 'init.mp4'},segment_template={out / 's$Number$.m4s'}"
    encrypt = (
        [
            "--enable_raw_key_encryption",
            "--keys",
            f"label=:key_id={key[0].hex}:key={key[1]}",
            "--iv",
            "0123456789abcdef",
        ]
        + ["--clear_lead", "0", "--protection_systems", "CommonSystem"]
        if key
        else []
    )
    subprocess.run(
        [str(binaries.ShakaPackager), stream, *encrypt, "--segment_duration", "2", "--fragment_duration", "2"],
        check=True,
        capture_output=True,
    )
    return (out / "init.mp4").read_bytes(), [(out / f"s{i}.m4s").read_bytes() for i in range(1, SEGMENTS + 1)]


@pytest.fixture(scope="module")
def clips(tmp_path_factory) -> dict[tuple[str, UUID | None], Media]:
    tmp = tmp_path_factory.mktemp("period-keys")
    return {
        (kind, key[0] if key else None): package(tmp, kind, key)
        for kind in ("video", "audio")
        for key in (A, B, C, None)
    }


def protection(kid: UUID | None, system: str = "widevine") -> str:
    """The ContentProtection of a period: "cenc" names only the default KID, "pssh" only a Widevine PSSH, "shared" only
    a Widevine PSSH of the KID and C, "keyless" only the scheme, "zero" names the zero default KID beside the PSSH,
    "both" adds a PlayReady object, and another scheme URI adds that key system."""
    if kid is None:
        return ""
    default = UUID(int=0) if system == "zero" else kid
    cenc = (
        f'<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc" cenc:default_KID="{default}"/>'
    )
    if system == "cenc":
        return cenc
    if system == "keyless":
        return '<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>'
    if system not in ("widevine", "pssh", "shared", "zero", "both"):
        return cenc + f'<ContentProtection schemeIdUri="{system}"/>'
    pssh = PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[kid, C[0]] if system == "shared" else [kid]).dumps()
    widevine = (
        f'<ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"><cenc:pssh>{pssh}</cenc:pssh>'
        "</ContentProtection>"
    )
    if system == "both":
        pro = f'<pro xmlns="urn:microsoft:playready">{playready_object(kid)}</pro>'
        widevine += f'<ContentProtection schemeIdUri="urn:uuid:{PLAYREADY_ID}">{pro}</ContentProtection>'
    return widevine if system in ("pssh", "shared") else cenc + widevine


def track_of(srv: Any, clips: dict, kind: str, periods: list[tuple], at: str, system: str = "widevine") -> Any:
    """The track of a manifest with one period per (packaging KID, ContentProtection KID[, `protection` system]).

    A None packaging KID packs the clear clip.
    """
    xml = []
    for n, (media_kid, named, *own) in enumerate(periods):
        init, segments = clips[(kind, media_kid)]
        srv.routes[f"/{at}/p{n}/init.mp4"] = init
        for i, segment in enumerate(segments):
            srv.routes[f"/{at}/p{n}/s{i}.m4s"] = segment
        urls = "".join(f'<SegmentURL media="p{n}/s{i}.m4s"/>' for i in range(len(segments)))
        rep = (
            '<AdaptationSet contentType="video" mimeType="video/mp4" lang="en"><Representation id="v0" '
            'codecs="avc1.64001e" bandwidth="1000000" width="640" height="360">'
            if kind == "video"
            else '<AdaptationSet contentType="audio" mimeType="audio/mp4" lang="en"><Representation id="a0" '
            'codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="44100">'
        )
        xml.append(
            f'<Period id="{n}" duration="PT6S">{rep}{protection(named, UNKNOWN_SYSTEM if named == C[0] else (own or [system])[0])}<SegmentList timescale="1" duration="2">'
            f'<Initialization sourceURL="p{n}/init.mp4"/>{urls}</SegmentList></Representation></AdaptationSet></Period>'
        )
    mpd = (
        '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="static"'
        f' mediaPresentationDuration="PT{6 * len(periods)}S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">'
        f"<BaseURL>{base(srv)}{at}/</BaseURL>{''.join(xml)}</MPD>"
    )
    tracks = DASH.from_text(mpd, url=f"{base(srv)}{at}/manifest.mpd").to_tracks(language="en")
    return (tracks.videos if kind == "video" else tracks.audio)[0]


def rewrite(data: bytes, track_id: int, edit_list: bool = True) -> bytes:
    """Media with each tkhd, trex and tfhd set to `track_id`, and its edts made a free box unless `edit_list`."""
    out = bytearray(data)
    for kind, body, _ in walk(data):
        if kind == b"tkhd":
            struct.pack_into(">I", out, body + (20 if data[body] == 1 else 12), track_id)
        elif kind in (b"trex", b"tfhd"):
            struct.pack_into(">I", out, body + 4, track_id)
        elif kind == b"edts" and not edit_list:
            out[body - 4 : body] = b"free"
    return bytes(out)


def zero_kid(init: bytes) -> bytes:
    """An init whose tenc names the zero KID; a clear init as it is."""
    if b"tenc" not in init:
        return init
    kid = init.index(b"tenc") + 12
    return init[:kid] + bytes(16) + init[kid + 16 :]


def zeroed(clips: dict) -> dict:
    return {key: (zero_kid(init), segments) for key, (init, segments) in clips.items()}


def presentation(path: Path) -> list[int]:
    """The presentation time of each video packet of a file, as FFprobe reads it."""
    probe = subprocess.run(
        [str(binaries.FFProbe), "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts", "-of", "csv=p=0"]
        + [str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return sorted(int(line) for line in probe.stdout.split())


class Licence:
    """The licence callback of a run: each call records the track KID and gets the content keys it holds."""

    def __init__(self, *keys: tuple[UUID, str]) -> None:
        self.keys = dict(keys)
        self.calls: list[UUID | None] = []

    def __call__(self, drm: Any, track_kid: UUID | None = None, **_: Any) -> None:
        self.calls.append(track_kid)
        for kid in {track_kid, *drm.kids} - {None}:
            if kid in self.keys:
                drm.content_keys[kid] = self.keys[kid]


def download(srv: Any, clips: dict, tmp_path: Path, kind: str, periods: list, at: str, licence: Callable) -> Path:
    track = track_of(srv, clips, kind, periods, at)
    ctx = make_ctx(tmp_path, f"{at}.mp4")
    ctx.license_widevine = licence
    DASH.download_track(track, ctx)
    return ctx.save_path


def reference(srv: Any, clips: dict, tmp_path: Path, kind: str, count: int) -> bytes:
    """The samples of the same periods packaged clear, through the same merge."""
    path = download(srv, clips, tmp_path, kind, [(None, None)] * count, f"clear-{kind}-{count}", Licence())
    return samples(path.read_bytes())


def segment_hits(srv: Any, at: str) -> dict[str, int]:
    return {path: srv.hits[path] for path in sorted(srv.routes) if path.startswith(f"/{at}/")}


DECRYPTERS = [("boltcutter", True), ("mp4decrypt", True), ("shaka", True), ("boltcutter", False)]


@pytest.mark.parametrize("kind", ["video", "audio"])
@pytest.mark.parametrize(
    "decryption, merge", DECRYPTERS, ids=[f"{d}-{'merge' if m else 'whole'}" for d, m in DECRYPTERS]
)
def test_each_period_decrypts_with_its_own_key(server, clips, tmp_path, monkeypatch, kind, decryption, merge):
    monkeypatch.setattr(config, "decryption", decryption)
    monkeypatch.setattr(config, "merge_segments", merge)
    monkeypatch.setattr(config, "decrypt_segments", merge)
    licence = Licence(A, B)

    path = download(server, clips, tmp_path, kind, [(A[0], A[0]), (B[0], B[0])], "two", licence)

    assert licence.calls == [A[0], B[0]]
    assert samples(path.read_bytes()) == reference(server, clips, tmp_path, kind, 2)
    assert not path.with_name(path.name + ".span").exists()


@pytest.mark.parametrize("period", [0, 1])
@pytest.mark.parametrize("decryption", ["shaka", "boltcutter"])
def test_an_html_segment_in_a_period_stops_the_track_before_the_decrypt(
    server, clips, tmp_path, monkeypatch, decryption, period
):
    """shaka-packager drops what follows the page and exits 0."""
    monkeypatch.setattr(config, "decryption", decryption)
    track = track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "html")
    server.routes[f"/html/p{period}/s1.m4s"] = b"<!DOCTYPE html><html></html>" * 10
    ctx = make_ctx(tmp_path, "html.mp4")
    ctx.license_widevine = Licence(A, B)

    with pytest.raises(click.ClickException, match="holds data that is not MP4.*<!DOCTYPE html>"):
        DASH.download_track(track, ctx)


@pytest.mark.parametrize(
    "periods",
    [[(None, None), (A[0], A[0])], [(A[0], A[0]), (None, None)]],
    ids=["clear-then-encrypted", "encrypted-then-clear"],
)
def test_a_clear_period_beside_an_encrypted_one_is_a_span_with_no_drm(server, clips, tmp_path, periods):
    licence = Licence(A)

    path = download(server, clips, tmp_path, "video", periods, "mixed", licence)

    assert licence.calls == [A[0]]
    assert samples(path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)


def test_a_key_that_comes_back_is_licensed_once(server, clips, tmp_path):
    licence = Licence(A, B)

    path = download(server, clips, tmp_path, "video", [(A[0], A[0]), (B[0], B[0]), (A[0], A[0])], "aba", licence)

    assert licence.calls == [A[0], B[0]]
    assert samples(path.read_bytes()) == reference(server, clips, tmp_path, "video", 3)


def test_the_same_key_in_every_period_keeps_the_requests_and_the_path_of_one_span(server, clips, tmp_path, monkeypatch):
    monkeypatch.setattr(
        DASH, "license_spans", lambda *a, **kw: pytest.fail("a single key span licenses as before"), raising=False
    )
    licence = Licence(A)
    track = track_of(server, clips, "video", [(A[0], A[0]), (A[0], A[0])], "same")
    ctx = make_ctx(tmp_path, "same.mp4")
    ctx.license_widevine = licence

    DASH.download_track(track, ctx)

    assert licence.calls == [A[0]]
    hits = segment_hits(server, "same")
    assert hits.pop("/same/p0/init.mp4") == 1 and hits.pop("/same/p1/init.mp4") == 0
    assert set(hits.values()) == {1}
    assert samples(ctx.save_path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)


def test_a_wrong_vault_key_in_the_second_period_flags_only_that_pair(server, clips, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "merge_segments", False)
    vault = Vault(tmp_path / "v.db", {A[0]: A[1], B[0]: WRONG_KEY})
    second = MemoryVault(name="second")
    run = Run(monkeypatch, vault, second, cdm=Cdm(dict([B])))
    track = track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "vault")
    ctx = make_ctx(tmp_path, "vault.mp4")
    ctx.license_widevine = run.keys.licence_for(track, None, key_table())

    DASH.download_track(track, ctx)
    run.vaults.wait_writes()

    assert rows(tmp_path / "v.db")["flags"] == [("TEST", B[0].hex, WRONG_KEY, "local")]
    assert run.cdm.calls == [B[0]]
    assert second.added == {A[0]: A[1], B[0]: B[1]}
    assert samples(ctx.save_path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)


@pytest.mark.parametrize(
    "periods, licence, message",
    [
        (
            [(A[0], A[0]), (C[0], C[0])],
            Licence(A),
            "No DRM system that unshackle can license encrypts period 1 of track",
        ),
        ([(A[0], A[0]), (B[0], B[0])], Licence(A), f"No content key for KID {B[0].hex} of period 1 of track"),
    ],
    ids=["no-drm", "no-key"],
)
def test_a_period_that_cannot_be_licensed_stops_before_the_download(server, clips, tmp_path, periods, licence, message):
    track = track_of(server, clips, "video", periods, "stop")
    ctx = make_ctx(tmp_path, "stop.mp4")
    ctx.license_widevine = licence

    with pytest.raises(click.ClickException) as raised:
        DASH.download_track(track, ctx)

    assert message in str(raised.value) and "\n" not in str(raised.value)
    assert not any(hits for path, hits in segment_hits(server, "stop").items() if "init" not in path)
    assert not ctx.save_path.exists()


def test_a_licence_only_run_licenses_every_span(server, clips, tmp_path, monkeypatch):
    licence = Licence(A, B)
    monkeypatch.setattr(DOWNLOAD_LICENCE_ONLY, "is_set", lambda: True)
    track = track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "only")
    ctx = make_ctx(tmp_path, "only.mp4")
    ctx.license_widevine = licence

    DASH.download_track(track, ctx)

    assert licence.calls == [A[0], B[0]]
    assert {kid for drm in track.drm for kid in drm.content_keys} == {A[0], B[0]}


def test_the_server_takes_the_pssh_and_kid_of_a_later_period(server, clips):
    track = track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "remote")
    later = PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[B[0]]).dumps()

    require_track_pssh(track, later, "widevine")

    assert client_track_kid(B[0].hex, track) == B[0]
    assert client_track_kid(C[0].hex, track) is None
    with pytest.raises(APIError):
        require_track_pssh(track, PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[C[0]]).dumps(), "widevine")
    assert ImportService.track_kids(track) == {A[0], B[0]}

    for bad in ("not base64", "AAAA"):
        [*track.data["dash"]["manifest"].iterfind(".//pssh")][-1].text = bad
        assert client_track_kid(A[0].hex, track) == A[0]


@pytest.mark.parametrize(
    "periods, asked",
    [([(A[0], None), (B[0], None)], [A[0], B[0]]), ([(None, None), (A[0], None)], [A[0]])],
    ids=["two-keys", "clear-then-encrypted"],
)
def test_a_drm_the_service_set_licenses_every_span(server, clips, tmp_path, periods, asked):
    track = track_of(server, clips, "video", periods, "service")
    track.drm = [Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[asked[0]]))]
    licence = Licence(A, B)
    ctx = make_ctx(tmp_path, "service.mp4")
    ctx.license_widevine = licence

    DASH.download_track(track, ctx)

    assert licence.calls == asked
    assert samples(ctx.save_path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)


@pytest.mark.parametrize(
    "periods, spans",
    [
        ([(A[0], A[0]), (B[0], B[0])], 2),
        ([(A[0], A[0]), (A[0], None)], 1),
        ([(A[0], A[0], "pssh"), (A[0], A[0])], 1),
        ([(None, None), (A[0], A[0], "zero")], 1),
        ([(A[0], A[0]), (B[0], B[0], "pssh")], 2),
    ],
    ids=["two-keys", "same-key-named-once", "same-key-named-later", "zero-default-kid", "second-key-named-by-pssh"],
)
def test_an_init_that_names_the_zero_kid_takes_the_kids_of_its_manifest(server, clips, tmp_path, periods, spans):
    licence = Licence(A, B)

    path = download(server, zeroed(clips), tmp_path, "video", periods, f"zero-{spans}", licence)

    assert len(licence.calls) == spans
    assert samples(path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)


@pytest.mark.parametrize(
    "periods, spans, zero",
    [
        ([(A[0], A[0]), (A[0], A[0], "shared")], 1, True),
        ([(A[0], A[0], "zero"), (B[0], B[0], "zero")], 2, True),
        ([(A[0], A[0], "zero"), (B[0], B[0], "zero")], 2, False),
    ],
    ids=["earlier-key-in-a-shared-pssh", "zero-kid-named-twice", "real-kid-named-twice"],
)
def test_a_later_period_takes_the_kids_its_own_manifest_gives(server, clips, tmp_path, periods, spans, zero):
    media = zeroed(clips) if zero else clips
    licence = Licence(A, B, C)

    path = download(server, media, tmp_path, "video", periods, f"later-{spans}-{zero}", licence)

    assert len(licence.calls) == spans
    assert samples(path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)


SHARED_LATER = [(A[0], A[0]), (A[0], A[0], "shared"), (C[0], A[0], "shared")]


@pytest.mark.parametrize(
    "periods, preset, pssh, message",
    [
        (
            [(A[0], A[0]), (B[0], B[0], "keyless")],
            False,
            True,
            "No DRM system that unshackle can license encrypts period 1",
        ),
        ([(A[0], A[0]), (B[0], B[0], "keyless")], True, True, "The manifest names no KID for the zero KID of period 1"),
        ([(A[0], A[0]), (C[0], A[0], "shared")], False, True, "No content key of its own for the zero KID of period 1"),
        (SHARED_LATER, False, True, "No content key of its own for the zero KID of period 2"),
        (
            [(A[0], A[0]), (C[0], A[0], "shared")],
            False,
            False,
            "The manifest names no KID for the zero KID of period 1",
        ),
    ],
    ids=[
        "no-kid-in-the-manifest",
        "no-kid-in-the-manifest-service-drm",
        "later-key-in-a-shared-pssh",
        "later-key-in-a-second-shared-pssh",
        "no-init-pssh",
    ],
)
def test_a_later_zero_kid_period_that_names_no_one_kid_stops_before_the_download(
    server, clips, tmp_path, periods, preset, pssh, message
):
    media = {
        key: (init if pssh else init.replace(b"pssh", b"free"), segments)
        for key, (init, segments) in zeroed(clips).items()
    }
    track = track_of(server, media, "video", periods, "unnamed")
    if preset:
        track.drm = [Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[A[0]]))]
    ctx = make_ctx(tmp_path, "unnamed.mp4")
    ctx.license_widevine = Licence(A, B, C)

    with pytest.raises(click.ClickException) as raised:
        DASH.download_track(track, ctx)

    assert message in str(raised.value) and "\n" not in str(raised.value)
    assert not any(hits for path, hits in segment_hits(server, "unnamed").items() if "init" not in path)


def test_a_zero_kid_span_whose_drm_owns_another_kid_stops_before_the_download(server, clips, tmp_path):
    track = track_of(server, zeroed(clips), "video", [(A[0], A[0]), (B[0], B[0])], "zero-service", system="cenc")
    track.drm = [Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[A[0]]))]
    licence = Licence(A, B)
    ctx = make_ctx(tmp_path, "zero-service.mp4")
    ctx.license_widevine = licence

    with pytest.raises(click.ClickException, match="No content key of its own for the zero KID of period 1 of track"):
        DASH.download_track(track, ctx)

    assert licence.calls == [A[0], B[0]]
    assert not any(hits for path, hits in segment_hits(server, "zero-service").items() if "init" not in path)


@pytest.mark.parametrize(
    "periods, track_id, edit_list",
    [([(None, None), (A[0], A[0])], 2, True), ([(A[0], A[0]), (B[0], B[0])], 1, False)],
    ids=["track-id-2", "no-edit-list"],
)
def test_a_span_that_shaka_renumbers_or_moves_joins_in_place(
    server, clips, tmp_path, monkeypatch, periods, track_id, edit_list
):
    monkeypatch.setattr(config, "decryption", "shaka")
    changed = {
        key: (rewrite(init, track_id, edit_list), [rewrite(s, track_id) for s in segments])
        for key, (init, segments) in clips.items()
    }

    path = download(server, changed, tmp_path, "video", periods, f"shaka-{track_id}", Licence(A, B))
    clear = download(server, changed, tmp_path, "video", [(None, None)] * 2, f"shaka-clear-{track_id}", Licence())

    joined, source = presentation(path), presentation(clear)
    assert len(joined) == len(source) == 2 * SEGMENTS * 48
    assert [pts - joined[0] for pts in joined] == [pts - source[0] for pts in source]


def mark_kept(ctx: Any) -> set[int]:
    """Give each segment file a failed run kept the KEPT mtime, and return their indices."""
    kept = set()
    for path in ctx.save_dir.iterdir():
        if (index := segment_index(path)) is not None and not path.name.endswith(".!dev"):
            os.utime(path, ns=(KEPT, KEPT))
            kept.add(index)
    return kept


def test_a_failure_in_the_second_span_resumes_and_a_changed_span_does_not(server, clips, tmp_path, monkeypatch):
    """A run that resumes merges the segment files the failed run kept, untouched; a changed span merges none of them.

    The KEPT mtime marks a kept file, so a fetch of it again shows on the client side, whatever requests the server
    counts for a segment that failed or was cut in flight.
    """
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    merged: list[dict[int, int]] = []
    merge = dash.merge_spans

    def spy(track: Any, ctx: Any, *args: Any) -> None:
        files = (path for path in ctx.save_dir.iterdir() if not path.name.endswith(".!dev"))
        merged.append({i: path.stat().st_mtime_ns for path in files if (i := segment_index(path)) is not None})
        merge(track, ctx, *args)

    monkeypatch.setattr(dash, "merge_spans", spy)
    licence = Licence(A, B, C)
    track = track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "resume")
    lost = server.routes.pop("/resume/p1/s1.m4s")
    ctx = make_ctx(tmp_path, "resume.mp4")
    ctx.license_widevine = licence
    ctx.max_workers = 1

    with pytest.raises(requests.HTTPError):
        DASH.download_track(track, ctx)
    DOWNLOAD_CANCELLED.clear()
    server.routes["/resume/p1/s1.m4s"] = lost
    kept = mark_kept(ctx)
    DASH.download_track(track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "resume"), ctx)

    assert kept and 4 not in kept
    assert sorted(merged[-1]) == list(range(2 * SEGMENTS))
    assert {i: merged[-1][i] for i in kept} == dict.fromkeys(kept, KEPT)
    assert samples(ctx.save_path.read_bytes()) == reference(server, clips, tmp_path, "video", 2)

    track = track_of(server, clips, "video", [(A[0], A[0]), (B[0], B[0])], "resume")
    server.routes.pop("/resume/p1/s2.m4s")
    with pytest.raises(requests.HTTPError):
        DASH.download_track(track, ctx)
    DOWNLOAD_CANCELLED.clear()
    assert mark_kept(ctx)
    DASH.download_track(track_of(server, clips, "video", [(A[0], A[0]), (C[0], B[0])], "resume"), ctx)

    assert sorted(merged[-1]) == list(range(2 * SEGMENTS))
    assert KEPT not in merged[-1].values()
    assert samples(ctx.save_path.read_bytes()) == samples(
        download(server, clips, tmp_path, "video", [(A[0], A[0]), (C[0], B[0])], "changed", Licence(A, C)).read_bytes()
    )
