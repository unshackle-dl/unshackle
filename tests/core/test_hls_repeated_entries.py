"""A master playlist that lists one variant or one media entry twice gives one track, not an error.

Some manifest proxies list a rendition twice now and then. The track id is a hash of the entry, so the second
copy raised "Duplicate track ID" and failed the whole title.
"""

from __future__ import annotations

import pytest

from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks import Audio

URL = "https://example.test/master.m3u8"
AUDIO = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="en",NAME="English",LANGUAGE="en",CHANNELS="2",URI="audio/en.m3u8"'


def variant(bandwidth: int, path: str) -> str:
    return (
        f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION=3840x2160,CODECS="hvc1.2.4.L153.B0,mp4a.40.2",AUDIO="en"\n'
        f"{path}\n"
    )


def tracks(text: str):
    return HLS.from_text(f"#EXTM3U\n{text}", URL).to_tracks(language="en")


def test_a_variant_listed_twice_gets_one_track() -> None:
    result = tracks(variant(5_000_000, "video/uhd.m3u8") * 2)

    assert [str(video.url) for video in result.videos] == ["https://example.test/video/uhd.m3u8"]


@pytest.mark.parametrize("repeat", [AUDIO, AUDIO + ',CHARACTERISTICS=""'], ids=["same", "empty-attribute"])
def test_a_media_entry_listed_twice_gets_one_track(repeat: str) -> None:
    result = tracks(AUDIO + "\n" + repeat + "\n" + variant(5_000_000, "video/uhd.m3u8"))

    assert [str(audio.url) for audio in result.audio] == ["https://example.test/audio/en.m3u8"]


PLAIN = '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=3840x2160,CODECS="hvc1.2.4.L153.B0",VIDEO-RANGE=PQ'
COMPOSITE = PLAIN + ',SUPPLEMENTAL-CODECS="dvh1.08.06/db1p"'


def test_variants_with_other_supplemental_codecs_and_other_links_stay_apart() -> None:
    result = tracks(f"{PLAIN}\nhdr10.m3u8\n{COMPOSITE}\ndv.m3u8\n")

    flags = {str(video.url).rsplit("/", 1)[-1]: video.dv_compatible_bitstream for video in result.videos}
    assert flags == {"hdr10.m3u8": False, "dv.m3u8": True}


@pytest.mark.parametrize("first, second", [(PLAIN, COMPOSITE), (COMPOSITE, PLAIN)], ids=["plain", "composite"])
def test_one_link_listed_with_and_without_supplemental_codecs_keeps_the_dv_flag(first: str, second: str) -> None:
    """The two entries share a link, so they give one track; the flag goes by link, not by entry."""
    result = tracks(f"{first}\nuhd.m3u8\n{second}\nuhd.m3u8\n")

    assert [video.dv_compatible_bitstream for video in result.videos] == [True]


def test_a_media_entry_listed_twice_with_other_channel_counts_keeps_both() -> None:
    result = tracks(
        AUDIO.replace('CHANNELS="2"', 'CHANNELS="6"')
        + "\n"
        + AUDIO.replace('CHANNELS="2"', 'CHANNELS="5.1"')
        + "\n"
        + variant(5_000_000, "video/uhd.m3u8")
    )

    assert len(result.audio) == 2


SUBTITLE = '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s1",NAME="English",LANGUAGE="en",URI="subs/en.m3u8"'


@pytest.mark.parametrize(
    "first, second",
    [
        (AUDIO, AUDIO.replace('NAME="English"', 'NAME="Commentary"')),
        (AUDIO, AUDIO.replace('LANGUAGE="en"', 'LANGUAGE="fr"')),
        (AUDIO, AUDIO + ',CHARACTERISTICS="public.accessibility.describes-video"'),
        (SUBTITLE, SUBTITLE + ",FORCED=YES"),
    ],
    ids=["name", "language", "characteristics", "forced"],
)
def test_two_media_entries_of_one_link_that_describe_other_tracks_stay_apart(first: str, second: str) -> None:
    result = tracks(f"{first}\n{second}\n" + variant(5_000_000, "video/uhd.m3u8"))

    assert len([*result.audio, *result.subtitles]) == 2


def test_a_subtitle_shared_by_groups_gets_one_track_with_the_same_id_in_each_order() -> None:
    copies = [SUBTITLE, SUBTITLE.replace('"s1"', '"s2"')]
    results = [tracks("\n".join([*order, variant(5_000_000, "uhd.m3u8")])) for order in (copies, copies[::-1])]

    (first,), (second,) = (result.subtitles for result in results)
    assert first.id == second.id


