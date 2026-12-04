"""The range verdict: request mode x status x Content-Range -> verdict, as a table."""

import pytest

from unshackle.core.downloaders.ranges import Answer, Mode, Verdict, has_range_header, range_answer

pytestmark = pytest.mark.unit

W, A, F, RESTART, REJECT = Verdict.WRITE, Verdict.APPEND, Verdict.FINISHED, Verdict.RESTART, Verdict.REJECT


def rng(value: str | None) -> dict[str, str]:
    return {} if value is None else {"Range": value}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({}, False),
        ({"headers": None}, False),
        ({"headers": {}}, False),
        ({"headers": {"Accept": "*/*"}}, False),
        ({"headers": {"Range": "bytes=0-127"}}, True),
        ({"headers": {"range": "bytes=0-127"}}, True),
    ],
)
def test_has_range_header(item, expected):
    assert has_range_header(item) is expected


@pytest.mark.parametrize(
    ("requested", "status", "content_range", "known", "kwargs", "expected"),
    [
        (None, 200, None, None, {"length": 100}, Answer(W, 100, 100)),
        (None, 200, None, None, {}, Answer(W, None, 0)),
        (None, 200, None, 80, {"length": 100}, Answer(W, 80, 100)),
        (None, 204, None, None, {}, Answer(W, None, 0)),
        (None, 416, "bytes */100", None, {}, Answer(W, None, 0)),
        (None, 206, None, None, {}, Answer(W, None, 0)),
        (None, 206, "garbage", None, {}, Answer(W, None, 0)),
        (None, 206, "bytes 0-99/100", None, {}, Answer(W, 100, 0, (0, 99, 100))),
        (None, 206, "bytes 0-49/*", None, {}, Answer(W, None, 0, (0, 49, None))),
        (
            None,
            206,
            "bytes 5-99/100",
            None,
            {},
            Answer(REJECT, None, 0, reason="206 body starts at byte 5, expected 0"),
        ),
        (None, 206, "bytes 5-99/100", 100, {}, Answer(W, 100, 0)),
        ("bytes=40-", 416, "bytes */40", None, {}, Answer(F, None, 0)),
        ("bytes=40-", 416, "bytes */40", 40, {}, Answer(F, 40, 0)),
        (
            "bytes=40-",
            416,
            "bytes */40",
            100,
            {},
            Answer(RESTART, 100, 0, reason="resume from byte 40 got a 416, complete length 40"),
        ),
        (
            "bytes=40-",
            416,
            "bytes */100",
            None,
            {},
            Answer(RESTART, None, 0, reason="resume from byte 40 got a 416, complete length 100"),
        ),
        (
            "bytes=40-",
            416,
            None,
            None,
            {},
            Answer(RESTART, None, 0, reason="resume from byte 40 got a 416, complete length None"),
        ),
        ("bytes=40-", 206, "bytes 40-99/100", None, {"length": 60}, Answer(A, 100, 60, (40, 99, 100))),
        ("bytes=40-", 206, b"BYTES 40-99/*", 100, {}, Answer(A, 100, 0, (40, 99, None))),
        ("bytes=40-59", 206, "bytes 40-59/100", None, {}, Answer(A, 100, 0, (40, 59, 100))),
        (
            "bytes=40-",
            206,
            "bytes 40-99/100",
            None,
            {"encoded": True},
            Answer(RESTART, 100, 0, reason="resume from byte 40 came back content-encoded"),
        ),
        ("bytes=40-", 206, "bytes 0-99/100", None, {}, Answer(W, 100, 0, (0, 99, 100))),
        ("bytes=40-", 206, "bytes 0-99/100", 120, {}, Answer(W, 120, 0)),
        (
            "bytes=40-",
            206,
            "bytes 0-49/100",
            None,
            {},
            Answer(RESTART, None, 0, reason="resume from byte 40 got Content-Range (0, 49, 100)"),
        ),
        (
            "bytes=40-",
            206,
            "bytes 30-99/100",
            None,
            {},
            Answer(RESTART, None, 0, reason="resume from byte 40 got Content-Range (30, 99, 100)"),
        ),
        (
            "bytes=40-",
            206,
            "bytes 0-99/*",
            None,
            {},
            Answer(RESTART, None, 0, reason="resume from byte 40 got Content-Range (0, 99, None)"),
        ),
        (
            "bytes=40-",
            206,
            None,
            None,
            {},
            Answer(RESTART, None, 0, reason="resume from byte 40 got Content-Range None"),
        ),
        ("bytes=40-", 200, None, None, {"length": 100}, Answer(W, 100, 100)),
        ("bytes=40-", 503, None, 100, {}, Answer(W, 100, 0)),
    ],
)
def test_resume(requested, status, content_range, known, kwargs, expected):
    assert range_answer(Mode.RESUME, rng(requested), status, content_range, total=known, **kwargs) == expected


PART = (100, 199)


