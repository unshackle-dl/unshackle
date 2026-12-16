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


def test_a_step_that_stops_early_is_the_failure_and_not_the_feed_it_cut_off() -> None:
    feed = python("import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)")

    with pytest.raises(RuntimeError) as raised:
        run_step(python("import sys; sys.stderr.write('Invalid PPS index'); sys.exit(1)"), feed=feed, label="step")

    assert str(raised.value) == "step failed: Invalid PPS index"


def test_an_interrupt_stops_the_feed_and_the_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pids = tmp_path / "pids"
    write_pid = f"import os, time; open({str(pids)!r}, 'a').write(f'{{os.getpid()}}\\n'); time.sleep(60)"

    def interrupted(self: subprocess.Popen, *args: object, **kwargs: object) -> None:
        end = time.monotonic() + 30
        while (len(pids.read_text().split()) if pids.exists() else 0) < 2 and time.monotonic() < end:
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_step(python(write_pid), feed=python(write_pid))
    monkeypatch.undo()

    assert [alive(int(pid)) for pid in pids.read_text().split()] == [False, False]
