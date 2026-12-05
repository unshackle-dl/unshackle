"""Unit tests for ContentKeyResolver.drm_lock, the per-key-set lock that makes tracks sharing KIDs
take turns so the second one reads the content keys out of the cache."""

from __future__ import annotations

from threading import Lock
from typing import Any
from uuid import UUID

import pytest

from unshackle.core.drm.key_resolution import ContentKeyResolver

pytestmark = pytest.mark.unit

KID_A = UUID("11111111111111111111111111111111")
KID_B = UUID("22222222222222222222222222222222")


class FakeDRM:
    def __init__(self, kids: list[Any] | None = None, content_id: str | None = None) -> None:
        self.kids = kids or []
        self.content_id = content_id


@pytest.fixture(autouse=True)
def clean_locks() -> Any:
    ContentKeyResolver.DRM_LOCKS.clear()
    yield
    ContentKeyResolver.DRM_LOCKS.clear()


def test_same_kid_set_shares_one_lock() -> None:
    lock = ContentKeyResolver.drm_lock(FakeDRM(kids=[KID_A, KID_B]))
    assert isinstance(lock, type(Lock()))
    assert ContentKeyResolver.drm_lock(FakeDRM(kids=[KID_A, KID_B])) is lock


def test_different_kids_get_different_locks() -> None:
    assert ContentKeyResolver.drm_lock(FakeDRM(kids=[KID_A])) is not ContentKeyResolver.drm_lock(FakeDRM(kids=[KID_B]))
    assert len(ContentKeyResolver.DRM_LOCKS) == 2


def test_no_kids_falls_back_to_content_id() -> None:
    lock = ContentKeyResolver.drm_lock(FakeDRM(content_id="EXAMPLE"))
    assert ContentKeyResolver.drm_lock(FakeDRM(content_id="EXAMPLE")) is lock
    assert ContentKeyResolver.drm_lock(FakeDRM(content_id="OTHER")) is not lock
    assert set(ContentKeyResolver.DRM_LOCKS) == {"EXAMPLE", "OTHER"}
