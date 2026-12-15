#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""
Build utilities for Pipecat Cloud CLI.

Provides functions for creating deterministic build contexts, uploading to S3,
and polling build status.
"""

import asyncio
import email.utils
import fnmatch
import gzip
import hashlib
import io
import math
import os
import random
import re
import socket
import struct
import sys
import tarfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiohttp
from aiohttp.abc import AbstractStreamWriter
from loguru import logger

from pipecatcloud._utils.log_utils import describe_exception

# Default patterns to exclude from build context
DEFAULT_EXCLUSIONS: set[str] = {
    # Version control
    ".git",
    ".gitignore",
    ".gitattributes",
    # Environment and secrets
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    # Python artifacts
    "__pycache__",
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.so",
    ".Python",
    # Virtual environments
    ".venv",
    "venv",
    "ENV",
    "env",
    # Testing
    ".pytest_cache",
    ".coverage",
    "htmlcov",
    ".tox",
    ".nox",
    # Type checking / Linting
    ".mypy_cache",
    ".ruff_cache",
    # IDE
    ".vscode",
    ".idea",
    "*.swp",
    "*.swo",
    # Build artifacts
    "dist",
    "build",
    "*.egg-info",
    "*.egg",
    ".eggs",
    # Node (if present)
    "node_modules",
    # CI/CD
    ".github",
    # AI tools
    ".claude",
    ".codex",
    ".cursor",
    # Pipecat config
    "pcc-deploy.toml",
    # Jupyter
    ".ipynb_checkpoints",
    # Caches
    ".cache",
    # Misc
    ".DS_Store",
    "Thumbs.db",
    "*.log",
}


@dataclass
class BuildContext:
    """Represents a packaged build context."""

    tarball: bytes
    context_hash: str
    file_count: int
    total_size: int


class BuildStatus:
    """Build status constants."""

    PENDING = "pending"
    BUILDING = "building"
    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"

    TERMINAL_STATUSES = {SUCCESS, FAILED, TIMEOUT}

    @classmethod
    def is_terminal(cls, status: str) -> bool:
        return status in cls.TERMINAL_STATUSES


def _should_exclude(path: Path, exclusions: set[str], base_path: Path) -> bool:
    """
    Check if a path should be excluded from the build context.

    Args:
        path: Path to check
        exclusions: Set of exclusion patterns
        base_path: Base directory for relative path calculation

    Returns:
        True if path should be excluded
    """
    rel_path = path.relative_to(base_path)
    path_parts = rel_path.parts

    for pattern in exclusions:
        # Check each part of the path against the pattern
        for part in path_parts:
            if fnmatch.fnmatch(part, pattern):
                return True
        # Check full relative path
        if fnmatch.fnmatch(str(rel_path), pattern):
            return True

    return False


def _normalize_pattern(pattern: str) -> str:
    """Normalize a single ``.dockerignore`` pattern for ``fnmatch`` matching.

    The matcher in ``_should_exclude`` walks the tree and compares each
    path component against every pattern with ``fnmatch.fnmatch``, which
    treats the pattern as literal text. ``.dockerignore`` (and the
    companion ``.gitignore`` grammar users pattern after) allows a few
    pieces of sugar that ``fnmatch`` does not understand: a trailing
    slash meaning "directory only", and a leading ``./`` anchoring to
    the context root. Both forms are common in the wild and routinely
    silently match nothing under a raw ``fnmatch`` implementation, so
    we strip them here to make the pattern intent actually take effect.
    """
    normalized = pattern.strip()
    if normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.rstrip("/")
    return normalized


def load_dockerignore(context_dir: Path) -> set[str] | None:
    """
    Load patterns from .dockerignore file if it exists.

    Args:
        context_dir: Directory containing .dockerignore

    Returns:
        Set of patterns or None if file doesn't exist
    """
    dockerignore_path = context_dir / ".dockerignore"
    if not dockerignore_path.exists():
        return None

    patterns = set()
    try:
        # errors="replace": a byte that isn't UTF-8 (say, a cp1252 comment) costs
        # only the line it's on, not every pattern in the file.
        with open(dockerignore_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                # Skip comments and empty lines
                if not stripped or stripped.startswith("#"):
                    continue
                normalized = _normalize_pattern(stripped)
                if normalized:
                    patterns.add(normalized)
    except Exception as e:
        logger.warning(f"Failed to read .dockerignore: {describe_exception(e)}")
        return None

    return patterns


def get_exclusions(context_dir: Path, extra_patterns: list[str] | None = None) -> set[str]:
    """
    Get the set of exclusion patterns to use.

    Priority:
    1. .dockerignore (if exists, takes precedence)
    2. Default exclusions + extra patterns

    Args:
        context_dir: Build context directory
        extra_patterns: Additional patterns from config

    Returns:
        Set of exclusion patterns
    """
    dockerignore = load_dockerignore(context_dir)
    if dockerignore is not None:
        # .dockerignore takes precedence
        return dockerignore

    # Use defaults + extras
    exclusions = DEFAULT_EXCLUSIONS.copy()
    if extra_patterns:
        for extra in extra_patterns:
            normalized = _normalize_pattern(extra)
            if normalized:
                exclusions.add(normalized)
    return exclusions


def create_deterministic_tarball(
    context_dir: str,
    exclusions: set[str],
    dockerfile_path: str = "Dockerfile",
) -> BuildContext:
    """
    Create a deterministic tarball from the build context directory.

    Determinism is achieved by:
    - Sorting files alphabetically
    - Setting mtime to Unix epoch (0)
    - Normalizing permissions (uid=0, gid=0)
    - Using gzip with mtime=0

    Args:
        context_dir: Directory containing build context
        exclusions: Set of patterns to exclude
        dockerfile_path: Path to Dockerfile (verified to exist)

    Returns:
        BuildContext with tarball bytes and metadata

    Raises:
        FileNotFoundError: If context_dir or Dockerfile doesn't exist
        ValueError: If context is too large (>500MB)
    """
    base_path = Path(context_dir).resolve()

    if not base_path.exists():
        raise FileNotFoundError(f"Context directory not found: {context_dir}")

    dockerfile_full = base_path / dockerfile_path
    if not dockerfile_full.exists():
        raise FileNotFoundError(f"Dockerfile not found: {dockerfile_full}")

    # Collect all files, sorted alphabetically
    files_to_add: list[tuple[Path, str]] = []

    for root, dirs, files in os.walk(base_path):
        root_path = Path(root)

        # Filter directories in-place to prevent descending into excluded dirs
        dirs[:] = [
            d for d in sorted(dirs) if not _should_exclude(root_path / d, exclusions, base_path)
        ]

        for filename in sorted(files):
            file_path = root_path / filename
            if not _should_exclude(file_path, exclusions, base_path):
                rel_path = file_path.relative_to(base_path)
                # Tar member names always use "/". TarInfo is built by hand below, so
                # tarfile never converts os.sep for us: str() would give "src\bot.py"
                # on Windows, which the Linux builder reads as one file at the root.
                files_to_add.append((file_path, rel_path.as_posix()))

    # Sort by relative path for determinism
    files_to_add.sort(key=lambda x: x[1])

    # Create tarball in memory
    tar_buffer = io.BytesIO()
    total_size = 0

    with tarfile.open(fileobj=tar_buffer, mode="w") as tar:
        for file_path, arc_name in files_to_add:
            # Create TarInfo with normalized attributes
            info = tarfile.TarInfo(name=arc_name)
            info.size = file_path.stat().st_size
            info.mtime = 0  # Unix epoch for determinism
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            # Normalize permissions: 0o644 for files, 0o755 for executables.
            # Windows has no executable bit and X_OK holds for every file, so a
            # Windows context packs everything as 0o755. `docker build` from
            # Windows does the same, and it keeps entrypoint scripts runnable.
            # So a Windows context and a Linux one hash differently and don't
            # share cached builds. Most Windows checkouts already differ by line
            # endings (git's core.autocrlf), so 0o644 would rarely buy a hit.
            if os.access(file_path, os.X_OK):
                info.mode = 0o755
            else:
                info.mode = 0o644

            with open(file_path, "rb") as f:
                tar.addfile(info, f)

            total_size += info.size

    # Check size limit (500MB)
    MAX_CONTEXT_SIZE = 500 * 1024 * 1024
    if total_size > MAX_CONTEXT_SIZE:
        raise ValueError(
            f"Build context too large: {total_size / (1024 * 1024):.1f}MB "
            f"(max {MAX_CONTEXT_SIZE / (1024 * 1024):.0f}MB)"
        )

    # Compress with gzip (mtime=0 for determinism)
    tar_bytes = tar_buffer.getvalue()
    gzip_buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=gzip_buffer, mode="wb", mtime=0) as gz:
        gz.write(tar_bytes)

    tarball = gzip_buffer.getvalue()

    # Compute MD5 hash (first 16 hex chars to match server-side)
    context_hash = hashlib.md5(tarball).hexdigest()[:16]

    logger.debug(
        f"Created tarball: {len(files_to_add)} files, "
        f"{len(tarball)} bytes compressed, hash={context_hash}"
    )

    return BuildContext(
        tarball=tarball,
        context_hash=context_hash,
        file_count=len(files_to_add),
        total_size=total_size,
    )


# ----- Upload
#
# The build context goes up as one presigned S3 POST. S3 needs the body's size up
# front (Content-Length) and refuses a chunked body (411 MissingContentLength), so
# it is sent whole.
#
# A transfer that has stopped is told from a slow one by progress, not by its
# length, so a large upload on a slow link has no time limit (but see the known
# limit below). An attempt fails when
# `stall_timeout` passes without progress: a minute, the socket timeout the AWS
# SDKs use (botocore's default `read_timeout`). Progress is seen as the body is
# handed to the operating system, in steps of up to about 256 KiB (see
# _SlicedPayload), so a link has to carry about 4 KiB/s to keep going.
#
# Once the last byte has been handed over, part of the body can still be in the
# kernel's send buffer, going out at the link's speed. Where the kernel says how
# much it still holds (Linux and macOS, see `_unsent_bytes`), that count changing
# is progress under the same rule, and the answer gets `response_timeout` from
# when it reaches zero. Elsewhere the answer gets `response_timeout` plus an
# estimate of that drain capped at `stall_timeout` (see `answer_wait`): two
# minutes at most.
#
# Known limit: local software that takes in the whole body before passing it on
# (an antivirus that inspects TLS, a local proxy) makes the hand-over immediate
# and empties the kernel's queue early, so the answer's clock starts while that
# software is still sending. Behind a slow uplink, such an upload can time out
# waiting for the answer.
#
# An attempt that fails for a reason that can pass (no connection, a stall, a
# connection that drops, a 5xx, one of RETRYABLE_UPLOAD_CODES, or an upload URL
# request that got no answer, a 5xx or a 429) is repeated, up to UPLOAD_ATTEMPTS
# in all, after a backoff with full jitter. Every attempt uses a fresh upload URL:
# the URL is signed with temporary credentials that can expire before the URL's
# own expiry. An object left by an abandoned attempt is removed by the bucket's
# lifecycle rule.

UPLOAD_ATTEMPTS = 3
UPLOAD_BACKOFF_BASE = 1.0
UPLOAD_BACKOFF_CAP = 10.0
# How much of the body each write hands to the connection. See _SlicedPayload.
UPLOAD_SLICE_SIZE = 64 * 1024

# S3 error codes worth another attempt. ExpiredToken is a URL whose temporary
# credentials ran out, which a fresh URL fixes. Any other 4xx is not repeated:
# AccessDenied, EntityTooLarge and failed policy conditions fail the same way again.
RETRYABLE_UPLOAD_CODES = frozenset(
    {"ExpiredToken", "InternalError", "RequestTimeout", "ServiceUnavailable", "SlowDown"}
)

# The most asyncio can still hold once the last slice is handed over. Over TLS,
# with its buffer lowered to a slice (see _SlicedPayload), the TLS layer holds up
# to two slices before it pauses the writer, and hands them to the socket's
# transport when that drains below its 16 KiB low-water mark: under 300 KiB in all
# (0.12 MiB measured). With the default 512 KiB buffer it would be about 1.16 MiB.
_ASYNCIO_QUEUE_BOUND = 384 * 1024
# The kernel send buffer assumed when the socket can't be asked: the default
# ceiling of the buffer's automatic sizing on Linux and macOS.
_DEFAULT_SEND_BUFFER = 4 * 1024 * 1024
# macOS's SO_NWRITE from <sys/socket.h>, which Python does not define.
_SO_NWRITE = 0x1024

_UPLOAD_OK = (200, 201, 204)


@dataclass(frozen=True)
class UploadLimits:
    """How long an upload attempt may go without progress. See the notes above."""

    # No progress for this long fails the attempt.
    stall_timeout: float = 60.0
    # The server's time to answer once the body has gone out.
    response_timeout: float = 60.0
    # Opening a connection: aiohttp's own default.
    connect_timeout: float = 30.0
    # The link speed assumed, in bytes per second, when the kernel can't say what
    # it still holds and the upload was too short to measure: 128 kbit/s.
    min_drain_rate: float = 16 * 1024
    # How often progress is checked.
    poll_interval: float = 1.0


DEFAULT_UPLOAD_LIMITS = UploadLimits()


@dataclass(frozen=True)
class UploadTarget:
    """Where one attempt sends the build context: a presigned URL, its form
    fields, and the id the build is then created from."""

    url: str
    fields: dict
    upload_id: str


class UploadTimedOut(Exception):
    """An attempt that stopped making progress for `seconds`: while connecting
    (`waiting_for="connect"`), while the body went out (`"send"`), or waiting for
    the answer once it had (`"answer"`)."""

    def __init__(self, waiting_for: str, seconds: float):
        super().__init__()
        self.waiting_for = waiting_for
        self.seconds = seconds


@dataclass(frozen=True)
class UploadFailure:
    """Why one upload attempt failed. It holds an HTTP status, an S3 error code,
    an exception, where the attempt had got to and how much of the body was sent,
    never a body, a header or a presigned field, and `describe_upload_failure`
    says it without the exception's text.

    `url_request` marks a failed request for the upload URL, whose `status` is
    the API's (None when it got no answer). `retry_after` is how long the API
    asked to wait before the next one. `phase` is "connecting", "sending" or
    "waiting" (for the answer), for a failure that is an exception."""

    retryable: bool
    elapsed: float
    status: int | None = None
    code: str | None = None
    error: BaseException | None = None
    url_request: bool = False
    retry_after: float | None = None
    phase: str | None = None
    sent: int | None = None
    size: int | None = None


@dataclass(frozen=True)
class UploadResult:
    """The outcome of `upload_build_context`. `upload_id` is set when an attempt
    succeeded. Otherwise `failure` is the last attempt's, or None when the
    caller's `get_target` stopped the upload (having said why)."""

    upload_id: str | None
    failure: UploadFailure | None
    attempts: int


