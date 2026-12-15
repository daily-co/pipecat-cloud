"""Unit tests for the build context: exclusion logic, and the upload.

The build-context matcher walks the project tree with ``os.walk`` and
calls ``fnmatch.fnmatch`` against each pattern for every path
component. ``.dockerignore`` users routinely write patterns like
``.venv/`` or ``./node_modules`` that real Docker BuildKit accepts but
that ``fnmatch`` treats as literal text, which caused silent no-op
exclusions and over-sized build contexts. These tests pin the
normalization behavior so those forms keep working.
"""

import asyncio
import email.utils
import errno
import io
import math
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

# Import from source, not installed package.
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from pipecatcloud._utils import build_utils
from pipecatcloud._utils.build_utils import (
    DEFAULT_EXCLUSIONS,
    UploadFailure,
    UploadLimits,
    UploadTarget,
    UploadTimedOut,
    _normalize_pattern,
    _send_buffer_size,
    _should_exclude,
    _unsent_bytes,
    answer_wait,
    create_deterministic_tarball,
    describe_upload_failure,
    get_exclusions,
    load_dockerignore,
    retry_after_seconds,
    upload_build_context,
    upload_to_s3,
)


class TestNormalizePattern:
    def test_strips_trailing_slash(self):
        assert _normalize_pattern(".venv/") == ".venv"

    def test_strips_multiple_trailing_slashes(self):
        assert _normalize_pattern("build///") == "build"

    def test_strips_leading_dot_slash(self):
        assert _normalize_pattern("./node_modules") == "node_modules"

    def test_strips_both_prefix_and_suffix(self):
        assert _normalize_pattern("./.venv/") == ".venv"

    def test_plain_pattern_unchanged(self):
        assert _normalize_pattern(".venv") == ".venv"

    def test_glob_preserved(self):
        assert _normalize_pattern("*.pyc") == "*.pyc"

    def test_nested_path_trailing_slash(self):
        assert _normalize_pattern("foo/bar/") == "foo/bar"


class TestShouldExclude:
    """Directory entries with trailing slashes must prune the subtree."""

    def test_trailing_slash_dir_pattern_excludes_dir(self, tmp_path: Path):
        patterns = load_dockerignore_from_text(tmp_path, ".venv/\n")
        assert patterns == {".venv"}
        target = tmp_path / ".venv"
        target.mkdir()
        assert _should_exclude(target, patterns, tmp_path) is True

    def test_trailing_slash_dir_pattern_excludes_nested_file(self, tmp_path: Path):
        patterns = load_dockerignore_from_text(tmp_path, ".venv/\n")
        nested = tmp_path / ".venv" / "lib" / "foo.py"
        nested.parent.mkdir(parents=True)
        nested.touch()
        assert _should_exclude(nested, patterns, tmp_path) is True

    def test_leading_dot_slash_pattern_excludes(self, tmp_path: Path):
        patterns = load_dockerignore_from_text(tmp_path, "./node_modules\n")
        target = tmp_path / "node_modules"
        target.mkdir()
        assert _should_exclude(target, patterns, tmp_path) is True

    def test_glob_pattern_still_works(self, tmp_path: Path):
        patterns = load_dockerignore_from_text(tmp_path, "*.pyc\n")
        target = tmp_path / "foo.pyc"
        target.touch()
        assert _should_exclude(target, patterns, tmp_path) is True

    def test_unrelated_path_not_excluded(self, tmp_path: Path):
        patterns = load_dockerignore_from_text(tmp_path, ".venv/\n")
        keeper = tmp_path / "src" / "main.py"
        keeper.parent.mkdir()
        keeper.touch()
        assert _should_exclude(keeper, patterns, tmp_path) is False


class TestLoadDockerignore:
    def test_returns_none_when_missing(self, tmp_path: Path):
        assert load_dockerignore(tmp_path) is None

    def test_skips_comments_and_blanks(self, tmp_path: Path):
        (tmp_path / ".dockerignore").write_text("# header\n\n.venv/\n   \n*.log   \n# trailing\n")
        assert load_dockerignore(tmp_path) == {".venv", "*.log"}

    def test_all_slash_pattern_is_dropped(self, tmp_path: Path):
        # A line that normalizes to the empty string must not become a
        # wildcard match (otherwise everything gets excluded).
        (tmp_path / ".dockerignore").write_text("/\n./\n")
        assert load_dockerignore(tmp_path) == set()


class TestGetExclusions:
    def test_dockerignore_takes_precedence(self, tmp_path: Path):
        (tmp_path / ".dockerignore").write_text(".venv/\n")
        assert get_exclusions(tmp_path) == {".venv"}

    def test_defaults_when_no_dockerignore(self, tmp_path: Path):
        assert get_exclusions(tmp_path) == DEFAULT_EXCLUSIONS

    def test_extra_patterns_are_normalized(self, tmp_path: Path):
        result = get_exclusions(tmp_path, extra_patterns=["./dist/", "secrets"])
        assert "dist" in result
        assert "secrets" in result


