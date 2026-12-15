"""The build context upload in a cloud-build deploy: a fresh upload URL for every
attempt, what each failed attempt says, and what the deploy says when it gives up,
in each output mode. Storage is a local server; the API client is a mock."""

import email.utils
import errno
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web

from pipecatcloud._utils import build_utils
from pipecatcloud._utils.build_utils import (
    UploadFailure,
    UploadLimits,
    UploadResult,
    UploadTimedOut,
)
from pipecatcloud._utils.console_utils import OutputMode, console
from pipecatcloud._utils.deploy_utils import BuildConfig
from pipecatcloud.api import _API
from pipecatcloud.cli.commands.deploy import (
    _cloud_build_flow,
    _upload_build_context,
    _upload_failed_message,
)

FAST = UploadLimits(
    stall_timeout=0.8,
    response_timeout=1.5,
    connect_timeout=5.0,
    min_drain_rate=100 * 1024 * 1024,
    poll_interval=0.02,
)
NO_ANSWER = {"error": "Could not reach the Pipecat Cloud API (ClientConnectorError)."}


def upload_url(base: str, n: int) -> tuple:
    """An upload URL answer: (data, error, HTTP status of a failure)."""
    data = {
        "uploadUrl": f"{base}/attempt-{n}",
        "uploadFields": {"key": f"key-{n}", "policy": "cG9saWN5"},
        "uploadId": f"upload-{n}",
    }
    return data, None, None


def fake_api(*url_answers: tuple) -> MagicMock:
    """The CLI's API client. Each upload URL request gets the next of
    `url_answers`, as (data, error, status), with status None for no answer, and
    optionally the failure's Retry-After header."""
    api = MagicMock()
    api.bubble_error.return_value = api
    api.build_list = AsyncMock(return_value=({"builds": []}, None))
    api.build_create = AsyncMock(return_value=({"build": {"id": "build-1"}, "cached": True}, None))
    answers = iter(url_answers)

    async def build_upload_url(org, region):
        data, error, status, *retry_after = next(answers)
        api.error_status = status
        api.error_retry_after = str(retry_after[0]) if retry_after else None
        api.no_response.return_value = error is not None and status is None
        return data, error

    api.build_upload_url = AsyncMock(side_effect=build_upload_url)
    return api


async def run_flow(tmp_path, api) -> str | None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")
    with (
        patch("pipecatcloud.cli.commands.deploy.API", api),
        patch.object(build_utils, "DEFAULT_UPLOAD_LIMITS", FAST),
        patch.object(build_utils, "UPLOAD_BACKOFF_BASE", 0.0),
    ):
        return await _cloud_build_flow(
            BuildConfig(context_dir=str(tmp_path)), region="eu-central", org="acme", auto_yes=True
        )


class StatusRecorder:
    """Stands in for the console's status line, keeping every update."""

    def __init__(self):
        self.updates: list[str | None] = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def update(self, status=None, **_):
        self.updates.append(status)


