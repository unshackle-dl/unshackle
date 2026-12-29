"""``strip_hearing_impaired`` fallback path (``tracks/subtitle.py``).

Pins the filter-subs fallback's warn-and-continue branch: an invalid subtitle file must
log a warning and return, not crash (it previously raised AttributeError via a
nonexistent ``self.log``).
"""

from __future__ import annotations

import logging
import sys

import pytest
import subby
import subtitle_filter
from langcodes import Language

from unshackle.commands.dl import strip_or_drop
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.tracks import Tracks
from unshackle.core.tracks.subtitle import Subtitle

SRT_SAMPLE = """1
00:00:01,000 --> 00:00:02,000
Hello
"""


@pytest.fixture()
def srt_track(tmp_path):
    path = tmp_path / "sub.srt"
    path.write_text(SRT_SAMPLE, encoding="utf-8")
    sub = Subtitle(url="https://example.test/x", language="en", codec=Subtitle.Codec.SubRip)
    sub.path = path
    return sub


def test_invalid_subtitle_warns_and_continues(srt_track, monkeypatch, caplog):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)

    def broken(*args, **kwargs):
        raise RuntimeError("subby unavailable")

    monkeypatch.setattr(subby, "CommonIssuesFixer", broken)

    def invalid(path):
        raise OSError(f"{path} is not valid subtitle file")

    monkeypatch.setattr(subtitle_filter, "Subtitles", invalid)

    with caplog.at_level("WARNING", logger="Subtitle"):
        srt_track.strip_hearing_impaired()

    assert any("Failed to strip SDH" in r.message for r in caplog.records)


def test_other_oserror_still_raises(srt_track, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)

    def broken(*args, **kwargs):
        raise RuntimeError("subby unavailable")

    monkeypatch.setattr(subby, "CommonIssuesFixer", broken)

    def denied(path):
        raise PermissionError("permission denied")

    monkeypatch.setattr(subtitle_filter, "Subtitles", denied)

    with pytest.raises(PermissionError):
        srt_track.strip_hearing_impaired()


SDH_VTT = """WEBVTT

00:00:01.000 --> 00:00:02.000
He said: run.

00:00:03.000 --> 00:00:04.000
Dr. Smith: Note: it works.

00:00:05.000 --> 00:00:06.000
{\\an8}[THUNDER]

00:00:07.000 --> 00:00:08.000
MEET ME AT 10:00

00:00:09.000 --> 00:00:10.000
[MUSIC PLAYING]
"""


def cue_texts(sub: Subtitle) -> list[str]:
    assert sub.path is not None
    return [block.split("\n", 2)[2] for block in sub.path.read_text(encoding="utf-8").strip().split("\n\n")]


@pytest.fixture()
def vtt_track(tmp_path, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)
    path = tmp_path / "sub.vtt"
    path.write_text(SDH_VTT, encoding="utf-8")
    sub = Subtitle(url="https://example.test/x", language="en", codec=Subtitle.Codec.WebVTT)
    sub.path = path
    return sub


SDH_TTML = (
    '<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body><div>'
    + "".join(
        f'<p begin="00:00:{2 * i + 1:02}.000" end="00:00:{2 * i + 2:02}.000">{text}</p>'
        for i, text in enumerate(
            ["He said: run.", "Dr. Smith: Note: it works.", "[THUNDER]", "MEET ME AT 10:00", "[MUSIC PLAYING]"]
        )
    )
    + "</div></body></tt>"
)


@pytest.mark.parametrize("method", ["auto", "subby"])
@pytest.mark.parametrize(
    "codec, text",
    [(Subtitle.Codec.WebVTT, SDH_VTT), (Subtitle.Codec.TimedTextMarkupLang, SDH_TTML)],
    ids=["vtt", "ttml"],
)
def test_subby_strips_a_non_srt_track_and_keeps_the_dialogue(vtt_track, monkeypatch, method, codec, text):
    monkeypatch.setattr(config, "subtitle", {"sdh_method": method}, raising=False)
    vtt_track.codec = codec
    vtt_track.path.write_text(text, encoding="utf-8")

    vtt_track.strip_hearing_impaired()

    assert vtt_track.codec == Subtitle.Codec.SubRip
    assert cue_texts(vtt_track) == ["He said: run.", "Dr. Smith: Note: it works.", "MEET ME AT 10:00"]


def test_auto_falls_back_to_filter_subs_when_subby_fails(vtt_track, monkeypatch):
    calls = []

    def broken(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("subby unavailable")

    monkeypatch.setattr(subby, "SDHStripper", broken)
    vtt_track.path.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n[MUSIC]\n\n00:00:03.000 --> 00:00:04.000\nPlain line.\n",
        encoding="utf-8",
    )
    vtt_track.strip_hearing_impaired()
    assert (len(calls), cue_texts(vtt_track)) == (1, ["Plain line."])


@pytest.mark.parametrize("track", ["srt_track", "vtt_track"])
def test_a_subby_that_cannot_be_imported_stops_the_strip(track, monkeypatch, request):
    sub = request.getfixturevalue(track)
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)

    def broken(self):
        raise ImportError("subby")

    monkeypatch.setattr(Subtitle, "strip_with_subby", broken)
    with pytest.raises(ImportError, match="subby"):
        sub.strip_hearing_impaired()


def test_a_subby_that_cannot_be_imported_keeps_the_subtitle(srt_track, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)
    monkeypatch.setitem(sys.modules, "subby", None)
    tracks = Tracks([srt_track])

    with pytest.raises(ImportError, match="subby"):
        strip_or_drop(tracks, [srt_track], logging.getLogger("test"))
    assert tracks.subtitles == [srt_track]
    assert srt_track.path.exists()


