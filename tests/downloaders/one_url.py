"""One URL through requests(), for the tests that drove the deleted download() of one file."""

import importlib
from pathlib import Path
from typing import Any

dl = importlib.import_module("unshackle.core.downloaders.requests")


def download(url: str, save_path: Path, session: Any = None, headers: dict[str, str] | None = None) -> Any:
    """Download url to save_path through boltcutter with one worker: one sequential request and its retries."""
    item = {"url": url, "headers": headers} if headers else url
    name = save_path.name.replace("{", "{{").replace("}", "}}")
    yield from dl.requests(item, save_path.parent, name, session=session, max_workers=1)