@pytest.mark.asyncio
async def test_every_attempt_failing_fails_the_deploy_and_says_what_to_do(
    storage, tmp_path, capsys
):
    url, received = await storage.answering(storage.Answer(503, "SlowDown"))
    api = fake_api(*(upload_url(url, n) for n in (1, 2, 3)))

    assert await run_flow(tmp_path, api) is None

    out = capsys.readouterr().out
    assert (
        len(
            re.findall(
                r"Upload attempt [12] of 3 failed after \d+s: HTTP 503 \(SlowDown\)\. Retrying\.",
                out,
            )
        )
        == 2
    )
    assert re.search(
        r"Upload attempt 3 of 3 failed after \d+s: HTTP 503 \(SlowDown\)\.$", out, re.M
    )
    assert (
        "Could not upload the build context after 3 attempts. Last error: HTTP 503 (SlowDown)."
        in out
    )
    assert "The storage service returned errors. Wait a minute, then run the command again." in out
    # A fresh URL for every attempt, always for the same region.
    assert [call.kwargs["region"] for call in api.build_upload_url.await_args_list] == [
        "eu-central"
    ] * 3
    assert [r.path for r in received] == ["/attempt-1", "/attempt-2", "/attempt-3"]
    api.build_create.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_retry_builds_from_the_upload_that_succeeded(storage, tmp_path, capsys):
    url, _ = await storage.answering(storage.Answer(503, "SlowDown"), storage.Answer())
    api = fake_api(upload_url(url, 1), upload_url(url, 2))

    assert await run_flow(tmp_path, api) == "build-1"

    out = capsys.readouterr().out
    assert re.search(r"Uploading build context \([^)]*\), attempt 2 of 3\.\.\.", out)
    assert "Upload complete" in out
    assert api.build_create.await_args.kwargs["upload_id"] == "upload-2"
    assert api.build_create.await_args.kwargs["region"] == "eu-central"


@pytest.mark.asyncio
async def test_a_refused_upload_is_not_repeated(storage, tmp_path, capsys):
    url, received = await storage.answering(storage.Answer(403, "AccessDenied"))
    api = fake_api(upload_url(url, 1))

    assert await run_flow(tmp_path, api) is None

    out = capsys.readouterr().out
    assert "Retrying" not in out
    assert "Could not upload the build context. Error: HTTP 403 (AccessDenied)." in out
    assert "If it fails the same way, contact support." in out
    assert len(received) == 1


@pytest.mark.asyncio
async def test_a_url_request_that_got_no_answer_is_retried(storage, tmp_path, capsys):
    url, _ = await storage.answering(storage.Answer())
    api = fake_api((None, NO_ANSWER, None), upload_url(url, 2))

    assert await run_flow(tmp_path, api) == "build-1"

    out = capsys.readouterr().out
    assert re.search(
        r"Upload attempt 1 of 3 failed after \d+s: upload URL request got no answer\. Retrying\.",
        out,
    )
    api.print_error.assert_not_called()
    assert api.build_create.await_args.kwargs["upload_id"] == "upload-2"


@pytest.mark.asyncio
async def test_a_url_request_failing_with_a_server_error_is_retried(storage, tmp_path, capsys):
    url, _ = await storage.answering(storage.Answer())
    api = fake_api((None, {"error": "Bad gateway", "code": "502"}, 502), upload_url(url, 2))

    assert await run_flow(tmp_path, api) == "build-1"

    assert "upload URL request failed (HTTP 502). Retrying." in capsys.readouterr().out


@pytest.mark.asyncio
async def test_a_url_request_the_api_refuses_ends_the_upload(storage, tmp_path, capsys):
    api = fake_api((None, {"error": "Forbidden", "code": "403"}, 403))

    assert await run_flow(tmp_path, api) is None

    out = capsys.readouterr().out
    # The API's own error, then what it stopped.
    api.print_error.assert_called_once()
    assert "Failed to get upload URL" in out
    assert "Could not upload the build context" not in out
    assert api.build_upload_url.await_count == 1


@pytest.mark.asyncio
async def test_a_url_request_asked_to_wait_briefly_is_retried(storage, tmp_path, capsys):
    url, _ = await storage.answering(storage.Answer())
    busy = {"error": "Too many requests", "code": "429"}
    api = fake_api((None, busy, 429, 0), upload_url(url, 2))

    assert await run_flow(tmp_path, api) == "build-1"

    assert "upload URL request failed (HTTP 429). Retrying." in capsys.readouterr().out
    api.print_error.assert_not_called()


@pytest.mark.asyncio
async def test_a_url_request_asked_to_wait_long_ends_the_upload(tmp_path, capsys):
    busy = {"error": "Too many requests", "code": "429"}
    api = fake_api((None, busy, 429, 30))

    assert await run_flow(tmp_path, api) is None

    api.print_error.assert_called_once()
    assert "Failed to get upload URL" in capsys.readouterr().out
    assert api.build_upload_url.await_count == 1


