"""run_step with a feed: a pipe from one tool to the next that names the tool that failed and stops both."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from unshackle.core.utils.subprocess import run_step


def python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def alive(pid: int) -> bool:
    if sys.platform == "win32":
        tasks = ["tasklist", "/FI", f"PID eq {pid}", "/NH"]
        return (
            str(pid) in subprocess.run(tasks, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
        )
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_the_feed_reaches_the_step_whole_while_both_write_much_stderr(tmp_path: Path) -> None:
    out = tmp_path / "out.bin"
    feed = python("import sys\nsys.stderr.write('f' * 4_000_000)\nsys.stdout.buffer.write(b'x' * 20_000_000)")
    sink = python(
        f"import sys\nsys.stderr.write('s' * 4_000_000)\nopen({str(out)!r}, 'wb').write(sys.stdin.buffer.read())"
    )

    run_step(sink, feed=feed, output=out, timeout=60)

    assert out.stat().st_size == 20_000_000


def test_a_failed_feed_ends_the_error_with_its_name_and_text(tmp_path: Path) -> None:
    feed = python("import sys; sys.stderr.write('No such file'); sys.exit(1)")

    with pytest.raises(RuntimeError) as raised:
        run_step(python("import sys; sys.stdin.buffer.read(); sys.exit(2)"), feed=feed, label="step", timeout=60)

    assert str(raised.value) == f"step failed: \n{Path(sys.executable).name} failed: No such file"


@pytest.mark.parametrize(
    ("feed", "step"),
    [
        (None, "open('out.txt', 'w').write(open('in.txt').read())"),
        ("print(open('in.txt').read(), end='')", "import sys; open('out.txt', 'w').write(sys.stdin.read())"),
    ],
)
def test_the_step_and_its_feed_run_in_the_given_folder(tmp_path: Path, feed: str | None, step: str) -> None:
    (folder := tmp_path / "temp 100%").mkdir()
    (folder / "in.txt").write_text("in")

    run_step(python(step), feed=feed and python(feed), output=folder / "out.txt", cwd=folder)

    assert (folder / "out.txt").read_text() == "in"


ENDLESS = "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)"
ENDLESS_IN_OTHER_WORDS = (
    "import os, sys\ntry:\n    while True: sys.stdout.buffer.write(b'x' * 65536)\n"
    "except OSError:\n    sys.stderr.write('OSError: [Errno 22] Invalid argument')\n    sys.stderr.flush()\n    os._exit(1)"
)


@pytest.mark.parametrize("code", [ENDLESS, ENDLESS_IN_OTHER_WORDS], ids=["broken-pipe", "other-words"])
def test_a_step_that_stops_early_is_the_failure_and_not_the_feed_it_cut_off(code: str) -> None:
    feed = python(code)

    with pytest.raises(RuntimeError) as raised:
        run_step(python("import sys; sys.stderr.write('Invalid PPS index'); sys.exit(1)"), feed=feed, label="step")

    assert str(raised.value) == "step failed: Invalid PPS index"


def test_a_feed_that_fails_just_after_the_step_ends_still_adds_its_line(tmp_path: Path) -> None:
    done = tmp_path / "step-done"
    feed = python(
        f"import os, sys, time\nwhile not os.path.exists({str(done)!r}): time.sleep(0.01)\n"
        "sys.stderr.write('late fault'); sys.stderr.flush(); os._exit(1)"
    )
    step = python(f"import sys; open({str(done)!r}, 'w').close(); sys.exit(2)")

    with pytest.raises(RuntimeError) as raised:
        run_step(step, feed=feed, label="step", timeout=60)

    assert str(raised.value) == f"step failed: \n{Path(sys.executable).name} failed: late fault"


def test_an_interrupt_stops_the_feed_and_the_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pids = tmp_path / "pids"
    pids.mkdir()
    write_pid = f"import os, time; open(os.path.join({str(pids)!r}, str(os.getpid())), 'w').close(); time.sleep(60)"

    def interrupted(self: subprocess.Popen, *args: object, **kwargs: object) -> None:
        end = time.monotonic() + 30
        while len(list(pids.iterdir())) < 2 and time.monotonic() < end:
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_step(python(write_pid), feed=python(write_pid))
    monkeypatch.undo()

    assert [alive(int(pid.name)) for pid in pids.iterdir()] == [False, False]