class TestTarballIntegration:
    """End-to-end: a ``.dockerignore`` with trailing slashes actually prunes."""

    def test_venv_slash_pattern_keeps_tarball_lean(self, tmp_path: Path):
        # Realistic layout: a tiny source tree plus a fake .venv with
        # several "large" files that would blow the size budget if
        # included.
        (tmp_path / "Dockerfile").write_text("FROM scratch\nCOPY main.py /\n")
        (tmp_path / "main.py").write_text("print('hi')\n")
        venv = tmp_path / ".venv" / "lib"
        venv.mkdir(parents=True)
        for i in range(3):
            (venv / f"fake{i}.so").write_bytes(b"\0" * 1024)
        (tmp_path / ".dockerignore").write_text(".venv/\n")

        exclusions = get_exclusions(tmp_path)
        ctx = create_deterministic_tarball(str(tmp_path), exclusions)

        # Dockerfile, main.py, and the .dockerignore itself survive.
        # Without the fix, the three fake .so files inside .venv would
        # be packed as well, pushing file_count to 6.
        assert ctx.file_count == 3


def load_dockerignore_from_text(root: Path, text: str) -> set[str]:
    (root / ".dockerignore").write_text(text)
    result = load_dockerignore(root)
    assert result is not None
    return result


class TestTarballMemberNames:
    """Member names use "/" whatever the local path separator is."""

    def _member_names(self, ctx) -> list[str]:
        with tarfile.open(fileobj=io.BytesIO(ctx.tarball), mode="r:gz") as tar:
            return tar.getnames()

    def test_nested_file_uses_forward_slash(self, tmp_path: Path):
        (tmp_path / "Dockerfile").write_text("FROM scratch\n")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "bot.py").write_text("print('hi')\n")

        ctx = create_deterministic_tarball(str(tmp_path), set())

        assert self._member_names(ctx) == ["Dockerfile", "src/bot.py"]

    def test_dockerignore_is_read_as_utf8(self, tmp_path: Path):
        # Windows' default code page would misread a non-ASCII pattern.
        (tmp_path / "Dockerfile").write_text("FROM scratch\n")
        (tmp_path / "café.txt").write_text("x\n")
        (tmp_path / ".dockerignore").write_text("café.txt\n", encoding="utf-8")

        ctx = create_deterministic_tarball(str(tmp_path), get_exclusions(tmp_path))

        assert "café.txt" not in self._member_names(ctx)

    def test_non_utf8_dockerignore_keeps_its_other_patterns(self, tmp_path: Path):
        # A cp1252 comment must not cost the file's other patterns.
        (tmp_path / "Dockerfile").write_text("FROM scratch\n")
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "big.bin").write_bytes(b"\0")
        (tmp_path / ".dockerignore").write_bytes("# Café data\ndata/\n".encode("cp1252"))

        ctx = create_deterministic_tarball(str(tmp_path), get_exclusions(tmp_path))

        assert "data/big.bin" not in self._member_names(ctx)


# ----- Upload

MiB = 1024 * 1024
BIG = 16 * MiB
# The name an errno goes by here: WSAECONNRESET on Windows.
RESET = errno.errorcode[errno.ECONNRESET]
FIELDS = {"key": "builds/context.tar.gz", "policy": "cG9saWN5", "x-amz-signature": "c2ln"}
# Short enough that each test takes a second or two, with a few times the
# headroom any one step needs on a loaded machine.
FAST = UploadLimits(
    stall_timeout=0.8,
    response_timeout=1.5,
    connect_timeout=5.0,
    min_drain_rate=100 * MiB,
    poll_interval=0.02,
)


def kernel_queue_readable() -> bool:
    with socket.socket() as sock:
        return _unsent_bytes(sock) is not None


needs_kernel_queue = pytest.mark.skipif(
    not kernel_queue_readable(), reason="the kernel's send queue can't be read here"
)


def pinned_send_buffer(addr_info) -> socket.socket:
    """A client socket with a fixed send buffer. Left to itself, the system sizes
    the buffer as it sees fit (Windows to the link's bandwidth and delay), and a
    stall test must not depend on how much of the body it takes in."""
    family, type_, proto, _, _ = addr_info
    sock = socket.socket(family, type_, proto)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
    return sock


@pytest.fixture
def pinned_client(monkeypatch):
    """Upload sessions whose connections have a fixed send buffer and take the
    test servers' self-signed certificate."""
    client_session = aiohttp.ClientSession

    def session(**kwargs):
        connector = aiohttp.TCPConnector(ssl=False, socket_factory=pinned_send_buffer)
        return client_session(connector=connector, **kwargs)

    monkeypatch.setattr(aiohttp, "ClientSession", session)


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(build_utils, "UPLOAD_BACKOFF_BASE", 0.0)


@pytest.fixture
def no_kernel_queue(monkeypatch):
    """As on Windows: the kernel can't say what it still holds."""
    monkeypatch.setattr(build_utils, "_unsent_bytes", lambda sock: None)