def describe_upload_failure(failure: UploadFailure) -> str:
    """Why an upload attempt failed, without anything the request or its answer carried."""
    if failure.url_request:
        if failure.status is not None:
            return f"upload URL request failed (HTTP {failure.status})"
        return "upload URL request got no answer"
    if failure.status is not None:
        return f"HTTP {failure.status}{f' ({failure.code})' if failure.code else ''}"
    error = failure.error
    if isinstance(error, UploadTimedOut):
        if error.waiting_for == "connect":
            return f"no connection after {error.seconds:.0f}s"
        if error.waiting_for == "send":
            return f"no data sent for {error.seconds:.0f}s"
        return f"no response for {error.seconds:.0f}s"
    text = describe_exception(error) if error is not None else "unknown error"
    if failure.phase == "connecting":
        return f"{text} while connecting"
    if failure.phase == "sending" and failure.sent is not None and failure.size:
        return (
            f"{text} while sending "
            f"({format_size(failure.sent)} of {format_size(failure.size)} sent)"
        )
    if failure.phase == "waiting":
        return f"{text} while waiting for the response"
    return text


def answer_wait(limits: UploadLimits, size: int, send_buffer: int, sending_time: float) -> float:
    """How long to wait for the answer once all `size` bytes of the body have been
    handed to the connection, `sending_time` seconds into the attempt, with a
    kernel send buffer of `send_buffer` bytes. For when the kernel can't say how
    much of the body it still holds.

    At most `queued` bytes of the body are still on this machine, and at most
    that many can have gone straight into the buffers when the upload began. The
    rest went out over the link during `sending_time`, so (size - queued) /
    sending_time is no more than the link's speed, and the queued tail needs no
    longer than queued / that to go out. The far end's buffers can take in an
    early burst too, which flatters that measure when the far end rather than the
    link sets the pace, so the tail gets twice that. The measure is used only
    when it covers at least as much of the body as the tail, which keeps the
    tail's time within twice the sending time; otherwise `min_drain_rate` stands
    in. Either way the tail gets at most `stall_timeout`.
    """
    queued = min(size, send_buffer + _ASYNCIO_QUEUE_BOUND)
    measured = size - queued
    if measured >= queued and measured > 0 and sending_time > 0:
        drain = 2 * queued * sending_time / measured
    else:
        drain = queued / limits.min_drain_rate
    return limits.response_timeout + min(drain, limits.stall_timeout)


