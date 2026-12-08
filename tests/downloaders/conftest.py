from collections.abc import Iterator

import pytest

from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper


@pytest.fixture(autouse=True)
def tell_each_reason() -> None:
    """Each test sees the log line of a reason the batch stays on the Python downloader, though the helper says it once."""
    helper.tell_python.cache_clear()


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The boltcutter binary that helper.binary() finds, with small ranged parts and one try per request."""
    monkeypatch.setattr(helper, "enabled", True)
    if helper.binary() is None:
        pytest.skip("no boltcutter binary of the job protocol")
    monkeypatch.setattr(helper.dl, "RANGE_PARALLEL_MIN_SIZE", 64 << 10)
    monkeypatch.setattr(helper.dl, "RANGE_PARALLEL_MIN_PART_SIZE", 32 << 10)
    monkeypatch.setattr(helper.dl, "RANGE_PARALLEL_PART_SIZE", 64 << 10)
    monkeypatch.setattr(helper.dl, "MAX_ATTEMPTS", 1)
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()
