import stat
import sys
from pathlib import Path

import pytest

from unshackle.core.proxies import proxy


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_write_private_sets_owner_only_mode_on_new_and_existing_file(tmp_path):
    new = tmp_path / "new.json"
    existing = tmp_path / "existing.json"
    existing.write_text("old content that is longer", encoding="utf-8")
    existing.chmod(0o644)

    proxy.write_private(new, "{}")
    proxy.write_private(existing, "new")

    assert new.read_text(encoding="utf-8") == "{}"
    assert existing.read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(new.stat().st_mode) == 0o600
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600


def test_write_private_without_fchmod_writes_text(tmp_path, monkeypatch):
    monkeypatch.delattr(proxy.os, "fchmod", raising=False)
    path = tmp_path / "tokens.json"

    proxy.write_private(path, "{}")

    assert path.read_text(encoding="utf-8") == "{}"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_private_without_fchmod_ignores_a_failed_chmod(tmp_path, monkeypatch):
    def refuse(self, mode):
        raise OSError("chmod refused")

    monkeypatch.delattr(proxy.os, "fchmod", raising=False)
    monkeypatch.setattr(Path, "chmod", refuse)
    path = tmp_path / "tokens.json"

    proxy.write_private(path, "{}")

    assert path.read_text(encoding="utf-8") == "{}"