def _socket_of(writer: AbstractStreamWriter | None):
    """The socket under the connection `writer` writes to, or None."""
    transport = writer.transport if writer is not None else None
    return transport.get_extra_info("socket") if transport is not None else None


def _send_buffer_size(sock) -> int:
    """The kernel send buffer of `sock`, in bytes."""
    if sock is not None:
        try:
            return sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        except OSError:
            pass
    return _DEFAULT_SEND_BUFFER


def _unsent_bytes(sock) -> int | None:
    """The bytes the kernel still holds for `sock` until the far end acknowledges
    them, or None where that can't be read: TIOCOUTQ on Linux (unsent and
    unacknowledged), SO_NWRITE on macOS (the send buffer's contents). Windows has
    no way to ask from Python."""
    if sock is None:
        return None
    try:
        if sys.platform == "linux":
            import fcntl
            import termios

            answer = fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0\0\0\0")
            return struct.unpack("i", answer)[0]
        if sys.platform == "darwin":
            return sock.getsockopt(socket.SOL_SOCKET, _SO_NWRITE)
    except (OSError, ValueError):
        pass
    return None


class _SlicedPayload(aiohttp.Payload):
    """The tarball, handed to the connection a slice at a time, with little
    buffered on the way.

    aiohttp writes a bytes payload in one call. Over TLS, asyncio then encrypts
    all of it at once and queues it on the socket, so the request counts as sent
    straight away: flow control never holds the writer back and upload progress
    reads 100% while nothing has left. Written in slices, each write waits for
    the network.

    The TLS layer also keeps a buffer of its own, 512 KiB by default, and hands
    all of it to the socket in one go, so progress moves in steps of that size:
    on a link under about 8 KiB/s a step takes longer than the stall timeout.
    Lowered to a slice, progress moves in steps of about 256 KiB (at 32 KiB/s,
    262 KB steps 8 s apart, against 590 KB steps 15 s apart). Throughput on a
    fast link is no lower (loopback TLS: about 940 MiB/s, against 820 MiB/s).
    The size is known up front, so the request keeps its Content-Length.
    """

    _autoclose = True  # bytes in memory, nothing to close

    def __init__(self, value: bytes, **kwargs):
        super().__init__(value, **kwargs)
        self._bytes = value
        self._size = len(value)
        # The writer the body went to, to ask its connection about its buffers.
        self.writer: AbstractStreamWriter | None = None
        # Bytes the writer has taken, all but the last slice or so on their way.
        self.handed_over = 0

    def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._bytes.decode(encoding, errors)

    async def as_bytes(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
        return self._bytes

    async def write(self, writer: AbstractStreamWriter) -> None:
        await self.write_with_length(writer, None)

    async def write_with_length(
        self, writer: AbstractStreamWriter, content_length: int | None
    ) -> None:
        self.writer = writer
        if writer.transport is not None:
            writer.transport.set_write_buffer_limits(high=UPLOAD_SLICE_SIZE)
        view = memoryview(self._bytes)
        if content_length is not None:
            view = view[:content_length]
        for start in range(0, len(view), UPLOAD_SLICE_SIZE):
            await writer.write(view[start : start + UPLOAD_SLICE_SIZE])
            self.handed_over = min(start + UPLOAD_SLICE_SIZE, len(view))


class _Refused(Exception):
    """S3 answered, and not with success."""

    def __init__(self, status: int, code: str | None):
        super().__init__()
        self.status = status
        self.code = code


@dataclass
class _Answer:
    """The status of storage's answer, once it has arrived."""

    status: int | None = None


async def _post(
    session: aiohttp.ClientSession,
    url: str,
    body: aiohttp.Payload,
    tracker: aiohttp.UploadTracker,
    answer: _Answer,
) -> int:
    async with session.post(url, data=body, upload_tracker=tracker) as response:
        if response.status in _UPLOAD_OK:
            return response.status
        # Kept before the error document is read, which can be cut short or stall.
        answer.status = response.status
        # S3's error document can echo the signed policy and the credential it
        # was given, so only its code is kept, and only one of a code's length.
        code = re.search(rb"<Code>(\w{1,64})</Code>", await response.read())
        raise _Refused(response.status, code[1].decode("ascii") if code else None)


async def _watch_progress(
    request: asyncio.Future,
    tracker: aiohttp.UploadTracker,
    file: _SlicedPayload,
    size: int | None,
    limits: UploadLimits,
    on_progress: Callable[[int, int | None], None] | None,
) -> None:
    """Wait for the request, failing it when it stops making progress: while the
    body is handed over, while the kernel's queue drains, and waiting for the
    answer. See the notes above."""
    loop = asyncio.get_running_loop()
    started = progressed_at = loop.time()
    phase = "send"
    sent = 0
    sock = None
    unsent = 0
    answer_wait_for = answer_by = 0.0

    def wait_for_answer(now: float, seconds: float) -> None:
        nonlocal phase, answer_wait_for, answer_by
        phase, answer_wait_for, answer_by = "answer", seconds, now + seconds

    while True:
        timeout = limits.poll_interval
        if phase == "answer":
            timeout = max(0.0, min(timeout, answer_by - loop.time()))
        done, _ = await asyncio.wait({request}, timeout=timeout)
        if done:
            return
        now = loop.time()
        if phase == "answer":
            if now >= answer_by:
                raise UploadTimedOut("answer", answer_wait_for)
            continue
        if phase == "send":
            written = tracker.bytes_written
            if written != sent:
                sent, progressed_at = written, now
                if on_progress is not None:
                    on_progress(sent, size)
            if size is None or sent < size:
                if now - progressed_at >= limits.stall_timeout:
                    # No writer yet: the connection itself never opened.
                    stage = "send" if file.writer is not None else "connect"
                    raise UploadTimedOut(stage, limits.stall_timeout)
                continue
            # All of the body has been handed over.
            sock = _socket_of(file.writer)
            phase, progressed_at = "drain", now
        queued = _unsent_bytes(sock)
        if queued is None:
            wait_for_answer(now, answer_wait(limits, sent, _send_buffer_size(sock), now - started))
        elif queued == 0:
            wait_for_answer(now, limits.response_timeout)
        elif queued != unsent:
            # It falls as the far end acknowledges, and rises as asyncio's last
            # bytes refill it, which also takes an acknowledgement.
            unsent, progressed_at = queued, now
        elif now - progressed_at >= limits.stall_timeout:
            raise UploadTimedOut("send", limits.stall_timeout)


async def upload_to_s3(
    tarball: bytes,
    upload_url: str,
    upload_fields: dict,
    *,
    limits: UploadLimits | None = None,
    on_progress: Callable[[int, int | None], None] | None = None,
) -> UploadFailure | None:
    """
    Upload the tarball once, with a presigned S3 POST.

    Args:
        tarball: Compressed tarball bytes
        upload_url: Presigned S3 URL
        upload_fields: Fields for multipart form upload
        limits: Stall and timeout limits (DEFAULT_UPLOAD_LIMITS when None)
        on_progress: Called with (bytes sent, body size) as the body goes out

    Returns:
        None on success, or why the attempt failed
    """
    limits = limits or DEFAULT_UPLOAD_LIMITS
    started = time.monotonic()

    # Create multipart form data
    data = aiohttp.FormData()

    # Add all presigned fields first (order matters for S3)
    for key, value in upload_fields.items():
        data.add_field(key, value)

    # S3 presigned POST requires Content-Type as a form field (not just multipart header)
    # Add it if not already in upload_fields
    if "Content-Type" not in upload_fields:
        data.add_field("Content-Type", "application/gzip")

    # Add file last (must be named "file" for S3 presigned POST)
    file = _SlicedPayload(tarball, content_type="application/gzip")
    data.add_field("file", file, filename="context.tar.gz")
    body = data()

    # No total limit and no `sock_read`: `_watch_progress` decides how long is too long.
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=limits.connect_timeout)
    tracker = aiohttp.UploadTracker()
    answer = _Answer()
    try:
        # A session per attempt, so a retry never reuses a connection that stalled.
        async with aiohttp.ClientSession(timeout=timeout) as session:
            request = asyncio.ensure_future(_post(session, upload_url, body, tracker, answer))
            try:
                await _watch_progress(request, tracker, file, body.size, limits, on_progress)
            finally:
                if not request.done():
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
            status = request.result()
    except Exception as e:
        error: Exception = e
        if answer.status is not None and not isinstance(e, _Refused):
            # Storage refused, and its error document then failed to arrive: the
            # status alone decides, as for a document with no code.
            error = _Refused(answer.status, None)
        # The tracker's count is only as fresh as its last poll, and a refusal can
        # come before the first one.
        sent = max(tracker.bytes_written, file.handed_over)
        return _upload_failure(error, started, file, sent, body.size)

    logger.debug(f"Upload successful: {status}")
    return None


