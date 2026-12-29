"""The download entry point: every batch runs in boltcutter. The constants are the tuning it sends to boltcutter."""

import errno
import math
import os
import re
import sys
import threading
import time
from collections.abc import Collection, Generator, MutableMapping
from http.cookiejar import CookieJar
from pathlib import Path
from string import Formatter
from typing import Any

from requests import Session
from requests.adapters import HTTPAdapter
from rich import filesize

from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.utilities import get_debug_logger, get_extension
from unshackle.core.utils import run_proxy

MAX_ATTEMPTS = 5
RETRY_WAIT = 2
GAVE_UP_NOTE = "gave up after"
# a failure with no HTTP response (DNS, refused, unreachable) is the network, not the host: it
# fails in milliseconds, so MAX_ATTEMPTS would spend its whole backoff in about 30 seconds
OUTAGE_ATTEMPTS = 9
LOCAL_DISK_ERRNOS = (errno.ENOSPC, errno.EDQUOT, errno.EROFS)
# a cut that still delivered bytes is resumable and refreshes the attempt budget; bound it
# so a server that sends a little and closes, over and over, still terminates
MAX_RESUMES = 50
MIN_RESUME_PROGRESS = 1024 * 1024

# a host that cuts a body it already started (per-request time limit, per-flow throttle) will
# cut the next one at the same place. After such a cut each following request asks for a
# bounded sub-range instead of the whole remainder, halving it on every further cut until the
# requests fit under the limit: a sub-range that completes is a success, so it costs neither
# an attempt nor a backoff nap.
REQUEST_CHUNK_SIZE = 4 * 1024 * 1024
MIN_REQUEST_CHUNK = 256 * 1024
PROGRESS_WINDOW = 2

# read timeout bounds the gap between chunks so a quiet connection errors instead of hanging
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30

# boltcutter does not read this value, but the job protocol requires the field
PROBE_DRAIN_LIMIT = 4096

# re-request a tail segment stuck past max(HEDGE_FACTOR * median segment time, HEDGE_MIN_WAIT), or past
# max(HEDGE_FACTOR * median segment time, HEDGE_STALL_WAIT) when no byte of it arrived in HEDGE_STALL_WAIT
HEDGE_FACTOR = 3
HEDGE_MIN_WAIT = 5.0
HEDGE_STALL_WAIT = 1.0

# A small segment costs a round trip for few bytes. With the default worker count, each worker runs more requests at
# once while the finished segments are small: enough to keep FAN_BYTES in flight per worker, as a 1 MiB segment does.
# Over HTTP/2 they share the connection of the worker, at most FAN_MAX_H2 streams; over HTTP/1 each takes a connection,
# at most FAN_MAX_H1 per worker. A 429, a burst of failures, two in a row of one segment or a response that waits
# HEDGE_STALL_WAIT for its hooks end it for the batch. A batch with hooks and a timeout per request has none: the wait
# for the hooks counts into that timeout.
FAN_BYTES = 1024 * 1024
FAN_MAX_H2 = 16
FAN_MAX_H1 = 4
# The connections above the workers of each batch and of each file in ranged parts, from the fan-out and the adaptive
# count, come from one budget for the run: the ceiling minus the workers. The ceiling is max_adaptive_workers, else the
# given workers, else this.
WORKER_CEILING = 64
# A batch that merges as it downloads holds each finished segment in memory until the merge reaches it, up to this many
# bytes in each boltcutter process; a segment that does not fit waits in its segment file.
MERGE_MEMORY = 64 * 1024 * 1024

# a smaller file is the answer to the first request; the gain on a long round trip begins near 40 MiB, and with a
# limit per connection here
RANGE_PARALLEL_MIN_SIZE = 16 * 1024 * 1024
RANGE_PARALLEL_MIN_PART_SIZE = 4 * 1024 * 1024
# the workers take parts from a shared queue, so a slow connection holds one part of this size
RANGE_PARALLEL_PART_SIZE = 16 * 1024 * 1024
# DASH.index_groups takes no smaller file: its extra requests cost more than the decryption during the download gains
INDEX_GROUPS_MIN_SIZE = 64 * 1024 * 1024
# on Linux, from this many part runners the parts share one writer: a handle each is faster for fewer, slower for more
SHARED_WRITER_MIN_RUNNERS = 8

