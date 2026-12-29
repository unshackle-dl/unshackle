"""Track selection through its interface: real tracks in, the kept tracks or the skip reason out."""

from __future__ import annotations

import logging
from dataclasses import fields
from typing import Any

import pytest

from unshackle.core.titles import Episode
from unshackle.core.tracks import Audio, Subtitle, Tracks, Video
from unshackle.core.tracks.selection import Kept, Skip, TrackSelection


def selection(**flags: Any) -> TrackSelection:
    """A TrackSelection with every filter off but the given flags."""
    off: dict[str, Any] = {}
    for flag in fields(TrackSelection):
        off[flag.name] = None if "None" in str(flag.type) else [] if str(flag.type).startswith("list") else False
    return TrackSelection(**{**off, **flags})


class EXAMPLE:
    """The service class an Episode names."""


def video(id_: str = "v", language: str = "en", **kwargs: Any) -> Video:
    kwargs.setdefault("codec", Video.Codec.AVC)
    kwargs.setdefault("range_", Video.Range.SDR)
    return Video(id_=id_, url=f"https://cdn.example/{id_}", language=language, **kwargs)


def audio(id_: str = "a", language: str = "en", **kwargs: Any) -> Audio:
    kwargs.setdefault("codec", Audio.Codec.AAC)
    return Audio(id_=id_, url=f"https://cdn.example/{id_}", language=language, **kwargs)


def subtitle(id_: str = "s", language: str = "en", **kwargs: Any) -> Subtitle:
    return Subtitle(id_=id_, url=f"https://cdn.example/{id_}", language=language, codec=Subtitle.Codec.WebVTT, **kwargs)


def episode(*tracks: Any, language: str | None = "en") -> Episode:
    title = Episode(id_="show-s01-e001", service=EXAMPLE, title="Show", season=1, number=1, language=language)
    title.tracks = Tracks(list(tracks))
    return title


def standard(**extra: bool) -> Episode:
    """One video, one audio and one subtitle in English; ad adds a descriptive track, forced a forced subtitle."""
    tracks: list[Any] = [video(), audio(bitrate=128_000)]
    if extra.get("ad"):
        tracks.append(audio("ad", bitrate=1, descriptive=True))
    tracks.append(subtitle())
    if extra.get("forced"):
        tracks.append(subtitle("sf", forced=True))
    return episode(*tracks)


def kept(outcome: Kept | Skip) -> dict[str, list[str]]:
    assert isinstance(outcome, Kept), outcome
    return {
        "video": [t.id for t in outcome.tracks.videos],
        "audio": [t.id for t in outcome.tracks.audio],
        "subs": [t.id for t in outcome.tracks.subtitles],
    }


def test_the_defaults_keep_every_track() -> None:
    assert kept(selection().select(standard(), False)) == {"video": ["v"], "audio": ["a"], "subs": ["s"]}


def test_ado_keeps_the_descriptive_track_and_the_other_types() -> None:
    sel = selection(audio_description=True, audio_description_only=True)
    assert kept(sel.select(standard(ad=True, forced=True), False)) == {"video": ["v"], "audio": ["ad"], "subs": ["s"]}


def test_only_flags_with_their_type_flags_give_a_single_kind() -> None:
    sel = selection(audio_description=True, audio_description_only=True, audio_only=True)
    assert kept(sel.select(standard(ad=True, forced=True), False)) == {"video": [], "audio": ["ad"], "subs": []}
    sel = selection(forced_subs=True, forced_subs_only=True, subs_only=True)
    assert kept(sel.select(standard(ad=True, forced=True), False)) == {"video": [], "audio": [], "subs": ["sf"]}


@pytest.mark.parametrize(
    ("flags", "reason"),
    [
        ({"audio_description": True, "audio_description_only": True}, "There's no audio description track."),
        ({"subs_only": True, "s_lang": ["fr"]}, "There's no track left for the selected options."),
        (
            {"forced_subs": True, "forced_subs_only": True, "subs_only": True},
            "There's no track left for the selected options.",
        ),
    ],
)
def test_a_kind_only_miss_is_a_kind_only_skip(flags: dict[str, Any], reason: str) -> None:
    assert selection(**flags).select(standard(), False) == Skip(reason, kind_only=True)