def targets(*bases: str):
    """A `get_target` handing attempt n the n-th of `bases` (the last one
    repeated), with a path, fields and upload id of its own; and its calls."""
    calls = []

    async def get_target(attempt: int, attempts: int) -> UploadTarget:
        calls.append((attempt, attempts))
        base = bases[min(attempt, len(bases)) - 1]
        return UploadTarget(
            url=f"{base}/attempt-{attempt}",
            fields={**FIELDS, "key": f"key-{attempt}"},
            upload_id=f"upload-{attempt}",
        )

    return get_target, calls


def failure_recorder():
    failures = []
    return failures, lambda attempt, attempts, failure: failures.append(
        (attempt, attempts, failure)
    )


def closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def raising_session(error: BaseException) -> MagicMock:
    """Stands in for `aiohttp.ClientSession`, failing every request with `error`."""
    session = MagicMock()
    session.post = MagicMock(side_effect=error)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


class TestUploadRequest:
    @pytest.mark.asyncio
    async def test_the_body_has_a_content_length_and_is_never_chunked(self, storage):
        url, received = await storage.answering(storage.Answer())
        context = os.urandom(300 * 1024)

        assert await upload_to_s3(context, f"{url}/up", FIELDS, limits=FAST) is None

        [upload] = received
        assert "transfer-encoding" not in upload.headers
        assert int(upload.headers["content-length"]) > len(context)
        assert upload.field_names == [*FIELDS, "Content-Type", "file"]
        assert upload.fields["Content-Type"] == "application/gzip"
        assert upload.file == context
        assert (upload.file_name, upload.file_type) == ("context.tar.gz", "application/gzip")

    @pytest.mark.asyncio
    async def test_a_slow_upload_that_keeps_progressing_is_not_cut_off(self, storage):
        # About 5 MB/s with a pause between every read, six times shorter than the
        # stall timeout: the upload takes longer than the stall timeout in all,
        # and never goes that long without progress.
        limits = UploadLimits(stall_timeout=0.6, response_timeout=1.5, poll_interval=0.02)
        url = await storage.slow(slice_size=512 * 1024, pause=0.1)
        progress = []
        started = time.monotonic()

        failure = await upload_to_s3(
            bytes(12 * MiB),
            f"{url}/up",
            FIELDS,
            limits=limits,
            on_progress=lambda sent, size: progress.append((sent, size)),
        )

        assert failure is None
        assert time.monotonic() - started > limits.stall_timeout
        assert len(progress) > 3
        assert [sent for sent, _ in progress] == sorted(sent for sent, _ in progress)
        assert progress[-1][0] == progress[-1][1]

    @needs_kernel_queue
    @pytest.mark.asyncio
    async def test_the_kernel_queue_is_read_until_it_empties(self, storage, monkeypatch):
        # Once the last byte is handed over, part of the body is still queued and
        # goes out at the server's slow pace. TestWatchProgress covers the rules;
        # this shows the queue is read from a real connection.
        read = build_utils._unsent_bytes
        queued = []
        monkeypatch.setattr(
            build_utils, "_unsent_bytes", lambda sock: queued.append(read(sock)) or queued[-1]
        )
        # The far end buffers about a megabyte the queue can't see: the response
        # timeout covers it.
        limits = UploadLimits(stall_timeout=2.0, response_timeout=2.0, poll_interval=0.01)
        url = await storage.slow(slice_size=256 * 1024, pause=0.05)

        assert await upload_to_s3(bytes(4 * MiB), f"{url}/up", FIELDS, limits=limits) is None
        assert queued[0] > 0
        assert queued[-1] == 0

    @pytest.mark.asyncio
    async def test_without_the_kernel_queue_a_slow_tail_still_succeeds(
        self, storage, no_kernel_queue
    ):
        limits = UploadLimits(stall_timeout=2.0, response_timeout=2.0, poll_interval=0.01)
        url = await storage.slow(slice_size=256 * 1024, pause=0.05)

        assert await upload_to_s3(bytes(4 * MiB), f"{url}/up", FIELDS, limits=limits) is None

    @pytest.mark.asyncio
    async def test_waiting_for_the_answer_is_not_a_stall(self, storage):
        limits = UploadLimits(stall_timeout=0.3, response_timeout=3.0, poll_interval=0.02)
        url, received = await storage.answering(storage.Answer(delay=1.2))

        assert await upload_to_s3(os.urandom(64 * 1024), f"{url}/up", FIELDS, limits=limits) is None
        assert len(received) == 1

    @needs_kernel_queue
    @pytest.mark.asyncio
    async def test_an_answer_that_never_comes_takes_the_response_timeout(self, storage):
        # Even for a body bigger than the send buffers: the clock starts when the
        # kernel holds nothing more, not after an estimate.
        limits = UploadLimits(
            stall_timeout=10.0, response_timeout=0.5, min_drain_rate=1.0, poll_interval=0.02
        )
        url, _ = await storage.answering(storage.Answer(never=True))
        started = time.monotonic()

        async with asyncio.timeout(10):
            failure = await upload_to_s3(bytes(6 * MiB), f"{url}/up", FIELDS, limits=limits)

        assert failure is not None and failure.retryable
        assert isinstance(failure.error, UploadTimedOut)
        assert (failure.error.waiting_for, failure.error.seconds) == ("answer", 0.5)
        assert time.monotonic() - started < 4

    @pytest.mark.asyncio
    async def test_without_the_kernel_queue_an_answer_that_never_comes_takes_at_most_twice(
        self, storage, no_kernel_queue
    ):
        # A body that fits in the buffers drains at the assumed rate, here a day
        # and more: the estimate is capped at the stall timeout.
        limits = UploadLimits(
            stall_timeout=0.5, response_timeout=0.5, min_drain_rate=1.0, poll_interval=0.02
        )
        url, _ = await storage.answering(storage.Answer(never=True))
        started = time.monotonic()

        async with asyncio.timeout(10):
            failure = await upload_to_s3(bytes(256 * 1024), f"{url}/up", FIELDS, limits=limits)

        assert failure is not None
        assert isinstance(failure.error, UploadTimedOut)
        assert failure.error.waiting_for == "answer"
        assert failure.error.seconds == pytest.approx(1.0)
        assert time.monotonic() - started < 5

    @pytest.mark.asyncio
    async def test_a_connection_that_never_opens_is_a_connect_stall(self, storage):
        # TLS to a server that never answers the handshake: no byte of the body
        # can go out because there is no connection yet.
        url = await storage.stalling()

        failure = await upload_to_s3(
            b"x", url.replace("http://", "https://") + "/up", FIELDS, limits=FAST
        )

        assert failure is not None and failure.retryable
        assert describe_upload_failure(failure) == "no connection after 1s"

    @pytest.mark.asyncio
    async def test_an_early_refusal_says_how_far_the_upload_got(self, storage):
        # S3 can refuse before it has the whole body and close the connection.
        # The client then sees the answer, or only the closed connection.
        url = await storage.refusing_early(after=100_000)

        failure = await upload_to_s3(bytes(BIG), f"{url}/up", FIELDS, limits=FAST)

        assert failure is not None
        if failure.status is not None:
            assert describe_upload_failure(failure) == "HTTP 403 (AccessDenied)"
        else:
            assert failure.phase == "sending"
            assert failure.sent is not None and 0 < failure.sent < BIG
            assert " while sending (" in describe_upload_failure(failure)

    @pytest.mark.asyncio
    async def test_a_reset_part_way_says_how_much_was_handed_over(self, storage):
        # The watcher never polls before the failure: the count comes from the
        # body's own writes.
        limits = UploadLimits(stall_timeout=60.0, response_timeout=60.0, poll_interval=30.0)
        url = await storage.resetting(after=100_000)

        async with asyncio.timeout(10):
            failure = await upload_to_s3(bytes(BIG), f"{url}/up", FIELDS, limits=limits)

        assert failure is not None and failure.retryable
        assert failure.phase == "sending"
        assert failure.sent is not None and 100_000 <= failure.sent < BIG
        assert " while sending (" in describe_upload_failure(failure)