# Tail-end boost: when idle workers outnumber the segments not started, a running segment whose response shows it is
# big and takes ranges goes to intra-segment range parts on the idle workers, and its request stops early in the body,
# so throughput holds to the end instead of collapsing to (few)x(per-connection).
TAIL_BOOST_MAX_PER_CYCLE = 4  # cap on segments split per drain cycle
TAIL_BOOST_MIN_SEGMENT_SIZE = 8 * 1024 * 1024
TAIL_BOOST_PART_SIZE = 4 * 1024 * 1024


class TokenBucket:
    """Aggregate byte-rate limiter shared by every batch; boltcutter asks it for byte grants."""

    def __init__(self, rate: float) -> None:
        self.rate = rate
        self.capacity = rate
        self.tokens = 0.0
        self.ts = time.monotonic()
        self.lock = threading.Lock()

    def consume(self, n: int) -> None:
        # tokens may go negative; waiting for n > capacity would deadlock
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.ts) * self.rate)
            self.ts = now
            self.tokens -= n
            wait = -self.tokens / self.rate if self.tokens < 0 else 0.0
        if wait > 0:
            DOWNLOAD_CANCELLED.wait(wait)


speed_limiter: TokenBucket | None = None

SPEED_UNITS = {
    "": 1,
    "b": 1,
    "k": 1_000,
    "kb": 1_000,
    "m": 1_000_000,
    "mb": 1_000_000,
    "g": 1_000_000_000,
    "gb": 1_000_000_000,
}


