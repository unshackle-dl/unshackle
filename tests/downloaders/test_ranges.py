"""answered_range: the Range value requested x status x Content-Range -> the proven range, as a table."""

import pytest

from unshackle.core.downloaders.ranges import answered_range, has_range_header

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("requested", "status", "content_range", "expected"),
    [
        ("bytes=100-227", 206, "bytes 100-227/1000", (100, 227, 1000)),
        ("bytes=100-", 206, "bytes 100-999/1000", (100, 999, 1000)),
        ("bytes=900-1099", 206, "bytes 900-999/1000", (900, 999, 1000)),
        ("bytes=900-999,0-9", 206, "bytes 900-999/1000", (900, 999, 1000)),
        ("bytes=100-227", 206, b"BYTES  100-227/*", (100, 227, None)),
        (" bytes=100-227 ", 206, " bytes 100-227/1000 ", (100, 227, 1000)),
        ("bytes=-500", 206, "bytes 500-999/1000", None),
        ("bytes=900-1099", 206, "bytes 900-999/*", None),
        ("bytes=100-227", 206, "bytes 0-999/1000", None),
        ("bytes=100-227", 206, "bytes 100-199/1000", None),
        ("bytes=100-", 206, None, None),
        ("bytes=0-99", 200, None, None),
        (" bytes=0-99 ", 200, None, None),
        ("bytes=10-99", 200, None, None),
        ("bytes=0-", 200, None, None),
        ("bytes=0-99,200-299", 200, None, None),
        ("bytes=0-99", 416, "bytes */50", None),
        ("bytes=0-99", 200, "bytes 0-99/100", None),
        ("bytes=100-227", 206, "bytes 0-227/1000", None),
        ("bytes=100-150", 206, "bytes 100-199/200", None),
    ],
)
def test_answered_range(requested, status, content_range, expected):
    assert answered_range(requested, status, content_range) == expected


@pytest.mark.parametrize(
    ("headers", "expected"), [({"range": "bytes=0-9"}, True), ({"Accept": "*/*"}, False), (None, False)]
)
def test_has_range_header_reads_any_case(headers, expected):
    assert has_range_header({"headers": headers}) is expected
