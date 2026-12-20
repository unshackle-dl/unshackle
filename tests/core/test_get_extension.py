"""The file extension that a segment URL gives to the local segment file."""

from __future__ import annotations

import pytest

from unshackle.core.utilities import get_extension


@pytest.mark.parametrize(
    ("url", "extension"),
    [
        ("https://x.example/a/seg-1.m4s?token=a.b", ".m4s"),
        ("seg.TS", ".TS"),
        ("seg", None),
        ("seg.", None),
        ("seg.a,output=evil", None),
        ("seg.ts'", None),
        ("seg.a\\b", None),
    ],
)
def test_only_plain_letters_and_digits_are_an_extension(url: str, extension: str | None) -> None:
    assert get_extension(url) == extension
