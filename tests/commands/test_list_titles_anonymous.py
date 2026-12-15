"""dl --list-titles skips the login for a service that sets ANONYMOUS_LIST_TITLES."""

from pathlib import Path

import pytest

from tests.commands.test_dl_exit_code import run_dl
from unshackle.commands import dl as dl_module
from unshackle.core import services
from unshackle.core.remote_service import RemoteService

pytestmark = pytest.mark.usefixtures("example_service")

LOGIN = ["get_cookie_jar", "get_credentials", "authenticate"]


def test_a_remote_run_never_lists_titles_anonymously() -> None:
    assert getattr(RemoteService, "ANONYMOUS_LIST_TITLES", False) is False


@pytest.mark.parametrize(
    ("anonymous", "flag", "expected"),
    [(True, "--list-titles", []), (False, "--list-titles", LOGIN), (True, "--list", LOGIN)],
    ids=["anonymous list-titles", "list-titles", "anonymous list"],
)
def test_only_an_anonymous_title_listing_skips_the_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, anonymous: bool, flag: str, expected: list[str]
) -> None:
    calls: list[str] = []

    def record(name: str) -> object:
        return lambda *a, **k: calls.append(name)

    monkeypatch.setattr(services.ensure_loaded("EXAMPLE"), "ANONYMOUS_LIST_TITLES", anonymous, raising=False)
    monkeypatch.setattr(dl_module.login, "get_cookie_jar", record("get_cookie_jar"))
    monkeypatch.setattr(dl_module.login, "get_credentials", record("get_credentials"))
    result = run_dl(monkeypatch, tmp_path, None, flag, "--no-cache", authenticate=record("authenticate"))
    assert (result.exit_code, calls) == (0, expected), result.output
