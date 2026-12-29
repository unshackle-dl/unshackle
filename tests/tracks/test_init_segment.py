"""The bytes that Track.get_init_segment asks a server for."""

from __future__ import annotations

import io
import re

import pytest
import requests
from requests.adapters import BaseAdapter

from tests.core.test_hdr10plus_probe import FullBodyAdapter
from unshackle.core.tracks import Video

URL = "https://cdn.example/v.mp4"


class Server(BaseAdapter):
    """Serves one file from memory, with support for a byte range."""

    def __init__(self, size: int) -> None:
        super().__init__()
        self.data = bytes(i % 251 for i in range(size))
        self.gets: list[str | None] = []

    def send(self, request: requests.PreparedRequest, *args: object, **kwargs: object) -> requests.Response:
        asked = request.headers.get("Range")
        response = requests.Response()
        response.status_code, body = 200, self.data
        if asked:
            start, end = map(int, re.findall(r"\d+", asked))
            response.status_code, body = 206, self.data[start : end + 1]
        response.headers["Content-Length"] = str(len(body))
        if request.method == "GET":
            self.gets.append(asked)
            response.raw = io.BytesIO(body)
        return response

    def close(self) -> None:
        pass


def init_segment(server: BaseAdapter, byte_range: str | None = None) -> bytes:
    session = requests.Session()
    session.mount("https://", server)
    return Video(url=URL, language="en").get_init_segment(byte_range=byte_range, session=session)


@pytest.mark.parametrize(("byte_range", "size"), [("900-1200", 301), ("5-5", 1)])
def test_a_valid_range_is_sent_unchanged(byte_range: str, size: int) -> None:
    server = Server(3000)
    assert len(init_segment(server, byte_range)) == size
    assert server.gets == [f"bytes={byte_range}"]


@pytest.mark.parametrize("byte_range", ["1200-900", "900-", "bytes=0-9"])
def test_a_reversed_or_malformed_range_is_refused(byte_range: str) -> None:
    server = Server(3000)
    with pytest.raises(ValueError, match="range"):
        init_segment(server, byte_range)
    assert server.gets == []


@pytest.mark.parametrize(("size", "asked"), [(3000, "bytes=0-2999"), (50000, "bytes=0-19999")])
def test_the_probe_asks_for_the_file_up_to_the_maximum_size(size: int, asked: str) -> None:
    server = Server(size)
    assert init_segment(server) == server.data[:20000]
    assert server.gets == [asked]


def test_a_server_without_ranges_is_read_for_one_chunk_only() -> None:
    data = bytes(50000)
    server = FullBodyAdapter({URL: data})
    assert init_segment(server) == data[:20000]
    assert server.raws[-1].read_to == 20000
