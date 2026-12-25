"""Unit tests for the HDR10+ to Dolby Vision conversion: the L1 built from HDR10+ histograms, the
generator config, the active-area share, and the dl and REST API entry points. Nothing runs
dovi_tool, hdr10plus_tool or FFmpeg."""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import unshackle.commands.dl as dl_module
from tests.admission import refusal
from tests.remote.sessions import launch_session
from unshackle.core import mux_step, temp
from unshackle.core.api import download_manager, handlers, key_policy
from unshackle.core.config import config
from unshackle.core.mux_step import hybrid_plan, hybrid_source_tracks, hybrid_step_error, missing_hybrid_error
from unshackle.core.service import Service, TrackRequest
from unshackle.core.services import Services
from unshackle.core.tracks import Audio, Chapter, Subtitle, Tracks, Video
from unshackle.core.tracks import hybrid as hybrid_mod
from unshackle.core.tracks.hybrid import (
    Hybrid,
    frame_stats,
    hdr10plus_mean_pq,
    hdr10plus_shots,
    measured_shots,
    nits_to_pq,
)
from unshackle.core.tracks.selection import (
    generated_dv_ranges,
    hybrid_gate_failure,
    keep_generated_dv_bases,
)

pytestmark = pytest.mark.unit

INDEXES = [1, 5, 10, 25, 50, 75, 90, 95, 99]


def histogram(nits: dict[int, float]) -> dict[int, float]:
    """A full 9-slot histogram: every distribution slot at 50 nits unless given."""
    return {index: nits.get(index, 50.0) for index in INDEXES}


def scene_info(values: dict[int, float], average_rgb: float = 30.0) -> dict[str, Any]:
    return {
        "LuminanceParameters": {
            "AverageRGB": round(average_rgb * 10),
            "LuminanceDistributions": {
                "DistributionIndex": list(values),
                "DistributionValues": [round(v * 10) for v in values.values()],
            },
            "MaxScl": [0, 0, 0],
        }
    }


def metadata(
    scenes: list[tuple[int, dict[int, float]]], first_frame: int = 0, average_rgb: float = 30.0
) -> dict[str, Any]:
    """HDR10+ JSON in hdr10plus_tool's layout, one SceneInfo entry per frame."""
    frames = [scene_info(values, average_rgb) for length, values in scenes for _ in range(length)]
    firsts, frame = [], first_frame
    for length, _ in scenes:
        firsts.append(frame)
        frame += length
    return {
        "JSONInfo": {"HDR10plusProfile": "B", "Version": "1.0"},
        "SceneInfo": frames,
        "SceneInfoSummary": {"SceneFirstFrameIndex": firsts, "SceneFrameNumbers": [n for n, _ in scenes]},
    }


def test_pq_matches_the_st2084_reference_points() -> None:
    assert round(nits_to_pq(100)) == 2081
    assert round(nits_to_pq(1000)) == 3079
    assert round(nits_to_pq(10000)) == 4095
    assert round(nits_to_pq(0)) == 0


def test_the_slots_outside_the_distribution_do_not_move_the_mean() -> None:
    """Index 5 is a luminance-Y value and index 10 a pixel share, so neither is a maxRGB percentile."""
    base = hdr10plus_mean_pq(histogram({5: 50.0, 10: 50.0}))
    changed = hdr10plus_mean_pq(histogram({5: 4000.0, 10: 9.7}))
    assert base == changed


def test_the_mean_is_taken_in_pq_not_in_linear_light() -> None:
    """Half the pixels at 1 nit and half at 1000: PQ of the linear mean is far brighter than the PQ mean."""
    values = histogram({1: 1.0, 25: 1.0, 50: 1.0, 75: 1000.0, 90: 1000.0, 95: 1000.0, 99: 1000.0})
    mean = hdr10plus_mean_pq(values)
    assert mean is not None
    assert mean < nits_to_pq(500.5) - 400


LETTERBOXED = histogram({1: 0.0, 25: 20.0, 50: 40.0, 75: 80.0, 90: 150.0, 95: 200.0, 99: 400.0})


def test_letterbox_bars_are_left_out_of_the_mean() -> None:
    """Black up to the bar share and flat above it: the active mean is the plateau itself."""
    bars_then_plateau = histogram({1: 0.0, 25: 200.0, 50: 200.0, 75: 200.0, 90: 200.0, 95: 200.0, 99: 200.0})
    full, active = hdr10plus_mean_pq(bars_then_plateau, 1.0), hdr10plus_mean_pq(bars_then_plateau, 0.75)
    assert full is not None and active is not None
    assert active == pytest.approx(nits_to_pq(200.0))
    assert full < active


def test_a_scene_with_no_black_pixels_keeps_its_whole_frame() -> None:
    """A title that changes aspect ratio has full-frame scenes, and those have no bars to leave out."""
    full_frame = {**LETTERBOXED, 1: 0.5}
    assert hdr10plus_mean_pq(full_frame, 0.75) == hdr10plus_mean_pq(full_frame, 1.0)


def test_each_scene_becomes_one_shot_with_its_own_cut() -> None:
    meta = metadata([(3, histogram({99: 200.0})), (5, histogram({99: 800.0}))], first_frame=1000)

    shots = hdr10plus_shots(meta)

    assert [(s["start"], s["duration"]) for s in shots] == [(0, 3), (3, 5)]
    levels = [s["metadata_blocks"][0]["Level1"] for s in shots]
    assert [lv["max_pq"] for lv in levels] == [round(nits_to_pq(200.0)), round(nits_to_pq(800.0))]
    assert all(lv["min_pq"] == 0 and lv["avg_pq"] < lv["max_pq"] for lv in levels)


def test_avg_is_the_pq_mean_and_not_the_average_rgb() -> None:
    """dovi_tool's PQ(AverageMaxRGB) is far brighter than the PQ mean; the shot must carry the PQ mean."""
    meta = metadata([(2, LETTERBOXED)], average_rgb=150.0)

    (shot,) = hdr10plus_shots(meta, 0.8)

    mean = hdr10plus_mean_pq(LETTERBOXED, 0.8)
    assert mean is not None and mean != hdr10plus_mean_pq(LETTERBOXED, 1.0)
    assert shot["metadata_blocks"][0]["Level1"]["avg_pq"] == round(mean)
    assert round(mean) < round(nits_to_pq(150.0)) - 100


