"""``ffmpeg_decodes`` must pass good media and fail a wrong content key, judged by a real FFmpeg.

Each test builds its media from FFmpeg lavfi sources, so no media file is kept in the repo.
The encrypted cases use Shaka Packager to encrypt with a clear lead and mp4decrypt to
decrypt with a wrong key, which writes noise in place of the encrypted samples.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from unshackle.core import binaries
from unshackle.core.drm.verify import KidMap, kid_windows
from unshackle.core.utils.subprocess import ffmpeg_decodes

pytestmark = pytest.mark.skipif(binaries.FFMPEG is None, reason="requires ffmpeg")

KID = "00000000098ac6820000000000000000"
KEY = "13c795e9383efc0387c0bad6a10df73f"
WRONG_KEY = "00000000000000000000000000000000"
IV = "0123456789abcdef"  # the packager's random IV would change the wrong-key noise on each run
# 24 fps with a keyframe every 48 frames: one 2 s GOP for each 2 s fragment.
GOP_PARAMS = "keyint=48:min-keyint=48:scenecut=0"
GOP = ["-x264-params", GOP_PARAMS]


def ffmpeg(out: Path, source: str, *codec: str) -> Path:
    subprocess.run(
        [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source, *codec, str(out)],
        check=True,
    )
    return out


def video(out: Path, *x264: str, codec: str = "libx264", size: str = "320x180") -> Path:
    return ffmpeg(
        out,
        f"testsrc2=size={size}:rate=24:duration=12",
        "-c:v",
        codec,
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        *x264,
    )


def test_audio_only_passes_fallback(tmp_path: Path) -> None:
    # -skip_frame on a file with no video decoder makes FFmpeg refuse to open it.
    audio = ffmpeg(tmp_path / "a.m4a", "sine=f=440:duration=12", "-c:a", "aac")
    assert ffmpeg_decodes(audio)
    assert ffmpeg_decodes(audio, video=False)


# An HEVC keyframe decrypted with a wrong key can decode without an error, so the HEVC cases
# prove that the check decodes the frames after it too. HEVC noise trips fewer decoder checks
# in a small frame, and a 320x180 window often decodes clean, so the HEVC clips are 640x360.
# Each param is the x265 params to add, or None for H.264.
@pytest.fixture(
    scope="module",
    params=[None, "", ":open-gop=1"],
    ids=["h264", "hevc", "hevc-open-gop"],
)
def encrypted(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> tuple[KidMap, Path, Path]:
    """The KID map of a clip encrypted after a clear lead, with its right-key and wrong-key decrypts."""
    if not binaries.ShakaPackager or not binaries.Mp4decrypt:
        pytest.skip("requires shaka packager and mp4decrypt")
    tmp = tmp_path_factory.mktemp("wrong_key")
    if request.param is None:
        src = video(tmp / "src.mp4", *GOP)
    else:
        x265 = f"{GOP_PARAMS}:log-level=none{request.param}"
        src = video(tmp / "src.mp4", "-x265-params", x265, codec="libx265", size="640x360")
    enc = tmp / "enc.mp4"
    subprocess.run(
        [
            str(binaries.ShakaPackager),
            f"in={src},stream=video,output={enc}",
            "--enable_raw_key_encryption",
            "--keys",
            f"label=:key_id={KID}:key={KEY}",
            "--iv",
            IV,
            "--clear_lead",
            "4",
            "--fragment_duration",
            "2",
            "--segment_duration",
            "2",
        ],
        check=True,
        capture_output=True,
    )
    right, wrong = tmp / "right.mp4", tmp / "wrong.mp4"
    subprocess.run([str(binaries.Mp4decrypt), "--key", f"{KID}:{KEY}", str(enc), str(right)], check=True)
    subprocess.run([str(binaries.Mp4decrypt), "--key", f"{KID}:{WRONG_KEY}", str(enc), str(wrong)], check=True)
    kid_map = kid_windows(enc)
    assert kid_map and list(kid_map.windows) == [UUID(KID)]
    return kid_map, right, wrong


def windows_pass(kid_map: KidMap, path: Path) -> list[bool]:
    return [ffmpeg_decodes(path, start=s, seconds=e - s, video=kid_map.video) for s, e in kid_map.windows[UUID(KID)]]


def test_right_key_passes_every_window(encrypted: tuple[KidMap, Path, Path]) -> None:
    kid_map, right, _ = encrypted
    assert all(windows_pass(kid_map, right))


def test_wrong_key_fails_the_kid(encrypted: tuple[KidMap, Path, Path]) -> None:
    # One failed window flags the KID, so one clean window of noise does not hide a wrong key.
    kid_map, _, wrong = encrypted
    assert not all(windows_pass(kid_map, wrong))


def test_wrong_key_passes_the_clear_lead(encrypted: tuple[KidMap, Path, Path]) -> None:
    # The window ends where the encrypted fragment starts, and B-frames put that fragment's
    # keyframe first in decode order: the decoder must not get it.
    kid_map, _, wrong = encrypted
    lead = kid_map.windows[UUID(KID)][0][0]
    assert ffmpeg_decodes(wrong, start=0.0, seconds=lead, video=True)


def test_wrong_key_fails_fallback(encrypted: tuple[KidMap, Path, Path]) -> None:
    assert not ffmpeg_decodes(encrypted[2])


INTERRUPTED = """
import os, signal, sys
from pathlib import Path
from unshackle.core import binaries
from unshackle.core.utils.subprocess import ffmpeg_decodes
signal.signal(signal.SIGINT, lambda *_: None)
os.environ["RUN_GROUP"] = str(os.getpgrp())
binaries.FFMPEG = Path(sys.argv[1])
print(ffmpeg_decodes(Path(sys.argv[1]), start=float(sys.argv[2]) if sys.argv[2:] else None))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX process group")
@pytest.mark.parametrize("start", [(), ("0",)], ids=["whole-file", "window"])
def test_a_ctrl_c_during_the_check_is_no_wrong_key(tmp_path: Path, start: tuple[str, ...]) -> None:
    """The terminal sends Ctrl+C to the process group of the run, here from the stub that stands for FFmpeg."""
    stub = tmp_path / "ffmpeg"
    stub.write_text(
        '#!/bin/sh\ncase "$*" in *pipe:1*) exit 0;; esac\nkill -s INT -- "-$RUN_GROUP"\nsleep 0.2\nexit 0\n'
    )
    stub.chmod(0o755)
    run = subprocess.run(
        [sys.executable, "-c", INTERRUPTED, str(stub), *start],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    assert run.stdout.split() == ["True"], run.stderr