def test_fso_keeps_forced_subs_where_present_and_no_subs_elsewhere(caplog: pytest.LogCaptureFixture) -> None:
    sel = selection(forced_subs=True, forced_subs_only=True)
    assert kept(sel.select(standard(forced=True), False)) == {"video": ["v"], "audio": ["a"], "subs": ["sf"]}
    with caplog.at_level(logging.WARNING):
        outcome = selection(forced_subs=True, forced_subs_only=True, forced_s_lang=["de"]).select(standard(), False)
    assert kept(outcome) == {"video": ["v"], "audio": ["a"], "subs": []}
    assert [r.getMessage() for r in caplog.records] == ["No forced subtitle track for the selected languages"]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        outcome = selection(forced_subs=True, forced_subs_only=True, s_lang=["fr"]).select(standard(), False)
    assert kept(outcome)["subs"] == []
    assert [r.getMessage() for r in caplog.records] == ["fr not found in subtitle tracks, continuing without subtitles"]


def test_fso_with_require_subs_still_skips_without_a_forced_track() -> None:
    sel = selection(forced_subs=True, forced_subs_only=True, require_subs=["en"])
    assert sel.select(standard(), False) == Skip("Required subtitle language(s) not found: en")


def test_ado_does_not_count_audio_embedded_in_the_video() -> None:
    def title() -> Episode:
        return episode(video(data={"audio_language": "ko"}), audio("ad", bitrate=1, descriptive=True))

    assert kept(selection(audio_description=True, a_lang=["ko"]).select(title(), False))["video"] == ["v"]
    sel = selection(audio_description=True, audio_description_only=True, a_lang=["ko"])
    assert sel.select(title(), False) == Skip("ko not found in audio description tracks")


def test_a_missing_audio_language_skips_unless_best_available(caplog: pytest.LogCaptureFixture) -> None:
    def title() -> Episode:
        return episode(video(), audio("ja", "ja", bitrate=1), audio("en", "en", bitrate=1), language="ja")

    assert selection(a_lang=["orig", "ko", "en"]).select(title(), False) == Skip("ko not found in audio tracks")
    with caplog.at_level(logging.WARNING):
        outcome = selection(a_lang=["orig", "ko", "en"], best_available=True).select(title(), False)
    assert kept(outcome)["audio"] == ["ja", "en"]
    assert "ko not found in audio tracks, continuing with: orig, en" in caplog.text


def test_an_lcevc_layer_is_left_out_unless_asked_for() -> None:
    def title() -> Episode:
        return episode(video(height=540), video("lcevc", codec=Video.Codec.LCEVC, height=1080), audio())

    assert kept(selection().select(title(), False))["video"] == ["v"]
    assert kept(selection(vcodec=[Video.Codec.LCEVC]).select(title(), False))["video"] == ["lcevc"]


def test_a_failed_hybrid_falls_back_to_the_other_ranges_only_with_best_available() -> None:
    ranges = [Video.Range.HYBRID, Video.Range.SDR]
    failure = "HYBRID needs HDR10/HDR10+/VIVID and DV tracks, available ranges: SDR"
    assert selection(range_=ranges).select(standard(), False) == Skip(failure)
    outcome = selection(range_=ranges, best_available=True).select(standard(), False)
    assert isinstance(outcome, Kept)
    assert outcome.ranges == [Video.Range.SDR]
    assert kept(outcome)["video"] == ["v"]


def test_the_selection_can_run_on_every_title_of_a_run() -> None:
    sel = selection(no_subs=True, range_=[Video.Range.HYBRID, Video.Range.SDR], best_available=True)
    for _ in range(2):
        outcome = sel.select(standard(), False)
        assert isinstance(outcome, Kept)
        assert outcome.ranges == [Video.Range.SDR]
        assert kept(outcome)["subs"] == []
    assert sel.range_ == [Video.Range.HYBRID, Video.Range.SDR]


def test_a_service_without_subtitles_drops_them_and_their_requirement() -> None:
    assert kept(selection(require_subs=["ko"]).select(standard(), True)) == {"video": ["v"], "audio": ["a"], "subs": []}


def check(outcome: Kept | Skip, kind: str, expected: list[str] | str) -> None:
    """Expect the ids kept of one track kind, or a Skip whose reason names the given fact."""
    if isinstance(expected, str):
        assert isinstance(outcome, Skip) and not outcome.kind_only, outcome
        assert expected in outcome.reason
    else:
        assert kept(outcome)[kind] == expected


def short_id(value: dict[str, Any] | list[str] | str) -> str:
    return value if isinstance(value, str) else "-".join(value)


