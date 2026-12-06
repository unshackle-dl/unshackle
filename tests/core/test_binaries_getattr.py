import pytest

from unshackle.core import binaries


@pytest.fixture
def find_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Record each find() call of the module __getattr__ and resolve nothing."""
    calls: list[tuple[str, ...]] = []

    def fake_find(*names: str, search_dirs: object = None) -> None:
        calls.append(names)

    monkeypatch.setattr(binaries, "find", fake_find)
    return calls


def test_dunder_lookup_raises_without_find(find_calls: list[tuple[str, ...]]) -> None:
    assert not hasattr(binaries, "__path__")
    with pytest.raises(AttributeError):
        binaries.__getattr__("__wrapped__")
    assert find_calls == []


def test_from_import_finds_only_the_registered_name(
    find_calls: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(vars(binaries), "FFMPEG", None)
    monkeypatch.delitem(vars(binaries), "FFMPEG")

    from unshackle.core.binaries import FFMPEG

    assert FFMPEG is None
    assert find_calls == [("ffmpeg",)]


def test_registered_dunder_name_still_resolves(
    find_calls: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(vars(binaries)["__binaries"], "__Example", ("exampletool",))
    monkeypatch.setitem(vars(binaries), "__Example", None)
    monkeypatch.delitem(vars(binaries), "__Example")

    assert getattr(binaries, "__Example") is None
    assert find_calls == [("exampletool",)]


@pytest.mark.parametrize(
    ("name", "candidates"),
    [("exampletool", ("exampletool",)), ("ExampleTool", ("ExampleTool", "exampletool"))],
)
def test_unregistered_name_candidates(
    find_calls: list[tuple[str, ...]], name: str, candidates: tuple[str, ...]
) -> None:
    with pytest.raises(AttributeError):
        getattr(binaries, name)
    assert find_calls == [candidates]
