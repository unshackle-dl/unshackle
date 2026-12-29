from collections.abc import Callable
from typing import Any

import pytest
from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeRemainingColumn

from unshackle.core.console import GradientPulseBarColumn, ProgressRow, console, use_gradients
from unshackle.core.tracks import Subtitle, Tracks


class Label:
    """Counts its renders, and calls ``during`` in the middle of the next one."""

    def __init__(self) -> None:
        self.renders = 0
        self.during: Callable[[], None] | None = None

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        self.renders += 1
        yield "A label that wraps in a narrow console"
        if self.during:
            during, self.during = self.during, None
            during()


class Row:
    def __init__(self) -> None:
        self.now = 100.0
        self.console = Console(force_terminal=True, color_system="truecolor", width=80, legacy_windows=False)
        self.progress = Progress(
            SpinnerColumn(finished_text=""),
            GradientPulseBarColumn(),
            TimeRemainingColumn(compact=True, elapsed_when_finished=True),
            TextColumn("{task.fields[downloaded]}"),
            console=self.console,
            get_time=lambda: self.now,
        )
        self.task = self.progress.add_task("", downloaded="-")
        self.label = Label()
        self.row = ProgressRow(self.label, self.progress)

    def update(self, **kwargs: Any) -> None:
        self.progress.update(self.task, **kwargs)

    def draw(self) -> list[Any]:
        return self.console.render_lines(self.row, pad=False)

    def draw_in_full(self) -> list[Any]:
        return self.console.render_lines(Group(Label(), self.progress), pad=False)

    def text(self) -> str:
        return "\n".join("".join(segment.text for segment in line) for line in self.draw())


@pytest.fixture
def row() -> Row:
    with use_gradients({}):
        return Row()


def test_a_scrolling_bar_matches_the_full_render_as_the_clock_moves() -> None:
    with use_gradients({"motion": "scroll", "bar": ("#000000", "#ffffff")}):
        row = Row()
    row.update(advance=10)
    for _ in range(15):
        assert row.draw() == row.draw_in_full()
        row.now += 0.09


def test_a_finished_row_renders_once(row: Row) -> None:
    row.update(completed=100, downloaded="Downloaded")
    for _ in range(50):
        assert "Downloaded" in row.text()
        row.now += 0.1
    assert row.label.renders == 1


def test_a_waiting_row_keeps_its_spinner_and_renders_once_per_spinner_frame(row: Row) -> None:
    drawn = set()
    for _ in range(100):
        assert row.draw() == row.draw_in_full()
        drawn.add(row.text())
        row.now += 0.08
    assert len(drawn) == 10
    assert row.label.renders <= 10


def test_every_state_and_width_matches_the_full_render(row: Row) -> None:
    steps: list[Callable[[], None]] = [
        lambda: None,
        lambda: row.update(advance=10),
        lambda: row.update(total=50),
        lambda: row.progress.reset(row.task, start=False),
        lambda: row.update(advance=1, downloaded="1.0 MB/s"),
        lambda: row.progress.start_task(row.task),
        lambda: row.update(total=60, completed=0),
        *[lambda: row.update(advance=5, downloaded="2.0 MB/s")] * 6,
        lambda: row.update(completed=0),
        *[lambda: row.update(advance=5, downloaded="2.0 MB/s")] * 6,
        lambda: row.update(downloaded="[red]FAILED"),
        lambda: row.update(completed=60, downloaded="Downloaded"),
        lambda: row.update(total=7, completed=0, downloaded="Merging"),
        lambda: row.update(completed=7, downloaded="[red]Decrypted"),
        lambda: row.update(downloaded="Decrypted"),
        lambda: row.update(total=90),
        lambda: row.update(total=0, completed=0),
    ]
    for step in steps:
        step()
        for width in (80, 30, 120, 80):
            row.console.width = width
            for _ in range(15):
                assert row.draw() == row.draw_in_full()
                row.now += 0.09


def test_an_update_during_a_render_is_not_kept_as_the_old_state(row: Row) -> None:
    row.update(completed=100, downloaded="Downloaded")
    row.label.during = lambda: row.update(downloaded="Decrypting")
    assert "Decrypting" in row.text()
    row.update(downloaded="Downloaded")
    assert "Decrypting" not in row.text()


def test_the_track_tree_renders_a_finished_track_once(monkeypatch: pytest.MonkeyPatch) -> None:
    tracks = Tracks(
        [
            Subtitle(url="https://example.test/s", language="en", id_=f"s{i}", codec=Subtitle.Codec.WebVTT)
            for i in range(3)
        ]
    )
    tree, callables = tracks.tree(add_progress=True)
    renders: list[Progress] = []
    make_tasks_table = Progress.make_tasks_table
    monkeypatch.setattr(
        Progress, "make_tasks_table", lambda self, tasks: renders.append(self) or make_tasks_table(self, tasks)
    )
    for update in callables:
        update(downloaded="Downloaded")
    for _ in range(5):
        console.render_lines(tree)
    assert len(renders) == 3
