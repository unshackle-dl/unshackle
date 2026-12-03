"""A held-key plugin DRM in an export: the import rebuilds it with the key the plugin lets an export carry."""

from __future__ import annotations

import json
from pathlib import Path

from tests.core.test_export import make_title, make_writer, written
from tests.core.test_import_track_keys import import_service
from unshackle.core.drm import CustomDRM

KEY = "00112233445566778899aabbccddeeff"


def test_an_imported_held_key_plugin_track_keeps_its_key(example_plugins: None, tmp_path: Path) -> None:
    title = make_title()
    writer = make_writer(tmp_path)
    writer.record(title, title.tracks.videos[0], CustomDRM("other", data={"key": KEY, "secret": "server only"}))
    export = written(writer)
    entry = json.loads(export.read_text(encoding="utf8"))["titles"][0]

    assert entry["x-unshackle"]["drm"] == [{"system": "other", "kids": [], "label": "OTHER", "data": {"key": KEY}}]
    assert entry.get("drm", []) == [] and "server only" not in json.dumps(entry)
    (drm,) = import_service(export).rebuild_drm({"id": "v1", "type": "Video"}, "movie-1") or []
    assert isinstance(drm, CustomDRM) and (drm.plugin_id, drm.data) == ("other", {"key": KEY})