@pytest.mark.asyncio
async def test_url_requests_failing_every_time_end_with_the_apis_error(tmp_path, capsys):
    api = fake_api(*[(None, NO_ANSWER, None)] * 3)

    assert await run_flow(tmp_path, api) is None

    out = capsys.readouterr().out
    api.print_error.assert_called_once()
    assert "Last error: upload URL request got no answer." in out
    assert api.build_upload_url.await_count == 3


@pytest_asyncio.fixture
async def api_host():
    """Starts a local stand-in for the API's upload URL route that gives each
    request the next of its answers (the last one repeated), and returns the
    real API client pointed at it, with the paths it was asked for."""
    runners = []

    async def start(*answers: Callable[[], web.Response]) -> tuple[_API, list[str]]:
        requests: list[str] = []

        async def handle(request: web.Request) -> web.Response:
            requests.append(request.path)
            return answers[min(len(requests), len(answers)) - 1]()

        app = web.Application()
        app.router.add_post("/orgs/{org}/builds/upload-url", handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        runners.append(runner)
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        api = _API(token="test-token", is_cli=True)
        api.construct_api_url = lambda path: f"{base}/orgs/{{org}}/builds"  # type: ignore[method-assign]
        return api, requests

    yield start
    for runner in runners:
        await runner.cleanup()


async def upload_through(api: _API) -> UploadResult:
    with (
        patch("pipecatcloud.cli.commands.deploy.API", api),
        patch.object(build_utils, "DEFAULT_UPLOAD_LIMITS", FAST),
        patch.object(build_utils, "UPLOAD_BACKOFF_BASE", 0.0),
    ):
        return await _upload_build_context(b"context", "acme", "eu-central")


def http_date(seconds_from_now: float) -> str:
    return email.utils.format_datetime(
        datetime.now(UTC) + timedelta(seconds=seconds_from_now), usegmt=True
    )


@pytest.mark.parametrize("status", [500, 502, 503, 429])
@pytest.mark.asyncio
async def test_a_url_request_failing_with_an_empty_body_is_retried(
    storage, api_host, capsys, status
):
    url, _ = await storage.answering(storage.Answer())
    data, _, _ = upload_url(url, 2)
    api, requests = await api_host(
        lambda: web.json_response({}, status=status), lambda: web.json_response(data)
    )

    upload = await upload_through(api)

    assert (upload.upload_id, upload.attempts) == ("upload-2", 2)
    assert f"upload URL request failed (HTTP {status}). Retrying." in capsys.readouterr().out
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_a_url_request_refused_with_an_empty_body_ends_the_upload(api_host, capsys):
    api, requests = await api_host(lambda: web.json_response({}, status=403))

    upload = await upload_through(api)

    assert (upload.upload_id, upload.failure, upload.attempts) == (None, None, 1)
    assert "Failed to get upload URL" in capsys.readouterr().out
    assert len(requests) == 1


BUSY = {"error": "Too many requests", "code": "429"}


@pytest.mark.parametrize(
    "header,retried",
    [
        (lambda: "0", True),
        (lambda: http_date(-60), True),
        (lambda: "30", False),
        (lambda: http_date(30), False),
        # Unreadable: it could be asking for any wait.
        (lambda: "soon", False),
        (lambda: "1.5", False),
    ],
    ids=["seconds-0", "date-past", "seconds-30", "date-30s", "word", "fraction"],
)
@pytest.mark.asyncio
async def test_a_url_request_asked_to_wait_retries_only_within_the_cap(
    storage, api_host, capsys, header, retried
):
    url, _ = await storage.answering(storage.Answer())
    data, _, _ = upload_url(url, 2)
    api, requests = await api_host(
        lambda: web.json_response(BUSY, status=429, headers={"Retry-After": header()}),
        lambda: web.json_response(data),
    )

    upload = await upload_through(api)

    out = capsys.readouterr().out
    if retried:
        assert (upload.upload_id, len(requests)) == ("upload-2", 2)
        assert "upload URL request failed (HTTP 429). Retrying." in out
    else:
        assert (upload.upload_id, upload.failure, len(requests)) == (None, None, 1)
        # The API's own error, then what it stopped.
        assert "Too many requests" in out
        assert "Failed to get upload URL" in out


@pytest.mark.asyncio
async def test_json_mode_keeps_every_upload_message_off_stdout(storage, tmp_path, capsys):
    console.set_output_mode(OutputMode.json)
    url, _ = await storage.answering(storage.Answer(503, "SlowDown"))
    api = fake_api(*(upload_url(url, n) for n in (1, 2, 3)))

    assert await run_flow(tmp_path, api) is None

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Upload attempt 1 of 3 failed" in captured.err
    assert "Could not upload the build context after 3 attempts" in captured.err


@pytest.mark.parametrize(
    "mode,shows_progress", [(OutputMode.rich, True), (OutputMode.plain, False)]
)
@pytest.mark.asyncio
async def test_progress_is_shown_on_a_terminal_only(storage, tmp_path, mode, shows_progress):
    console.set_output_mode(mode)
    # Big enough, and taken slowly enough, for the upload to be seen part way.
    (tmp_path / "data.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    url = await storage.slow(slice_size=256 * 1024, pause=0.02)
    api = fake_api(upload_url(url, 1))
    status = StatusRecorder()

    with patch.object(console, "status", return_value=status):
        assert await run_flow(tmp_path, api) == "build-1"

    assert any("%" in (update or "") for update in status.updates) is shows_progress


NETWORK = "Check your network connection and run the command again."
STORAGE = "The storage service returned errors. Wait a minute, then run the command again."
API_BUSY = "Pipecat Cloud is busy or having trouble. Wait a minute, then run the command again."
SUPPORT = "If this keeps happening, contact support."
RESET = aiohttp.ClientOSError(errno.ECONNRESET, "v")


@pytest.mark.parametrize(
    "failure,advice",
    [
        (UploadFailure(True, 60.0, error=UploadTimedOut("send", 60)), NETWORK),
        (UploadFailure(True, 30.0, error=UploadTimedOut("connect", 30)), NETWORK),
        (UploadFailure(True, 1.0, error=RESET, phase="connecting"), NETWORK),
        (UploadFailure(True, 1.0, status=400, code="RequestTimeout"), NETWORK),
        (UploadFailure(True, 1.0, status=503, code="SlowDown"), STORAGE),
        (UploadFailure(True, 1.0, status=500, code="InternalError"), STORAGE),
        (UploadFailure(True, 1.0, status=502, url_request=True), API_BUSY),
        (UploadFailure(True, 1.0, status=429, url_request=True), API_BUSY),
        (UploadFailure(True, 1.0, url_request=True), NETWORK),
        (
            UploadFailure(True, 1.0, error=RESET, phase="sending", sent=1024, size=4096),
            f"{NETWORK} {SUPPORT}",
        ),
    ],
)
def test_the_advice_after_every_attempt_fails_fits_the_last_failure(failure, advice):
    message = _upload_failed_message(UploadResult(upload_id=None, failure=failure, attempts=3))

    assert message.startswith("Could not upload the build context after 3 attempts.")
    assert message.endswith(f"\n\n{advice}")


def test_a_failure_that_would_repeat_says_to_contact_support():
    failure = UploadFailure(False, 1.0, status=403, code="AccessDenied")

    message = _upload_failed_message(UploadResult(upload_id=None, failure=failure, attempts=1))

    assert message == (
        "Could not upload the build context. Error: HTTP 403 (AccessDenied).\n\n"
        "Run the command again. If it fails the same way, contact support."
    )