def _upload_failure(
    error: Exception, started: float, file: _SlicedPayload, sent: int, size: int | None
) -> UploadFailure:
    elapsed = time.monotonic() - started
    if isinstance(error, _Refused):
        retryable = error.status >= 500 or error.code in RETRYABLE_UPLOAD_CODES
        return UploadFailure(retryable, elapsed, status=error.status, code=error.code)
    # Connection failures, timeouts and stalls, a response cut short. Anything
    # else (an unusable URL, a bug here) fails the same way again.
    retryable = isinstance(
        error, UploadTimedOut | aiohttp.ClientConnectionError | aiohttp.ClientPayloadError | OSError
    )
    # Where the attempt had got to. A connection closed part way through sending
    # can be the far end refusing the upload before it has all of it.
    if file.writer is None:
        phase = "connecting"
    elif size is None or sent < size:
        phase = "sending"
    else:
        phase = "waiting"
    return UploadFailure(retryable, elapsed, error=error, phase=phase, sent=sent, size=size)


def retry_after_seconds(value: str | None) -> float | None:
    """How long a `Retry-After` header asks to wait, in seconds, as a number of
    seconds or as an HTTP-date. None when there is no header, and infinity when
    there is one that can't be read: it could be asking for any wait."""
    if value is None:
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        return float(text)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return math.inf
    if when.tzinfo is None:
        # An HTTP-date is always in GMT, and its oldest form doesn't say so.
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _backoff_delay(retry: int) -> float:
    """Full jitter: a random wait up to an exponentially growing, capped bound."""
    return random.uniform(0, min(UPLOAD_BACKOFF_CAP, UPLOAD_BACKOFF_BASE * 2 ** (retry - 1)))


