#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""`auth login --no-wait`, the background process that finishes it, and
`auth status`.

The API and the OAuth provider are one real HTTP server on loopback. Its token
endpoint checks PKCE for real, against the challenge in the authorize URL, so a
login only succeeds with the verifier the waiter made. The lifecycle tests start
the waiter as `login --no-wait` does, as a detached process, and play the
browser's part over HTTP. The failure tests run the waiter's coroutine in this
process against the same server, so each case is quick and its logs can be read.
Only OIDC discovery is replaced: it insists on HTTPS endpoints.
"""

import asyncio
import base64
import errno
import hashlib
import json as jsonlib
import os
import signal
import site
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from loguru import logger
from typer.testing import CliRunner

# Import from source, not installed package
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pipecatcloud.cli.config as cli_config
from pipecatcloud._utils import pending_login
from pipecatcloud._utils.console_utils import console
from pipecatcloud._utils.onboarding_utils import OrganizationRef
from pipecatcloud._utils.pending_login import LoginState, WaiterLiveness
from pipecatcloud.api import _API
from pipecatcloud.cli import login_waiter
from pipecatcloud.cli.api import API
from pipecatcloud.cli.commands import auth
from pipecatcloud.cli.entry_point import entrypoint_cli_typer
from pipecatcloud.exception import ConfigError

runner = CliRunner()

SRC = str(Path(__file__).parent.parent / "src")

CLIENT_ID = "cli-client"
SCOPES = "openid profile email offline_access"
ORGS = "/v1/organizations"
USERS = "/v1/users"
READY = {
    "paymentMethodOnFile": True,
    "trialActive": False,
    "billingReady": True,
    "billingUrl": None,
}
NOT_READY = {
    "paymentMethodOnFile": False,
    "trialActive": False,
    "billingReady": False,
    "billingUrl": None,
}
POSIX = os.name != "nt"
# Windows process creation flags.
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008


def billing_path(org: str) -> str:
    return f"/v1/organizations/{org}/billing/status"


def org_list(*orgs: tuple[str, str]) -> tuple[int, dict]:
    return 200, {"organizations": [{"name": n, "verboseName": v} for n, v in orgs]}


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def query_of(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}


def port_of(authorize_url: str) -> int:
    port = urllib.parse.urlparse(query_of(authorize_url)["redirect_uri"]).port
    assert port is not None
    return port


# ---- The fake Pipecat Cloud API and OAuth provider


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - http.server's spelling
        self._answer()

    def do_POST(self):  # noqa: N802
        self._answer()

    def log_message(self, *_args):
        """Quiet: the tests assert on the CLI's output."""

    def _answer(self):
        fake: FakeServer = self.server.fake  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = self.path.split("?", 1)[0]
        is_json = self.headers.get("Content-Type", "").startswith("application/json")
        fake.requests.append(
            {
                "method": self.command,
                "path": path,
                "auth": self.headers.get("Authorization"),
                "json": jsonlib.loads(body) if body and is_json else None,
            }
        )
        if fake.on_request:
            fake.on_request(self.command, path)
        if self.command == "POST" and path == "/oauth/token":
            status, payload = fake.token(urllib.parse.parse_qs(body.decode()))
        elif self.command == "GET" and path == "/auth/config":
            status, payload = 200, {"issuer": fake.base, "client_id": CLIENT_ID, "scopes": SCOPES}
        else:
            status, payload = fake.answer(self.command, path)
        raw = jsonlib.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeServer:
    """Pipecat Cloud's API and its OAuth provider."""

    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.fake = self  # type: ignore[attr-defined]
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.requests: list[dict] = []
        self.routes: dict[tuple[str, str], list] = {}
        # Codes the provider issued: code -> (challenge, redirect_uri).
        self.issued: dict[str, tuple[str, str]] = {}
        # Every PKCE verifier the token endpoint was sent.
        self.verifiers: list[str] = []
        self.token_failure: tuple[int, dict] | None = None
        self.on_exchange = None
        # Called with each request's method and path before it is answered.
        self.on_request = None
        self.access_token = "browser-token"
        self._codes = 0
        # Refreshing: the refresh token the provider takes now, each one sent,
        # whether it hands out a new one each time, and how long it takes.
        self.live_refresh: str | None = "a-refresh"
        self.refreshes: list[str | None] = []
        self.rotate = True
        self.refresh_seconds = 0.0
        self._refreshed = 0
        self._refresh_lock = threading.Lock()

    def route(self, method: str, path: str, *answers) -> None:
        """Answer the route with each answer in turn, the last for good."""
        self.routes[(method, path)] = list(answers)

    def answer(self, method: str, path: str) -> tuple[int, dict]:
        queue = self.routes.get((method, path))
        if not queue:
            return 404, {"error": "Not found", "code": "404"}
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def sent(self, method: str, path: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == method and r["path"] == path]

    def token(self, form: dict) -> tuple[int, dict]:
        def field(key):
            return (form.get(key) or [None])[0]

        if field("grant_type") == "refresh_token":
            return self.refresh(field("refresh_token"), field("client_id"))
        verifier = field("code_verifier")
        if verifier:
            self.verifiers.append(verifier)
        if self.on_exchange:
            self.on_exchange()
        if self.token_failure:
            return self.token_failure
        issued = self.issued.pop(field("code") or "", None)
        if (
            field("grant_type") != "authorization_code"
            or field("client_id") != CLIENT_ID
            or issued is None
            or field("redirect_uri") != issued[1]
            or s256(verifier or "") != issued[0]
        ):
            return 400, {"error": "invalid_grant"}
        return 200, {
            "access_token": self.access_token,
            "refresh_token": "browser-refresh",
            "expires_in": 3600,
            "token_type": "Bearer",
        }

    def refresh(self, refresh_token: str | None, client_id: str | None) -> tuple[int, dict]:
        """A provider that may rotate refresh tokens: each is taken once, and one
        sent again revokes the sign-in."""
        with self._refresh_lock:
            self.refreshes.append(refresh_token)
            if client_id != CLIENT_ID or not refresh_token or refresh_token != self.live_refresh:
                self.live_refresh = None
                answer: tuple[int, dict] = (400, {"error": "invalid_grant"})
            else:
                self._refreshed += 1
                tokens = {
                    "access_token": f"a-refreshed-{self._refreshed}",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
                if self.rotate:
                    self.live_refresh = tokens["refresh_token"] = f"a-refresh-{self._refreshed}"
                answer = (200, tokens)
        time.sleep(self.refresh_seconds)
        return answer

    @property
    def discovery(self) -> dict:
        return {
            "issuer": self.base,
            "authorization_endpoint": f"{self.base}/oauth/authorize",
            "token_endpoint": f"{self.base}/oauth/token",
        }

    def authorize(self, url: str, **override: str) -> str:
        """The provider's side of the developer signing in: issue a code for this
        login, and return where it sends the browser back to."""
        query = query_of(url)
        assert url.startswith(self.discovery["authorization_endpoint"])
        assert query["client_id"] == CLIENT_ID
        assert query["code_challenge_method"] == "S256"
        assert query["scope"] == SCOPES
        self._codes += 1
        code = f"code-{self._codes}"
        self.issued[code] = (query["code_challenge"], query["redirect_uri"])
        answer = {"code": code, "state": query["state"], **override}
        return f"{query['redirect_uri']}?{urllib.parse.urlencode(answer)}"


@pytest.fixture
def fake():
    server = FakeServer()
    thread = threading.Thread(
        target=server.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        with patch.dict(os.environ, {"PIPECAT_API_HOST": server.base}):
            yield server
    finally:
        server.server.shutdown()
        server.server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def config_file(tmp_path, monkeypatch, fake):
    """A credentials file of the test's own, not signed in, in a directory of its
    own: the background login's files go beside it."""
    path = tmp_path / "config" / "pipecatcloud.toml"
    path.parent.mkdir()
    path.write_text("")
    path.chmod(0o600)
    monkeypatch.setattr(cli_config, "user_config_path", str(path))
    monkeypatch.setattr(cli_config, "user_config", cli_config._read_user_config())
    monkeypatch.setattr(API, "token", None)
    for name in ("PIPECAT_ORG", "PIPECAT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auth, "_fetch_oidc_discovery", AsyncMock(return_value=fake.discovery))
    monkeypatch.setattr(auth, "_open_url", lambda _url: False)
    return path


def write_config(path: Path, text: str, monkeypatch) -> None:
    path.write_text(text)
    monkeypatch.setattr(cli_config, "user_config", cli_config._read_user_config())


def stored(path: Path) -> dict:
    import tomllib

    return tomllib.loads(path.read_text())


@dataclass
class Spawned:
    command: list[str]
    env: dict[str, str]
    process: subprocess.Popen


class Waiters:
    def __init__(self):
        self.started: list[Spawned] = []
        self.params: list[dict] = []

    def wait_for_exit(self, index: int = -1, timeout: float = 20) -> int:
        return self.started[index].process.wait(timeout=timeout)


@pytest.fixture
def waiters(monkeypatch, config_file, callback_ports):
    """Every waiter started, with its command, environment and what it was sent on
    stdin. Each is stopped at the end: asked first, as a new login asks it, since on
    Windows the process started can be a launcher that runs the interpreter."""
    seen = Waiters()
    real_popen = pending_login._popen
    real_start = pending_login.start_waiter

    def popen(command, **kwargs):
        process = real_popen(command, **kwargs)
        seen.started.append(Spawned(list(command), dict(kwargs["env"]), process))
        return process

    def start_waiter(params, *args, **kwargs):
        seen.params.append(dict(params))
        return real_start(params, *args, **kwargs)

    monkeypatch.setattr(pending_login, "_popen", popen)
    monkeypatch.setattr(pending_login, "start_waiter", start_waiter)
    yield seen
    pending_login.cancel_pending_login(wait_seconds=10)
    for spawned in seen.started:
        if spawned.process.poll() is None:
            spawned.process.kill()
        try:
            spawned.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def invoke(*args: str, output: str = "json"):
    # Json mode points the console at the runner's stderr, which closes with the
    # run; a second run in the same test starts from the console's defaults.
    console._explicit_output_mode = None
    console._file = None
    return runner.invoke(entrypoint_cli_typer, ["--output", output, "auth", *args])


def status_json() -> dict:
    result = invoke("status")
    assert result.exit_code == 0, result.output
    return jsonlib.loads(result.stdout)


def state_text() -> str | None:
    # Read under the lock, as the CLI does: on Windows a file open for reading
    # can't be replaced.
    with pending_login.state_lock():
        try:
            return Path(pending_login.state_path()).read_text()
        except FileNotFoundError:
            return None


def state_json() -> dict | None:
    text = state_text()
    return jsonlib.loads(text) if text else None


def eventually(check, timeout: float = 20.0):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.05)


_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def browser_opens(url: str) -> str:
    """The browser follows a link; returns the page it shows."""
    with _NO_PROXY.open(url, timeout=60) as response:
        return response.read().decode()


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if POSIX:
            # As a server binds it: a connection the waiter closed may linger.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def assert_nothing_listens(port: int) -> None:
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=5).close()


_CALLBACK_PORTS_LOCK = os.path.join(tempfile.gettempdir(), "pipecatcloud-tests-callback-ports.lock")


@pytest.fixture
def callback_ports():
    """The callback ports, 8400-8404, for this test alone. These tests assert which
    port a login takes and that it lets go of it, so test runs in other worktrees
    take turns through a lock file, and a test skips when something else, such as
    a real login, holds one of the ports."""
    fd = pending_login._open_lock_file(_CALLBACK_PORTS_LOCK)
    try:
        deadline = time.monotonic() + 300
        while not pending_login._try_lock(fd):
            if time.monotonic() > deadline:
                pytest.skip("another test run held the callback ports for 5 minutes")
            time.sleep(0.1)
        try:
            deadline = time.monotonic() + 5
            while busy := [p for p in auth.CALLBACK_PORTS if not port_is_free(p)]:
                if time.monotonic() > deadline:
                    pytest.skip(f"callback ports in use by something else: {busy}")
                time.sleep(0.1)
            yield
        finally:
            pending_login._unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def all_callback_ports_taken():
    sockets = []
    try:
        for port in auth.CALLBACK_PORTS:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sockets.append(sock)
            if POSIX:
                # As a server binds it: a connection a test closed may linger.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
            sock.listen()
        yield
    finally:
        for sock in sockets:
            sock.close()


# ---- The whole lifecycle, with a real background process


class TestBackgroundLoginLifecycle:
    def test_start_sign_in_store_and_report(self, fake, config_file, waiters):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, READY))

        result = invoke("login", "--no-wait")

        assert result.exit_code == 0, result.output
        started = jsonlib.loads(result.stdout)
        assert set(started) == {
            "status",
            "url",
            "started_at",
            "expires_at",
            "opened_browser",
            "check_command",
            "token_source",
        }
        assert started["status"] == "pending"
        assert started["token_source"] == "stored"
        assert started["opened_browser"] is False
        assert started["check_command"] == "pipecat cloud --output json auth status"
        assert started["url"].startswith(fake.discovery["authorization_endpoint"])
        assert started["expires_at"].endswith("Z")
        port = port_of(started["url"])
        assert port in auth.CALLBACK_PORTS

        # It returned, and the login waits in the background, recorded as pending.
        process = waiters.started[0].process
        assert process.poll() is None
        pending_text = state_text()
        pending = jsonlib.loads(pending_text or "null")
        assert pending["status"] == "pending"
        assert pending["url"] == started["url"]
        assert pending["pid"] != os.getpid()
        if POSIX:
            assert stat.S_IMODE(os.stat(pending_login.state_path()).st_mode) == 0o600

        report = status_json()
        assert report["login"]["status"] == "pending"
        assert report["login"]["url"] == started["url"]
        assert report["login"]["expires_at"] == started["expires_at"]
        assert report["signed_in"] is False
        assert report["next_command"] is None

        # The developer signs in. The page says how it went once it is stored.
        page = browser_opens(fake.authorize(started["url"]))
        assert "Signed in to Pipecat Cloud" in page

        assert waiters.wait_for_exit() == 0
        saved = stored(config_file)
        assert saved["token"] == "browser-token"
        assert saved["refresh_token"] == "browser-refresh"
        assert saved["org"] == "acme"
        # The organizations were read with the new sign-in.
        assert fake.sent("GET", ORGS)[0]["auth"] == "Bearer browser-token"
        assert_nothing_listens(port)
        assert list(config_file.parent.glob("*.login-*.lock")) == []

        report = status_json()
        assert report == {
            "login": {
                "status": "succeeded",
                "url": None,
                "started_at": started["started_at"],
                "expires_at": started["expires_at"],
                "finished_at": report["login"]["finished_at"],
                "reason": None,
                "message": None,
            },
            "signed_in": True,
            "auth_method": "oauth",
            "token_source": "stored",
            "organization": {"name": "acme", "verbose_name": "Acme"},
            "has_org": True,
            "billing": {
                "payment_method_on_file": True,
                "trial_active": False,
                "billing_ready": True,
            },
            "billing_url": "https://pipecat.daily.co/acme/settings/billing",
            "next_command": None,
            "account_error": None,
            "organization_source": "stored",
            "unusable_stored_organization": None,
        }
        assert report["login"]["finished_at"].endswith("Z")

        # The secrets never left the background process.
        [verifier] = fake.verifiers
        oauth_state = query_of(started["url"])["state"]
        spawned = waiters.started[0]
        for secret in (verifier, oauth_state):
            assert secret not in " ".join(spawned.command)
            assert not any(secret in value for value in spawned.env.values())
            assert secret not in jsonlib.dumps(waiters.params)
        assert verifier not in (pending_text or "")
        assert verifier not in (state_text() or "")
        # `state` is in the state file only inside the URL, while it is pending.
        assert oauth_state not in jsonlib.dumps({**pending, "url": None})
        assert oauth_state not in (state_text() or "")

    def test_expiry_releases_the_port_and_reads_expired(self, fake, config_file, waiters):
        with patch.object(auth, "LOGIN_TIMEOUT_SECONDS", 1):
            result = invoke("signup", "--no-wait")
        assert result.exit_code == 0, result.output
        port = port_of(jsonlib.loads(result.stdout)["url"])

        assert waiters.wait_for_exit() == 0

        assert port_is_free(port)
        assert list(config_file.parent.glob("*.login-*.lock")) == []
        recorded = state_json() or {}
        assert recorded["status"] == "expired"
        assert recorded["reason"] == "timed_out"
        assert recorded["url"] is None
        report = status_json()
        assert report["login"]["status"] == "expired"
        assert report["login"]["reason"] == "timed_out"
        assert report["signed_in"] is False
        # Another background login: a command that waits would outlast the agent's shell.
        assert report["next_command"] == "pipecat cloud auth login --no-wait"
        assert config_file.read_text() == ""

    def test_a_new_login_stops_the_pending_one_and_its_link(self, fake, config_file, waiters):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        first = jsonlib.loads(invoke("login", "--no-wait").stdout)
        first_nonce = (state_json() or {})["nonce"]

        second_result = invoke("login", "--no-wait")

        assert second_result.exit_code == 0, second_result.output
        second = jsonlib.loads(second_result.stdout)
        assert waiters.wait_for_exit(0) == 0
        assert not pending_login.waiter_running(first_nonce)
        recorded = state_json() or {}
        assert recorded["nonce"] != first_nonce
        assert recorded["url"] == second["url"]
        # The second login listens elsewhere, so the first link reaches nothing.
        assert port_of(second["url"]) != port_of(first["url"])
        with pytest.raises(urllib.error.URLError):
            browser_opens(fake.authorize(first["url"]))
        assert "token" not in stored(config_file)
        assert fake.verifiers == []

        # The new one still completes.
        assert "Signed in" in browser_opens(fake.authorize(second["url"]))
        assert waiters.wait_for_exit(1) == 0
        assert stored(config_file)["token"] == "browser-token"
        assert status_json()["login"]["status"] == "succeeded"

    def test_a_waiter_that_crashed_reads_as_failed(self, fake, config_file, waiters):
        invoke("login", "--no-wait")
        recorded = state_json() or {}
        assert recorded["status"] == "pending"

        # The interpreter that runs it, by the pid it recorded: our own child here.
        os.kill(recorded["pid"], getattr(signal, "SIGKILL", signal.SIGTERM))
        waiters.wait_for_exit()

        report = status_json()
        assert report["login"]["status"] == "failed"
        assert report["login"]["reason"] == "waiter_exited"
        assert report["login"]["url"] is None
        assert report["next_command"] == "pipecat cloud auth login --no-wait"
        # Recorded, so it reads the same next time.
        assert (state_json() or {})["status"] == "failed"

    def test_a_blocking_login_stops_the_background_one_first(
        self, fake, config_file, waiters, monkeypatch
    ):
        first = jsonlib.loads(invoke("login", "--no-wait").stdout)
        nonce = (state_json() or {})["nonce"]
        seen = {}

        async def start_callback_server(expected_state, avoid_port=None, page=None):
            seen["avoid_port"] = avoid_port
            seen["waiter_running"] = pending_login.waiter_running(nonce)
            seen["state"] = state_text()
            future = asyncio.get_running_loop().create_future()
            future.set_result((None, expected_state, "access_denied"))
            server = MagicMock()
            server.cleanup = AsyncMock()
            return server, 8400, future

        monkeypatch.setattr(auth, "_start_callback_server", start_callback_server)
        result = invoke("login", output="plain")

        assert result.exit_code == 1
        assert seen == {
            "avoid_port": port_of(first["url"]),
            "waiter_running": False,
            "state": None,
        }
        assert waiters.wait_for_exit() == 0

    def test_logout_stops_a_pending_login(self, fake, config_file, waiters, monkeypatch):
        write_config(config_file, 'token = "old-token"\n', monkeypatch)
        invoke("login", "--no-wait")
        nonce = (state_json() or {})["nonce"]

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        assert not pending_login.waiter_running(nonce)
        assert state_text() is None
        assert waiters.wait_for_exit() == 0

    def test_logout_with_no_stored_sign_in_still_stops_a_pending_login(
        self, fake, config_file, waiters
    ):
        invoke("login", "--no-wait")
        nonce = (state_json() or {})["nonce"]

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        assert "Stopped the login waiting in the background" in result.output
        assert not pending_login.waiter_running(nonce)
        assert state_text() is None
        assert waiters.wait_for_exit() == 0

    def test_logout_revokes_the_stored_sign_in_with_its_own_token(
        self, fake, config_file, monkeypatch
    ):
        # PIPECAT_TOKEN can be another account's: the stored session is revoked with
        # the stored token, and the variable stays in use.
        write_config(
            config_file, 'token = "file-token"\nrefresh_token = "file-refresh"\n', monkeypatch
        )
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")
        fake.route("POST", "/auth/logout", (200, {}))

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        [revocation] = fake.sent("POST", "/auth/logout")
        assert revocation["auth"] == "Bearer file-token"
        assert revocation["json"] == {"refresh_token": "file-refresh"}
        assert not config_file.exists()
        assert "PIPECAT_TOKEN is still set" in result.output

    def test_logout_with_only_pipecat_token_has_nothing_to_remove(
        self, fake, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")

        result = invoke("logout")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "not_signed_in"
        assert "No sign-in is stored on this computer" in error["error"]
        assert fake.sent("POST", "/auth/logout") == []

    def test_logout_signed_out_writes_the_same_error_object(self, fake, config_file):
        result = invoke("logout")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "not_signed_in"
        assert "You are not logged in" in error["error"]

    @pytest.mark.parametrize(
        "at_start",
        ["", 'token = "old-token"\nrefresh_token = "old-refresh"\n'],
        ids=["no_earlier_sign_in", "an_earlier_sign_in"],
    )
    def test_logout_removes_a_sign_in_a_background_login_stored_after_it_started(
        self, fake, config_file, monkeypatch, at_start
    ):
        write_config(config_file, at_start, monkeypatch)
        fake.route("POST", "/auth/logout", (200, {}))

        def login_finished_first():
            config_file.write_text('token = "new-token"\nrefresh_token = "new-refresh"\n')
            return None

        monkeypatch.setattr(pending_login, "cancel_pending_login", login_finished_first)

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        assert [r["auth"] for r in fake.sent("POST", "/auth/logout")] == ["Bearer new-token"]
        assert not config_file.exists()

    def test_using_a_personal_access_token_stops_a_pending_login(
        self, fake, config_file, waiters, monkeypatch
    ):
        import getpass

        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        invoke("login", "--no-wait")
        nonce = (state_json() or {})["nonce"]
        monkeypatch.setattr(getpass, "getpass", lambda _prompt="": "pcc_pat_0123456789abcdef")

        result = invoke("use-pat", output="plain")

        assert result.exit_code == 0, result.output
        assert not pending_login.waiter_running(nonce)
        assert state_text() is None
        assert waiters.wait_for_exit() == 0
        assert stored(config_file)["token"] == "pcc_pat_0123456789abcdef"

    @pytest.mark.skipif(not POSIX, reason="a shell script stands in for xdg-open")
    def test_json_stays_pure_when_the_browser_launcher_writes_and_lingers(
        self, fake, config_file, callback_ports, tmp_path
    ):
        """On Linux the browser launcher (xdg-open) and the browser it starts inherit
        the CLI's stdout and stderr. Here a stand-in writes to both, and leaves a
        process behind holding them, as a browser started for the link does."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        lingering = tmp_path / "lingering.pid"
        opener = bin_dir / "xdg-open"
        opener.write_text(
            "#!/bin/sh\n"
            'echo "Opening in existing browser session."\n'
            'echo "launcher warning" >&2\n'
            "sleep 60 &\n"
            f'echo $! > "{lingering}"\n'
        )
        opener.chmod(0o755)
        script = tmp_path / "run_cli.py"
        script.write_text(
            "import json, sys\n"
            "from unittest.mock import AsyncMock\n"
            "from pipecatcloud.cli.commands import auth\n"
            "auth._fetch_oidc_discovery = AsyncMock(return_value=json.loads(sys.argv[1]))\n"
            "from pipecatcloud.cli.entry_point import entrypoint_cli_typer\n"
            'entrypoint_cli_typer(["--output", "json", "auth", "login", "--no-wait"], '
            'prog_name="pipecat")\n'
        )
        env = {
            **os.environ,
            "BROWSER": "xdg-open",
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "PIPECAT_CONFIG_PATH": str(config_file),
            "PYTHONPATH": SRC,
        }
        for name in ("WSL_DISTRO_NAME", "WSL_INTEROP", "PIPECAT_OUTPUT"):
            env.pop(name, None)

        try:
            # A command whose output is captured returns once its stdout closes:
            # with the launcher's process holding it, not for a minute.
            result = subprocess.run(
                [sys.executable, str(script), jsonlib.dumps(fake.discovery)],
                env=env,
                cwd=str(tmp_path),
                capture_output=True,
                timeout=30,
            )

            assert result.returncode == 0, result.stderr
            assert lingering.exists()  # The launcher ran.
            payload = jsonlib.loads(result.stdout)  # One JSON object, and nothing else.
            assert payload["status"] == "pending"
            assert b"Opening in existing browser session" not in result.stdout + result.stderr
            assert b"launcher warning" not in result.stderr
        finally:
            if lingering.exists():
                try:
                    os.kill(int(lingering.read_text()), signal.SIGKILL)
                except (ValueError, ProcessLookupError):
                    pass
            stopped = pending_login.cancel_pending_login(wait_seconds=10)
            if stopped is not None:
                assert not pending_login.waiter_running(stopped.nonce)


class TestStartingTheBackgroundLogin:
    def test_human_output_gives_the_link_the_wait_and_the_check(self, fake, config_file, waiters):
        result = invoke("login", "--no-wait", output="plain")

        assert result.exit_code == 0, result.output
        url = (state_json() or {})["url"]
        lines = result.output.splitlines()
        # The link on a line of its own, whole, to copy.
        assert url in lines
        assert "Open this link in a browser" in result.output
        assert "waits up to 10 minutes, until" in result.output
        assert "pipecat cloud auth status" in result.output

    def test_says_nothing_of_pipecat_token_when_it_is_not_set(self, fake, config_file, waiters):
        result = invoke("login", "--no-wait", output="plain")

        assert result.exit_code == 0, result.output
        assert "PIPECAT_TOKEN" not in result.output

    def test_with_pipecat_token_set_it_says_the_variable_stays_in_use(
        self, fake, config_file, waiters, monkeypatch
    ):
        # The background process stores the sign-in later, with no terminal to
        # say it on; this shell is where the variable is set.
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")

        result = invoke("login", "--no-wait", output="plain")

        assert result.exit_code == 0, result.output
        assert (
            "PIPECAT_TOKEN is set, so commands in this shell keep using it, not the sign-in "
            "this login stores, until you unset it."
        ) in result.output
        assert "PIPECAT_ORG" not in result.output

    def test_json_names_the_token_source_and_the_words_go_to_stderr(
        self, fake, config_file, waiters, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")
        monkeypatch.setenv("PIPECAT_ORG", "env-org")

        result = invoke("login", "--no-wait")

        assert result.exit_code == 0, result.output
        started = jsonlib.loads(result.stdout)
        assert (started["status"], started["token_source"]) == ("pending", "environment")
        assert "PIPECAT_TOKEN is set" in result.stderr
        assert "Unset PIPECAT_ORG too" in result.stderr

    def test_says_when_it_opened_the_browser(self, fake, config_file, waiters, monkeypatch):
        opened = []
        monkeypatch.setattr(auth, "_open_url", lambda url: opened.append(url) or True)

        result = invoke("login", "--no-wait")

        payload = jsonlib.loads(result.stdout)
        assert payload["opened_browser"] is True
        assert opened == [payload["url"]]

    def test_no_auth_configuration_starts_nothing(self, fake, config_file, waiters, monkeypatch):
        monkeypatch.setattr(
            auth, "_fetch_oauth_config", AsyncMock(side_effect=RuntimeError("unreachable"))
        )

        result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        assert jsonlib.loads(result.stdout)["error"]["reason"] == "auth_config_unavailable"
        assert waiters.started == []

    def test_a_waiter_that_fails_to_start_is_reported(
        self, fake, config_file, waiters, monkeypatch
    ):
        monkeypatch.setattr(pending_login, "WAITER_MODULE", "pipecatcloud.cli.no_such_module")

        result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "waiter_exited"
        assert "exited before it started" in error["error"]
        assert "run pipecat cloud auth login without --no-wait" in error["error"]
        assert state_text() is None

    def test_the_waiter_is_started_detached_from_the_terminal(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pending_login, "_popen", lambda command, **kwargs: calls.append(kwargs) or "process"
        )

        monkeypatch.setattr(sys, "platform", "linux")
        pending_login._spawn(["python"], {}, ".")
        monkeypatch.setattr(sys, "platform", "win32")
        pending_login._spawn(["python"], {}, ".")

        posix, windows = calls
        assert posix["start_new_session"] is True
        assert "creationflags" not in posix
        # A console without a window, its own process group, out of the terminal's job.
        assert windows["creationflags"] == CREATE_NO_WINDOW | 0x00000200 | 0x01000000
        # Not DETACHED_PROCESS: a launcher started with no console starts the
        # interpreter in a console window of its own (and Windows ignores
        # CREATE_NO_WINDOW beside it).
        assert not windows["creationflags"] & DETACHED_PROCESS
        assert "start_new_session" not in windows
        for kwargs in calls:
            assert kwargs["stdin"] == subprocess.PIPE
            assert kwargs["stdout"] == subprocess.PIPE
            assert kwargs["stderr"] == subprocess.DEVNULL

    def test_on_windows_a_job_that_refuses_breakaway_still_starts_it(self, monkeypatch):
        calls = []

        def popen(command, **kwargs):
            calls.append(kwargs["creationflags"])
            if kwargs["creationflags"] & 0x01000000:
                raise PermissionError(5, "Access is denied")
            return "process"

        monkeypatch.setattr(pending_login, "_popen", popen)
        monkeypatch.setattr(sys, "platform", "win32")

        assert pending_login._spawn(["python"], {}, ".") == "process"
        assert calls == [CREATE_NO_WINDOW | 0x00000200 | 0x01000000, CREATE_NO_WINDOW | 0x00000200]

    def test_its_environment_finds_this_package_without_shadowing_the_standard_library(
        self, monkeypatch
    ):
        import pipecatcloud

        root = os.path.dirname(os.path.dirname(os.path.abspath(pipecatcloud.__file__)))
        monkeypatch.setenv("PYTHONPATH", "elsewhere")

        monkeypatch.setattr(pending_login, "_site_directories", lambda: set())
        assert pending_login._waiter_environment()["PYTHONPATH"] == root + os.pathsep + "elsewhere"

        monkeypatch.setattr(
            pending_login, "_site_directories", lambda: {pending_login._same_path(root)}
        )
        assert pending_login._waiter_environment()["PYTHONPATH"] == "elsewhere"

    def test_its_environment_drops_empty_path_entries(self, monkeypatch):
        """An empty entry is the working directory, which -P keeps off the path."""
        import pipecatcloud

        root = os.path.dirname(os.path.dirname(os.path.abspath(pipecatcloud.__file__)))
        monkeypatch.setattr(
            pending_login, "_site_directories", lambda: {pending_login._same_path(root)}
        )

        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["", "elsewhere", ""]))
        assert pending_login._waiter_environment()["PYTHONPATH"] == "elsewhere"
        monkeypatch.setenv("PYTHONPATH", os.pathsep)
        assert "PYTHONPATH" not in pending_login._waiter_environment()

    def test_a_site_directory_reached_through_a_symlink_is_still_one(self, monkeypatch, tmp_path):
        import pipecatcloud

        root = os.path.dirname(os.path.dirname(os.path.abspath(pipecatcloud.__file__)))
        link = tmp_path / "site-packages"
        try:
            link.symlink_to(root, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("this system can't make a symlink")
        monkeypatch.setattr(site, "getsitepackages", lambda: [str(link)])
        monkeypatch.setattr(site, "getusersitepackages", lambda: str(tmp_path / "user-site"))
        monkeypatch.delenv("PYTHONPATH", raising=False)

        assert "PYTHONPATH" not in pending_login._waiter_environment()

    def test_its_environment_names_the_credentials_file_in_full(self, config_file):
        env = pending_login._waiter_environment()
        assert env["PIPECAT_CONFIG_PATH"] == str(config_file)
        assert os.path.isabs(env["PIPECAT_CONFIG_PATH"])

    def test_waiting_for_an_answer_gives_up(self):
        read_fd, write_fd = os.pipe()
        stream = os.fdopen(read_fd, "rb")
        try:
            assert pending_login._read_line(stream, 0.1) is None
        finally:
            # The end of the pipe lets the reader go; then the stream can close.
            os.close(write_fd)
            stream.close()

    def test_a_directory_it_cant_create_is_reported(self, fake, config_file, waiters, tmp_path):
        blocker = tmp_path / "a-file"
        blocker.write_text("")
        with patch.object(cli_config, "user_config_path", str(blocker / "cfg" / "pc.toml")):
            result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert "run pipecat cloud auth login without --no-wait" in error["error"]
        assert waiters.started == []

    def test_no_free_port_is_reported(self, fake, config_file, waiters):
        with all_callback_ports_taken():
            result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "no_port"
        assert "run pipecat cloud auth login without --no-wait" in error["error"]
        assert waiters.wait_for_exit() == 1
        assert state_text() is None

    def test_a_waiter_that_doesnt_answer_in_time_is_stopped_and_can_never_begin(
        self, config_file, monkeypatch
    ):
        """On Windows the process started can be a launcher, and killing it may leave
        the interpreter behind it running. That waiter can never record itself as
        pending: its start is recorded as failed, under its nonce."""
        started: list[subprocess.Popen] = []
        real_popen = pending_login._popen

        def popen(_command, **kwargs):
            # Never answers.
            process = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
            started.append(process)
            return process

        monkeypatch.setattr(pending_login, "_popen", popen)

        with pytest.raises(pending_login.WaiterStartError) as raised:
            pending_login.start_waiter({"protocol": pending_login.WAITER_PROTOCOL}, timeout=0.5)

        assert raised.value.reason == "start_timeout"
        [process] = started
        assert process.poll() is not None  # Killed, and waited for.
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "start_timeout")
        assert pending_login.begin(a_login(nonce=recorded["nonce"])) is False
        assert (state_json() or {})["status"] == "failed"

    def test_a_cancel_that_cant_take_the_lock_starts_nothing(
        self, fake, config_file, stuck_state, monkeypatch
    ):
        spawned = []
        monkeypatch.setattr(pending_login, "_popen", lambda *a, **k: spawned.append(a))

        result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert "Could not stop the login waiting in the background" in error["error"]
        assert spawned == []


# ---- How a background login ends, run in this process


def waiter_params(fake: FakeServer, timeout: float = 60) -> dict:
    return {
        "protocol": pending_login.WAITER_PROTOCOL,
        "authorize_endpoint": fake.discovery["authorization_endpoint"],
        "token_endpoint": fake.discovery["token_endpoint"],
        "client_id": CLIENT_ID,
        "scopes": SCOPES,
        "timeout_seconds": timeout,
        "nonce": pending_login.new_nonce(),
    }


async def start_waiter_here(params: dict, record_start: bool = True) -> tuple[asyncio.Task, dict]:
    """Run a waiter in this process, recording its start first as the CLI does."""
    if record_start:
        pending_login.record_start(params["nonce"])
    answered: asyncio.Future = asyncio.get_running_loop().create_future()

    def answer(message: dict) -> None:
        if not answered.done():
            answered.set_result(message)

    task = asyncio.create_task(login_waiter.run(params, answer))
    return task, await asyncio.wait_for(answered, 10)


async def browser_visits(url: str) -> tuple[int, str]:
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            return response.status, await response.text()


async def browser_opens_async(url: str) -> str:
    return (await browser_visits(url))[1]


@pytest.fixture
def debug_log():
    lines: list[str] = []
    handler = logger.add(lambda m: lines.append(str(m)), level="DEBUG", format="{message}")
    yield lines
    logger.remove(handler)


@pytest.mark.usefixtures("callback_ports")
class TestHowABackgroundLoginEnds:
    @pytest.mark.asyncio
    async def test_success_stores_the_sign_in_and_keeps_the_secrets(
        self, fake, config_file, debug_log
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))
        task, answer = await start_waiter_here(waiter_params(fake))
        assert answer["ok"] is True
        pending_text = state_text() or ""

        page = await browser_opens_async(fake.authorize(answer["url"]))

        assert await asyncio.wait_for(task, 10) == 0
        assert "Signed in to Pipecat Cloud" in page
        # Named, so a sign-in to someone else's account shows.
        assert "Your active organization is Acme (acme)." in page
        assert "pipecat cloud auth logout" in page
        saved = stored(config_file)
        assert (saved["token"], saved["org"]) == ("browser-token", "acme")
        recorded = state_json() or {}
        assert recorded["status"] == "succeeded"
        assert recorded["organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert recorded["has_org"] is True
        [verifier] = fake.verifiers
        oauth_state = query_of(answer["url"])["state"]
        logged = "\n".join(debug_log)
        for secret in (verifier, oauth_state):
            assert secret not in logged
            assert secret not in (state_text() or "")
            assert secret not in jsonlib.dumps({k: v for k, v in answer.items() if k != "url"})
        assert verifier not in pending_text
        assert verifier not in answer["url"]

    @pytest.mark.asyncio
    async def test_keeps_the_active_organization_the_account_has(
        self, fake, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old"\norg = "beta"\n', monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme"), ("beta", "Beta")))
        task, answer = await start_waiter_here(waiter_params(fake))

        await browser_opens_async(fake.authorize(answer["url"]))

        await asyncio.wait_for(task, 10)
        assert stored(config_file)["org"] == "beta"

    @pytest.mark.asyncio
    async def test_an_account_with_no_organization_is_signed_in_without_one(
        self, fake, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old"\norg = "someone-elses"\n', monkeypatch)
        fake.route("GET", ORGS, org_list())
        task, answer = await start_waiter_here(waiter_params(fake))

        page = await browser_opens_async(fake.authorize(answer["url"]))

        await asyncio.wait_for(task, 10)
        assert "no organization yet" in page
        saved = stored(config_file)
        assert saved["token"] == "browser-token"
        assert "org" not in saved
        recorded = state_json() or {}
        assert (recorded["status"], recorded["organization"], recorded["has_org"]) == (
            "succeeded",
            None,
            False,
        )

    @pytest.mark.asyncio
    async def test_unreadable_organizations_still_store_the_sign_in(
        self, fake, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "old"\norg = "beta"\n', monkeypatch)
        fake.route("GET", ORGS, (500, {"error": "Internal error"}))
        task, answer = await start_waiter_here(waiter_params(fake))

        await browser_opens_async(fake.authorize(answer["url"]))

        await asyncio.wait_for(task, 10)
        saved = stored(config_file)
        assert (saved["token"], saved["org"]) == ("browser-token", "beta")
        recorded = state_json() or {}
        assert recorded["status"] == "succeeded"
        assert recorded["has_org"] is None
        assert "could not be read" in recorded["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "forged",
        [{"state": "forged"}, {"state": ""}, {"error": "access_denied", "state": "forged"}],
        ids=["wrong-state", "no-state", "error-wrong-state"],
    )
    async def test_a_callback_without_its_state_is_refused_and_it_keeps_waiting(
        self, fake, config_file, forged
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        task, answer = await start_waiter_here(waiter_params(fake))
        redirect_uri = query_of(answer["url"])["redirect_uri"]

        status, page = await browser_visits(f"{redirect_uri}?{urllib.parse.urlencode(forged)}")

        assert status == 400
        assert "the sign-in that is waiting" in page
        assert (state_json() or {})["status"] == "pending"
        assert fake.verifiers == []
        assert not task.done()
        # Its own browser still finishes it.
        assert "Signed in" in await browser_opens_async(fake.authorize(answer["url"]))
        assert await asyncio.wait_for(task, 10) == 0
        assert (state_json() or {})["status"] == "succeeded"

    @pytest.mark.asyncio
    async def test_a_callback_without_a_code_fails(self, fake, config_file):
        task, answer = await start_waiter_here(waiter_params(fake))
        query = query_of(answer["url"])

        page = await browser_opens_async(f"{query['redirect_uri']}?state={query['state']}")

        assert await asyncio.wait_for(task, 10) == 0
        assert "Sign-in failed" in page
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "missing_code")
        assert config_file.read_text() == ""

    @pytest.mark.asyncio
    async def test_an_exchange_the_provider_refuses_fails(self, fake, config_file):
        fake.token_failure = (400, {"error": "invalid_grant"})
        task, answer = await start_waiter_here(waiter_params(fake))

        page = await browser_opens_async(fake.authorize(answer["url"]))

        await asyncio.wait_for(task, 10)
        assert "Sign-in failed" in page
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "exchange_failed")
        assert "status 400" in recorded["message"]
        assert config_file.read_text() == ""

    @pytest.mark.asyncio
    async def test_cancelling_in_the_browser_fails(self, fake, config_file):
        task, answer = await start_waiter_here(waiter_params(fake))
        query = query_of(answer["url"])
        callback = f"{query['redirect_uri']}?error=access_denied&state={query['state']}"

        page = await browser_opens_async(callback)

        await asyncio.wait_for(task, 10)
        assert "cancelled" in page
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "cancelled")
        assert config_file.read_text() == ""

    @pytest.mark.asyncio
    async def test_another_error_from_the_sign_in_page_fails(self, fake, config_file):
        task, answer = await start_waiter_here(waiter_params(fake))
        query = query_of(answer["url"])

        await browser_opens_async(
            f"{query['redirect_uri']}?error=server_error<script>&state={query['state']}"
        )

        await asyncio.wait_for(task, 10)
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "authorization_error")
        assert "(server_errorscript)" in recorded["message"]

    @pytest.mark.asyncio
    async def test_a_login_replaced_during_the_exchange_stores_nothing(self, fake, config_file):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        # A new sign-in starts while this one's code is being exchanged.
        fake.on_exchange = lambda: pending_login.cancel_pending_login(wait_seconds=0)
        task, answer = await start_waiter_here(waiter_params(fake))

        page = await browser_opens_async(fake.authorize(answer["url"]))

        assert await asyncio.wait_for(task, 10) == 0
        assert "out of date" in page
        assert config_file.read_text() == ""
        assert state_text() is None

    @pytest.mark.asyncio
    async def test_a_replaced_login_stops_waiting(self, fake, config_file):
        task, answer = await start_waiter_here(waiter_params(fake))

        pending_login.cancel_pending_login(wait_seconds=0)

        assert await asyncio.wait_for(task, 5) == 0
        assert port_is_free(answer["port"])
        assert state_text() is None

    @pytest.mark.asyncio
    async def test_expiry_in_this_process_too(self, fake, config_file):
        task, answer = await start_waiter_here(waiter_params(fake, timeout=0.3))

        assert await asyncio.wait_for(task, 10) == 0

        assert port_is_free(answer["port"])
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("expired", "timed_out")

    @pytest.mark.asyncio
    async def test_a_waiter_from_another_version_refuses(self, fake, config_file):
        _, answer = await start_waiter_here({**waiter_params(fake), "protocol": 99})

        assert (answer["ok"], answer["reason"]) == (False, "protocol_mismatch")
        assert (state_json() or {})["status"] == "starting"  # The CLI's, untouched.

    @pytest.mark.asyncio
    async def test_no_free_port_is_answered(self, fake, config_file):
        with all_callback_ports_taken():
            task, answer = await start_waiter_here(waiter_params(fake))
            assert await asyncio.wait_for(task, 10) == 1

        assert (answer["ok"], answer["reason"]) == (False, "no_port")
        assert (state_json() or {})["status"] == "starting"  # The CLI's, untouched.

    @pytest.mark.asyncio
    async def test_a_waiter_the_cli_gave_up_on_never_waits(self, fake, config_file):
        pending_login.record_start(NONCE)
        pending_login.abandon_start(NONCE)

        task, answer = await start_waiter_here(
            {**waiter_params(fake), "nonce": NONCE}, record_start=False
        )

        assert await asyncio.wait_for(task, 10) == 1
        assert (answer["ok"], answer["reason"]) == (False, "start_abandoned")
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "start_timeout")
        assert all(port_is_free(port) for port in auth.CALLBACK_PORTS)

    @pytest.mark.asyncio
    async def test_a_sign_in_it_cant_store_is_recorded_and_the_page_shows_no_path(
        self, fake, config_file, monkeypatch
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        path = "/home/someone/.config/pipecatcloud/pipecatcloud.toml"

        def cant_store(_sign_in):
            raise ConfigError(f"IO error when writing configuration: {path}")

        monkeypatch.setattr(auth, "_store_sign_in", cant_store)
        task, answer = await start_waiter_here(waiter_params(fake))

        page = await browser_opens_async(fake.authorize(answer["url"]))

        assert await asyncio.wait_for(task, 10) == 0
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "storing_failed")
        # For the developer, through `auth status`; not for whoever reaches the port.
        assert path in recorded["message"]
        assert "could not be stored" in page
        assert "pipecatcloud.toml" not in page
        assert "someone" not in page

    @pytest.mark.asyncio
    async def test_an_unexpected_failure_is_described_without_any_secret(
        self, fake, config_file, monkeypatch, debug_log
    ):
        task, answer = await start_waiter_here(waiter_params(fake))
        callback = fake.authorize(answer["url"])
        returned = query_of(callback)
        secret_values: list[str] = []

        async def fails(tokens):
            secret_values.extend(
                [
                    fake.verifiers[-1],
                    returned["state"],
                    returned["code"],
                    tokens["access_token"],
                    tokens["refresh_token"],
                ]
            )
            # A type named after them, the worst an exception can carry into a message.
            failure = type("Unexpected_" + "_".join(secret_values), (RuntimeError,), {})
            raise failure(" ".join(secret_values))

        monkeypatch.setattr(auth, "_read_new_sign_in", fails)

        page = await browser_opens_async(callback)

        assert await asyncio.wait_for(task, 10) == 0
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("failed", "internal_error")
        assert recorded["message"].startswith(
            "The background login failed unexpectedly (Unexpected_"
        )
        assert "[redacted]" in recorded["message"]
        assert "failed unexpectedly" in page
        logged = "\n".join(debug_log)
        assert len(secret_values) == 5
        for value in secret_values:
            assert value not in recorded["message"]
            assert value not in page
            assert value not in logged
        assert config_file.read_text() == ""

    @pytest.mark.asyncio
    async def test_a_sign_in_slow_to_finish_shows_still_signing_in(
        self, fake, config_file, monkeypatch
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        monkeypatch.setattr(auth, "CALLBACK_PAGE_WAIT_SECONDS", 0.2)
        read_new_sign_in = auth._read_new_sign_in

        async def slow(tokens):
            await asyncio.sleep(1)
            return await read_new_sign_in(tokens)

        monkeypatch.setattr(auth, "_read_new_sign_in", slow)
        task, answer = await start_waiter_here(waiter_params(fake))

        page = await browser_opens_async(fake.authorize(answer["url"]))

        assert "Still signing in" in page
        assert "pipecat cloud auth status" in page
        # Not over, so not the failure's red cross.
        assert "#a3a3a3" in page
        assert "#f87171" not in page
        assert await asyncio.wait_for(task, 10) == 0
        assert (state_json() or {})["status"] == "succeeded"

    @pytest.mark.asyncio
    async def test_a_wall_clock_change_doesnt_end_the_wait(self, fake, config_file, monkeypatch):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        real_time = time.time
        calls = []

        class JumpingClock:
            """The wall clock jumps a day ahead once the login has started."""

            monotonic = staticmethod(time.monotonic)

            @staticmethod
            def time():
                calls.append(None)
                return real_time() + (86400 if len(calls) > 1 else 0)

        monkeypatch.setattr(login_waiter, "time", JumpingClock)
        task, answer = await start_waiter_here(waiter_params(fake, timeout=60))
        await asyncio.sleep(0.6)  # Past a couple of its checks.

        assert not task.done()
        assert "Signed in" in await browser_opens_async(fake.authorize(answer["url"]))
        assert await asyncio.wait_for(task, 10) == 0
        assert (state_json() or {})["status"] == "succeeded"


class TestWhatTheBrowserIsShown:
    """The page at the edges: a link that expired, or one a newer login replaced."""

    @pytest.mark.asyncio
    async def test_a_login_past_its_deadline_says_its_link_expired(self, fake, config_file):
        login = login_waiter._Login(waiter_params(fake))
        record(a_login(nonce=login.nonce))
        never = asyncio.get_running_loop().create_future()

        title, _message, tone = await login_waiter._complete(
            login, never, "http://127.0.0.1:8400/oauth_callback", time.monotonic()
        )

        assert (title, tone) == ("This sign-in link has expired", "failure")
        recorded = state_json() or {}
        assert (recorded["status"], recorded["reason"]) == ("expired", "timed_out")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "callback",
        [("code-1", None, None), (None, None, "access_denied"), (None, None, None)],
        ids=["code", "error", "no-code"],
    )
    async def test_a_replaced_login_says_its_link_is_out_of_date(self, fake, config_file, callback):
        login = login_waiter._Login(waiter_params(fake))
        newer = a_login()
        record(newer)
        code, _state, error = callback
        arrived = asyncio.get_running_loop().create_future()
        arrived.set_result((code, login.state, error))

        title, _message, tone = await login_waiter._complete(
            login, arrived, "http://127.0.0.1:8400/oauth_callback", time.monotonic() + 60
        )

        assert (title, tone) == ("This sign-in link is out of date", "failure")
        assert (state_json() or {})["nonce"] == newer.nonce
        assert (state_json() or {})["status"] == "pending"
        assert fake.verifiers == []


# ---- auth status, in every state


def record(state: LoginState) -> None:
    with pending_login.state_lock():
        pending_login.write_state(state)


NONCE = "0123456789abcdef0123456789abcdef"
OTHER_NONCE = "fedcba9876543210fedcba9876543210"


def a_login(status: str = "pending", **fields) -> LoginState:
    now = time.time()
    values = {
        "status": status,
        "nonce": NONCE,
        "pid": 4242,
        "started_at": now - 60,
        "expires_at": now + 540,
        "url": "https://auth.example.com/authorize?state=s&code_challenge=c"
        if status == "pending"
        else None,
        "port": 8400,
        **fields,
    }
    return LoginState(**values)  # type: ignore[arg-type]


@pytest.fixture
def running_waiter(config_file):
    """A waiter that is running, as far as anyone can tell: its lock is held."""
    liveness = WaiterLiveness(NONCE)
    liveness.acquire()
    yield
    liveness.release()


@pytest.fixture
def stuck_state(config_file, monkeypatch):
    """A login recorded as pending whose state can't be changed: something else
    holds its lock for longer than the CLI waits."""
    record(a_login())
    monkeypatch.setattr(pending_login, "LOCK_TIMEOUT_SECONDS", 0.2)
    with pending_login.state_lock():
        yield


class TestAuthStatus:
    def test_nothing_at_all(self, fake, config_file):
        assert status_json() == {
            "login": {
                "status": "none",
                "url": None,
                "started_at": None,
                "expires_at": None,
                "finished_at": None,
                "reason": None,
                "message": None,
            },
            "signed_in": False,
            "auth_method": None,
            "token_source": None,
            "organization": None,
            "has_org": None,
            "billing": None,
            "billing_url": None,
            "next_command": "pipecat cloud auth login",
            "account_error": None,
            "organization_source": None,
            "unusable_stored_organization": None,
        }
        assert fake.requests == []

    def test_pending(self, fake, config_file, running_waiter):
        record(a_login())

        report = status_json()

        assert report["login"]["status"] == "pending"
        assert (
            report["login"]["url"] == "https://auth.example.com/authorize?state=s&code_challenge=c"
        )
        assert report["login"]["expires_at"].endswith("Z")
        assert report["signed_in"] is False
        assert report["next_command"] is None

    def test_pending_while_an_older_sign_in_is_stored(
        self, fake, config_file, running_waiter, monkeypatch
    ):
        write_config(config_file, 'token = "old"\norg = "acme"\n', monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, READY))
        record(a_login())

        report = status_json()

        assert report["login"]["status"] == "pending"
        assert report["signed_in"] is True
        assert report["organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert report["next_command"] is None

    def test_succeeded_with_an_organization_and_billing_not_set_up(
        self, fake, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "browser-token"\norg = "acme"\n', monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, NOT_READY))
        record(
            a_login().finished(
                "succeeded", organization=OrganizationRef("acme", "Acme"), has_org=True
            )
        )

        report = status_json()

        assert report["login"]["status"] == "succeeded"
        assert report["login"]["url"] is None
        assert report["signed_in"] is True
        assert report["has_org"] is True
        assert report["billing"] == {
            "payment_method_on_file": False,
            "trial_active": False,
            "billing_ready": False,
        }
        assert report["billing_url"] == "https://pipecat.daily.co/acme/settings/billing"
        # Billing is a page to visit, not a command.
        assert report["next_command"] is None
        assert fake.sent("GET", ORGS)[0]["auth"] == "Bearer browser-token"

    def test_succeeded_without_an_organization(self, fake, config_file, monkeypatch):
        write_config(config_file, 'token = "browser-token"\n', monkeypatch)
        fake.route("GET", ORGS, org_list())
        record(a_login().finished("succeeded", has_org=False))

        report = status_json()

        assert report["signed_in"] is True
        assert report["organization"] is None
        assert report["has_org"] is False
        assert report["billing"] is None
        assert report["billing_url"] is None
        assert report["next_command"] == "pipecat cloud auth onboard --org-name <org-id>"

    def test_a_new_account_the_api_has_no_record_of_yet(self, fake, config_file, monkeypatch):
        write_config(config_file, 'token = "browser-token"\n', monkeypatch)
        fake.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        fake.route("GET", USERS, (200, {"user": {"userId": "u1"}}))

        report = status_json()

        assert (report["signed_in"], report["has_org"]) == (True, False)
        assert report["next_command"] == "pipecat cloud auth onboard --org-name <org-id>"

    @pytest.mark.parametrize("status", ["failed", "expired"])
    def test_a_login_that_did_not_finish(self, fake, config_file, status):
        record(a_login().finished(status, "cancelled", "The sign-in was cancelled in the browser."))

        report = status_json()

        assert report["login"]["status"] == status
        assert report["login"]["reason"] == "cancelled"
        assert report["login"]["message"] == "The sign-in was cancelled in the browser."
        assert report["login"]["finished_at"].endswith("Z")
        assert report["next_command"] == "pipecat cloud auth login --no-wait"

    def test_a_crashed_waiter_before_its_expiry_reads_failed(self, fake, config_file):
        record(a_login())

        login = status_json()["login"]

        assert (login["status"], login["reason"]) == ("failed", "waiter_exited")
        assert login["message"] == pending_login.WAITER_EXITED_MESSAGE

    def test_a_crashed_waiter_after_its_expiry_reads_expired(self, fake, config_file):
        record(a_login(expires_at=time.time() - 5))

        assert status_json()["login"]["status"] == "expired"

    def test_a_waiter_running_long_past_its_expiry_reads_expired(
        self, fake, config_file, running_waiter
    ):
        record(a_login(expires_at=time.time() - pending_login.EXPIRY_GRACE_SECONDS - 5))

        assert status_json()["login"]["status"] == "expired"

    @pytest.mark.parametrize(
        "answer",
        [
            (404, {"error": "Not found"}),
            (429, {"error": "Too many requests"}),
            (500, {"error": "Internal error"}),
            (200, {"unexpected": True}),
        ],
    )
    def test_billing_that_cant_be_read_is_unknown_not_unready(
        self, fake, config_file, monkeypatch, answer
    ):
        write_config(config_file, 'token = "browser-token"\norg = "acme"\n', monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), answer)

        report = status_json()

        assert report["billing"] is None
        assert report["billing_url"] == "https://pipecat.daily.co/acme/settings/billing"

    def test_a_refused_sign_in(self, fake, config_file, monkeypatch):
        write_config(config_file, 'token = "stale"\n', monkeypatch)
        fake.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        fake.route("GET", USERS, (401, {"error": "Unauthorized", "code": "401"}))

        report = status_json()

        assert report["signed_in"] is False
        assert report["account_error"]["reason"] == "unauthorized"
        assert report["next_command"] == "pipecat cloud auth login"

    def test_an_api_that_cant_be_reached_is_unknown(self, fake, config_file, monkeypatch):
        write_config(config_file, 'token = "browser-token"\norg = "acme"\n', monkeypatch)
        fake.route("GET", ORGS, (503, {"error": "Unavailable"}))

        report = status_json()

        assert report["signed_in"] is None
        assert report["has_org"] is None
        assert report["organization"] == {"name": "acme", "verbose_name": None}
        assert report["billing"] is None
        assert report["account_error"] == {
            "reason": "unavailable",
            "status": 503,
            "message": "Unavailable",
        }
        assert report["next_command"] is None

    def test_an_expired_sign_in_is_refreshed_first(self, fake, config_file, monkeypatch):
        write_config(
            config_file,
            f'token = "expired"\nrefresh_token = "r"\ntoken_expires_at = {time.time() - 10}\n',
            monkeypatch,
        )
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        monkeypatch.setattr(
            auth,
            "refresh_access_token",
            AsyncMock(return_value={"access_token": "fresh", "expires_in": 3600}),
        )

        report = status_json()

        assert report["signed_in"] is True
        assert fake.sent("GET", ORGS)[0]["auth"] == "Bearer fresh"
        assert stored(config_file)["token"] == "fresh"

    def test_a_personal_access_token_without_an_organization_needs_a_browser_sign_in(
        self, fake, config_file, monkeypatch
    ):
        write_config(config_file, 'token = "pcc_pat_abc"\n', monkeypatch)
        fake.route("GET", ORGS, org_list())

        report = status_json()

        assert (report["auth_method"], report["token_source"]) == ("pat", "stored")
        assert report["next_command"] == "pipecat cloud auth login"

    def test_a_token_from_the_environment_is_said_to_be_one(self, fake, config_file, monkeypatch):
        monkeypatch.setenv("PIPECAT_TOKEN", "pcc_pat_env")
        fake.route("GET", ORGS, org_list(("acme", "Acme")))

        report = status_json()

        assert (report["signed_in"], report["token_source"]) == (True, "environment")
        assert fake.sent("GET", ORGS)[0]["auth"] == "Bearer pcc_pat_env"

    def test_a_refused_token_from_the_environment_is_not_fixed_by_logging_in(
        self, fake, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_TOKEN", "pcc_pat_revoked")
        fake.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        fake.route("GET", USERS, (401, {"error": "Unauthorized", "code": "401"}))

        report = status_json()
        plain = invoke("status", output="plain")

        assert report["signed_in"] is False
        assert report["next_command"] is None
        assert "replace or unset PIPECAT_TOKEN" in plain.output

    def test_the_stored_token_given_as_the_variable_is_the_stored_one(
        self, fake, config_file, monkeypatch
    ):
        # As `auth login` names it: the variable holds the stored sign-in.
        write_config(config_file, 'token = "browser-token"\n', monkeypatch)
        monkeypatch.setenv("PIPECAT_TOKEN", "browser-token")
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, READY))

        report = status_json()
        plain = invoke("status", output="plain")

        assert (report["signed_in"], report["token_source"]) == (True, "stored")
        assert "from PIPECAT_TOKEN" not in plain.output

    def test_a_refused_stored_token_in_the_variable_is_not_fixed_by_logging_in(
        self, fake, config_file, monkeypatch
    ):
        # A new sign-in would leave the variable holding the refused token.
        write_config(config_file, 'token = "browser-token"\n', monkeypatch)
        monkeypatch.setenv("PIPECAT_TOKEN", "browser-token")
        fake.route("GET", ORGS, (401, {"error": "Unauthorized", "code": "401"}))
        fake.route("GET", USERS, (401, {"error": "Unauthorized", "code": "401"}))

        report = status_json()
        plain = invoke("status", output="plain")

        assert (report["signed_in"], report["token_source"]) == (False, "stored")
        assert report["next_command"] is None
        assert "replace or unset PIPECAT_TOKEN" in plain.output

    def test_an_empty_variable_hides_the_stored_sign_in(self, fake, config_file, monkeypatch):
        # Commands read it ahead of the credentials file even when empty, and so
        # send no token: logging in again doesn't change that.
        write_config(config_file, 'token = "browser-token"\n', monkeypatch)
        monkeypatch.setenv("PIPECAT_TOKEN", "")

        report = status_json()
        plain = invoke("status", output="plain")

        assert (report["signed_in"], report["auth_method"], report["token_source"]) == (
            False,
            None,
            "environment",
        )
        assert report["next_command"] is None
        assert "Signed in: no. PIPECAT_TOKEN is set, but empty." in plain.output
        assert "replace or unset PIPECAT_TOKEN" in plain.output
        assert fake.requests == []

    def _token_beside_the_files_sign_in(self, config_file, monkeypatch) -> None:
        """PIPECAT_TOKEN set, with another sign-in and its organization in the file."""
        write_config(config_file, 'token = "file-token"\norg = "file-org"\n', monkeypatch)
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")

    def test_a_token_from_the_environment_outside_the_files_organization_has_none(
        self, fake, config_file, monkeypatch
    ):
        # The file's organization goes with the file's sign-in: commands would send it
        # with the token, whose account doesn't belong to it.
        self._token_beside_the_files_sign_in(config_file, monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme")))

        report = status_json()
        plain = invoke("status", output="plain")

        assert report["signed_in"] is True
        assert (report["organization"], report["organization_source"]) == (None, None)
        assert report["unusable_stored_organization"] == "file-org"
        assert (report["billing"], report["billing_url"]) == (None, None)
        assert fake.sent("GET", billing_path("file-org")) == []
        assert "Organization: none selected. Commands would use file-org" in plain.output
        assert "set PIPECAT_ORG" in plain.output

    def test_a_token_from_the_environment_in_the_files_organization_uses_it(
        self, fake, config_file, monkeypatch
    ):
        self._token_beside_the_files_sign_in(config_file, monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme"), ("file-org", "Shared")))
        fake.route("GET", billing_path("file-org"), (200, READY))

        report = status_json()

        assert report["organization"] == {"name": "file-org", "verbose_name": "Shared"}
        assert report["organization_source"] == "stored"
        assert report["unusable_stored_organization"] is None

    def test_an_organization_named_by_pipecat_org_says_so(self, fake, config_file, monkeypatch):
        self._token_beside_the_files_sign_in(config_file, monkeypatch)
        monkeypatch.setenv("PIPECAT_ORG", "acme")
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, READY))

        report = status_json()
        plain = invoke("status", output="plain")

        assert report["organization"] == {"name": "acme", "verbose_name": "Acme"}
        assert report["organization_source"] == "environment"
        assert "Organization: Acme (acme) (from PIPECAT_ORG)" in plain.output

    def test_without_an_active_organization_the_accounts_first_is_the_default(
        self, fake, config_file, monkeypatch
    ):
        monkeypatch.setenv("PIPECAT_TOKEN", "env-token")
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, READY))

        report = status_json()

        assert report["organization"]["name"] == "acme"
        assert report["organization_source"] == "default"

    def test_human_output_while_pending(self, fake, config_file, running_waiter):
        record(a_login())

        result = invoke("status", output="plain")

        assert result.exit_code == 0
        assert "Login: waiting for the browser until" in result.output
        assert "https://auth.example.com/authorize?state=s&code_challenge=c" in (
            result.output.splitlines()
        )
        assert "Signed in: no." in result.output
        assert "finish the sign-in in the browser" in result.output

    def test_human_output_signed_in_without_an_organization(self, fake, config_file, monkeypatch):
        write_config(config_file, 'token = "browser-token"\n', monkeypatch)
        fake.route("GET", ORGS, org_list())
        record(a_login().finished("succeeded", has_org=False))

        result = invoke("status", output="plain")

        assert result.exit_code == 0
        assert "Login: succeeded at" in result.output
        assert "Signed in: yes, with a browser sign-in." in result.output
        assert "Organization: none yet." in result.output
        assert "Next: pipecat cloud auth onboard --org-name <org-id>" in result.output

    def test_human_output_signed_in_with_billing_set_up(self, fake, config_file, monkeypatch):
        write_config(config_file, 'token = "browser-token"\norg = "acme"\n', monkeypatch)
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        fake.route("GET", billing_path("acme"), (200, READY))

        result = invoke("status", output="plain")

        assert "Organization: Acme (acme)" in result.output
        assert "Billing is set up (a card on file)." in result.output
        assert "Next:" not in result.output

    def test_human_output_after_expiry(self, fake, config_file):
        record(a_login().finished("expired", "timed_out", "Nobody finished signing in."))

        result = invoke("status", output="plain")

        assert "Login: expired. Nobody finished signing in." in result.output
        assert "Next: pipecat cloud auth login --no-wait" in result.output

    def test_a_login_state_it_cant_read_exits_1(self, fake, config_file, stuck_state):
        result = invoke("status")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "login_state_unavailable"
        assert "TimeoutError" in error["error"]

    def test_while_a_login_waits_an_expired_sign_in_isnt_refreshed(
        self, fake, config_file, monkeypatch, running_waiter
    ):
        """A refresh could land after the waiter stores the new sign-in, and put
        the old account's token back."""
        write_config(
            config_file,
            'token = "a-token"\nrefresh_token = "a-refresh"\ntoken_expires_at = 1\norg = "a-org"\n',
            monkeypatch,
        )
        record(a_login())
        refresh = AsyncMock(return_value={"access_token": "a-refreshed", "expires_in": 3600})
        monkeypatch.setattr(auth, "refresh_access_token", refresh)

        report = status_json()

        refresh.assert_not_called()
        assert report["login"]["status"] == "pending"
        assert report["signed_in"] is None
        assert report["account_error"]["reason"] == "not_checked"
        assert report["billing"] is None
        assert stored(config_file)["token"] == "a-token"
        assert fake.sent("GET", ORGS) == []


# ---- The state file


class TestStateFile:
    @pytest.mark.skipif(not POSIX, reason="POSIX permissions")
    def test_only_its_owner_can_read_it(self, config_file):
        record(a_login())
        liveness = WaiterLiveness(NONCE)
        liveness.acquire()
        try:
            paths = list(config_file.parent.glob("*.login*"))
            assert len(paths) == 3  # the state, its lock, the waiter's lock
            for path in paths:
                assert stat.S_IMODE(os.stat(path).st_mode) == 0o600, path
        finally:
            liveness.release()

    def test_lives_beside_the_credentials_file_and_is_named_after_it(self, config_file):
        assert pending_login.state_path() == str(config_file.parent / "pipecatcloud.login.json")

    @pytest.mark.parametrize(
        "data",
        [
            None,
            {"version": 2, "status": "pending", "nonce": NONCE},
            {"version": 1, "status": "unknown", "nonce": NONCE},
            {"version": 1, "status": "pending", "nonce": "../../etc/passwd"},
        ],
    )
    def test_what_it_cant_read_is_no_login(self, data):
        assert LoginState.from_file(data) is None

    def test_an_unreadable_file_is_no_login(self, fake, config_file):
        Path(pending_login.state_path()).write_text("{not json")

        assert status_json()["login"]["status"] == "none"

    def test_round_trips(self, config_file):
        state = a_login().finished(
            "succeeded", organization=OrganizationRef("acme", "Acme"), has_org=True
        )
        record(state)

        with pending_login.state_lock():
            assert pending_login.read_state() == state


# ---- A login that can't be stopped is reported, not passed over


class TestALoginThatCantBeStopped:
    def test_logout_still_removes_the_sign_in_and_says_so(
        self, fake, config_file, stuck_state, monkeypatch
    ):
        write_config(config_file, 'token = "old-token"\n', monkeypatch)

        result = invoke("logout", output="plain")

        assert result.exit_code == 1
        assert "Could not stop the login waiting in the background" in result.output
        assert not config_file.exists()

    def test_logout_with_no_stored_sign_in(self, fake, config_file, stuck_state):
        result = invoke("logout", output="plain")

        assert result.exit_code == 1
        assert "Could not stop the login waiting in the background" in result.output

    def test_use_pat_stores_nothing(self, fake, config_file, stuck_state, monkeypatch):
        import getpass

        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        monkeypatch.setattr(getpass, "getpass", lambda _prompt="": "pcc_pat_0123456789abcdef")

        result = invoke("use-pat", output="plain")

        assert result.exit_code == 1
        assert "Could not stop the login waiting in the background" in result.output
        assert config_file.read_text() == ""

    def test_a_blocking_login_doesnt_start(self, fake, config_file, stuck_state, monkeypatch):
        started = []

        async def start_callback_server(*args, **kwargs):
            started.append(args)
            raise AssertionError("started a sign-in beside the background one")

        monkeypatch.setattr(auth, "_start_callback_server", start_callback_server)

        result = invoke("login", output="plain")

        assert result.exit_code == 1
        assert "Could not stop the login waiting in the background" in result.output
        assert started == []


# ---- A token refresh while a new sign-in is stored


class TestATokenRefreshAndANewSignIn:
    """The stored sign-in (account A) expired. A command refreshes it while the
    background login stores account B's."""

    @pytest.fixture
    def account_a(self, config_file, monkeypatch):
        write_config(
            config_file,
            'token = "a-token"\nrefresh_token = "a-refresh"\ntoken_expires_at = 1\norg = "a-org"\n',
            monkeypatch,
        )
        monkeypatch.setattr(API, "token", "a-token")

    @pytest.mark.asyncio
    async def test_a_sign_in_stored_during_the_refresh_is_kept(
        self, fake, config_file, account_a, monkeypatch
    ):
        # A background login is recorded: the only time a waiter stores.
        record(a_login())

        async def refresh_while_b_is_stored(refresh_token, _endpoint=None):
            assert refresh_token == "a-refresh"
            # The waiter stores B, as it does: under the lock.
            with pending_login.state_lock():
                auth._store_sign_in(
                    auth._SignIn(
                        "b-token", "b-refresh", time.time() + 3600, [OrganizationRef("b-org")]
                    )
                )
            return {
                "access_token": "a-refreshed",
                "refresh_token": "a-refresh-2",
                "expires_in": 3600,
            }

        monkeypatch.setattr(auth, "refresh_access_token", refresh_while_b_is_stored)

        token = await API._refresh_oauth_token()

        saved = stored(config_file)
        assert (saved["token"], saved["refresh_token"], saved["org"]) == (
            "b-token",
            "b-refresh",
            "b-org",
        )
        assert token == "b-token"
        assert API.token == "b-token"

    @pytest.mark.asyncio
    async def test_otherwise_the_refresh_is_stored(self, fake, config_file, account_a, monkeypatch):
        monkeypatch.setattr(
            auth,
            "refresh_access_token",
            AsyncMock(
                return_value={
                    "access_token": "a-refreshed",
                    "refresh_token": "a-refresh-2",
                    "expires_in": 3600,
                }
            ),
        )

        token = await API._refresh_oauth_token()

        saved = stored(config_file)
        assert (saved["token"], saved["refresh_token"], saved["org"]) == (
            "a-refreshed",
            "a-refresh-2",
            "a-org",
        )
        assert token == API.token == "a-refreshed"


# ---- Odds and ends


class TestSecretsAndFiles:
    def test_a_sign_in_never_shows_its_tokens(self):
        sign_in = auth._SignIn("secret-access", "secret-refresh", 0.0, [])

        assert "secret-access" not in repr(sign_in)
        assert "secret-refresh" not in repr(sign_in)

    @pytest.mark.skipif(not POSIX, reason="O_NOFOLLOW")
    def test_a_state_file_that_is_a_symlink_is_not_followed(self, config_file, tmp_path):
        elsewhere = tmp_path / "elsewhere.json"
        elsewhere.write_text(jsonlib.dumps(a_login().to_file()))
        os.symlink(elsewhere, pending_login.state_path())

        with pending_login.state_lock():
            assert pending_login.read_state() is None
        record(a_login("failed"))

        assert not os.path.islink(pending_login.state_path())
        assert jsonlib.loads(elsewhere.read_text())["status"] == "pending"

    @pytest.mark.skipif(not POSIX, reason="O_NOFOLLOW")
    def test_a_lock_file_that_is_a_symlink_is_not_followed(self, fake, config_file, tmp_path):
        target = tmp_path / "created-through-the-link"
        os.symlink(target, f"{pending_login._base_path()}.login.lock")
        record_path = Path(pending_login.state_path())
        record_path.write_text("{}")

        with pytest.raises(OSError):
            with pending_login.state_lock():
                pass
        assert not target.exists()
        assert invoke("status").exit_code == 1

    @pytest.mark.skipif(not POSIX, reason="O_NOFOLLOW")
    def test_a_waiters_lock_that_is_a_symlink_is_no_waiter(self, config_file, tmp_path):
        target = tmp_path / "a-lock"
        target.write_text("")
        os.symlink(target, f"{pending_login._base_path()}.login-{NONCE}.lock")

        assert pending_login.waiter_running(NONCE) is False

    def test_on_windows_a_file_open_elsewhere_is_replaced_once_it_is_closed(
        self, monkeypatch, tmp_path
    ):
        """Every CLI command reads the credentials file as it starts, and on Windows
        a file can't be replaced while another process has it open."""
        path = tmp_path / "credentials.toml"
        path.write_text("old")
        attempts = []
        real_replace = os.replace

        def replace(src, dst):
            attempts.append(dst)
            if len(attempts) < 3:
                raise PermissionError(13, "The process cannot access the file")
            real_replace(src, dst)

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(cli_config, "REPLACE_RETRY_SECONDS", 0)

        cli_config.write_private_file(str(path), "new")

        assert path.read_text() == "new"
        assert len(attempts) == 3

    def test_elsewhere_or_for_good_it_fails(self, monkeypatch, tmp_path):
        path = tmp_path / "credentials.toml"
        path.write_text("old")

        def replace(_src, _dst):
            raise PermissionError(13, "denied")

        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(cli_config, "REPLACE_RETRY_SECONDS", 0)
        for platform in ("linux", "win32"):
            monkeypatch.setattr(sys, "platform", platform)
            with pytest.raises(PermissionError):
                cli_config.write_private_file(str(path), "new")

        assert path.read_text() == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["credentials.toml"]


# ---- Filesystems where file locks don't work, and the users who never wait in
# the background


def _no_locks_here(*_args, **_kwargs):
    raise OSError(errno.ENOLCK, "No locks available")


def break_file_locks(monkeypatch) -> None:
    """From here on in the test, file locks fail as they do on some network home
    directories."""
    if POSIX:
        monkeypatch.setattr(pending_login.fcntl, "flock", _no_locks_here)  # type: ignore[attr-defined]
    else:
        monkeypatch.setattr(pending_login.msvcrt, "locking", _no_locks_here)  # type: ignore[attr-defined]


@pytest.fixture
def unsupported_lock(monkeypatch):
    break_file_locks(monkeypatch)


# A waiter whose file locks fail as well: it shares the filesystem.
_WAITER_WITHOUT_LOCKS = """
import errno
import sys


def no_locks_here(*_args, **_kwargs):
    raise OSError(errno.ENOLCK, "No locks available")


if sys.platform == "win32":
    import msvcrt

    msvcrt.locking = no_locks_here
else:
    import fcntl

    fcntl.flock = no_locks_here

from pipecatcloud.cli import login_waiter

sys.exit(login_waiter.main())
"""

ACCOUNT_A = 'token = "a-token"\nrefresh_token = "a-refresh"\ntoken_expires_at = 1\norg = "a-org"\n'


def lock_files(config_file: Path) -> list[str]:
    return sorted(p.name for p in config_file.parent.glob("*.lock"))


class TestWhereFileLocksDontWork:
    @pytest.fixture(params=["working", "unsupported"])
    def locks(self, request, monkeypatch):
        if request.param == "unsupported":
            request.getfixturevalue("unsupported_lock")
        return request.param

    @pytest.mark.asyncio
    async def test_without_a_recorded_login_a_refresh_isnt_held_up(
        self, fake, config_file, monkeypatch, locks
    ):
        write_config(config_file, ACCOUNT_A, monkeypatch)
        monkeypatch.setattr(API, "token", "a-token")
        monkeypatch.setattr(
            auth,
            "refresh_access_token",
            AsyncMock(return_value={"access_token": "a-refreshed", "expires_in": 3600}),
        )

        started = time.monotonic()
        token = await API._refresh_oauth_token()

        assert time.monotonic() - started < 2
        assert token == "a-refreshed"
        assert stored(config_file)["token"] == "a-refreshed"
        # Only the refresh's own lock: no background login's.
        assert lock_files(config_file) == ["pipecatcloud.refresh.lock"]

    def test_without_a_recorded_login_a_blocking_login_takes_no_lock(
        self, fake, config_file, monkeypatch, locks
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        monkeypatch.setattr(
            auth,
            "_sign_in",
            AsyncMock(return_value={"access_token": "browser-token", "expires_in": 3600}),
        )

        started = time.monotonic()
        result = invoke("login")

        assert result.exit_code == 0, result.output
        assert time.monotonic() - started < 3
        assert stored(config_file)["token"] == "browser-token"
        assert lock_files(config_file) == []

    def test_without_a_recorded_login_use_pat_and_logout_take_no_lock(
        self, fake, config_file, monkeypatch, locks
    ):
        import getpass

        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        monkeypatch.setattr(getpass, "getpass", lambda _prompt="": "pcc_pat_0123456789abcdef")

        started = time.monotonic()
        stored_pat = invoke("use-pat", output="plain")
        assert stored(config_file)["token"] == "pcc_pat_0123456789abcdef"
        logged_out = invoke("logout", output="plain")

        assert (stored_pat.exit_code, logged_out.exit_code) == (0, 0)
        assert time.monotonic() - started < 3
        assert not config_file.exists()
        assert lock_files(config_file) == []

    @pytest.mark.asyncio
    async def test_with_a_recorded_login_a_refresh_isnt_held_up_by_an_unsupported_lock(
        self, fake, config_file, monkeypatch
    ):
        write_config(config_file, ACCOUNT_A, monkeypatch)
        record(a_login("failed"))
        monkeypatch.setattr(API, "token", "a-token")
        monkeypatch.setattr(
            auth,
            "refresh_access_token",
            AsyncMock(return_value={"access_token": "a-refreshed", "expires_in": 3600}),
        )
        break_file_locks(monkeypatch)

        started = time.monotonic()
        token = await API._refresh_oauth_token()

        assert time.monotonic() - started < 2
        assert token == stored(config_file)["token"] == "a-refreshed"

    def test_a_lock_is_busy_only_while_another_holds_it(self, config_file):
        path = f"{pending_login._base_path()}.test.lock"
        first = pending_login._open_lock_file(path)
        second = pending_login._open_lock_file(path)
        try:
            assert pending_login._try_lock(first) is True
            assert pending_login._try_lock(second) is False
            pending_login._unlock(first)
            assert pending_login._try_lock(second) is True
        finally:
            os.close(first)
            os.close(second)

    def test_a_lock_that_cant_work_fails_at_once(self, config_file, unsupported_lock):
        record_path = Path(pending_login.state_path())
        record_path.write_text("{}")

        started = time.monotonic()
        with pytest.raises(OSError) as raised:
            with pending_login.state_lock():
                pass
        assert raised.value.errno == errno.ENOLCK
        with pytest.raises(pending_login.PendingLoginError):
            pending_login.cancel_pending_login()
        with pytest.raises(OSError):
            WaiterLiveness(NONCE).acquire()
        # A failed attempt leaves no liveness file behind.
        assert not Path(pending_login._liveness_path(NONCE)).exists()

        assert time.monotonic() - started < 2
        # Can't tell whether a waiter runs: its expiry still ends the login.
        Path(pending_login._liveness_path(NONCE)).write_text("")
        assert pending_login.waiter_running(NONCE) is True

    def test_status_fails_at_once(self, fake, config_file, unsupported_lock):
        Path(pending_login.state_path()).write_text("{}")

        started = time.monotonic()
        result = invoke("status")

        assert result.exit_code == 1
        assert time.monotonic() - started < 2
        assert jsonlib.loads(result.stdout)["error"]["reason"] == "login_state_unavailable"

    def test_no_wait_fails_at_once_and_names_the_fallback(
        self, fake, config_file, waiters, unsupported_lock, monkeypatch, tmp_path
    ):
        helpers = tmp_path / "helpers"
        helpers.mkdir()
        (helpers / "waiter_without_locks.py").write_text(_WAITER_WITHOUT_LOCKS)
        monkeypatch.setenv("PYTHONPATH", str(helpers))
        monkeypatch.setattr(pending_login, "WAITER_MODULE", "waiter_without_locks")

        started = time.monotonic()
        result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        assert time.monotonic() - started < pending_login.LOCK_TIMEOUT_SECONDS / 2
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert "Could not record the login" in error["error"]
        assert "run pipecat cloud auth login without --no-wait" in error["error"]
        # The start can't be recorded, so no waiter is started.
        assert waiters.started == []
        assert state_text_unlocked() is None

    def test_logout_names_the_file_to_delete_when_locks_dont_work(
        self, fake, config_file, monkeypatch
    ):
        record(a_login("pending"))
        break_file_locks(monkeypatch)

        result = invoke("logout")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert "File locks don't work" in error["error"]
        assert pending_login.state_path() in error["error"]

    def test_with_a_recorded_login_no_wait_fails_at_once(self, fake, config_file, monkeypatch):
        record(a_login("failed"))
        spawned = []
        monkeypatch.setattr(pending_login, "_popen", lambda *a, **k: spawned.append(a))
        break_file_locks(monkeypatch)

        started = time.monotonic()
        result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        assert time.monotonic() - started < 2
        assert jsonlib.loads(result.stdout)["error"]["reason"] == "state_unavailable"
        assert spawned == []


def state_text_unlocked() -> str | None:
    try:
        return Path(pending_login.state_path()).read_text()
    except FileNotFoundError:
        return None


def owned_by_someone_else(path: str, monkeypatch) -> None:
    """From here on in the test, the file at `path` reads as another user's."""
    inode = os.stat(path).st_ino
    someone_else = os.getuid() + 1  # type: ignore[attr-defined]
    real_fstat = os.fstat

    def fstat(fd):
        info = real_fstat(fd)
        if info.st_ino != inode:
            return info
        values = list(info[:10])
        values[4] = someone_else  # st_uid
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", fstat)


class TestAStateFileAnotherUserOwns:
    @pytest.mark.skipif(not POSIX, reason="file owners")
    def test_is_no_login(self, fake, config_file, monkeypatch):
        """In a directory others can write to, it could name their link."""
        record(a_login())
        owned_by_someone_else(pending_login.state_path(), monkeypatch)

        with pending_login.state_lock():
            assert pending_login.read_state() is None
        assert status_json()["login"]["status"] == "none"


# ---- A record a cancel can't remove


@pytest.fixture
def state_file_held_open(monkeypatch):
    """The state file can't be removed, as on Windows while another program (an
    antivirus scanner, an indexer) has it open."""
    real_remove = os.remove

    def remove(path, *args, **kwargs):
        if os.path.abspath(path) == pending_login.state_path():
            raise PermissionError(13, "The process cannot access the file")
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(os, "remove", remove)


class TestARecordACancelCantRemove:
    def test_it_is_overwritten_as_cancelled(self, fake, config_file, state_file_held_open):
        record(a_login())

        stopped = pending_login.cancel_pending_login(wait_seconds=0)

        assert stopped is not None and stopped.nonce == NONCE
        assert (state_json() or {})["status"] == "cancelled"
        # Its waiter can no longer store a sign-in, record how it ended, or begin.
        with pending_login.owned_by(NONCE) as current:
            assert current is None
        assert pending_login.is_current(NONCE) is False
        assert pending_login.begin(a_login(nonce=NONCE)) is False
        assert status_json()["login"]["status"] == "none"

    @pytest.mark.asyncio
    async def test_its_waiter_stops_and_its_link_signs_no_one_in(
        self, fake, config_file, callback_ports, state_file_held_open
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        task, answer = await start_waiter_here(waiter_params(fake))

        pending_login.cancel_pending_login(wait_seconds=0)

        assert await asyncio.wait_for(task, 5) == 0
        assert port_is_free(answer["port"])
        assert config_file.read_text() == ""
        assert fake.verifiers == []

    def test_one_it_cant_change_at_all_is_not_reported_stopped(
        self, fake, config_file, state_file_held_open, monkeypatch
    ):
        record(a_login())
        write_config(config_file, 'token = "old-token"\n', monkeypatch)

        def replace(_src, _dst):
            raise PermissionError(13, "The process cannot access the file")

        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(cli_config, "REPLACE_RETRY_SECONDS", 0)

        with pytest.raises(pending_login.PendingLoginError):
            pending_login.cancel_pending_login(wait_seconds=0)
        result = invoke("logout", output="plain")

        assert result.exit_code == 1
        assert "Could not stop the login waiting in the background" in result.output
        assert "Stopped the login" not in result.output
        assert not config_file.exists()


# ---- A waiter the CLI gave up on, and logins started at once


@pytest.fixture
def given_up(config_file):
    """The CLI gave up waiting for the waiter named NONCE to start. On Windows the
    interpreter behind a launcher can outlive the CLI's kill, and get on with it."""
    pending_login.record_start(NONCE)
    pending_login.abandon_start(NONCE)


class TestAWaiterTheCliGaveUpOn:
    def test_never_begins_after_another_sign_in_or_a_logout(self, fake, given_up):
        # `auth login`, `use-pat`, `logout` and a new `--no-wait` all cancel first.
        pending_login.cancel_pending_login(wait_seconds=0)

        assert pending_login.begin(a_login(nonce=NONCE)) is False
        assert state_text() is None

    def test_never_replaces_a_newer_background_login(self, fake, given_up):
        pending_login.cancel_pending_login(wait_seconds=0)
        pending_login.record_start(OTHER_NONCE)
        assert pending_login.begin(a_login(nonce=OTHER_NONCE)) is True

        assert pending_login.begin(a_login(nonce=NONCE)) is False
        recorded = state_json() or {}
        assert (recorded["nonce"], recorded["status"]) == (OTHER_NONCE, "pending")

    @pytest.mark.asyncio
    async def test_a_late_waiter_answers_that_it_was_stopped(self, fake, callback_ports, given_up):
        pending_login.cancel_pending_login(wait_seconds=0)

        task, answer = await start_waiter_here(
            {**waiter_params(fake), "nonce": NONCE}, record_start=False
        )

        assert await asyncio.wait_for(task, 10) == 1
        assert (answer["ok"], answer["reason"]) == (False, "start_abandoned")
        assert state_text() is None
        assert all(port_is_free(port) for port in auth.CALLBACK_PORTS)

    @pytest.mark.asyncio
    async def test_a_waiter_without_the_clis_nonce_never_starts(self, fake, config_file):
        params = waiter_params(fake)
        del params["nonce"]

        _, answer = await start_waiter_here(params, record_start=False)

        assert (answer["ok"], answer["reason"]) == (False, "bad_request")
        assert state_text() is None


class TestTwoLoginsStartedAtOnce:
    def test_the_later_start_wins_whichever_waiter_gets_there_first(self, config_file):
        pending_login.record_start(NONCE)
        pending_login.record_start(OTHER_NONCE)

        assert pending_login.begin(a_login(nonce=NONCE)) is False
        assert pending_login.begin(a_login(nonce=OTHER_NONCE)) is True
        assert (state_json() or {})["nonce"] == OTHER_NONCE

    def test_logout_stops_a_login_still_starting(self, fake, config_file):
        pending_login.record_start(NONCE)

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        assert "Stopped the login waiting in the background" in result.output
        assert pending_login.begin(a_login(nonce=NONCE)) is False


class TestALoginStillStarting:
    def test_reads_as_starting(self, fake, config_file):
        pending_login.record_start(NONCE)

        report = status_json()

        assert report["login"]["status"] == "starting"
        assert report["login"]["url"] is None
        assert report["login"]["started_at"].endswith("Z")
        assert report["next_command"] is None

    def test_says_so(self, fake, config_file):
        pending_login.record_start(NONCE)

        result = invoke("status", output="plain")

        assert result.exit_code == 0, result.output
        assert "Login: starting in the background." in result.output
        assert "check again in a moment" in result.output

    def test_long_after_the_cli_would_have_given_up_it_reads_failed(self, fake, config_file):
        record(LoginState(status="starting", nonce=NONCE, started_at=time.time() - 3600))

        report = status_json()

        assert (report["login"]["status"], report["login"]["reason"]) == (
            "failed",
            "start_timeout",
        )
        assert (state_json() or {})["status"] == "failed"
        assert pending_login.begin(a_login(nonce=NONCE)) is False


# ---- A blocking login that finishes while a background one waits


BLOCKING_TOKENS = {
    "access_token": "blocking-token",
    "refresh_token": "blocking-refresh",
    "expires_in": 3600,
}


class TestABlockingLoginThatFinishes:
    """`auth login` is open in the browser when an agent runs `login --no-wait`."""

    def test_stops_the_background_login_started_meanwhile(
        self, fake, config_file, waiters, monkeypatch
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        background: dict = {}

        async def sign_in():
            # The developer is in the browser when the background login starts.
            background.update(pending_login.start_waiter(waiter_params(fake)))
            return dict(BLOCKING_TOKENS)

        monkeypatch.setattr(auth, "_sign_in", sign_in)

        result = invoke("login")

        assert result.exit_code == 0, result.output
        assert stored(config_file)["token"] == "blocking-token"
        report = status_json()
        assert report["login"]["status"] == "none"
        assert report["signed_in"] is True
        assert waiters.wait_for_exit() == 0
        # Its link reaches nothing, so it can't replace the sign-in.
        with pytest.raises(urllib.error.URLError):
            browser_opens(fake.authorize(background["url"]))
        assert fake.verifiers == []
        assert stored(config_file)["token"] == "blocking-token"

    def test_one_it_cant_stop_is_reported_once_the_sign_in_is_stored(
        self, fake, config_file, monkeypatch
    ):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))
        monkeypatch.setattr(pending_login, "LOCK_TIMEOUT_SECONDS", 0.2)
        with ExitStack() as held:

            async def sign_in():
                record(a_login())
                # Something holds the state's lock for longer than the CLI waits.
                held.enter_context(pending_login.state_lock())
                return dict(BLOCKING_TOKENS)

            monkeypatch.setattr(auth, "_sign_in", sign_in)

            result = invoke("login")

        assert result.exit_code == 1
        payload = jsonlib.loads(result.stdout)
        assert payload["signed_in"] is True
        assert payload["error"]["reason"] == "state_unavailable"
        error = payload["error"]["error"]
        assert "Signed in, and the sign-in is stored." in error
        assert "Could not stop the login waiting in the background" in error
        # What keeps the sign-in: not using the other link. Not another trip to the browser.
        assert "if its link is used, it replaces this sign-in" in error
        assert "Try again" not in error
        # A lock held too long: locks work here, so nothing needs deleting.
        assert f"Check on it with {auth.STATUS_COMMAND}" in error
        assert "File locks don't work" not in error
        assert stored(config_file)["token"] == "blocking-token"


# ---- Windows: the waiter runs without a console window


@pytest.mark.skipif(POSIX, reason="Windows consoles")
class TestTheWaiterOnWindows:
    def test_it_has_no_visible_window_and_reads_its_pipe(self, tmp_path):
        """`sys.executable` is a launcher in a virtualenv or a `uv tool` install;
        what runs here is the interpreter, its child, as the waiter's would be."""
        code = (
            "import ctypes, os, sys\n"
            "sent = sys.stdin.read()\n"
            "window = ctypes.windll.kernel32.GetConsoleWindow()\n"
            "shown = bool(window) and bool(ctypes.windll.user32.IsWindowVisible(window))\n"
            "print(sent, os.getpid(), 'shown' if shown else 'hidden', flush=True)\n"
        )
        process = pending_login._spawn(
            [sys.executable, "-c", code], dict(os.environ), str(tmp_path)
        )
        try:
            out, _ = process.communicate(b"params", timeout=60)
        finally:
            if process.poll() is None:
                process.kill()

        sent, interpreter_pid, window = out.split()
        # Started straight, the interpreter has no window under the old flags
        # either: only a launcher in between makes this a test of the fix.
        assert int(interpreter_pid) != process.pid, (
            f"{sys.executable} ran the code itself, not through a launcher, so this "
            "test can't tell the console flags apart. Run the tests from a virtualenv."
        )
        assert (sent, window) == (b"params", b"hidden")


# ---- Commands that refresh the stored sign-in at the same moment


_REFRESH_IN_A_PROCESS = """
import asyncio
import json
import sys
from unittest.mock import AsyncMock

from pipecatcloud.cli.commands import auth

auth._fetch_oidc_discovery = AsyncMock(return_value=json.loads(sys.argv[1]))

from pipecatcloud.api import _API

print(asyncio.run(_API("a-token", is_cli=True)._refresh_oauth_token()))
"""


def refresh_lock_path() -> str:
    return f"{pending_login._base_path()}.refresh.lock"


class TestCommandsRefreshingAtOnce:
    """The stored sign-in expired, and two commands find it so at once, as a coding
    agent running commands side by side does. The provider takes each refresh token
    once: the second to send it would have the sign-in revoked."""

    @pytest.fixture
    def account_a(self, config_file, monkeypatch):
        write_config(config_file, ACCOUNT_A, monkeypatch)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rotate", [True, False], ids=["rotating", "reused"])
    async def test_the_refresh_token_is_sent_once(self, fake, config_file, account_a, rotate):
        fake.rotate = rotate
        fake.refresh_seconds = 0.3

        tokens = await asyncio.gather(
            _API("a-token", is_cli=True)._refresh_oauth_token(),
            _API("a-token", is_cli=True)._refresh_oauth_token(),
        )

        assert fake.refreshes == ["a-refresh"]
        assert tokens == ["a-refreshed-1", "a-refreshed-1"]
        saved = stored(config_file)
        assert saved["token"] == "a-refreshed-1"
        # What is stored is what the provider takes: the sign-in still works.
        assert saved["refresh_token"] == fake.live_refresh
        assert fake.live_refresh == ("a-refresh-1" if rotate else "a-refresh")
        if POSIX:
            assert stat.S_IMODE(os.stat(refresh_lock_path()).st_mode) == 0o600

    def test_by_two_processes(self, fake, config_file, account_a, tmp_path):
        fake.refresh_seconds = 1.0
        script = tmp_path / "refresh.py"
        script.write_text(_REFRESH_IN_A_PROCESS)
        env = {**os.environ, "PIPECAT_CONFIG_PATH": str(config_file), "PYTHONPATH": SRC}

        processes = [
            subprocess.Popen(
                [sys.executable, str(script), jsonlib.dumps(fake.discovery)],
                env=env,
                cwd=str(tmp_path),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(2)
        ]
        outputs = [process.communicate(timeout=60) for process in processes]

        for process, (_, err) in zip(processes, outputs, strict=True):
            assert process.returncode == 0, err.decode()
        assert [out.decode().strip() for out, _ in outputs] == ["a-refreshed-1"] * 2
        assert fake.refreshes == ["a-refresh"]
        assert stored(config_file)["refresh_token"] == fake.live_refresh == "a-refresh-1"

    @pytest.mark.asyncio
    async def test_where_locks_dont_work_neither_is_held_up(
        self, fake, config_file, account_a, monkeypatch
    ):
        break_file_locks(monkeypatch)
        fake.rotate = False
        fake.refresh_seconds = 0.2

        started = time.monotonic()
        tokens = await asyncio.gather(
            _API("a-token", is_cli=True)._refresh_oauth_token(),
            _API("a-token", is_cli=True)._refresh_oauth_token(),
        )

        assert time.monotonic() - started < 2
        # Unordered, as before the lock: each refreshes.
        assert sorted(tokens) == ["a-refreshed-1", "a-refreshed-2"]  # type: ignore[type-var]
        assert len(fake.refreshes) == 2

    @pytest.mark.skipif(not POSIX, reason="O_NOFOLLOW")
    @pytest.mark.asyncio
    async def test_a_lock_file_it_cant_open_doesnt_hold_it_up(
        self, fake, config_file, account_a, tmp_path
    ):
        target = tmp_path / "created-through-the-link"
        os.symlink(target, refresh_lock_path())

        started = time.monotonic()
        token = await _API("a-token", is_cli=True)._refresh_oauth_token()

        assert time.monotonic() - started < 2
        assert token == stored(config_file)["token"] == "a-refreshed-1"
        assert not target.exists()

    @pytest.mark.asyncio
    async def test_a_token_endpoint_that_hangs_holds_the_lock_only_so_long(
        self, fake, config_file, account_a, monkeypatch
    ):
        monkeypatch.setattr(pending_login, "REFRESH_TIMEOUT_SECONDS", 0.3)

        async def hangs(*_args):
            await asyncio.sleep(3600)

        monkeypatch.setattr(auth, "refresh_access_token", hangs)

        token = await asyncio.wait_for(_API("a-token", is_cli=True)._refresh_oauth_token(), 5)

        assert token is None
        assert stored(config_file)["token"] == "a-token"
        # It let go: the next command takes the lock at once.
        fd = pending_login._open_lock_file(refresh_lock_path())
        try:
            assert pending_login._try_lock(fd) is True
            pending_login._unlock(fd)
        finally:
            os.close(fd)

    @pytest.mark.asyncio
    async def test_a_holder_that_never_lets_go_holds_it_up_only_so_long(
        self, fake, config_file, account_a, monkeypatch
    ):
        monkeypatch.setattr(pending_login, "REFRESH_LOCK_WAIT_SECONDS", 0.3)
        fd = pending_login._open_lock_file(refresh_lock_path())
        assert pending_login._try_lock(fd) is True
        try:
            started = time.monotonic()
            token = await asyncio.wait_for(_API("a-token", is_cli=True)._refresh_oauth_token(), 5)
            assert time.monotonic() - started < 2
        finally:
            pending_login._unlock(fd)
            os.close(fd)

        assert token == stored(config_file)["token"] == "a-refreshed-1"

    @pytest.mark.asyncio
    async def test_a_sign_in_stored_while_it_waited_is_used_as_it_is(
        self, fake, config_file, account_a
    ):
        """`use-pat` stored a Personal Access Token while another command refreshed:
        the sign-in this command would refresh is gone, and its expiry with it."""
        fd = pending_login._open_lock_file(refresh_lock_path())
        assert pending_login._try_lock(fd) is True
        try:
            refreshing = asyncio.create_task(_API("a-token", is_cli=True)._refresh_oauth_token())
            await asyncio.sleep(0.2)  # It waits for the lock.
            cli_config.update_user_config(
                token="pcc_pat_0123456789abcdef", refresh_token="", token_expires_at=0
            )
        finally:
            pending_login._unlock(fd)
            os.close(fd)

        assert await asyncio.wait_for(refreshing, 5) == "pcc_pat_0123456789abcdef"
        assert fake.refreshes == []
        assert stored(config_file)["token"] == "pcc_pat_0123456789abcdef"


# ---- Round 2: lock files, the refresh's bound, logout's window, an error while starting


def hold_lock(path: str) -> int:
    """Take the lock at `path` as another process would, and return its fd."""
    fd = pending_login._open_lock_file(path)
    assert pending_login._try_lock(fd) is True
    return fd


def let_go(fd: int) -> None:
    pending_login._unlock(fd)
    os.close(fd)


@pytest.mark.skipif(not POSIX, reason="file owners and FIFOs")
class TestALockFileThatIsntThisUsers:
    """In a directory others can write to, another user can make a lock file and
    hold its lock, to keep this user's commands waiting."""

    @pytest.mark.asyncio
    async def test_a_refresh_goes_ahead_at_once(self, fake, config_file, monkeypatch):
        write_config(config_file, ACCOUNT_A, monkeypatch)
        fd = hold_lock(refresh_lock_path())
        owned_by_someone_else(refresh_lock_path(), monkeypatch)
        try:
            started = time.monotonic()
            token = await asyncio.wait_for(_API("a-token", is_cli=True)._refresh_oauth_token(), 5)
            assert time.monotonic() - started < 2
        finally:
            let_go(fd)

        assert token == stored(config_file)["token"] == "a-refreshed-1"

    def test_the_state_lock_fails_at_once_rather_than_timing_out(self, config_file, monkeypatch):
        monkeypatch.setattr(pending_login, "LOCK_TIMEOUT_SECONDS", 1)
        fd = hold_lock(pending_login._lock_path())
        owned_by_someone_else(pending_login._lock_path(), monkeypatch)
        try:
            with pytest.raises(pending_login.UntrustedLockFileError) as raised:
                with pending_login.state_lock():
                    pass
        finally:
            let_go(fd)

        assert raised.value.filename == pending_login._lock_path()

    def test_one_that_isnt_a_regular_file_is_refused(self, config_file):
        os.mkfifo(refresh_lock_path())

        with pytest.raises(OSError):
            pending_login._open_lock_file(refresh_lock_path())


class TestWhyALoginCouldntBeStopped:
    """What to do about it depends on why the state's lock couldn't be taken."""

    def test_a_lock_held_too_long_is_worth_trying_again(self, fake, config_file, monkeypatch):
        monkeypatch.setattr(pending_login, "LOCK_TIMEOUT_SECONDS", 0.2)
        record(a_login("pending"))
        fd = hold_lock(pending_login._lock_path())
        try:
            result = invoke("logout")
        finally:
            let_go(fd)

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert "Try again in a moment" in error["error"]
        assert "File locks don't work" not in error["error"]

    @pytest.mark.skipif(not POSIX, reason="file owners and symlinks")
    @pytest.mark.parametrize("lock_file", ["another_users", "a_symlink"])
    def test_a_lock_file_that_isnt_this_users_is_named(
        self, fake, config_file, monkeypatch, tmp_path, lock_file
    ):
        record(a_login("pending"))
        lock = pending_login._lock_path()
        if lock_file == "another_users":
            owned_by_someone_else(lock, monkeypatch)
        else:
            os.remove(lock)
            os.symlink(tmp_path / "elsewhere", lock)

        result = invoke("logout")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert f"The lock file {lock} isn't a regular file you own" in error["error"]
        assert "Delete it and try again." in error["error"]
        assert "File locks don't work" not in error["error"]

    @pytest.mark.skipif(not POSIX, reason="file owners")
    def test_one_found_once_the_sign_in_is_stored_is_named(self, fake, config_file, monkeypatch):
        fake.route("GET", ORGS, org_list(("acme", "Acme")))

        async def sign_in():
            record(a_login())
            owned_by_someone_else(pending_login._lock_path(), monkeypatch)
            return dict(BLOCKING_TOKENS)

        monkeypatch.setattr(auth, "_sign_in", sign_in)

        result = invoke("login")

        assert result.exit_code == 1
        payload = jsonlib.loads(result.stdout)
        assert payload["signed_in"] is True
        error = payload["error"]["error"]
        assert f"The lock file {pending_login._lock_path()} isn't a regular file you own" in error
        assert f"Delete it, then check on the other login with {auth.STATUS_COMMAND}" in error
        assert "File locks don't work" not in error
        assert stored(config_file)["token"] == "blocking-token"

    @pytest.mark.skipif(not POSIX, reason="symlinks")
    def test_one_found_when_starting_is_named(self, fake, config_file, tmp_path):
        lock = pending_login._lock_path()
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        os.symlink(tmp_path / "elsewhere", lock)

        result = invoke("login", "--no-wait")

        assert result.exit_code == 1
        error = jsonlib.loads(result.stdout)["error"]
        assert error["reason"] == "state_unavailable"
        assert f"The lock file {lock} isn't a regular file you own" in error["error"]
        assert "UntrustedLockFileError" not in error["error"]


def renewed_by_another_command(refresh_token: str = "a-refresh-0") -> str:
    return (
        f'token = "a-refreshed-0"\nrefresh_token = "{refresh_token}"\n'
        f'token_expires_at = {time.time() + 3600}\norg = "a-org"\n'
    )


class TestTheRefreshOnItsOwnBound:
    @pytest.fixture
    def account_a(self, config_file, monkeypatch):
        write_config(config_file, ACCOUNT_A, monkeypatch)

    @pytest.mark.asyncio
    async def test_a_sign_in_another_command_renewed_long_ago_is_renewed_again(
        self, fake, config_file, account_a
    ):
        """This command read the sign-in at its start, and ran past a token's life
        (a long deploy, say). Another command refreshed it meanwhile, and that
        token has expired too."""
        config_file.write_text(
            'token = "a-refreshed-0"\nrefresh_token = "a-refresh-0"\n'
            'token_expires_at = 1\norg = "a-org"\n'
        )
        fake.live_refresh = "a-refresh-0"

        token = await _API("a-token", is_cli=True)._refresh_oauth_token()

        assert fake.refreshes == ["a-refresh-0"]
        assert token == stored(config_file)["token"] == "a-refreshed-1"
        assert stored(config_file)["refresh_token"] == fake.live_refresh == "a-refresh-1"

    @pytest.mark.asyncio
    async def test_slow_discovery_doesnt_cut_the_token_request_short(
        self, fake, config_file, account_a, monkeypatch
    ):
        """A rotating provider's answer holds the only copy of the next refresh
        token: one the CLI stops waiting for leaves it a spent one."""
        monkeypatch.setattr(pending_login, "REFRESH_TIMEOUT_SECONDS", 1.0)
        fake.refresh_seconds = 0.4

        async def slow_discovery(_issuer):
            await asyncio.sleep(0.8)
            return fake.discovery

        monkeypatch.setattr(auth, "_fetch_oidc_discovery", slow_discovery)

        token = await _API("a-token", is_cli=True)._refresh_oauth_token()

        assert token == "a-refreshed-1"
        assert stored(config_file)["refresh_token"] == fake.live_refresh == "a-refresh-1"

    @pytest.mark.asyncio
    async def test_discovery_that_hangs_gives_up_before_the_lock(
        self, fake, config_file, account_a, monkeypatch
    ):
        import pipecatcloud.api as api_module

        monkeypatch.setattr(api_module, "REFRESH_DISCOVERY_TIMEOUT_SECONDS", 0.3)

        async def hangs(_issuer):
            await asyncio.sleep(3600)

        monkeypatch.setattr(auth, "_fetch_oidc_discovery", hangs)

        token = await asyncio.wait_for(_API("a-token", is_cli=True)._refresh_oauth_token(), 5)

        assert token is None
        assert fake.refreshes == []
        assert stored(config_file)["token"] == "a-token"

    @pytest.mark.asyncio
    async def test_without_discovery_a_token_another_command_stored_is_still_used(
        self, fake, config_file, account_a, monkeypatch
    ):
        async def fails_as_another_command_stores():
            # Another command refreshed the sign-in while this one looked for
            # where to send its own refresh.
            config_file.write_text(renewed_by_another_command())
            return None

        monkeypatch.setattr(auth, "discover_refresh_endpoint", fails_as_another_command_stores)

        token = await _API("a-token", is_cli=True)._refresh_oauth_token()

        assert token == "a-refreshed-0"
        assert fake.refreshes == []

    @pytest.mark.asyncio
    async def test_the_refresh_lock_is_free_while_discovery_runs(
        self, fake, config_file, account_a, monkeypatch
    ):
        """Discovery can take its whole bound: no other command waits on it."""
        free: list[bool] = []

        async def discovery_that_tries_the_lock(_issuer):
            fd = pending_login._open_lock_file(refresh_lock_path())
            try:
                free.append(pending_login._try_lock(fd))
                if free[-1]:
                    pending_login._unlock(fd)
            finally:
                os.close(fd)
            return fake.discovery

        monkeypatch.setattr(auth, "_fetch_oidc_discovery", discovery_that_tries_the_lock)

        token = await _API("a-token", is_cli=True)._refresh_oauth_token()

        assert free == [True]
        assert token == stored(config_file)["token"] == "a-refreshed-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "refresh_token", ["a-refresh-0", "a-refresh"], ids=["rotated", "not_rotated"]
    )
    async def test_a_sign_in_another_command_renewed_is_used_with_no_request_and_no_lock(
        self, fake, config_file, account_a, refresh_token
    ):
        """This command read the sign-in before another refreshed it, whether or
        not the provider rotated the refresh token."""
        config_file.write_text(renewed_by_another_command(refresh_token))
        fd = hold_lock(refresh_lock_path())  # A third command is refreshing.
        try:
            started = time.monotonic()
            token = await asyncio.wait_for(_API("a-token", is_cli=True)._refresh_oauth_token(), 5)
            elapsed = time.monotonic() - started
        finally:
            let_go(fd)

        assert token == "a-refreshed-0"
        assert fake.sent("GET", "/auth/config") == []
        assert fake.refreshes == []
        assert elapsed < 2


class TestALoginStartedWhileLoggingOut:
    """`logout` waits up to 10 seconds on the call that revokes its session."""

    def test_is_stopped_with_the_sign_in(self, fake, config_file, waiters, monkeypatch):
        write_config(
            config_file, 'token = "old-token"\nrefresh_token = "old-refresh"\n', monkeypatch
        )
        fake.route("POST", "/auth/logout", (200, {}))
        background: dict = {}

        def during_revocation(method, path):
            if (method, path) == ("POST", "/auth/logout") and not background:
                background.update(pending_login.start_waiter(waiter_params(fake)))

        fake.on_request = during_revocation

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        assert background  # It started during the call.
        assert not config_file.exists()
        assert status_json()["login"]["status"] == "none"
        assert waiters.wait_for_exit() == 0
        with pytest.raises(urllib.error.URLError):
            browser_opens(fake.authorize(background["url"]))

    def test_one_that_finished_meanwhile_is_revoked_too(self, fake, config_file, monkeypatch):
        write_config(
            config_file, 'token = "old-token"\nrefresh_token = "old-refresh"\n', monkeypatch
        )
        fake.route("POST", "/auth/logout", (200, {}))

        def finished_during_revocation(method, path):
            if (method, path) == ("POST", "/auth/logout") and len(fake.requests) == 1:
                # A background login stores its sign-in as it does: under the lock.
                record(a_login("succeeded"))
                with pending_login.state_lock():
                    cli_config.update_user_config(
                        token="late-token", refresh_token="late-refresh", token_expires_at=1e12
                    )

        fake.on_request = finished_during_revocation

        result = invoke("logout", output="plain")

        assert result.exit_code == 0, result.output
        assert [r["auth"] for r in fake.sent("POST", "/auth/logout")] == [
            "Bearer old-token",
            "Bearer late-token",
        ]
        assert not config_file.exists()
        assert "Logged out and session revoked." in result.output
        assert status_json()["login"]["status"] == "none"


class TestAnErrorWhileStarting:
    """Something unexpected part way through the start. Not a Ctrl-C in the CLI:
    `auth login` runs on synchronicity's event-loop thread, and SIGINT reaches only
    the main thread, so a Ctrl-C never raises in `start_waiter`."""

    @pytest.mark.parametrize("when", ["before_the_answer", "as_the_answer_arrives"])
    def test_leaves_no_login_waiting(self, fake, config_file, waiters, monkeypatch, when):
        real_read_line = pending_login._read_line

        def fails(stream, timeout):
            if when == "as_the_answer_arrives":
                assert real_read_line(stream, timeout)  # The waiter has begun.
            raise RuntimeError("unexpected")

        monkeypatch.setattr(pending_login, "_read_line", fails)

        with pytest.raises(RuntimeError):
            pending_login.start_waiter(waiter_params(fake))

        [spawned] = waiters.started
        assert spawned.process.poll() is not None  # Our own child, stopped.
        assert state_text() is None
        assert status_json()["login"]["status"] == "none"