JA_CC = """1
00:00:01,000 --> 00:00:02,000
\u200e（雷鳴）

2
00:00:03,000 --> 00:00:04,000
\u200e（美咲(みさき)）雷 近づいてますよね？

3
00:00:05,000 --> 00:00:06,000
{\\an8}（田畠(たばたけ)）安全な場所で
やり過ごしましょう

4
00:00:07,000 --> 00:00:08,000
{\\an8}（二階堂(にかいどう)）
ハァ… ああ 寒(さみ)い

5
00:00:09,000 --> 00:00:10,000
\u200e-（小駒）同行者は？
\u200e-（鑑識係官）単独です

6
00:00:11,000 --> 00:00:12,000
\u200eそれは寒(さみ)
\u200e（雷鳴）

7
00:00:13,000 --> 00:00:14,000
\u200e（アナウンサー:ラジオ）明日は（ノイズ）晴れ

8
00:00:15,000 --> 00:00:16,000
\u200e-（直）ね～
\u200e-（携帯電話の着信音）

9
00:00:17,000 --> 00:00:18,000
\u200e♪～
\u200e（歌声）
"""

JA_STRIPPED = """1
00:00:03,000 --> 00:00:04,000
\u200e雷 近づいてますよね？

2
00:00:05,000 --> 00:00:06,000
{\\an8}安全な場所で
やり過ごしましょう

3
00:00:07,000 --> 00:00:08,000
{\\an8}ハァ… ああ 寒(さみ)い

4
00:00:09,000 --> 00:00:10,000
\u200e-同行者は？
\u200e-単独です

5
00:00:11,000 --> 00:00:12,000
\u200eそれは寒(さみ)

6
00:00:13,000 --> 00:00:14,000
\u200e明日は晴れ

7
00:00:15,000 --> 00:00:16,000
\u200eね～
"""


@pytest.mark.parametrize("method", ["auto", "subby", "filter-subs", "subtitleedit"])
def test_full_width_sdh_leaves_japanese_dialogue_and_ruby(tmp_path, monkeypatch, method):
    runs = []
    monkeypatch.setattr(binaries, "SubtitleEdit", tmp_path / "SubtitleEdit")
    monkeypatch.setattr("unshackle.core.tracks.subtitle.run_tool", lambda *args, **kwargs: runs.append(args))
    monkeypatch.setattr(config, "subtitle", {"sdh_method": method}, raising=False)
    path = tmp_path / "ja.srt"
    path.write_text(JA_CC, encoding="utf-8")
    sub = Subtitle(url="https://example.test/x", language="ja", codec=Subtitle.Codec.SubRip)
    sub.path = path

    sub.strip_hearing_impaired()

    assert path.read_text(encoding="utf-8") == JA_STRIPPED
    assert runs == []


ZH_VTT = """WEBVTT

00:00:01.000 --> 00:00:02.000
（敲门声）

00:00:03.000 --> 00:00:04.000
［音乐］
你好

00:00:05.000 --> 00:00:06.000
【笑声】(敲门声)谢谢

00:00:07.000 --> 00:00:08.000
〔旁白〕再见
"""


@pytest.mark.parametrize(
    "method, subtitleedit, expected",
    [
        ("auto", False, ["你好", "谢谢", "再见"]),
        ("subby", False, ["你好", "谢谢", "再见"]),
        ("filter-subs", False, ["你好", "谢谢", "再见"]),
        ("auto", True, ["你好", "谢谢", "再见"]),
        ("subtitleedit", True, ["你好", "(敲门声)谢谢", "再见"]),
    ],
)
def test_full_width_sdh_reaches_every_route_of_a_non_srt_track(vtt_track, monkeypatch, method, subtitleedit, expected):
    runs = []
    if subtitleedit:
        monkeypatch.setattr(binaries, "SubtitleEdit", vtt_track.path.parent / "SubtitleEdit")
    monkeypatch.setattr(
        "unshackle.core.tracks.subtitle.run_tool", lambda *args, **kwargs: runs.append(kwargs["format"])
    )
    monkeypatch.setattr(config, "subtitle", {"sdh_method": method}, raising=False)
    vtt_track.language = Language.get("zh-Hans")
    vtt_track.path.write_text(ZH_VTT, encoding="utf-8")

    vtt_track.strip_hearing_impaired()

    assert (vtt_track.codec, cue_texts(vtt_track)) == (Subtitle.Codec.SubRip, expected)
    assert runs == (["subrip"] if method == "subtitleedit" else [])


T1, T2, T3 = (f"00:00:0{i},000 --> 00:00:0{i},500" for i in (1, 2, 3))


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"{T1}\n（雷鳴）\n\n{T2}\nはい\n", f"1\n{T2}\nはい\n"),
        (f"1\n{T1}\n（美咲）\n\nはい\n", f"1\n{T1}\nはい\n"),
        (f"1\n{T1}\n<i>（雷鳴）</i>\n\n2\n{T2}\n{{\\an8}}{{\\i1}}（雷鳴）\n\n3\n{T3}\nはい\n", f"1\n{T3}\nはい\n"),
        (f"1\n{T1}\n（気象予報士）\n-10度です\n", f"1\n{T1}\n-10度です\n"),
        (f"1\n{T1}\n（ドアが（バタン））あ\n", f"1\n{T1}\nあ\n"),
    ],
    ids=["no-cue-numbers", "blank-line-in-cue", "format-tags", "minus-sign", "nested"],
)
def test_full_width_sdh_keeps_dialogue_of_loose_srt(text, expected):
    assert Subtitle.strip_full_width_sdh(text) == expected