@pytest.mark.parametrize(
    ("requested", "status", "content_range", "expected"),
    [
        ("bytes=100-199", 206, "bytes 100-199/1000", Answer(W, None, 0, (100, 199, 1000))),
        ("bytes=150-199", 206, "bytes 150-199/*", Answer(W, None, 0, (150, 199, None))),
        ("bytes=100-149", 206, "bytes 100-140/1000", Answer(W, None, 0, (100, 140, 1000))),
        ("bytes=100-199", 200, None, Answer(REJECT, None, 0, reason="expected 206 for ranged part, got 200")),
        ("bytes=100-199", 416, "bytes */1000", Answer(REJECT, None, 0, reason="expected 206 for ranged part, got 416")),
        ("bytes=100-199", 206, None, Answer(REJECT, None, 0, reason="part 100-199 got Content-Range None")),
        (
            "bytes=150-199",
            206,
            "bytes 100-199/1000",
            Answer(REJECT, None, 0, reason="part 100-199 got Content-Range (100, 199, 1000)"),
        ),
        (
            "bytes=100-149",
            206,
            "bytes 100-199/1000",
            Answer(REJECT, None, 0, reason="part 100-199 got Content-Range (100, 199, 1000)"),
        ),
        (
            "bytes=100-199",
            206,
            "bytes 100-199/199",
            Answer(REJECT, None, 0, reason="part 100-199 got Content-Range (100, 199, 199)"),
        ),
        ("bytes=100-199", 206, "bytes 100-199/200", Answer(W, None, 0, (100, 199, 200))),
    ],
)
def test_part(requested, status, content_range, expected):
    assert range_answer(Mode.PART, rng(requested), status, content_range, part=PART) == expected


@pytest.mark.parametrize(
    ("requested", "status", "content_range", "kwargs", "expected"),
    [
        ("bytes=100-227", 206, "bytes 100-227/1000", {"length": 999}, Answer(W, None, 128, (100, 227, 1000))),
        (
            "bytes=100-227",
            206,
            "bytes 100-227/1000",
            {"length": 50, "encoded": True},
            Answer(W, None, 50, (100, 227, 1000)),
        ),
        ("bytes=100-", 206, "bytes 100-999/1000", {}, Answer(W, None, 900, (100, 999, 1000))),
        ("bytes=900-1099", 206, "bytes 900-999/1000", {}, Answer(W, None, 100, (900, 999, 1000))),
        ("bytes=900-999,0-9", 206, "bytes 900-999/1000", {}, Answer(W, None, 100, (900, 999, 1000))),
        ("bytes=-500", 206, "bytes 500-999/1000", {"length": 500}, Answer(W, None, 500)),
        (
            "bytes=900-1099",
            206,
            "bytes 900-999/*",
            {},
            Answer(REJECT, None, 0, reason="byte-range segment got Content-Range (900, 999, None), expected 900-1099"),
        ),
        (
            "bytes=100-227",
            206,
            "bytes 0-999/1000",
            {},
            Answer(REJECT, None, 0, reason="byte-range segment got Content-Range (0, 999, 1000), expected 100-227"),
        ),
        (
            "bytes=100-227",
            206,
            "bytes 100-199/1000",
            {},
            Answer(REJECT, None, 0, reason="byte-range segment got Content-Range (100, 199, 1000), expected 100-227"),
        ),
        (
            "bytes=100-",
            206,
            None,
            {},
            Answer(REJECT, None, 0, reason="byte-range segment got Content-Range None, expected 100-"),
        ),
        ("bytes=0-99", 200, None, {"length": 100}, Answer(W, None, 100)),
        (" bytes=0-99 ", 200, None, {"length": 100}, Answer(W, None, 100)),
        (
            "bytes=0-99",
            200,
            None,
            {"length": 101},
            Answer(REJECT, None, 101, reason="expected 206 for byte-range segment, got 200"),
        ),
        ("bytes=0-99", 200, None, {}, Answer(REJECT, None, 0, reason="expected 206 for byte-range segment, got 200")),
        (
            "bytes=10-99",
            200,
            None,
            {"length": 100},
            Answer(REJECT, None, 100, reason="expected 206 for byte-range segment, got 200"),
        ),
        (
            "bytes=10-109",
            200,
            None,
            {"length": 100},
            Answer(REJECT, None, 100, reason="expected 206 for byte-range segment, got 200"),
        ),
        (
            "bytes=0-",
            200,
            None,
            {"length": 100},
            Answer(REJECT, None, 100, reason="expected 206 for byte-range segment, got 200"),
        ),
        (
            "bytes=0-99,200-299",
            200,
            None,
            {"length": 100},
            Answer(REJECT, None, 100, reason="expected 206 for byte-range segment, got 200"),
        ),
        (
            "bytes=0-99",
            416,
            "bytes */50",
            {},
            Answer(REJECT, None, 0, reason="expected 206 for byte-range segment, got 416"),
        ),
    ],
)
def test_item(requested, status, content_range, kwargs, expected):
    assert range_answer(Mode.ITEM, rng(requested), status, content_range, **kwargs) == expected


def test_item_reads_the_range_header_in_any_case():
    answer = range_answer(Mode.ITEM, {"range": "bytes=100-227"}, 206, "bytes 100-227/1000")
    assert answer.content_range == (100, 227, 1000)
