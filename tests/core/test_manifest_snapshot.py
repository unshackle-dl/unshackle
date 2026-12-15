"""A manifest snapshot must keep the periods a service filtered out across a capture, a JSON trip and a restore."""

from __future__ import annotations

import base64
import json
import logging
import zlib
from copy import deepcopy
from typing import Any

import pytest

from unshackle.core.manifests import DASH
from unshackle.core.manifests import snapshot as snapshot_module
from unshackle.core.manifests.snapshot import capture, parse, restore
from unshackle.core.tracks import Tracks
from unshackle.core.tracks.track import Track
from unshackle.core.wire import track_from_dict, track_to_dict

URL = "https://cdn.example/title/manifest.mpd"


def period(pid: str | None, kind: str) -> str:
    attr = f' id="{pid}"' if pid else ""
    name = pid or "noid"
    return f"""
  <Period{attr} duration="PT30S">
    <SupplementalProperty schemeIdUri="urn:example:adtype" value="{kind}"/>
    <AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
      <Representation id="v1" codecs="avc1.640028" bandwidth="5000000" width="1920" height="1080" frameRate="24">
        <SegmentTemplate media="{name}/v1_$Number$.m4s" initialization="{name}/v1_init.mp4"
                         duration="4" timescale="1" startNumber="1"/>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="en">
      <Representation id="a1" codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="48000">
        <SegmentTemplate media="{name}/a1_$Number$.m4s" initialization="{name}/a1_init.mp4"
                         duration="4" timescale="1" startNumber="1"/>
      </Representation>
    </AdaptationSet>
  </Period>"""


def mpd(*periods: str) -> str:
    return f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT3M" minBufferTime="PT2S"
     profiles="urn:mpeg:dash:profile:isoff-live:2011">{"".join(periods)}