def test_no_video_keeps_the_other_types_and_ignores_every_video_filter() -> None:
    sel = selection(
        no_video=True,
        vcodec=[Video.Codec.HEVC],
        range_=[Video.Range.HLG],
        quality=[2160],
        vbitrate=1,
        vbitrate_min=1,
        vbitrate_max=2,
        video_excl=["en"],
        v_lang=["ko"],
    )
    assert kept(sel.select(standard(), False)) == {"video": [], "audio": ["a"], "subs": ["s"]}


def test_a_video_codec_that_is_absent_warns_and_skips_only_when_none_is_left(caplog: pytest.LogCaptureFixture) -> None:
    outcome = selection(vcodec=[Video.Codec.HEVC, Video.Codec.AVC]).select(standard(), False)
    assert kept(outcome)["video"] == ["v"]
    assert "HEVC" in caplog.text and "AVC" not in caplog.text
    check(selection(vcodec=[Video.Codec.HEVC]).select(standard(), False), "video", "HEVC")


def test_a_range_that_is_absent_skips_when_none_is_left() -> None:
    check(selection(range_=[Video.Range.HLG]).select(standard(), False), "video", "HLG")


@pytest.mark.parametrize("hdr10plus", [True, False])
def test_a_missing_hdr10p_range_hints_at_a_dv_track_that_carries_it(
    hdr10plus: bool, caplog: pytest.LogCaptureFixture
) -> None:
    title = episode(video(), video("dv", range_=Video.Range.DV, hdr10plus=hdr10plus))
    outcome = selection(range_=[Video.Range.SDR, Video.Range.HDR10P]).select(title, False)
    assert kept(outcome)["video"] == ["v"]
    assert "HDR10P" in caplog.text
    assert ("-r HYBRID" in caplog.text) is hdr10plus


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"vbitrate": 5000}, ["mid"]),
        ({"vbitrate": 4999}, "4999"),
        ({"vbitrate_min": 3000, "vbitrate_max": 5000}, ["mid"]),
        ({"vbitrate_min": 5000, "vbitrate_max": 8000, "worst": True}, ["mid"]),
        ({"vbitrate_min": 6000, "vbitrate_max": 7000}, "6000-7000"),
    ],
    ids=short_id,
)
def test_a_video_bitrate_matches_in_whole_kbps(flags: dict[str, Any], expected: list[str] | str) -> None:
    rates = {"low": 3_000_000, "mid": 5_000_999, "high": 8_000_000, "unknown": None}
    title = episode(*(video(id_, bitrate=rate) for id_, rate in rates.items()))
    check(selection(**flags).select(title, False), "video", expected)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"vbitrate": 5000}, ["base", "dv"]),
        ({"vbitrate": 1000}, "1000"),
        ({"vbitrate": 1000, "range_": [Video.Range.HYBRID, Video.Range.DV], "best_available": True}, ["dv"]),
        ({"vbitrate_min": 4000, "vbitrate_max": 6000}, ["base", "dv"]),
        ({"vbitrate_min": 5000, "vbitrate_max": 8000, "worst": True}, ["base", "dv"]),
        ({"vbitrate_min": 500, "vbitrate_max": 2000}, "500-2000"),
        ({"vbitrate_min": 500, "vbitrate_max": 2000, "range_": [Video.Range.DV]}, ["dv"]),
        (
            {
                "vbitrate_min": 500,
                "vbitrate_max": 2000,
                "range_": [Video.Range.HYBRID, Video.Range.DV],
                "best_available": True,
            },
            ["dv"],
        ),
        ({"vbitrate_min": 500, "vbitrate_max": 2000, "range_": [Video.Range.HYBRID, Video.Range.DV]}, "HYBRID needs"),
    ],
    ids=short_id,
)
def test_a_video_bitrate_keeps_the_dv_track_of_a_hybrid(flags: dict[str, Any], expected: list[str] | str) -> None:
    hevc: dict[str, Any] = {"codec": Video.Codec.HEVC, "height": 1080}
    title = episode(
        video("top", range_=Video.Range.HDR10, bitrate=8_000_000, **hevc),
        video("base", range_=Video.Range.HDR10, bitrate=5_000_000, **hevc),
        video("dv", range_=Video.Range.DV, bitrate=1_000_000, **hevc),
    )
    outcome = selection(**{"range_": [Video.Range.HYBRID], **flags}).select(title, False)
    check(outcome, "video", expected)


