from collections.abc import Iterator

import pytest

from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The boltcutter binary that helper.binary() finds, with small ranged parts and one try per request.

    A missing binary, or one of another job protocol, fails the test with the one line of helper.binary().
    """
    helper.binary()
    monkeypatch.setattr(helper.dl, "RANGE_PARALLEL_MIN_SIZE", 64 << 10)
    monkeypatch.setattr(helper.dl, "RANGE_PARALLEL_MIN_PART_SIZE", 32 << 10)
    monkeypatch.setattr(helper.dl, "RANGE_PARALLEL_PART_SIZE", 64 << 10)
    monkeypatch.setattr(helper.dl, "MAX_ATTEMPTS", 1)
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()
