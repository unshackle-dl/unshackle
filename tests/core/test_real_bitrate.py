import logging
from typing import Any

import m3u8

from unshackle.core.tracks import Video
from unshackle.core.utils.bitrate import hls_segments, measure_real_bitrate


class NoRequests:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.calls.append(name)
        raise AssertionError(f"unexpected session.{name}")


def playlist(*segments: tuple[str, str]) -> str:
    body = "".join(f"#EXTINF:4.0,\n#EXT-X-BYTERANGE:{byterange}\n{uri}\n" for uri, byterange in segments)
    return f'#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-MAP:URI="v.mp4",BYTERANGE="100@0"\n{body}'


def test_offsetless_byte_ranges_of_equal_length_each_count_once() -> None:
    text = playlist(("v.mp4", "1000@100"), ("v.mp4", "1000"), ("v.mp4", "1000"), ("v.mp4", "2000"))
    track = Video(
        id_="v1",
        url="https://cdn.example/a/v.m3u8",
        language="en",
        codec=Video.Codec.AVC,
        descriptor=Video.Descriptor.HLS,
        data={"hls": {"playlist_text": text}},
    )
    session = NoRequests()

    bitrate = measure_real_bitrate(track, session, log=logging.getLogger("test"))  # type: ignore[arg-type]

    assert session.calls == []
    assert bitrate == 2500


def test_each_resource_keeps_its_own_running_offset() -> None:
    text = playlist(("a.mp4", "1000@0"), ("b.mp4", "500@0"), ("a.mp4", "1000"), ("b.mp4", "500"))

    segments = hls_segments(m3u8.loads(text, "https://cdn.example/x/").segments)

    assert [(s.url.rsplit("/", 1)[-1], s.byte_range, s.known_size) for s in segments] == [
        ("a.mp4", "0-999", 1000),
        ("b.mp4", "0-499", 500),
        ("a.mp4", "1000-1999", 1000),
        ("b.mp4", "500-999", 500),
    ]