@pytest.mark.parametrize(
    "flags",
    [
        {},
        *(
            {**bitrate, **flags}
            for bitrate in ({"vbitrate_min": 4000, "vbitrate_max": 6000}, {"vbitrate": 5000})
            for flags in ({}, {"worst": True}, {"quality": [2160], "best_available": True})
        ),
    ],
    ids=short_id,
)
@pytest.mark.parametrize("dv_rate", [5_000_000, 3_500_000])
def test_a_hybrid_takes_its_height_from_the_bases_and_the_rpu_from_the_lowest_dv_track(
    dv_rate: int, flags: dict[str, Any]
) -> None:
    hdr10: dict[str, Any] = {"codec": Video.Codec.HEVC, "range_": Video.Range.HDR10}
    dovi: dict[str, Any] = {"codec": Video.Codec.HEVC, "range_": Video.Range.DV}
    title = episode(
        *([video("base-2160", bitrate=15_000_000, height=2160, **hdr10)] if flags else []),
        video("base-1080", bitrate=5_000_000, height=1080, **hdr10),
        video("dv-2160", bitrate=14_000_000, height=2160, **dovi),
        video("dv-1080", bitrate=dv_rate, height=1080, **dovi),
        video("dv-540", bitrate=1_000_000, height=540, **dovi),
        video("dv-3d", bitrate=5_000_000, height=360, stereo=True, **dovi),
    )
    check(selection(range_=[Video.Range.HYBRID], **flags).select(title, False), "video", ["base-1080", "dv-540"])


@pytest.mark.parametrize("bitrate", [{"vbitrate_min": 5000, "vbitrate_max": 5000}, {"vbitrate": 5000}], ids=short_id)
@pytest.mark.parametrize(
    ("dv", "flags", "expected"),
    [
        ({"dv-1080": (1080, 5000, 25), "dv-540": (540, 900, 50)}, {}, ["base", "dv-1080"]),
        ({"dv-540": (540, 900, 50)}, {}, ["base", "dv-540"]),
        ({"dv-540": (540, 900, 50)}, {"generate_dv": True}, ["base"]),
        ({"dv-en": (1080, 4000), "dv-es": (540, 900)}, {"lang": ["en"]}, ["base", "dv-en"]),
        ({"dv-en": (1080, 4000), "dv-es": (540, 5000)}, {"lang": ["en"]}, ["base", "dv-en"]),
        ({"finished": (540, 1000)}, {}, ["base", "finished"]),
        ({"finished": (540, 1000)}, {"worst": True}, ["base", "finished"]),
        ({"finished": (540, 1000)}, {"quality": [540]}, "540p"),
        (
            {"dv-1080": (1080, 4000), "dv-540": (540, 900)},
            {"range_": [Video.Range.HYBRID, Video.Range.DV]},
            ["base", "dv-540"],
        ),
        (
            {"dv-es": (540, 900)},
            {"range_": [Video.Range.HYBRID, Video.Range.DV, Video.Range.SDR], "best_available": True, "lang": ["es"]},
            "HYBRID needs",
        ),
    ],
    ids=short_id,
)
def test_a_dv_track_outside_the_bitrate_only_gives_the_rpu(
    dv: dict[str, tuple[int, ...]], flags: dict[str, Any], expected: list[str] | str, bitrate: dict[str, int]
) -> None:
    title = episode(
        video(
            "base", "en-GB", range_=Video.Range.HDR10, bitrate=5_000_000, height=1080, codec=Video.Codec.HEVC, fps=25
        ),
        *(
            video(
                id_,
                "es" if id_ == "dv-es" else "en",
                range_=Video.Range.DV,
                codec=Video.Codec.HEVC,
                height=height,
                bitrate=rate * 1000,
                fps=fps[0] if fps else None,
                hdr10plus=id_ == "finished",
            )
            for id_, (height, rate, *fps) in dv.items()
        ),
    )
    outcome = selection(**{"range_": [Video.Range.HYBRID], **bitrate, **flags}).select(title, False)
    check(outcome, "video", expected)
    if isinstance(outcome, Kept):
        assert all(v.hybrid_base_only for v in outcome.tracks.videos)