</MPD>"""


MPD = mpd(
    period("pre-1", "PRE_ROLL"),
    period("main-1", "CONTENT"),
    period(None, "MID_ROLL"),
    period("main-2", "CONTENT"),
    period("mid-2", "MID_ROLL"),
    period("main-3", "CONTENT"),
)


def is_ad(p: Any) -> bool:
    return any(x.get("value", "").endswith("_ROLL") for x in p.findall("SupplementalProperty"))


def service_tracks(text: str = MPD) -> Tracks:
    return DASH.from_text(text, URL).to_tracks(language="en", period_filter=is_ad)


def detach_video(tracks: Tracks, track_id: str | None = None) -> Track:
    """Give the video an AdaptationSet outside the tree, the way a service that builds its own does."""
    video = tracks.videos[0]
    data = video.data["dash"]
    data["adaptation_set"] = deepcopy(data["adaptation_set"])
    data["representation"] = data["adaptation_set"].find("Representation")
    if track_id:
        video.id = track_id
    return video


def export_and_import(tmp_path: Any, tracks: Tracks) -> Tracks:
    from tests.core.test_export import StubService, import_ctx, make_writer, written
    from unshackle.core.import_service import ImportService
    from unshackle.core.titles import Movie

    writer = make_writer(tmp_path)
    title = Movie(id_="movie-1", service=StubService, name="Example Movie", year=2024, language="en")
    title.tracks = tracks
    for track in title.tracks:
        writer.record(title, track)
    service = ImportService(import_ctx(), "EXAMPLE", "movie-1", str(written(writer)))
    return service.get_tracks(next(iter(service.get_titles())))


def stitched(track: Track) -> list[str]:
    """The media template of each period download_track would stitch for this track."""
    data = track.data["dash"]
    filtered = data.get("filtered_period_ids", [])
    out = []
    for p in data["manifest"].findall("Period"):
        if not DASH.is_content_period(p, filtered):
            continue
        if p is data["period"]:
            rep = data["representation"]
        else:
            found = DASH.resolve_representation(p, data["representation_id"], data["adaptation_set"])
            if found is None:
                continue
            rep = found[1]
        out.append(rep.find("SegmentTemplate").get("media").split("/")[0])
    return out


def round_trip(tracks: Tracks, level: int = -1) -> Tracks:
    snapshot = json.loads(json.dumps(capture(tracks, level)))
    assert {"manifests", "track_manifests"} <= set(snapshot)
    client = Tracks()
    for track in tracks:
        client.add(track_from_dict(track_to_dict(track)))
    restore(client, snapshot)
    return client


def inflated_size(entry: dict[str, Any]) -> int:
    return len(zlib.decompress(base64.b64decode(entry["data"])))


def test_service_filter_drops_every_ad_period_after_the_first_content_period():
    assert stitched(service_tracks().videos[0]) == ["main-1", "main-2", "main-3"]


def test_one_track_fragment_keeps_every_period_and_the_service_filter():
    tracks = service_tracks()
    detach_video(tracks)
    snapshot = json.loads(json.dumps(capture(tracks)))
    assert len(snapshot["track_manifests"]) == 1
    video = round_trip(tracks).videos[0]
    assert stitched(video) == ["main-1", "main-2", "main-3"]


def test_capture_on_a_remote_client_saves_the_whole_manifest_not_a_fragment():
    tracks = service_tracks()
    detach_video(tracks)
    client = round_trip(tracks)
    saved = parse(capture(client), URL, "en")
    assert saved is not None
    assert (len(saved.videos), len(saved.audio)) == (1, 1)


def test_import_rebuilds_a_service_built_track_from_its_fragment(tmp_path):
    tracks = service_tracks()
    detach_video(tracks, "service-built")
    imported = export_and_import(tmp_path, tracks)
    video = next(t for t in imported.videos if t.id == "service-built")
    assert stitched(video) == ["main-1", "main-2", "main-3"]


def test_a_filtered_period_that_reuses_a_kept_id_keeps_the_content():
    tracks = service_tracks(mpd(period("main-1", "CONTENT"), period("main-1", "MID_ROLL"), period("main-2", "CONTENT")))
    assert stitched(tracks.videos[0]) == ["main-1", "main-2"]


@pytest.mark.parametrize("snapshot", ["garbage", {"manifests": "x"}, {"manifests": [1]}, {"track_manifests": {"a": 1}}])
def test_a_malformed_snapshot_restores_nothing(snapshot):
    client = Tracks()
    client.add(track_from_dict(track_to_dict(service_tracks().videos[0])))
    restore(client, snapshot)
    assert not client.videos[0].data.get("dash")
    assert parse(snapshot, URL, "en") is None


def test_the_inflate_budget_covers_every_entry_of_one_restore(monkeypatch, caplog):
    saved = capture(service_tracks())
    entry = saved["manifests"][0]
    size = inflated_size(entry)
    saved["manifests"].append({**entry, "url": URL + "?copy"})
    monkeypatch.setattr(snapshot_module, "MAX_SNAPSHOT_BYTES", size)
    assert parse(saved, URL, "en") is not None

    client = Tracks()
    client.add(track_from_dict(track_to_dict(service_tracks().videos[0])))
    with caplog.at_level(logging.WARNING, logger="snapshot"):
        restore(client, saved)
    assert client.videos[0].data.get("dash")
    assert ["expands beyond allowed size" in r.getMessage() for r in caplog.records] == [True]

    monkeypatch.setattr(snapshot_module, "MAX_SNAPSHOT_BYTES", size - 1)
    assert parse(saved, URL, "en") is None


def test_the_fragments_and_the_whole_manifests_share_one_budget(monkeypatch):
    tracks = service_tracks()
    detach_video(tracks)
    monkeypatch.setattr(snapshot_module, "MAX_SNAPSHOT_BYTES", inflated_size(capture(tracks)["manifests"][0]))
    client = round_trip(tracks)
    assert client.videos[0].data.get("dash")
    assert not client.audio[0].data.get("dash")


def test_an_export_from_a_remote_client_imports_every_track(tmp_path):
    tracks = service_tracks()
    detach_video(tracks)
    imported = export_and_import(tmp_path, round_trip(tracks))
    assert (len(imported.videos), len(imported.audio)) == (1, 1)
    assert stitched(imported.videos[0]) == ["main-1", "main-2", "main-3"]


OTHER_MPD = mpd("""
  <Period id="main-1" duration="PT30S">
    <AdaptationSet contentType="audio" mimeType="audio/mp4" lang="en">
      <Representation id="a1" codecs="mp4a.40.2" bandwidth="128000" audioSamplingRate="48000">
        <SegmentTemplate media="other/a1_$Number$.m4s" initialization="other/a1_init.mp4"
                         duration="4" timescale="1" startNumber="1"/>
      </Representation>
      <Representation id="a2" codecs="mp4a.40.2" bandwidth="256000" audioSamplingRate="96000">
        <SegmentTemplate media="other/a2_$Number$.m4s" initialization="other/a2_init.mp4"
                         duration="4" timescale="1" startNumber="1"/>
      </Representation>
    </AdaptationSet>
  </Period>""")


def two_trees(other_url: str = URL) -> Tracks:
    """The tracks of two manifests under one URL, the way a service merges a second release.

    Its first audio track has the attributes and the parser id of the first tree's audio, so the
    service gives every track an id of its own.
    """
    tracks = Tracks()
    tracks.manifest_url = URL
    other = DASH.from_text(OTHER_MPD, other_url).to_tracks(language="en")
    for index, track in enumerate([*service_tracks(), *other]):
        track.id = f"EXAMPLE-{index}"
        tracks.add(track)
    return tracks


def media(track: Track) -> str:
    return track.data["dash"]["representation"].find("SegmentTemplate").get("media")


def test_every_tree_under_one_url_restores_its_own_tracks():
    tracks = two_trees()
    client = round_trip(tracks)
    assert {t.id: media(t) for t in client} == {t.id: media(t) for t in tracks}
    assert stitched(client.videos[0]) == ["main-1", "main-2", "main-3"]


@pytest.mark.parametrize("other_url", [URL, URL + "?sig=2"])
def test_an_import_restores_every_tree_under_one_url(tmp_path, other_url):
    tracks = two_trees(other_url)
    imported = export_and_import(tmp_path, tracks)
    assert sorted(media(t) for t in imported) == sorted(media(t) for t in tracks)


def test_one_tree_parsed_twice_is_saved_once():
    first, second = service_tracks(), service_tracks()
    tracks = Tracks(first.videos[0], second.audio[0])
    saved = capture(tracks)["manifests"]
    assert len(saved) == 1
    assert sorted(saved[0]["track_ids"]) == sorted(str(t.id) for t in tracks)


def test_a_snapshot_without_track_ids_still_restores():
    tracks = service_tracks()
    saved = json.loads(json.dumps(capture(tracks)))
    for entry in saved["manifests"]:
        entry.pop("track_ids", None)
    client = Tracks()
    for track in tracks:
        client.add(track_from_dict(track_to_dict(track)))
    restore(client, saved)
    assert {t.id: media(t) for t in client} == {t.id: media(t) for t in tracks}


UND_MPD = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT10S"><Period id="0">
<AdaptationSet id="0" contentType="audio" mimeType="audio/mp4">
<Representation id="1" codecs="flac" bandwidth="1000000" audioSamplingRate="44100">
<BaseURL>https://example.com/a.mp4?ql=CD</BaseURL><SegmentBase indexRange="0-100"/></Representation>
<Representation id="2" codecs="flac" bandwidth="2000000" audioSamplingRate="96000">
<BaseURL>https://example.com/b.mp4?ql=HD</BaseURL><SegmentBase indexRange="0-100"/></Representation>
</AdaptationSet></Period></MPD>"""


def und_tracks(languages: tuple[str, str]) -> Tracks:
    """Tracks parsed with a placeholder language and then set to these, so a re-parse cannot rebuild their ids."""
    tracks = DASH.from_text(UND_MPD, url="https://example.com/tracks/X").to_tracks(language="zxx")
    for track, language in zip(tracks.audio, languages, strict=True):
        track.language = language
    return tracks


UND_LANGUAGES = pytest.mark.parametrize(
    "languages", [("und", "und"), ("und-Latn", "und-Latn"), ("fr", "und")], ids=["every-und", "und-script", "mixed"]
)


@UND_LANGUAGES
def test_tracks_a_service_set_to_und_restore_with_no_parse_language(languages):
    tracks = und_tracks(languages)
    client = round_trip(tracks)
    assert {str(t.id): t.data["dash"]["representation"].get("id") for t in client} == {
        str(t.id): t.data["dash"]["representation"].get("id") for t in tracks
    }


@UND_LANGUAGES
def test_an_import_does_not_add_a_reparsed_copy_of_a_track_its_fragment_restores(tmp_path, languages):
    imported = export_and_import(tmp_path, und_tracks(languages))
    assert sorted(t.data["dash"]["representation_id"] for t in imported) == ["1", "2"]