def parse_speed_limit(value: str | int | float | None) -> float | None:
    """
    Parse a human-readable speed limit into bytes/sec, or None for unlimited.

    Accepts plain numbers (exact bytes/sec) or a decimal suffix with optional
    /s, case-insensitive: "500k", "5M", "10MB/s", "1.5G", 5000000. Suffixes
    match the displayed speeds (5M = 5.0 MB/s). Values are bytes, not bits.
    "", 0, "off", "none" and "unlimited" mean no limit.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if not 0 <= value <= sys.float_info.max:
            raise ValueError(f"Invalid speed limit {value!r}: must be a positive number of bytes/sec.")
        return float(value) or None
    text = value.strip().lower().removesuffix("/s")
    if text in ("", "0", "off", "none", "unlimited"):
        return None
    match = re.fullmatch(r"(\d*\.?\d+)\s*([kmg]b?|b)?", text)
    if not match:
        raise ValueError(f"Invalid speed limit {value!r}: expected 500k, 5M, 1.5G, bytes per second or 'off'")
    rate = float(match.group(1)) * SPEED_UNITS[match.group(2) or ""]
    if rate > sys.float_info.max:
        raise ValueError(f"Invalid speed limit {value!r}: too large")
    return rate


def format_speed(bytes_per_sec: float) -> str:
    """Format a byte rate in the same decimal units the progress bars show."""
    return f"{filesize.decimal(math.ceil(bytes_per_sec))}/s"


def set_speed_limit(bytes_per_sec: float | None) -> None:
    """Set (or clear) the download speed limit shared by all threads."""
    global speed_limiter
    speed_limiter = TokenBucket(bytes_per_sec) if bytes_per_sec else None


def rnet_read_timeout() -> float:
    """The stall timeout for a segment request on an RnetSession: ``network.read_timeout`` when configured, else READ_TIMEOUT.

    A per-request value overrides the wreq client's own, so this must give the configured one.
    """
    return config.network.get("read_timeout") or READ_TIMEOUT


# The adaptive count decides once per tick from the received bytes. It doubles from the start while a step gains
# ADAPTIVE_GAIN, then probes one step up or down after ADAPTIVE_WAIT seconds, twice as long after each probe that does
# not pay. ADAPTIVE_ERROR_BURST failures in one tick halve it down to the start; only a 429 goes below, to ADAPTIVE_MIN
# (a batch with again never does).
ADAPTIVE_TICK = 0.5
ADAPTIVE_MIN = 2
ADAPTIVE_ERROR_BURST = 3
ADAPTIVE_GAIN = 0.05
ADAPTIVE_WAIT = 8.0

worker_ceiling: int | None = None


def set_worker_ceiling(ceiling: int | None) -> None:
    """Set (or clear) the max_adaptive_workers of the run."""
    global worker_ceiling
    worker_ceiling = ceiling


def ceiling_of(workers: int, default_workers: bool) -> int:
    """The most connections of a batch of workers: max_adaptive_workers, else the given workers, else WORKER_CEILING."""
    return max(workers, worker_ceiling or (WORKER_CEILING if default_workers else workers))


def log_worker_target(old: int, new: int, speed: float, reason: str | None) -> None:
    """Write the adaptive_workers debug-log record of a worker target change."""
    debug_logger = get_debug_logger()
    if debug_logger:
        debug_logger.log(
            level="DEBUG",
            operation="adaptive_workers",
            message=f"worker target {old} -> {new}",
            context={"old": old, "new": new, "speed_bps": round(speed), "reason": reason},
        )


def log_ranged_failure(exc: BaseException, status: int | None) -> None:
    """Write the ranged_parallel_failed debug-log record; a permanent status raises, any other failure falls back."""
    debug_logger = get_debug_logger()
    if debug_logger:
        debug_logger.log(
            level="DEBUG",
            operation="ranged_parallel_failed",
            message=f"ranged download failed: {exc.__class__.__name__}",
            context={
                "error": exc.__class__.__name__,
                "status": status,
                "action": "raise" if status is not None else "sequential_fallback",
            },
        )


def log_batch_failure(err: BaseException, url_count: int, output_dir: Path) -> None:
    """Write the downloader_failed debug-log record of a segment batch."""
    debug_logger = get_debug_logger()
    if debug_logger:
        debug_logger.log(
            level="ERROR",
            operation="downloader_failed",
            message=f"Download failed: {err}",
            error=err,
            context={"url_count": url_count, "output_dir": str(output_dir)},
        )


def permanent_status(exc: BaseException) -> int | None:
    """HTTP status of ``exc`` when it is a client error that no retry can fix.

    408 and 429 do not count: they are transient, and a fan-out that trips a per-client rate
    limit can still succeed over one sequential connection.
    """
    from unshackle.core.session import failure_response

    status = getattr(failure_response(exc), "status_code", None)
    if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
        return status
    return None


def network_failure(exc: BaseException) -> bool:
    """Whether ``exc`` is a failed transfer, and not a full disk or an answer such as 403 or 404 (``permanent_status``)."""
    return isinstance(exc, OSError) and exc.errno not in LOCAL_DISK_ERRNOS and permanent_status(exc) is None


def retries_exhausted(exc: BaseException) -> bool:
    """Whether ``exc`` is the error of a request that spent every attempt."""
    return any(str(note).startswith(GAVE_UP_NOTE) for note in getattr(exc, "__notes__", ()))


def is_requests_session(session: Any) -> bool:
    """Whether the HTTP session is a standard requests.Session."""
    return isinstance(session, Session)


def is_rnet_session(session: Any) -> bool:
    """Whether the HTTP session is an RnetSession."""
    from unshackle.core.session import RnetSession

    return isinstance(session, RnetSession)


def is_content_encoded(value: str | None) -> bool:
    """Whether a Content-Encoding value names any coding other than absent or `identity`."""
    return any(coding.strip() not in ("", "identity") for coding in (value or "").lower().split(","))


def submission_window(target: int) -> int:
    """Requests to keep queued for ``target`` download workers: twice the target, so a worker that finishes a segment
    finds its next one staged."""
    return target * 2


def rebuildable_adapter(adapter: Any) -> bool:
    """Whether boltcutter sends a request as ``adapter`` would with no settings of its own.

    TimeoutHTTPAdapter counts: its one override is a default timeout, and every request of a batch has its own.
    """
    from unshackle.core.service import TimeoutHTTPAdapter

    return type(adapter) in (HTTPAdapter, TimeoutHTTPAdapter)


def plain_session(
    headers: MutableMapping[str, str | bytes] | None,
    cookies: MutableMapping[str, str] | CookieJar | None,
    proxy: str | None,
) -> Session:
    """The requests.Session that requests() downloads with when it gets no HTTP session."""
    session = Session()
    if headers:
        session.headers.update({k: v for k, v in headers.items() if k.lower() != "accept-encoding"})
    if cookies:
        session.cookies.update(cookies)
    if proxy:
        session.proxies.update({"all": proxy})
        run_proxy.pin(session)
    return session


def default_max_workers() -> int:
    """Return the per-track worker count to use when the caller gives none."""
    return min(16, (os.cpu_count() or 1) + 4)


def requests(
    urls: str | dict[str, Any] | list[str] | list[dict[str, Any]] | list[str | dict[str, Any]],
    output_dir: Path,
    filename: str,
    headers: MutableMapping[str, str | bytes] | None = None,
    cookies: MutableMapping[str, str] | CookieJar | None = None,
    proxy: str | None = None,
    max_workers: int | None = None,
    session: Any | None = None,
    adaptive: bool = False,
    skip: Collection[int] = frozenset(),
    merge: dict[str, Any] | None = None,
    again: bool = False,
) -> Generator[dict[str, Any], None, None]:
    """
    Download files through boltcutter.

    Supports both requests.Session and RnetSession. When you give a RnetSession
    (for example, from a service's get_session()), every segment download keeps the
    TLS fingerprint.

    A file already at its computed save path counts as finished from an earlier run. This function
    reports it as downloaded at its on-disk size without any request, so a second call resumes a
    batch from the segments the earlier run completed.

    Yields these download status updates while the segments download:

    - {total: 123} (there are 123 segments to download)
    - {total: None} (there are an unknown number of segments to download)
    - {advance: 1} (the downloader finished one segment)
    - {downloaded: "10.1 MB/s"} (currently downloading at a rate of 10.1 MB/s)
    - {file_downloaded: Path(...), written: 1024} (download finished, has the save path and size)

    The data is in the same format accepted by rich's progress.update() function.
    However, The `downloaded`, `file_downloaded` and `written` keys are custom and not
    natively accepted by rich progress bars.

    Parameters:
        urls: Web URL(s) to file(s) to download. You can use a dictionary with the key
            "url" for the URI, and "headers" or "proxies" for that URL.
        output_dir: The folder to save the file into. If the save path's directory does
            not exist then it will be made automatically.
        filename: The filename or filename template to use for each file. The variables
            you can use are `i` for the URL index and `ext` for the URL extension.
        headers: A mapping of HTTP Header Key/Values to use for all downloads.
        cookies: A mapping of Cookie Key/Values or a `CookieJar` to use for all downloads.
        proxy: An optional proxy URI to route connections through for all downloads.
        max_workers: The maximum amount of connections to use for downloads. Defaults to
            min(16, cpu_count + 4). A batch of small segments with the default may run more requests per worker
            (see FAN_BYTES); a given value is a hard cap on the requests at once, unless adaptive is on and
            max_adaptive_workers is higher.
        session: An optional requests.Session or RnetSession to use. When you give one,
            boltcutter sends each request as this HTTP session would. With None, it sends them as a
            new requests.Session with `headers`, `cookies` and `proxy` would.
        adaptive: Scale the connections of the batch, or of a single file in ranged parts, to the measured
            throughput and CDN errors, from max_workers up to the ceiling of ceiling_of().
        skip: The indices of the files an earlier step already holds in another form. This function makes
            no request for them and counts them as done in one {advance: n}, never as file_downloaded.
        merge: The merge job of boltcutter (see segment_pipeline.Engine.job): it merges the files into one output as
            they download and yields {merged: (cursor, length)} in place of file_downloaded.
        again: The caller can download the files in another way. A network failure then raises DownloadAgain and does not
            stop the other batches, and adaptive keeps at least max_workers connections.

    Raises helper.Uncopyable when the HTTP session has a setting that boltcutter cannot send.
    """
    if not urls:
        raise ValueError("urls must be provided and not empty")
    elif not isinstance(urls, (str, dict, list)):
        raise TypeError(f"Expected urls to be {str} or {dict} or a list of one of them, not {type(urls)}")

    if not output_dir:
        raise ValueError("output_dir must be provided")
    elif not isinstance(output_dir, Path):
        raise TypeError(f"Expected output_dir to be {Path}, not {type(output_dir)}")

    if not filename:
        raise ValueError("filename must be provided")
    elif not isinstance(filename, str):
        raise TypeError(f"Expected filename to be {str}, not {type(filename)}")

    if not isinstance(headers, (MutableMapping, type(None))):
        raise TypeError(f"Expected headers to be {MutableMapping}, not {type(headers)}")

    if not isinstance(cookies, (MutableMapping, CookieJar, type(None))):
        raise TypeError(f"Expected cookies to be {MutableMapping} or {CookieJar}, not {type(cookies)}")

    if not isinstance(proxy, (str, type(None))):
        raise TypeError(f"Expected proxy to be {str}, not {type(proxy)}")

    if not isinstance(max_workers, (int, type(None))):
        raise TypeError(f"Expected max_workers to be {int}, not {type(max_workers)}")

    debug_logger = get_debug_logger()

    if not isinstance(urls, list):
        urls = [urls]

    default_workers = not max_workers
    if not max_workers:
        max_workers = default_max_workers()

    from unshackle.core.downloaders import helper
    from unshackle.core.drm.verify import DownloadAgain

    # only resolve each URL's extension when the template actually references {ext};
    # DASH/ISM use "{i}.mp4" (no ext), so this skips a urlparse per segment for them
    needs_ext = any(name == "ext" for _, name, _, _ in Formatter().parse(filename))
    given = len(urls)
    kept = [(i, url) for i, url in enumerate(urls) if i not in skip]
    output_dir.mkdir(parents=True, exist_ok=True)
    if given > len(kept):
        yield dict(advance=given - len(kept))
        if not kept:
            return
    spec = helper.session_spec(session, headers, cookies, proxy, [url for _, url in kept])
    urls = [
        dict(save_path=save_path, **url) if isinstance(url, dict) else dict(url=url, save_path=save_path)
        for i, url in kept
        for save_path in [
            output_dir
            / filename.format(
                i=i,
                ext=(get_extension(url["url"] if isinstance(url, dict) else url) or "") if needs_ext else "",
            )
        ]
    ]

    if debug_logger:
        first_url = urls[0].get("url", "") if urls else ""
        url_display = first_url[:200] + "..." if len(first_url) > 200 else first_url
        debug_logger.log(
            level="DEBUG",
            operation="downloader_start",
            message="Starting download",
            context={
                "url_count": len(urls),
                "first_url": url_display,
                "output_dir": str(output_dir),
                "filename": filename,
                "max_workers": max_workers,
                "has_proxy": bool(proxy),
                "session_type": type(spec["session"]).__name__,
                "adaptive": adaptive,
            },
        )

    try:
        yield from helper.requests(
            urls, spec, max_workers, given > 1 or bool(merge), adaptive, default_workers, merge, again
        )
    except (DownloadCancelled, DownloadAgain, helper.MergeRefused):
        raise
    except Exception as failure:
        if given > 1:
            log_batch_failure(failure, len(urls), output_dir)
        raise

    if debug_logger:
        debug_logger.log(
            level="DEBUG",
            operation="downloader_complete",
            message="Download completed successfully",
            context={
                "url_count": len(urls),
                "output_dir": str(output_dir),
                "filename": filename,
            },
        )


__all__ = ("requests", "format_speed", "parse_speed_limit", "set_speed_limit", "set_worker_ceiling")