async def upload_build_context(
    tarball: bytes,
    get_target: Callable[[int, int], Awaitable[UploadTarget | UploadFailure | None]],
    *,
    attempts: int | None = None,
    limits: UploadLimits | None = None,
    on_failure: Callable[[int, int, UploadFailure], None] | None = None,
    on_progress: Callable[[int, int | None], None] | None = None,
) -> UploadResult:
    """
    Upload the build context, repeating an attempt that failed for a reason
    that can pass.

    Args:
        tarball: Compressed tarball bytes
        get_target: Called with (attempt, attempts) before every attempt for a
            fresh upload URL. Returns the target; an UploadFailure when the
            request for it failed, which counts as that attempt's failure; or
            None to stop, having said why
        attempts: Attempts in all (UPLOAD_ATTEMPTS when None)
        limits: Stall and timeout limits (DEFAULT_UPLOAD_LIMITS when None)
        on_failure: Called with (attempt, attempts, failure) after each failed attempt
        on_progress: Called with (bytes sent, body size) as the body goes out

    Returns:
        The upload id on success, or the last attempt's failure
    """
    attempts = attempts or UPLOAD_ATTEMPTS
    failure: UploadFailure | None = None
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            delay = _backoff_delay(attempt - 1)
            if failure is not None and failure.retry_after is not None:
                delay = max(delay, failure.retry_after)
            await asyncio.sleep(delay)
        target = await get_target(attempt, attempts)
        if target is None:
            return UploadResult(upload_id=None, failure=None, attempts=attempt)
        if isinstance(target, UploadFailure):
            failure = target
        else:
            failure = await upload_to_s3(
                tarball, target.url, target.fields, limits=limits, on_progress=on_progress
            )
            if failure is None:
                return UploadResult(upload_id=target.upload_id, failure=None, attempts=attempt)
        logger.debug(
            f"Upload attempt {attempt} of {attempts} failed after {failure.elapsed:.1f}s: "
            f"{describe_upload_failure(failure)}"
        )
        if on_failure is not None:
            on_failure(attempt, attempts, failure)
        if not failure.retryable:
            return UploadResult(upload_id=None, failure=failure, attempts=attempt)
    return UploadResult(upload_id=None, failure=failure, attempts=attempts)