def test_a_scene_without_a_full_distribution_falls_back_to_the_average_rgb() -> None:
    values = histogram({})
    del values[25]
    meta = metadata([(2, values)])

    (shot,) = hdr10plus_shots(meta)

    assert shot["metadata_blocks"][0]["Level1"]["avg_pq"] == round(nits_to_pq(30.0))


def test_the_peak_skips_the_pixel_share_slot_but_keeps_the_luminance_slot() -> None:
    """Index 10 holds a percentage (100 = every pixel under 100 nits), which would read as 10 nits in a
    near-black scene. Index 5 holds the 99.99% luminance, a real brightness that can top index 99."""
    dark = {index: 0.2 for index in INDEXES}
    dark[10] = 10.0
    (dark_shot,) = hdr10plus_shots(metadata([(2, dark)]))
    assert dark_shot["metadata_blocks"][0]["Level1"]["max_pq"] == round(nits_to_pq(0.2))

    (bright_shot,) = hdr10plus_shots(metadata([(2, histogram({5: 1400.0, 99: 1200.0}))]))
    assert bright_shot["metadata_blocks"][0]["Level1"]["max_pq"] == round(nits_to_pq(1400.0))


def test_an_empty_histogram_takes_its_peak_from_maxscl_and_caps_the_avg() -> None:
    meta = metadata([(2, {})], average_rgb=900.0)
    meta["SceneInfo"][0]["LuminanceParameters"]["MaxScl"] = [4000, 6000, 5000]

    (shot,) = hdr10plus_shots(meta)

    level1 = shot["metadata_blocks"][0]["Level1"]
    assert level1["max_pq"] == round(nits_to_pq(600.0))
    assert level1["avg_pq"] == level1["max_pq"]


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(config, "generate_dv_mode", "v29")
    monkeypatch.setattr(hybrid_mod, "log_event", lambda *a, **k: None)

    @contextlib.contextmanager
    def no_status(*args: Any, **kwargs: Any) -> Iterator[None]:
        yield

    monkeypatch.setattr(hybrid_mod.console, "status", no_status)


def make_hybrid() -> Hybrid:
    """Build a Hybrid without __init__, which would demux real video tracks."""
    obj = Hybrid.__new__(Hybrid)
    obj.log = logging.getLogger("hybrid-test")
    obj.rpu_file = "RPU.bin"
    obj.hdr10plus_file = "HDR10Plus.json"
    obj.base_path = config.directories.temp / "base.mp4"
    obj.raw_base = None
    return obj


def hybrid_track(path: Path, range_: Video.Range, transfer: str | None = None, **probe: Any) -> Any:
    """A downloaded track as the hybrid step reads it, with the FFprobe result given."""
    colour = {"color_transfer": transfer, **probe} if transfer else probe
    return SimpleNamespace(
        id="b", path=path, width=None, height=2160, range=range_, sample_start=0.0, _probe_colour=lambda: colour
    )


def stub_hybrid_steps(monkeypatch: pytest.MonkeyPatch, *steps: str, tool: str | None = "hdr10plus_tool") -> None:
    """Make the stream, Level 5 and inject steps (and those named) do nothing, with a fixed active area."""
    for name in ("extract_stream", "level_5", "injecting", *steps):
        monkeypatch.setattr(Hybrid, name, lambda self, *a, **k: None)
    monkeypatch.setattr(Hybrid, "detect_active_area", lambda self, path: ((0, 100, 0, 100), 0.9))
    monkeypatch.setattr(hybrid_mod.console, "print", lambda *a, **k: None)
    monkeypatch.setattr(hybrid_mod, "HDR10PlusTool", tool)


def capture_generate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The config that dovi.generate gets, filled in when it runs."""
    written: dict[str, Any] = {}
    monkeypatch.setattr(
        hybrid_mod.dovi,
        "generate",
        lambda config_path, output, **k: written.update(json.loads(config_path.read_text())),
    )
    return written


@pytest.mark.parametrize("top, expected", [(277, (2160 - 554) / 2160), (1000, None)])
def test_active_area_share(top: int, expected: float | None, quiet: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A letterboxed picture gives its crop and share of the frame; an implausibly small one gives None.

    cropdetect settles over its frames, so the last crop line counts.
    """

    def fake_run(self: Hybrid, args: list[str]) -> SimpleNamespace:
        if "format=duration" in args:
            return SimpleNamespace(returncode=0, stdout='{"format": {"duration": "100"}}', stderr="")
        if "stream=width,height" in args:
            return SimpleNamespace(returncode=0, stdout='{"streams": [{"width": 3840, "height": 2160}]}', stderr="")
        return SimpleNamespace(
            returncode=0, stdout="", stderr=f"crop=3840:2160:0:0\ncrop=3840:{2160 - 2 * top}:0:{top}"
        )

    monkeypatch.setattr(Hybrid, "run_crop_tool", fake_run)

    area = make_hybrid().detect_active_area(Path("base.mkv"))

    if expected is None:
        assert area is None
    else:
        assert area is not None
        assert area[0] == (0, top, 0, top)
        assert area[1] == pytest.approx(expected)


def test_conversion_writes_a_cm29_config_with_shots_and_cleans_up(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "HDR10Plus.json").write_text(json.dumps(metadata([(4, LETTERBOXED), (2, histogram({99: 900.0}))])))
    hybrid = make_hybrid()
    monkeypatch.setattr(hybrid, "probe_hdr_metadata", lambda: (1000, 1, 650, 120))
    seen: dict[str, Any] = {}

    def fake_generate(config_json: Path, output: Path, **kwargs: Any) -> bytes:
        seen.update(json.loads(config_json.read_text()))
        output.write_bytes(b"rpu")
        return b""

    monkeypatch.setattr(hybrid_mod.dovi, "generate", fake_generate)

    hybrid.convert_hdr10plus_to_dv(0.9)

    assert seen["cm_version"] == "V29"
    assert seen["level6"]["max_content_light_level"] == 650
    assert [s["duration"] for s in seen["shots"]] == [4, 2]
    assert seen["shots"][0]["metadata_blocks"][0]["Level1"]["avg_pq"] == round(hdr10plus_mean_pq(LETTERBOXED, 0.9) or 0)
    assert "length" not in seen
    assert (tmp_path / "RPU.bin").exists()
    assert not (tmp_path / "HDR10Plus.json").exists() and not (tmp_path / "generate.json").exists()


