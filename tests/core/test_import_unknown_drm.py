"""An import stops on a DRM system it does not know, and never turns it into a Widevine stub."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click
import pytest

from tests.core.test_import_bridged import export_bridged
from tests.core.test_import_track_keys import import_service, keys_by_track, write_export
from unshackle.core.remote_protocol import APIErrorCode


def rewrite(export: Path, change: Any) -> None:
    doc = json.loads(export.read_text(encoding="utf8"))
    change(doc["titles"][0])
    export.write_text(json.dumps(doc), encoding="utf8")


def own_system(entry: dict[str, Any]) -> None:
    for d in entry["x-unshackle"]["drm"]:
        d["system"] = "FutureDRM"


def shared_system(entry: dict[str, Any]) -> None:
    del entry["x-unshackle"]["drm"]
    entry["drm"] = [*entry["drm"], {"system": "futuredrm"}]


@pytest.mark.parametrize("row_kids", [True, False], ids=["row-kids", "stub-fallback"])
@pytest.mark.parametrize(
    ("change", "system"), [(own_system, "FutureDRM"), (shared_system, "futuredrm")], ids=["own", "shared"]
)
def test_an_unknown_export_system_stops_the_track(tmp_path: Path, row_kids: bool, change: Any, system: str) -> None:
    export, video_id = export_bridged(tmp_path, row_kids=row_kids)
    rewrite(export, change)
    svc = import_service(export)

    with pytest.raises(click.ClickException, match=rf"^Unknown DRM system '{system}' in the export$") as e:
        svc.rebuild_drm({"id": video_id, "type": "Video"}, "movie-1")

    assert e.value.error_code is APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("change", "system"), [(own_system, "FutureDRM"), (shared_system, "futuredrm")], ids=["own", "shared"]
)
def test_an_unknown_export_system_stops_a_reparsed_dash_title(tmp_path: Path, change: Any, system: str) -> None:
    export = write_export(tmp_path)
    rewrite(export, change)
    svc = import_service(export)

    with pytest.raises(click.ClickException, match=rf"^Unknown DRM system '{system}' in the export$"):
        keys_by_track(svc)


def test_a_shared_hls_aes_entry_still_imports(tmp_path: Path) -> None:
    export, video_id = export_bridged(tmp_path)

    def hls_aes(entry: dict[str, Any]) -> None:
        entry["drm"] = [*entry["drm"], {"system": "aes-128"}]
        del entry["x-unshackle"]["drm"]

    rewrite(export, hls_aes)

    assert import_service(export).rebuild_drm({"id": video_id, "type": "Video"}, "movie-1")