@pytest.fixture
def tls_server_context(tmp_path) -> ssl.SSLContext:
    """A server-side TLS context with a throwaway self-signed certificate."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("needs the openssl command to make a certificate")
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    try:
        subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
            + ["-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert)],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        pytest.skip("the openssl command could not make a certificate")
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    return context


class TestUploadOverTls:
    @pytest.mark.asyncio
    async def test_a_stall_is_seen_while_sending_not_after(
        self, storage, tls_server_context, pinned_client
    ):
        # aiohttp hands a bytes body over in one write, and asyncio's TLS layer
        # encrypts and queues all of it at once: the body would count as sent
        # straight away, and a stall would only show as a missing answer.
        url = await storage.stalling(tls=tls_server_context)

        failure = await upload_to_s3(bytes(BIG), f"{url}/up", FIELDS, limits=FAST)

        assert failure is not None
        assert isinstance(failure.error, UploadTimedOut)
        assert failure.error.waiting_for == "send"

    @pytest.mark.asyncio
    async def test_the_body_goes_out_a_slice_at_a_time_with_little_buffered(self):
        # The TLS layer's own buffer is lowered to a slice, so progress moves in
        # small steps on a slow link.
        slice_size = build_utils.UPLOAD_SLICE_SIZE
        writer = MagicMock(write=AsyncMock())
        payload = build_utils._SlicedPayload(bytes(3 * slice_size + 1))

        await payload.write_with_length(writer, None)

        writer.transport.set_write_buffer_limits.assert_called_once_with(high=slice_size)
        written = [len(call.args[0]) for call in writer.write.await_args_list]
        assert written == [slice_size, slice_size, slice_size, 1]
        assert payload.handed_over == 3 * slice_size + 1


class TestUploadRetries:
    @pytest.mark.asyncio
    async def test_a_stalled_upload_is_retried_with_a_fresh_url(
        self, storage, no_backoff, pinned_client
    ):
        stalled = await storage.stalling()
        url, received = await storage.answering(storage.Answer())
        get_target, calls = targets(stalled, url)
        failures, on_failure = failure_recorder()
        started = time.monotonic()

        result = await upload_build_context(
            bytes(BIG), get_target, limits=FAST, on_failure=on_failure
        )

        assert result.upload_id == "upload-2"
        [(attempt, attempts, failure)] = failures
        assert (attempt, attempts) == (1, 3)
        assert failure.retryable
        assert isinstance(failure.error, UploadTimedOut)
        assert failure.error.waiting_for == "send"
        assert time.monotonic() - started < 10
        assert [(r.path, r.fields["key"]) for r in received] == [("/attempt-2", "key-2")]

    @pytest.mark.parametrize(
        "status,code",
        [
            (503, "SlowDown"),
            (400, "RequestTimeout"),
            (400, "ExpiredToken"),
            (500, "InternalError"),
            (503, "ServiceUnavailable"),
            (502, None),
        ],
        ids=lambda v: str(v),
    )
    @pytest.mark.asyncio
    async def test_a_refusal_that_can_pass_is_retried_with_a_fresh_url(
        self, storage, no_backoff, status, code
    ):
        url, received = await storage.answering(storage.Answer(status, code), storage.Answer())
        get_target, calls = targets(url)
        failures, on_failure = failure_recorder()

        result = await upload_build_context(
            os.urandom(64 * 1024), get_target, limits=FAST, on_failure=on_failure
        )

        assert result.upload_id == "upload-2"
        [(_, _, failure)] = failures
        assert (failure.status, failure.code, failure.retryable) == (status, code, True)
        assert calls == [(1, 3), (2, 3)]
        assert [(r.path, r.fields["key"]) for r in received] == [
            ("/attempt-1", "key-1"),
            ("/attempt-2", "key-2"),
        ]

    @pytest.mark.parametrize(
        "status,code",
        [
            (403, "AccessDenied"),
            (403, "SignatureDoesNotMatch"),
            (400, "EntityTooLarge"),
            (400, None),
        ],
        ids=lambda v: str(v),
    )
    @pytest.mark.asyncio
    async def test_a_lasting_refusal_is_not_retried(self, storage, no_backoff, status, code):
        url, received = await storage.answering(storage.Answer(status, code))
        get_target, calls = targets(url)

        result = await upload_build_context(os.urandom(64 * 1024), get_target, limits=FAST)

        assert result.upload_id is None
        assert result.attempts == 1
        assert result.failure is not None
        assert (result.failure.status, result.failure.retryable) == (status, False)
        assert calls == [(1, 3)]
        assert len(received) == 1

    @pytest.mark.parametrize("stall", [False, True], ids=["cut-short", "stalled"])
    @pytest.mark.asyncio
    async def test_a_refusal_whose_document_never_arrives_keeps_its_status(
        self, storage, no_backoff, stall
    ):
        url = await storage.refusing_unreadably(stall=stall)
        get_target, calls = targets(url)

        result = await upload_build_context(os.urandom(64 * 1024), get_target, limits=FAST)

        assert result.failure is not None
        failure = result.failure
        assert (failure.status, failure.code, failure.retryable) == (403, None, False)
        assert describe_upload_failure(failure) == "HTTP 403"
        assert calls == [(1, 3)]

    @pytest.mark.asyncio
    async def test_an_error_code_of_any_length_is_not_taken_whole(self, storage, no_backoff):
        url, _ = await storage.answering(storage.Answer(403, "A" * 65))
        get_target, _ = targets(url)

        result = await upload_build_context(b"x", get_target, limits=FAST)

        assert result.failure is not None
        assert (result.failure.status, result.failure.code) == (403, None)

    @pytest.mark.asyncio
    async def test_every_attempt_failing_ends_with_the_last_failure(self, storage, no_backoff):
        url, received = await storage.answering(storage.Answer(503, "SlowDown"))
        get_target, calls = targets(url)
        failures, on_failure = failure_recorder()

        result = await upload_build_context(
            os.urandom(64 * 1024), get_target, limits=FAST, on_failure=on_failure
        )

        assert result.upload_id is None
        assert result.attempts == 3
        assert result.failure is not None
        assert describe_upload_failure(result.failure) == "HTTP 503 (SlowDown)"
        assert [(attempt, attempts) for attempt, attempts, _ in failures] == [
            (1, 3),
            (2, 3),
            (3, 3),
        ]
        assert len(received) == 3

    @pytest.mark.asyncio
    async def test_a_connection_that_fails_is_retried(self, storage, no_backoff):
        url, received = await storage.answering(storage.Answer())
        get_target, _ = targets(closed_port_url(), url)
        failures, on_failure = failure_recorder()
        # Windows takes about 2 s to refuse a connection to a closed local port:
        # the stall timeout must not run out first.
        limits = UploadLimits(stall_timeout=10.0, response_timeout=1.5, poll_interval=0.02)

        result = await upload_build_context(
            os.urandom(64 * 1024), get_target, limits=limits, on_failure=on_failure
        )

        assert result.upload_id == "upload-2"
        [(_, _, failure)] = failures
        assert failure.retryable
        assert isinstance(failure.error, aiohttp.ClientConnectionError)
        assert failure.phase == "connecting"

    @pytest.mark.asyncio
    async def test_an_os_error_is_retried(self, no_backoff):
        # An OSError that aiohttp did not wrap in one of its own errors.
        error = ConnectionResetError(errno.ECONNRESET, "reset")

        with patch.object(aiohttp, "ClientSession", return_value=raising_session(error)):
            failure = await upload_to_s3(b"x", "https://bucket.test/", FIELDS, limits=FAST)

        assert failure is not None and failure.retryable
        assert (
            describe_upload_failure(failure) == f"ConnectionResetError ({RESET}) while connecting"
        )

    @pytest.mark.asyncio
    async def test_a_failed_url_request_counts_as_an_attempt(self, storage, no_backoff):
        url, _ = await storage.answering(storage.Answer())
        failures, on_failure = failure_recorder()

        async def get_target(attempt: int, attempts: int):
            if attempt == 1:
                return UploadFailure(retryable=True, elapsed=0.1, url_request=True)
            return UploadTarget(f"{url}/attempt-{attempt}", FIELDS, f"upload-{attempt}")

        result = await upload_build_context(
            os.urandom(1024), get_target, limits=FAST, on_failure=on_failure
        )

        assert result.upload_id == "upload-2"
        assert describe_upload_failure(failures[0][2]) == "upload URL request got no answer"

    @pytest.mark.asyncio
    async def test_a_retry_after_from_the_api_is_waited_out(self, storage, monkeypatch):
        monkeypatch.setattr(build_utils, "_backoff_delay", lambda retry: 0.0)
        url, _ = await storage.answering(storage.Answer())
        asked_at = []

        async def get_target(attempt: int, attempts: int):
            asked_at.append(time.monotonic())
            if attempt == 1:
                return UploadFailure(
                    retryable=True, elapsed=0.0, status=429, url_request=True, retry_after=0.5
                )
            return UploadTarget(f"{url}/attempt-{attempt}", FIELDS, f"upload-{attempt}")

        result = await upload_build_context(b"x", get_target, limits=FAST)

        assert result.upload_id == "upload-2"
        assert asked_at[1] - asked_at[0] >= 0.5

    @pytest.mark.asyncio
    async def test_no_url_ends_the_upload_without_a_failure_of_its_own(self, no_backoff):
        async def get_target(attempt: int, attempts: int):
            return None

        result = await upload_build_context(b"x", get_target, limits=FAST)

        assert (result.upload_id, result.failure) == (None, None)

    @pytest.mark.asyncio
    async def test_attempts_are_spaced_by_the_backoff(self, storage, monkeypatch):
        retries = []
        monkeypatch.setattr(
            build_utils, "_backoff_delay", lambda retry: retries.append(retry) or 0.0
        )
        url, _ = await storage.answering(storage.Answer(503, "SlowDown"))
        get_target, _ = targets(url)

        await upload_build_context(b"x", get_target, limits=FAST)

        assert retries == [1, 2]

    def test_the_backoff_is_full_jitter_under_a_capped_exponential_bound(self, monkeypatch):
        monkeypatch.setattr(build_utils.random, "uniform", lambda low, high: (low, high))

        bounds = [build_utils._backoff_delay(retry) for retry in (1, 2, 3, 4, 5)]

        assert bounds == [(0, 1.0), (0, 2.0), (0, 4.0), (0, 8.0), (0, 10.0)]


class TestAnswerWait:
    LIMITS = UploadLimits(stall_timeout=60.0, response_timeout=60.0, min_drain_rate=16 * 1024)
    ASYNCIO = build_utils._ASYNCIO_QUEUE_BOUND

    def test_the_queued_tail_goes_out_at_the_rate_the_upload_ran(self):
        # 100 MiB were handed over in 95 s. At most 4 MiB of kernel buffer and
        # asyncio's share are still queued; the rest went out at that rate or
        # faster, and the tail gets twice the time it needs at that rate.
        queued = 4 * MiB + self.ASYNCIO
        drain = 2 * queued * 95.0 / (100 * MiB - queued)

        assert answer_wait(self.LIMITS, 100 * MiB, 4 * MiB, 95.0) == pytest.approx(60 + drain)
        assert drain < 10

    def test_a_small_body_that_fit_in_the_buffers_drains_at_the_assumed_rate(self):
        # Nothing to measure: 256 KiB at 16 KiB/s is 16 s.
        assert answer_wait(self.LIMITS, 256 * 1024, 4 * MiB, 0.5) == pytest.approx(76.0)

    def test_a_body_under_twice_the_buffers_drains_at_the_assumed_rate(self):
        # Less went out than may still be queued: too little to measure a rate
        # from. 64 KiB of kernel buffer and asyncio's share at 16 KiB/s.
        queued = 64 * 1024 + self.ASYNCIO
        size = queued + 64 * 1024

        assert answer_wait(self.LIMITS, size, 64 * 1024, 10.0) == pytest.approx(
            60 + queued / (16 * 1024)
        )

    @pytest.mark.parametrize(
        "size,send_buffer",
        [
            (1 * MiB, 4 * MiB),
            (5 * MiB, 4 * MiB),
            (int(5.01 * MiB), 4 * MiB),
            (int(1.07 * MiB), 64 * 1024),
            (10 * MiB, 1 * MiB),
        ],
        ids=lambda v: str(v),
    )
    def test_the_drain_is_capped_at_the_stall_timeout(self, size, send_buffer):
        assert answer_wait(self.LIMITS, size, send_buffer, 1024.0) <= 120.0

    @pytest.mark.parametrize("send_buffer", [64 * 1024, 4 * MiB])
    @pytest.mark.parametrize("sending_time", [0.01, 1.0, 100.0])
    def test_the_wait_has_no_spike_around_the_buffers_size(self, send_buffer, sending_time):
        bound = send_buffer + self.ASYNCIO
        sizes = [int(bound * k / 20) for k in range(10, 80)]
        waits = [answer_wait(self.LIMITS, size, send_buffer, sending_time) for size in sizes]

        assert max(waits) <= 120.0
        # Above twice the bound the measure is used, and only shrinks as the body grows.
        measured = [w for size, w in zip(sizes, waits, strict=True) if size >= 2 * bound]
        assert measured == sorted(measured, reverse=True)

    def test_the_send_buffer_is_read_from_the_socket(self):
        with socket.socket() as sock:
            assert _send_buffer_size(sock) == sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)

    def test_without_a_socket_the_send_buffer_is_assumed(self):
        assert _send_buffer_size(None) == build_utils._DEFAULT_SEND_BUFFER


SIZE = 4 * MiB


def draining(queued: int, seconds: float):
    """A kernel queue holding `queued` bytes at its first read, emptying steadily
    over `seconds`."""
    first = []

    def unsent(now: float) -> int:
        first[:] = first or [now]
        return max(0, int(queued * (1 - (now - first[0]) / seconds)))

    return unsent


class TestWatchProgress:
    """The watcher alone: all of the body handed over at once, then the kernel's
    queue as scripted."""

    @staticmethod
    async def watch(monkeypatch, unsent, limits, request=None):
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(build_utils, "_socket_of", lambda writer: None)
        monkeypatch.setattr(build_utils, "_unsent_bytes", lambda sock: unsent(loop.time()))
        # Stand-ins for the parts the watcher reads.
        tracker = cast(aiohttp.UploadTracker, SimpleNamespace(bytes_written=SIZE))
        file = cast(build_utils._SlicedPayload, SimpleNamespace(writer=object()))
        request = request if request is not None else loop.create_future()
        async with asyncio.timeout(10):
            await build_utils._watch_progress(request, tracker, file, SIZE, limits, None)

    @pytest.mark.asyncio
    async def test_the_answer_clock_starts_when_the_queue_is_empty(self, monkeypatch):
        # The queue takes longer to drain than both the stall and response
        # timeouts: neither may run out while it falls.
        limits = UploadLimits(stall_timeout=0.4, response_timeout=0.3, poll_interval=0.01)
        started = time.monotonic()

        with pytest.raises(UploadTimedOut) as timed_out:
            await self.watch(monkeypatch, draining(1 * MiB, 0.8), limits)

        assert (timed_out.value.waiting_for, timed_out.value.seconds) == ("answer", 0.3)
        assert time.monotonic() - started >= 0.8 + 0.3

    @pytest.mark.asyncio
    async def test_an_answer_while_the_queue_drains_ends_the_watch(self, monkeypatch):
        limits = UploadLimits(stall_timeout=0.4, response_timeout=0.3, poll_interval=0.01)
        request = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_later(0.3, request.set_result, 204)

        await self.watch(monkeypatch, draining(1 * MiB, 10.0), limits, request)

    @pytest.mark.asyncio
    async def test_a_queue_that_stops_falling_is_a_stall(self, monkeypatch):
        # It falls for longer than the stall timeout, then holds: the stall is
        # timed from its last change.
        limits = UploadLimits(stall_timeout=0.4, response_timeout=10.0, poll_interval=0.01)
        falling = draining(1 * MiB, 1.0)
        started = time.monotonic()

        with pytest.raises(UploadTimedOut) as timed_out:
            await self.watch(monkeypatch, lambda now: max(falling(now), 400_000), limits)

        assert (timed_out.value.waiting_for, timed_out.value.seconds) == ("send", 0.4)
        assert 0.6 + 0.4 <= time.monotonic() - started < 4

    @pytest.mark.asyncio
    async def test_a_queue_that_rises_is_progress_too(self, monkeypatch):
        # asyncio's last bytes refill the queue as the far end takes some.
        limits = UploadLimits(stall_timeout=0.3, response_timeout=0.3, poll_interval=0.01)
        first = []

        def unsent(now: float) -> int:
            first[:] = first or [now]
            elapsed = now - first[0]
            return 0 if elapsed > 0.9 else 100_000 + int(elapsed * 1000) * 10

        with pytest.raises(UploadTimedOut) as timed_out:
            await self.watch(monkeypatch, unsent, limits)

        assert timed_out.value.waiting_for == "answer"

    @pytest.mark.asyncio
    async def test_without_the_queue_the_wait_is_estimated(self, monkeypatch):
        # 4 MiB fits in the assumed send buffer, so it drains at the assumed rate.
        limits = UploadLimits(
            stall_timeout=0.5, response_timeout=0.2, min_drain_rate=40 * MiB, poll_interval=0.01
        )

        with pytest.raises(UploadTimedOut) as timed_out:
            await self.watch(monkeypatch, lambda now: None, limits)

        assert timed_out.value.waiting_for == "answer"
        assert timed_out.value.seconds == pytest.approx(0.2 + SIZE / (40 * MiB))


class TestKernelQueue:
    @needs_kernel_queue
    def test_the_queue_holds_what_the_far_end_has_not_taken_and_empties_when_it_does(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            client = socket.create_connection(server.getsockname())
            peer, _ = server.accept()
            with client, peer:
                client.setblocking(False)
                sent = 0
                try:
                    while sent < 8 * MiB:
                        sent += client.send(bytes(64 * 1024))
                except BlockingIOError:
                    pass
                assert (_unsent_bytes(client) or 0) > 0

                peer.settimeout(5)
                received = 0
                while received < sent:
                    received += len(peer.recv(1024 * 1024))
                deadline = time.monotonic() + 5
                while _unsent_bytes(client) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert _unsent_bytes(client) == 0

    def test_without_a_socket_there_is_no_queue_to_read(self):
        assert _unsent_bytes(None) is None


class TestDescribeUploadFailure:
    @pytest.mark.parametrize(
        "failure,text",
        [
            (UploadFailure(True, 1.0, status=503, code="SlowDown"), "HTTP 503 (SlowDown)"),
            (UploadFailure(True, 1.0, status=502), "HTTP 502"),
            (
                UploadFailure(True, 61.0, error=UploadTimedOut("connect", 60)),
                "no connection after 60s",
            ),
            (UploadFailure(True, 61.0, error=UploadTimedOut("send", 60)), "no data sent for 60s"),
            (
                UploadFailure(True, 80.0, error=UploadTimedOut("answer", 75.4)),
                "no response for 75s",
            ),
            (
                UploadFailure(True, 1.0, error=aiohttp.ClientOSError(errno.ECONNRESET, "v")),
                f"ClientOSError ({RESET})",
            ),
            (
                UploadFailure(
                    True,
                    1.0,
                    error=aiohttp.ClientOSError(errno.ECONNRESET, "v"),
                    phase="sending",
                    sent=100 * 1024,
                    size=32 * MiB,
                ),
                f"ClientOSError ({RESET}) while sending (100.0 KB of 32.0 MB sent)",
            ),
            (
                UploadFailure(True, 1.0, error=TimeoutError(), phase="connecting"),
                "TimeoutError while connecting",
            ),
            (
                UploadFailure(True, 1.0, error=aiohttp.ServerDisconnectedError(), phase="waiting"),
                "ServerDisconnectedError while waiting for the response",
            ),
            (
                UploadFailure(True, 1.0, status=503, url_request=True),
                "upload URL request failed (HTTP 503)",
            ),
            (UploadFailure(True, 1.0, url_request=True), "upload URL request got no answer"),
        ],
    )
    def test_a_failure_is_said_without_its_text(self, failure, text):
        assert describe_upload_failure(failure) == text


class TestRetryAfterSeconds:
    @pytest.mark.parametrize(
        "header,seconds",
        [
            (None, None),
            ("0", 0.0),
            (" 30 ", 30.0),
            ("Sun, 06 Nov 1994 08:49:37 GMT", 0.0),
            ("Sunday, 06-Nov-94 08:49:37 GMT", 0.0),
            ("Sun Nov  6 08:49:37 1994", 0.0),
            ("soon", math.inf),
            ("1.5", math.inf),
            ("-1", math.inf),
            ("", math.inf),
        ],
    )
    def test_seconds_or_a_date_are_read_and_anything_else_is_unbounded(self, header, seconds):
        assert retry_after_seconds(header) == seconds

    def test_a_date_is_the_wait_until_it(self):
        when = datetime.now(UTC) + timedelta(seconds=30)

        wait = retry_after_seconds(email.utils.format_datetime(when, usegmt=True))

        assert wait is not None and 28 < wait <= 30


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