@pytest.mark.parametrize("bitrate", [{"vbitrate_min": 4000, "vbitrate_max": 6000}, {"vbitrate": 5000}], ids=short_id)
@pytest.mark.parametrize(("native", "base", "expected"), [(5000, 8000, ["native"]), (8000, 5000, ["base", "dv"])])
def test_a_video_bitrate_applies_to_a_dv_track_that_is_a_finished_hybrid(
    native: int, base: int, expected: list[str], bitrate: dict[str, int]
) -> None:
    hevc: dict[str, Any] = {"codec": Video.Codec.HEVC, "height": 1080}
    title = episode(
        video("native", range_=Video.Range.DV, bitrate=native * 1000, hdr10plus=True, **hevc),
        video("base", range_=Video.Range.HDR10, bitrate=base * 1000, **hevc),
        video("dv", range_=Video.Range.DV, bitrate=1_000_000, **{**hevc, "height": 540}),
    )
    outcome = selection(range_=[Video.Range.HYBRID], **bitrate).select(title, False)
    check(outcome, "video", expected)


@pytest.mark.parametrize(
    ("flags", "kind", "expected"),
    [
        ({"lang": ["all"], "video_excl": ["es"]}, "video", ["v-en"]),
        ({"video_excl": ["es", "en"]}, "video", "es"),
        ({"audio_excl": ["es"]}, "audio", ["a-en"]),
        ({"audio_excl": ["es", "en"]}, "audio", "es"),
        ({"s_lang_excl": ["es"], "forced_subs": True}, "subs", ["s-en"]),
        ({"lang": ["all"], "video_excl": ["orig", "es"], "exact_lang": True}, "video", ["v-es-419"]),
        ({"audio_excl": ["orig", "es"], "exact_lang": True}, "audio", ["a-es-419"]),
        ({"s_lang_excl": ["orig", "es"], "exact_lang": True, "forced_subs": True}, "subs", ["s-es-419"]),
    ],
    ids=short_id,
)
def test_an_excluded_language_drops_every_variant_unless_exact_lang(
    flags: dict[str, Any], kind: str, expected: list[str] | str
) -> None:
    tags = ("en", "es-ES", "es-419")
    title = episode(
        *(video(f"v-{tag}", tag) for tag in tags),
        *(audio(f"a-{tag}", tag) for tag in tags),
        *(subtitle(f"s-{tag}", tag) for tag in tags),
        subtitle("forced", "es-ES", forced=True),
    )
    check(selection(**flags).select(title, False), kind, expected)


@pytest.mark.parametrize(("flag", "kind", "kept_id"), [("v_lang", "video", "v-en"), ("a_lang", "audio", "a-en")])
def test_orig_is_left_out_with_a_warning_when_the_title_has_no_language(
    flag: str, kind: str, kept_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    def outcome(*languages: str) -> Kept | Skip:
        title = episode(
            video("v-ja", "ja"), video("v-en"), audio("a-ja", "ja"), audio("a-en"), subtitle(), language=None
        )
        return selection(**{flag: list(languages)}).select(title, False)

    check(outcome("orig", "en"), kind, [kept_id])
    assert "'orig'" in caplog.text
    check(outcome("orig"), kind, "orig")


@pytest.mark.parametrize(("flag", "kind"), [("v_lang", "video"), ("a_lang", "audio")])
def test_best_available_skips_when_no_requested_language_is_left(flag: str, kind: str) -> None:
    outcome = selection(best_available=True, **{flag: ["ko", "fr"]}).select(standard(), False)
    check(outcome, kind, "ko, fr")


def test_a_title_with_only_descriptive_audio_skips_without_its_flag() -> None:
    title = episode(video(), audio("ad", descriptive=True))
    check(selection().select(title, False), "audio", "--audio-description")


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"acodec": [Audio.Codec.OPUS]}, "OPUS"),
        ({"channels": 5.1}, ["surround", "atmos"]),
        ({"channels": 6.0}, ["surround", "atmos"]),
        ({"channels": 7.1}, "7.1"),
        ({"no_atmos": True}, ["stereo", "surround", "unknown"]),
        ({"acodec": [Audio.Codec.EC3], "no_atmos": True}, "Atmos"),
        ({"abitrate": 128}, ["stereo"]),
        ({"abitrate": 127}, "127"),
        ({"abitrate_min": 128, "abitrate_max": 256}, ["stereo", "surround"]),
        ({"abitrate_min": 300, "abitrate_max": 400}, "300-400"),
    ],
    ids=short_id,
)
def test_an_audio_filter_keeps_every_match_or_skips(flags: dict[str, Any], expected: list[str] | str) -> None:
    title = episode(
        video(),
        audio("stereo", channels="2.0", bitrate=128_999),
        audio("surround", channels="5.1", bitrate=256_000),
        audio("atmos", channels="5.1", bitrate=768_000, codec=Audio.Codec.EC3, joc=16),
        audio("unknown"),
    )
    check(selection(**flags).select(title, False), "audio", expected)
