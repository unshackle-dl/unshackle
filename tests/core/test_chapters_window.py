"""``Chapters.window`` and ``Chapters.ffmetadata`` give a music remux the chapters of its cut."""

from __future__ import annotations

from unshackle.core.tracks import Chapter, Chapters


def listed(chapters: Chapters) -> list[tuple[str, str | None]]:
    return [(chapter.timestamp, chapter.name) for chapter in chapters]


def test_a_chapter_just_after_a_fractional_offset_does_not_collide_with_the_clamped_one() -> None:
    chapters = Chapters([Chapter(0, "A"), Chapter(10.0, "B"), Chapter("00:00:10.001", "C")])

    assert listed(chapters.window(10.0005, 5)) == [("00:00:00.000", "B"), ("00:00:00.001", "C")]


def test_a_cut_keeps_the_fallback_number_of_the_whole_list() -> None:
    chapters = Chapters([Chapter(0), Chapter(10.0), Chapter(20.0), Chapter(30.0, "End")])

    window = chapters.window(15.0, 10.0, "Chapter {i:02}")

    assert listed(window) == [("00:00:00.000", "Chapter 02"), ("00:00:05.000", "Chapter 03")]


def test_ffmetadata_escapes_each_special_character_and_ends_the_last_chapter_at_the_length() -> None:
    chapters = Chapters([Chapter(0, "a=b;c#d\\e\rf\ng"), Chapter(2.5, "Two")])

    assert chapters.ffmetadata(6.0).splitlines(keepends=False) == [
        ";FFMETADATA1",
        "[CHAPTER]",
        "TIMEBASE=1/1000",
        "START=0",
        "END=2500",
        "title=a\\=b\\;c\\#d\\\\e\\",
        "f\\",
        "g",
        "[CHAPTER]",
        "TIMEBASE=1/1000",
        "START=2500",
        "END=6000",
        "title=Two",
    ]