def run_conversion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str) -> tuple[dict, dict]:
    """Convert a two-scene HDR10+ file in the given generate_dv_mode; return the config and generate's kwargs."""
    monkeypatch.setattr(config, "generate_dv_mode", mode)
    (tmp_path / "HDR10Plus.json").write_text(json.dumps(metadata([(4, LETTERBOXED), (2, histogram({99: 900.0}))])))
    hybrid = make_hybrid()
    monkeypatch.setattr(hybrid, "probe_hdr_metadata", lambda: (1000, 1, 650, 120))
    seen: dict[str, Any] = {}
    called: dict[str, Any] = {}

    def fake_generate(config_json: Path, output: Path, **kwargs: Any) -> bytes:
        seen.update(json.loads(config_json.read_text()))
        called.update(
            kwargs, hdr10plus_existed=bool(kwargs.get("hdr10plus_json") and kwargs["hdr10plus_json"].exists())
        )
        output.write_bytes(b"rpu")
        return b""

    monkeypatch.setattr(hybrid_mod.dovi, "generate", fake_generate)
    hybrid.convert_hdr10plus_to_dv(0.9)
    return seen, called


def test_v40_mode_keeps_the_shots_and_asks_for_the_cm40_avg_floor(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen, called = run_conversion(monkeypatch, tmp_path, "v40")

    assert seen["cm_version"] == "V29" and seen["l1_avg_pq_cm_version"] == "V40"
    assert [s["duration"] for s in seen["shots"]] == [4, 2]
    assert not called.get("hdr10plus_json")


def test_v29_mode_leaves_the_avg_floor_to_the_cm_version(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen, called = run_conversion(monkeypatch, tmp_path, "v29")

    assert "l1_avg_pq_cm_version" not in seen and not called.get("hdr10plus_json")


def test_legacy_mode_hands_the_hdr10plus_json_to_dovi_tool(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen, called = run_conversion(monkeypatch, tmp_path, "legacy")

    assert "shots" not in seen and seen["length"] == 0 and seen["level6"]["max_content_light_level"] == 650
    assert called["hdr10plus_existed"]
    assert not (tmp_path / "HDR10Plus.json").exists() and not (tmp_path / "generate.json").exists()


def test_an_unknown_mode_is_refused_before_dovi_tool_runs(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="v29, v40, legacy"):
        run_conversion(monkeypatch, tmp_path, "v50")


def test_a_failed_generate_still_removes_the_temp_files(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "HDR10Plus.json").write_text(json.dumps(metadata([(2, histogram({}))])))
    hybrid = make_hybrid()
    monkeypatch.setattr(hybrid, "probe_hdr_metadata", lambda: (1000, 1, 0, 0))

    def failed_generate(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError("dovi_tool failed")

    monkeypatch.setattr(hybrid_mod.dovi, "generate", failed_generate)

    with pytest.raises(ValueError):
        hybrid.convert_hdr10plus_to_dv()
    assert not (tmp_path / "HDR10Plus.json").exists() and not (tmp_path / "generate.json").exists()


def test_a_conversion_run_removes_its_rpus_so_the_next_base_makes_its_own(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each base's RPU comes from its own HDR10+, and level_6 reuses an RPU_L6.bin that it finds."""
    base = tmp_path / "base.mkv"
    base.write_bytes(b"")
    (tmp_path / "RPU_L6.bin").write_bytes(b"stale")
    seen: dict[str, Any] = {}

    def convert(self: Hybrid, active_fraction: float = 1.0) -> None:
        seen["stale_l6"] = (tmp_path / "RPU_L6.bin").exists()
        seen["active_fraction"] = active_fraction
        (tmp_path / "RPU.bin").write_bytes(b"rpu")

    def level_6(self: Hybrid) -> None:
        (tmp_path / "RPU_L6.bin").write_bytes(b"rpu")

    stub_hybrid_steps(monkeypatch, "extract_hdr10plus")
    monkeypatch.setattr(Hybrid, "convert_hdr10plus_to_dv", convert)
    monkeypatch.setattr(Hybrid, "level_6", level_6)

    Hybrid([hybrid_track(base, Video.Range.HDR10P)], "TEST")

    assert seen == {"stale_l6": False, "active_fraction": 0.9}
    assert not (tmp_path / "RPU.bin").exists() and not (tmp_path / "RPU_L6.bin").exists()


@pytest.mark.parametrize("range_, tool", [(Video.Range.HDR10, "hdr10plus_tool"), (Video.Range.HDR10P, None)])
def test_a_base_without_usable_hdr10plus_is_measured_inside_its_crop(
    range_: Video.Range, tool: str | None, quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = tmp_path / "base.mkv"
    base.write_bytes(b"")
    (tmp_path / "RPU_L6.bin").write_bytes(b"stale")
    seen: dict[str, Any] = {}

    def measure(self: Hybrid, crop: Any = None) -> None:
        seen.update(crop=crop, stale_l6=(tmp_path / "RPU_L6.bin").exists())
        (tmp_path / "RPU.bin").write_bytes(b"rpu")

    stub_hybrid_steps(monkeypatch, "level_6", tool=tool)
    monkeypatch.setattr(Hybrid, "measure_dv", measure)

    Hybrid([hybrid_track(base, range_)], "TEST")

    assert seen == {"crop": (0, 100, 0, 100), "stale_l6": False}
    assert not (tmp_path / "RPU.bin").exists()


@pytest.mark.parametrize("transfer", ["smpte2084", None, "arib-std-b67", "bt2020-10"])
def test_a_vivid_base_makes_a_hybrid_only_on_pq(
    transfer: str | None, quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """HDR Vivid sits on PQ or HLG, and the injected profile 8.1 RPU needs PQ."""
    path = tmp_path / "base.mkv"
    path.write_bytes(b"")
    extracted: list[str] = []
    stub_hybrid_steps(monkeypatch, "level_6", "measure_dv")
    monkeypatch.setattr(Hybrid, "extract_stream", lambda self, path, type_: extracted.append(type_))
    base = hybrid_track(path, Video.Range.VIVID, transfer)
    if transfer == "smpte2084":
        assert Hybrid([base], "TEST").hdr_type == "VIVID"
    else:
        with pytest.raises(ValueError, match="needs a PQ base"):
            Hybrid([base], "TEST")
        assert not extracted


@pytest.mark.parametrize(
    ("base", "dv", "refused"),
    [
        ("60/1", "24/1", True),
        ("50/1", "25/1", True),
        ("24000/1001", "24/1", False),
        ("0/0", "24/1", False),
        (None, "24/1", False),
        ("junk", "24/1", False),
    ],
)
@pytest.mark.parametrize("range_", [Video.Range.VIVID, Video.Range.HDR10])
def test_two_frame_rates_make_no_hybrid(base: str | None, dv: str, refused: bool, range_: Video.Range) -> None:
    tracks = [
        hybrid_track(Path("b.mp4"), range_, "smpte2084", avg_frame_rate=base),
        hybrid_track(Path("d.mp4"), Video.Range.DV, avg_frame_rate=dv),
    ]
    if refused:
        with pytest.raises(ValueError, match="fps and the Dolby Vision track"):
            Hybrid.check_base(*tracks)
    else:
        Hybrid.check_base(*tracks)


@pytest.mark.parametrize(
    "probe",
    [{"transfer": "arib-std-b67"}, {"side_data_list": [{"dv_profile": 8, "dv_bl_signal_compatibility_id": 4}]}],
)
def test_an_hlg_dv_track_makes_no_hybrid(probe: dict[str, Any]) -> None:
    base = hybrid_track(Path("b.mp4"), Video.Range.HDR10, "smpte2084")
    with pytest.raises(ValueError, match="profile 8.4"):
        Hybrid.check_base(base, hybrid_track(Path("d.mp4"), Video.Range.DV, **probe))


def test_an_hdr10plus_label_without_metadata_is_measured(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = tmp_path / "base.mkv"
    base.write_bytes(b"")
    measured: list[Any] = []

    def no_metadata(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError("hdr10plus_tool extract failed: Error: File doesn't contain dynamic metadata")

    stub_hybrid_steps(monkeypatch, "level_6")
    monkeypatch.setattr(Hybrid, "measure_dv", lambda self, crop=None: measured.append(crop))
    monkeypatch.setattr(hybrid_mod, "run_step", no_metadata)

    hybrid = Hybrid([hybrid_track(base, Video.Range.HDR10P)], "TEST")

    assert measured == [(0, 100, 0, 100)] and hybrid.hdr10plus_to_dv is False


MEASURED = """frame:0    pts:0       pts_time:0
lavfi.scd.score=0.000
lavfi.signalstats.YMIN=1600
lavfi.signalstats.YAVG=16000.5
lavfi.signalstats.YMAX=32000
frame:1    pts:42      pts_time:0.042
lavfi.scd.score=0.100
lavfi.signalstats.YMIN=800
lavfi.signalstats.YAVG=32000.5
lavfi.signalstats.YMAX=48000
frame:2    pts:83      pts_time:0.083
lavfi.scd.score=55.000
lavfi.scd.time=0.083
lavfi.signalstats.YMIN=160
lavfi.signalstats.YAVG=1600
lavfi.signalstats.YMAX=3200
"""


def test_measured_frames_become_one_shot_per_scene_cut() -> None:
    frames = frame_stats(MEASURED.splitlines(keepends=True))
    assert frames == [(1600, 16000.5, 32000, False), (800, 32000.5, 48000, False), (160, 1600.0, 3200, True)]

    shots = measured_shots(frames[:2] * 6 + frames[2:])

    assert [(s["start"], s["duration"]) for s in shots] == [(0, 12), (12, 1)]
    assert shots[0]["metadata_blocks"] == [{"Level1": {"min_pq": 50, "max_pq": 2999, "avg_pq": 1500}}]
    assert shots[1]["metadata_blocks"] == [{"Level1": {"min_pq": 10, "max_pq": 200, "avg_pq": 100}}]


def test_a_cut_on_the_first_frame_or_inside_a_flash_burst_opens_no_shot() -> None:
    still, cut = (0, 1.0, 2, False), (0, 1.0, 2, True)
    shots = measured_shots([cut] + [still] * 11 + [cut, still, cut] + [still] * 9 + [cut])
    assert [(s["start"], s["duration"]) for s in shots] == [(0, 12), (12, 12), (24, 1)]


@pytest.mark.parametrize("stream, expected", [((0, 0), (1000, 400)), ((800, 200), (800, 200))])
def test_measured_light_levels_fill_only_what_the_stream_does_not_state(
    stream: tuple[int, int], expected: tuple[int, int], quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    peak = round(nits_to_pq(1000.0) * 65535 / 4095)
    frames = [(0, 100.0, peak, False)]
    written = capture_generate(monkeypatch)
    hybrid = make_hybrid()
    monkeypatch.setattr(Hybrid, "extract_stream", lambda self, *a: None)
    monkeypatch.setattr(Hybrid, "measure_frames", lambda self, path, crop: (frames, 400 * 65535 / 10000))
    monkeypatch.setattr(Hybrid, "dropped_leading_frames", lambda self, path: 0)
    monkeypatch.setattr(Hybrid, "probe_hdr_metadata", lambda self: (1000, 1, *stream))

    hybrid.measure_dv()

    level6 = written["level6"]
    assert (level6["max_content_light_level"], level6["max_frame_average_light_level"]) == expected
    assert written["shots"] == measured_shots(frames) and "l1_avg_pq_cm_version" not in written
    assert not (tmp_path / "generate.json").exists()


def test_leading_frames_the_decoder_dropped_go_to_the_first_shot(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """dovi_tool pads a short RPU at its end, which would put every cut early."""
    frames = [(10, 100.0, 1000, False)] * 12 + [(20, 200.0, 2000, True)]
    written = capture_generate(monkeypatch)
    monkeypatch.setattr(Hybrid, "extract_stream", lambda self, *a: None)
    monkeypatch.setattr(Hybrid, "measure_frames", lambda self, path, crop: (frames, 0.0))
    monkeypatch.setattr(Hybrid, "dropped_leading_frames", lambda self, path: 2)
    monkeypatch.setattr(Hybrid, "probe_hdr_metadata", lambda self: (1000, 1, 800, 200))

    make_hybrid().measure_dv()

    assert [(s["start"], s["duration"]) for s in written["shots"]] == [(0, 14), (14, 1)]


@pytest.mark.parametrize("stream, expected", [((0, 0), (600, 30)), ((650, 120), (650, 120))])
def test_an_hdr10plus_conversion_fills_light_levels_the_stream_does_not_state(
    stream: tuple[int, int], expected: tuple[int, int], quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    meta = metadata([(2, LETTERBOXED)])
    meta["SceneInfo"][1]["LuminanceParameters"]["MaxScl"] = [4000, 6000, 5000]
    (tmp_path / "HDR10Plus.json").write_text(json.dumps(meta))
    hybrid = make_hybrid()
    monkeypatch.setattr(hybrid, "probe_hdr_metadata", lambda: (1000, 1, *stream))
    seen = capture_generate(monkeypatch)

    hybrid.convert_hdr10plus_to_dv()

    level6 = seen["level6"]
    assert (level6["max_content_light_level"], level6["max_frame_average_light_level"]) == expected


@pytest.mark.parametrize(
    "dv_start, expected",
    [
        (122.0, {"duplicate": [{"source": 0, "offset": 0, "length": 48}]}),
        (119.0, {"remove": ["0-23"]}),
        (120.0, None),
        (119.99, None),
        (120.01, None),
    ],
)
def test_a_sample_rpu_is_shifted_to_the_first_frame_of_the_base(
    dv_start: float, expected: dict[str, Any] | None, quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--sample cuts each track on its own segment grid, so the RPU can start before or after the base."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        hybrid_mod.dovi, "editor", lambda source, spec, output, **k: seen.update(json.loads(spec.read_text()))
    )
    hybrid = make_hybrid()

    hybrid.align_rpu(SimpleNamespace(sample_start=120.0, fps=None), SimpleNamespace(sample_start=dv_start, fps=24.0))  # type: ignore[arg-type]

    assert (seen or None) == expected
    assert hybrid.rpu_file == ("RPU_ALIGN.bin" if expected else "RPU.bin")


def test_a_base_range_with_the_flag_runs_as_a_hybrid_of_that_base_alone() -> None:
    R = Video.Range
    assert generated_dv_ranges([R.HDR10], True) == ([R.HYBRID], [R.HDR10])
    assert generated_dv_ranges([R.HDR10P, R.SDR], True) == ([R.HYBRID, R.SDR], [R.HDR10P])
    for unchanged in ([R.HDR10], False), ([R.HYBRID, R.HDR10P], True), ([R.DV], True), ([R.HDR10, R.DV], True):
        assert generated_dv_ranges(*unchanged) == (unchanged[0], [])

    videos = [video("dv", R.DV), video("h", R.HDR10), video("p", R.HDR10P), video("s", R.SDR)]
    assert [v.id for v in keep_generated_dv_bases(videos, [R.HDR10])] == ["h", "s"]
    assert hybrid_gate_failure(keep_generated_dv_bases(videos, [R.HDR10]), True) is None


@pytest.mark.parametrize("area", [((0, 138, 0, 138), 0.9), None], ids=["letterbox", "no area found"])
def test_the_sources_go_after_the_area_is_read_and_level_5_uses_it(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, area: Any
) -> None:
    """Without an area, level_5 does not run, so the Level 5 of the DV source stays. The injection reads the base, and
    this base is no MP4, so dovi_tool gets its raw stream."""
    steps: list[Any] = []
    for name in ("base.mkv", "dv.mkv"):
        (tmp_path / name).write_bytes(b"")
    monkeypatch.setattr(Hybrid, "extract_stream", lambda self, *a, **k: steps.append("stream"))

    def detect_active_area(self: Hybrid, path: Path) -> Any:
        steps.append(("area", path.exists()))
        return area

    monkeypatch.setattr(Hybrid, "detect_active_area", detect_active_area)
    monkeypatch.setattr(Hybrid, "extract_rpu", lambda self, dv: (tmp_path / "RPU.bin").write_bytes(b"x"))
    monkeypatch.setattr(Hybrid, "level_6", lambda self: steps.append("level_6"))
    monkeypatch.setattr(hybrid_mod.dovi, "inject_rpu", lambda *a, **k: steps.append("inject"))
    monkeypatch.setattr(Hybrid, "level_5", lambda self, crop: steps.append(("level_5", crop)))
    monkeypatch.setattr(hybrid_mod.console, "print", lambda *a, **k: None)

    def sources_read() -> None:
        steps.append("released")
        for name in ("base.mkv", "dv.mkv"):
            (tmp_path / name).unlink()

    videos = [hybrid_track(tmp_path / "base.mkv", Video.Range.HDR10), hybrid_track(tmp_path / "dv.mkv", Video.Range.DV)]
    Hybrid(videos, "TEST", sources_read=sources_read)

    level_5 = [("level_5", area[0])] if area else []
    assert steps == [("area", True), "level_6", *level_5, "stream", "released", "inject"]


@pytest.mark.parametrize("error", [ValueError("corrupt"), RuntimeError("dovi_tool")], ids=["value", "runtime"])
def test_a_failed_rpu_extraction_beside_the_crop_detection_reaches_the_caller(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: Exception
) -> None:
    def failed_extract(self: Hybrid, dv: Any) -> None:
        raise error

    stub_hybrid_steps(monkeypatch, "level_6")
    monkeypatch.setattr(Hybrid, "extract_rpu", failed_extract)
    for name in ("base.mkv", "dv.mkv"):
        (tmp_path / name).write_bytes(b"")
    videos = [hybrid_track(tmp_path / "base.mkv", Video.Range.HDR10), hybrid_track(tmp_path / "dv.mkv", Video.Range.DV)]

    with pytest.raises(type(error)) as raised:
        Hybrid(videos, "TEST")
    assert raised.value is error


def test_an_interrupt_reaches_the_rpu_extraction_in_the_main_thread(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Python raises KeyboardInterrupt in the main thread only, and the tools of the extraction must stop on it."""
    threads: dict[str, threading.Thread] = {}

    def interrupted(self: Hybrid, dv: Any) -> None:
        threads["rpu"] = threading.current_thread()
        raise KeyboardInterrupt

    stub_hybrid_steps(monkeypatch, "level_6")
    monkeypatch.setattr(Hybrid, "extract_rpu", interrupted)
    monkeypatch.setattr(
        Hybrid, "detect_active_area", lambda self, path: threads.update(area=threading.current_thread())
    )
    for name in ("base.mkv", "dv.mkv"):
        (tmp_path / name).write_bytes(b"")
    videos = [hybrid_track(tmp_path / "base.mkv", Video.Range.HDR10), hybrid_track(tmp_path / "dv.mkv", Video.Range.DV)]

    with pytest.raises(KeyboardInterrupt):
        Hybrid(videos, "TEST")
    assert threads["rpu"] is threading.main_thread() and threads["area"] is not threads["rpu"]


@pytest.mark.parametrize("slow, count", [("format=duration", 1), ("cropdetect=round=2", 10)], ids=["probe", "samples"])
def test_an_interrupt_kills_the_tools_of_the_crop_detection_and_starts_no_more(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slow: str, count: int
) -> None:
    """The pool waits for the crop detection, so a tool that goes on holds the end of the process back."""
    popen = subprocess.Popen
    started: list[subprocess.Popen] = []
    probed = {"format": {"duration": "100"}, "streams": [{"width": 3840, "height": 2160}]}

    def tool(args: list[str], **kwargs: Any) -> subprocess.Popen:
        code = "import time; time.sleep(30)" if slow in args else f"print({json.dumps(probed)!r})"
        process = popen([sys.executable, "-c", code], **kwargs)
        if slow in args or started:
            started.append(process)
        return process

    def interrupted(self: Hybrid, dv: Any) -> None:
        end = time.monotonic() + 30
        while len(started) < count and time.monotonic() < end:
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", tool)
    monkeypatch.setattr(hybrid_mod.console, "print", lambda *a, **k: None)
    monkeypatch.setattr(Hybrid, "extract_rpu", interrupted)
    for name in ("base.mkv", "dv.mkv"):
        (tmp_path / name).write_bytes(b"")
    videos = [hybrid_track(tmp_path / "base.mkv", Video.Range.HDR10), hybrid_track(tmp_path / "dv.mkv", Video.Range.DV)]

    with pytest.raises(KeyboardInterrupt):
        Hybrid(videos, "TEST")
    assert len(started) == count
    assert all(process.returncode for process in started)


def test_a_refusal_during_the_write_makes_the_raw_stream_of_the_base_again(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--generate-dv measured the raw stream, and the injection deletes it before it writes."""
    hybrid = make_hybrid()
    hybrid.output, hybrid.sources_read, hybrid.hdr_type = tmp_path / "out.hevc", None, "HDR10"
    stream = tmp_path / "HDR10.hevc"
    made: list[bool] = []
    read: list[bool] = []

    def extract(self: Hybrid, path: Path, type_: str) -> None:
        made.append(stream.exists())
        stream.write_bytes(b"hevc")

    def refused(output: Path) -> None:
        raise ValueError("a sample with no picture")

    monkeypatch.setattr(Hybrid, "extract_stream", extract)
    monkeypatch.setattr(hybrid_mod, "RpuInjection", lambda base, rpu: SimpleNamespace(write=refused))
    monkeypatch.setattr(hybrid_mod.RpuInjection, "UNREADABLE", (ValueError,), raising=False)
    monkeypatch.setattr(hybrid_mod.dovi, "inject_rpu", lambda source, *a, **k: read.append(source.exists()))
    assert hybrid.base_stream() == hybrid.base_stream() == stream

    hybrid.injecting()

    assert made == [False, False] and read == [True]


@pytest.mark.parametrize("suffix", [".mp4", ".hevc"])
def test_a_finished_output_of_either_kind_is_taken_again(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, suffix: str
) -> None:
    stub_hybrid_steps(monkeypatch)
    monkeypatch.setattr(Hybrid, "extract_rpu", lambda self, dv: pytest.fail("the RPU was extracted again"))
    for name in ("base.mkv", "dv.mkv", f"HDR10-DV-2160p{suffix}"):
        (tmp_path / name).write_bytes(b"")
    videos = [hybrid_track(tmp_path / "base.mkv", Video.Range.HDR10), hybrid_track(tmp_path / "dv.mkv", Video.Range.DV)]

    assert Hybrid(videos, "TEST", "HDR10-DV-2160p.hevc").output == tmp_path / f"HDR10-DV-2160p{suffix}"


def test_a_failed_resolution_removes_its_crop_edits_and_keeps_the_dv_files(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """level_5 reuses an RPU_L5.bin it finds, so a failure must not leave the crop of another resolution.

    The RPU comes from the same DV track for every resolution, so it stays.
    """
    for name in ("base.mkv", "dv.mkv"):
        (tmp_path / name).write_bytes(b"")
    writes = {"extract_rpu": "RPU.bin", "level_6": "RPU_L6.bin", "level_5": "RPU_L5.bin"}
    for name, written in writes.items():
        monkeypatch.setattr(Hybrid, name, lambda self, *a, _w=written, **k: (tmp_path / _w).write_bytes(b"x"))
    monkeypatch.setattr(Hybrid, "extract_stream", lambda self, *a, **k: (tmp_path / "HDR10.hevc").write_bytes(b""))
    monkeypatch.setattr(Hybrid, "detect_active_area", lambda self, path: ((0, 100, 0, 100), 0.9))

    def failed_inject(self: Hybrid) -> None:
        (tmp_path / "L5.json").write_text("{}")
        raise ValueError("dovi_tool failed")

    monkeypatch.setattr(Hybrid, "injecting", failed_inject)
    monkeypatch.setattr(hybrid_mod.console, "print", lambda *a, **k: None)
    videos = [
        hybrid_track(tmp_path / "base.mkv", Video.Range.HDR10),
        hybrid_track(tmp_path / "dv.mkv", Video.Range.DV),
    ]

    with pytest.raises(ValueError):
        Hybrid(videos, "TEST")

    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["RPU.bin", "RPU_L6.bin", "base.mkv", "dv.mkv"]


def test_a_failed_extract_raises_instead_of_exiting(quiet: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A SystemExit would kill a REST worker; the title must be able to go on without this resolution."""

    def failed_step(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(hybrid_mod, "run_step", failed_step)

    with pytest.raises(ValueError, match="HDR10 stream"):
        make_hybrid().extract_stream(Path("base.mkv"), "HDR10")


def test_an_empty_hdr10plus_file_is_removed_before_the_error(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The next resolution returns early on a metadata file it finds, so an empty one must not stay."""
    monkeypatch.setattr(hybrid_mod, "HDR10PlusTool", "hdr10plus_tool")
    monkeypatch.setattr(Hybrid, "extract_stream", lambda self, *a: None)
    monkeypatch.setattr(hybrid_mod, "run_step", lambda *a, output, **k: output.write_bytes(b""))

    with pytest.raises(ValueError, match="No HDR10\\+ metadata"):
        make_hybrid().extract_hdr10plus(SimpleNamespace(id="b"))
    assert not (tmp_path / "HDR10Plus.json").exists()


@pytest.mark.parametrize(
    "error", [ValueError("bad"), KeyError("duration"), FileNotFoundError("tool"), RuntimeError("x")]
)
def test_a_hybrid_failure_is_reported_so_the_title_goes_on(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def failed_hybrid(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(mux_step, "Hybrid", failed_hybrid)
    monkeypatch.setattr(temp, "LOW_FREE_SPACE", 0)

    assert hybrid_step_error([], "TEST", "HDR10-DV-2160p.hevc") == str(error)


def test_a_hybrid_that_fills_the_temp_volume_names_the_free_space_before_its_files_go(
    quiet: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = tmp_path / "base.mkv"
    base.write_bytes(b"")
    stream = tmp_path / "HDR10.hevc"
    present: list[bool] = []

    def full(self: Hybrid) -> None:
        stream.write_bytes(b"hevc")
        raise OSError(28, "No space left on device")

    def usage(path: Any) -> Any:
        present.append(stream.exists())
        return SimpleNamespace(free=38_000_000)

    stub_hybrid_steps(monkeypatch, "measure_dv", "level_6")
    monkeypatch.setattr(Hybrid, "injecting", full)
    monkeypatch.setattr(temp.shutil, "disk_usage", usage)
    video = hybrid_track(base, Video.Range.HDR10)

    error = hybrid_step_error([video], "TEST", "HDR10-DV-2160p.hevc")  # type: ignore[list-item]

    assert error == f"[Errno 28] No space left on device, 38.0 MB free on {tmp_path}"
    assert present == [True] and not stream.exists()


def test_a_working_hybrid_reports_no_error_and_an_exit_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        mux_step, "Hybrid", lambda tracks, source, output_name, sources_read: seen.update(name=output_name)
    )
    assert hybrid_step_error([], "TEST", "HDR10-DV-2160p.hevc") is None and seen == {"name": "HDR10-DV-2160p.hevc"}

    def exiting(*args: Any, **kwargs: Any) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(mux_step, "Hybrid", exiting)
    with pytest.raises(SystemExit):
        hybrid_step_error([], "TEST", "HDR10-DV-2160p.hevc")


def test_a_title_without_a_hybrid_file_fails() -> None:
    bases = [video("h2160", Video.Range.HDR10), video("h1080", Video.Range.HDR10, 1080)]
    assert missing_hybrid_error(bases, 1) is None
    assert missing_hybrid_error([], 0) == "No HEVC HDR10, HDR10+ or VIVID track to make a hybrid from"
    assert missing_hybrid_error(bases, 0) == ("Every hybrid failed (2160p, 1080p), so the title has no hybrid file")


@pytest.mark.parametrize(
    "dv_available, to_dv, hdr10_gives, fetched, kept",
    [
        (True, True, ["HDR10"], ["HDR10", "DV"], ["DV", "HDR10"]),
        (False, False, ["HDR10"], ["HDR10", "DV"], ["HDR10"]),
        (False, True, ["HDR10"], ["HDR10", "DV", "HDR10P"], ["HDR10", "HDR10P"]),
        (False, True, ["HDR10", "HDR10P"], ["HDR10", "DV"], ["HDR10", "HDR10P"]),
    ],
)
def test_hybrid_asks_for_hdr10plus_only_for_a_conversion_without_dv(
    dv_available: bool, to_dv: bool, hdr10_gives: list[str], fetched: list[str], kept: list[str]
) -> None:
    """The HDR10 request may not return HDR10+, and the conversion needs it as its base.

    When that request already returned HDR10+, there is nothing more to ask for.
    """
    calls: list[str] = []

    def fetch(title: Any, codec: Any, range_: Video.Range) -> Tracks:
        calls.append(range_.name)
        if range_ == Video.Range.DV and not dv_available:
            raise ValueError("no DV")
        tracks = Tracks()
        for name in hdr10_gives if range_ == Video.Range.HDR10 else [range_.name]:
            tracks.add(Video(url="https://example.invalid/v", language="en", id_=name, range_=Video.Range[name]))
        return tracks

    service = SimpleNamespace(
        track_request=TrackRequest(ranges=[Video.Range.HYBRID], generate_dv=to_dv),
        log=logging.getLogger("variants-test"),
    )

    tracks = Service.get_tracks_for_variants(service, None, fetch)  # type: ignore[arg-type]

    assert calls == fetched
    assert sorted(v.range.name for v in tracks.videos) == kept


def test_the_hybrid_step_gets_the_base_alone_when_there_is_no_dv(tmp_path: Path) -> None:
    base = SimpleNamespace(id="base", path=tmp_path / "base.mp4", width=None, height=2160, range=Video.Range.HDR10P)

    tracks = hybrid_source_tracks(base, None)  # type: ignore[arg-type]

    assert len(tracks) == 1 and tracks[0].range == Video.Range.HDR10P


def test_the_api_takes_generate_dv_with_any_range_as_dl_does(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("unshackle.core.binaries.DoviTool", Path("dovi_tool"))
    for data in ({}, {"range": ["SDR"]}, {"range": ["DV"]}, {"range": ["HYBRID"]}, {"range": ["HDR10"]}):
        assert refusal({"generate_dv": True, **data}) is None
    assert "boolean" in (refusal({"generate_dv": "yes", "range": ["HYBRID"]}) or "")


class _Captured(Exception):
    pass


@pytest.mark.parametrize("to_dv", [False, True])
def test_a_rest_job_gives_the_flag_to_the_service_ctx_and_to_dl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, to_dv: bool
) -> None:
    """The REST manager calls dl.result() directly, so the flag must take both of the CLI's paths."""
    import click

    class FakeDl:
        cli = dl_module.dl.cli

        def __init__(self, ctx: click.Context, **kwargs: object) -> None:
            self.ctx = ctx

        def result(self, **kwargs: object) -> None:
            raise _Captured(self.ctx.params["generate_dv"], kwargs["generate_dv"])

    class FakeService:
        cli = click.Command("svc", callback=lambda title: object())

    monkeypatch.setattr(dl_module, "dl", FakeDl)
    monkeypatch.setattr(Services, "get_path", staticmethod(lambda s: tmp_path))
    monkeypatch.setattr(Services, "load", staticmethod(lambda s: FakeService))
    monkeypatch.setattr(handlers, "load_full_cdm", lambda *a: None)
    params = {"generate_dv": True} if to_dv else {}

    with pytest.raises(_Captured) as exc:
        download_manager.perform_download("job-1", "EXAMPLE", "t1", params)

    assert exc.value.args == (to_dv, to_dv)


@pytest.mark.parametrize("to_dv", [False, True])
def test_a_remote_session_puts_the_flag_in_the_service_ctx(monkeypatch: pytest.MonkeyPatch, to_dv: bool) -> None:
    seen: dict[str, Any] = {}

    def fake_instantiate(parent_ctx: Any, *args: Any) -> object:
        seen["ctx"] = parent_ctx
        return SimpleNamespace()

    monkeypatch.setattr(key_policy, "load_service_config", lambda service: {})
    monkeypatch.setattr(handlers, "load_full_cdm", lambda *args: None)
    monkeypatch.setattr(handlers.Services, "load", lambda service: None)
    monkeypatch.setattr(handlers, "instantiate_service", fake_instantiate)
    data = {"generate_dv": True} if to_dv else {}

    launch_session("EXAMPLE", "title", data)

    assert seen["ctx"].params["generate_dv"] is to_dv


def video(
    id_: str,
    range_: Video.Range,
    height: int = 2160,
    codec: Video.Codec | None = Video.Codec.HEVC,
    native_hybrid: bool = False,
) -> Any:
    return SimpleNamespace(
        id=id_, height=height, range=range_, codec=codec, native_hybrid=native_hybrid, stereo=False, rpu_source=False
    )


def test_hybrid_fails_with_neither_a_base_nor_dv() -> None:
    assert hybrid_gate_failure([video("sdr", Video.Range.SDR)], True) == (
        "HYBRID needs HDR10/HDR10+/VIVID and DV tracks, available ranges: SDR"
    )
    assert hybrid_gate_failure([], True) == "HYBRID needs HDR10/HDR10+/VIVID and DV tracks, available ranges: none"


def test_hybrid_goes_on_without_dv_when_the_flag_has_an_hdr10plus_base() -> None:
    assert hybrid_gate_failure([video("p", Video.Range.HDR10P), video("h", Video.Range.HDR10)], True) is None


def test_hybrid_goes_on_with_a_base_and_dv_whatever_the_flag() -> None:
    videos = [video("h", Video.Range.HDR10), video("dv", Video.Range.DV)]
    assert hybrid_gate_failure(videos, False) is None
    assert hybrid_gate_failure(videos, True) is None


def test_hybrid_fails_up_front_when_no_base_is_hevc() -> None:
    """dovi_tool injects into HEVC, so an all-AV1 title fails before it downloads anything."""
    videos = [video("av1", Video.Range.HDR10P, codec=Video.Codec.AV1), video("dv", Video.Range.DV)]
    assert hybrid_gate_failure(videos, False) == "HYBRID needs an HEVC HDR10/HDR10+/VIVID base, available codecs: AV1"
    assert hybrid_gate_failure(videos + [video("h", Video.Range.HDR10, codec=None)], False) is None


@pytest.mark.parametrize("range_", [Video.Range.HDR10P, Video.Range.HDR10])
def test_hybrid_fails_without_dv_and_hints_at_the_flag(range_: Video.Range) -> None:
    assert hybrid_gate_failure([video("v", range_)], False) == (
        f"HYBRID needs HDR10/HDR10+/VIVID and DV tracks, available ranges: {range_.name}; add --generate-dv to make DV"
    )


@pytest.mark.parametrize("to_dv", [False, True])
def test_real_dv_takes_every_base_and_the_lowest_dv(to_dv: bool) -> None:
    videos = [
        video("h2160", Video.Range.HDR10),
        video("p1080", Video.Range.HDR10P, 1080),
        video("dv2160", Video.Range.DV),
        video("dv1080", Video.Range.DV, 1080),
    ]

    bases, dv = hybrid_plan(videos, to_dv)

    assert [v.id for v in bases] == ["h2160", "p1080"]
    assert dv is not None and dv.id == "dv1080"


def test_the_flag_without_dv_takes_hdr10_and_hdr10plus_bases() -> None:
    videos = [video("h2160", Video.Range.HDR10), video("p1080", Video.Range.HDR10P, 1080)]

    bases, dv = hybrid_plan(videos, True)

    assert [v.id for v in bases] == ["h2160", "p1080"] and dv is None


def test_no_dv_and_no_flag_gives_no_bases() -> None:
    assert hybrid_plan([video("h", Video.Range.HDR10), video("p", Video.Range.HDR10P)], False) == ([], None)


def test_a_native_hybrid_passes_the_gate_and_takes_no_base_at_its_resolution() -> None:
    videos = [video("dvp2160", Video.Range.DV, native_hybrid=True), video("h1080", Video.Range.HDR10, 1080)]
    assert hybrid_gate_failure(videos[:1], False) is None

    bases, dv = hybrid_plan(videos + [video("p2160", Video.Range.HDR10P)], False)

    assert [v.id for v in bases] == ["h1080"]
    assert dv is not None and dv.id == "dvp2160"


@pytest.mark.parametrize(
    "ranges, codecs, surround_on",
    [
        ([Video.Range.SDR, Video.Range.HDR10], [], Video.Range.HDR10),
        ([Video.Range.HYBRID], [Video.Codec.AVC, Video.Codec.HEVC], Video.Range.DV),
    ],
)
def test_variants_merge_every_manifest_but_skip_a_subtitle_copy_and_later_chapters(
    ranges: list[Video.Range], codecs: list[Video.Codec], surround_on: Video.Range
) -> None:
    """Audio and a subtitle language that only a later manifest offers are kept. A track whose ID
    differs per manifest (a signed URL) is not duplicated, and later chapters do not clash."""
    fetches = 0

    def fetch(title: Any, codec: Any, range_: Video.Range) -> Tracks:
        nonlocal fetches
        fetches += 1
        tracks = Tracks()
        tracks.add(
            Video(
                url="https://example.invalid/v", language="en", id_=f"{range_.name}{codec}", codec=codec, range_=range_
            )
        )
        tracks.add(Audio(url="https://example.invalid/a2", language="en", id_=f"stereo{fetches}", channels=2))
        if range_ == surround_on:
            tracks.add(Audio(url="https://example.invalid/a6", language="en", id_="surround", channels=6))
        tracks.add(Subtitle(url=f"https://example.invalid/s?tok={fetches}", language="en", id_=f"sub{fetches}"))
        if range_ == surround_on:
            tracks.add(Subtitle(url=f"https://example.invalid/j?tok={fetches}", language="ja", id_=f"ja{fetches}"))
        tracks.add(Chapter(0))
        return tracks

    service = SimpleNamespace(
        track_request=TrackRequest(codecs=codecs, ranges=ranges),
        log=logging.getLogger("variants-test"),
    )

    tracks = Service.get_tracks_for_variants(service, None, fetch)  # type: ignore[arg-type]

    assert fetches > 1
    assert sorted(a.id for a in tracks.audio) == ["stereo1", "surround"]
    assert [str(s.language) for s in tracks.subtitles] == ["en", "ja"]
    assert tracks.subtitles[0].id == "sub1"
    assert len(tracks.chapters) == 1
    assert len(tracks.videos) == fetches