@pytest.mark.parametrize("first, second", [("low", "high"), ("high", "low")], ids=["low-first", "high-first"])
def test_a_rendition_shared_by_groups_gets_one_track_of_the_lowest_group(first: str, second: str) -> None:
    """The low group also stands beside the best video, and its variants name no audio codec."""
    shared = AUDIO.replace('CHANNELS="2"', 'CHANNELS="6"')
    entries = [(first, shared), ("high", shared.replace("en.m3u8", "own.m3u8")), (second, shared)]
    variants = [(20_192_000, "low", ""), (5_576_000, "high", ",ec-3"), (5_192_000, "low", "")]
    result = tracks(
        "".join(entry.replace('GROUP-ID="en"', f'GROUP-ID="{group}"') + "\n" for group, entry in entries)
        + "".join(
            variant(bandwidth, f"{bandwidth}.m3u8").replace(',mp4a.40.2",AUDIO="en"', f'{codec}",AUDIO="{group}"')
            for bandwidth, group, codec in variants
        )
    )

    assert [audio.data["hls"]["media"].group_id for audio in result.audio] == ["low", "high"]
    assert result.audio[0].codec is Audio.Codec.EC3
    for video in result.videos:
        assert {media.channels for media in video.data["hls"]["playlist"].media} == {5.1}


def test_a_playlist_listed_once_per_audio_group_gets_one_track_of_the_lowest_line() -> None:
    """Only AUDIO, BANDWIDTH and the audio codec differ, so the lowest line is the nearest to the video alone."""
    media = "".join(
        AUDIO.replace('GROUP-ID="en"', f'GROUP-ID="{group}"').replace("en.m3u8", f"{group}.m3u8") + "\n"
        for group in ("ec3", "aac", "atmos")
    )
    lines = [
        ("ec3", "hvc1.2.4.L153.B0,ec-3", 5_448_000, "uhd.m3u8"),
        ("aac", "avc1.64001f,mp4a.40.2", 2_128_000, "hd.m3u8"),
        ("aac", "hvc1.2.4.L153.B0,mp4a.40.2", 5_128_000, "uhd.m3u8"),
        ("atmos", "hvc1.2.4.L153.B0,ec-3", 5_192_000, "https://example.test/uhd.m3u8"),
    ]
    result = tracks(
        media
        + "".join(
            f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},CODECS="{codecs}",RESOLUTION=1920x1080,AUDIO="{group}"\n{uri}\n'
            for group, codecs, bandwidth, uri in lines
        )
    )

    assert [(str(video.url).rsplit("/", 1)[-1], video.bitrate) for video in result.videos] == [
        ("uhd.m3u8", 5_128_000),
        ("hd.m3u8", 2_128_000),
    ]
    codecs = {audio.data["hls"]["media"].group_id: audio.codec for audio in result.audio}
    assert codecs == {"ec3": Audio.Codec.EC3, "aac": Audio.Codec.AAC, "atmos": Audio.Codec.EC3}


def test_copies_of_one_playlist_with_equal_bandwidth_keep_the_first_line() -> None:
    other = variant(5_000_000, "uhd.m3u8").replace(',mp4a.40.2",AUDIO="en"', ',ec-3",AUDIO="fr"')
    result = tracks(variant(5_000_000, "uhd.m3u8") + other)

    assert [video.data["hls"]["playlist"].stream_info.audio for video in result.videos] == ["en"]


def test_a_layout_on_a_later_copy_marks_the_video_stereo() -> None:
    stereo = variant(5_000_000, "uhd.m3u8").replace('AUDIO="en"', 'AUDIO="fr",REQ-VIDEO-LAYOUT="CH-STEREO"')

    assert [video.stereo for video in tracks(variant(4_000_000, "uhd.m3u8") + stereo).videos] == [True]


CC = '#EXT-X-MEDIA:TYPE=CLOSED-CAPTIONS,GROUP-ID="cc",NAME="CC1",INSTREAM-ID="CC1"'
CC_VARIANT = variant(5_000_000, "video/uhd.m3u8").replace('AUDIO="en"', 'AUDIO="en",CLOSED-CAPTIONS="cc"')


def test_a_closed_caption_entry_listed_twice_is_carried_once() -> None:
    result = tracks(CC + "\n" + CC + "\n" + CC_VARIANT)

    assert not result.subtitles
    assert result.videos[0].closed_captions == [
        {"language": None, "name": "CC1", "instream_id": "CC1", "characteristics": None}
    ]