async def poll_build_status(
    build_id: str,
    org: str,
    api_client,
    poll_interval: float = 3.0,
    max_duration: float = 600.0,  # 10 minutes
    status_callback: Callable[[dict], None] | None = None,
) -> tuple[bool, dict]:
    """
    Poll build status until completion or timeout.

    Args:
        build_id: Build ID to poll
        org: Organization ID
        api_client: API client instance
        poll_interval: Seconds between polls
        max_duration: Maximum wait time in seconds
        status_callback: Optional callback(build_data) on each poll

    Returns:
        Tuple of (success: bool, final_build_data: dict)
    """
    start_time = time.time()

    while True:
        elapsed = time.time() - start_time
        if elapsed > max_duration:
            return False, {"status": "timeout", "error": "Polling timeout exceeded"}

        data, error = await api_client.build_get(org=org, build_id=build_id)

        if error:
            return False, {"status": "error", "error": str(error)}

        if not data:
            return False, {"status": "error", "error": "Build not found"}

        build = data.get("build", data)
        status = build.get("status", "unknown")

        if status_callback:
            status_callback(build)

        if BuildStatus.is_terminal(status):
            return status == BuildStatus.SUCCESS, build

        await asyncio.sleep(poll_interval)


def format_size(size_bytes: int) -> str:
    """Format byte size as human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
