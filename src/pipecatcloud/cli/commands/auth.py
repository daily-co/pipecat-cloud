#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import asyncio
import base64
import hashlib
import html
import os
import re
import secrets
import shlex
import sys
import time
import urllib.parse
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, NoReturn

import aiohttp
import questionary
import typer
from loguru import logger
from rich.columns import Columns
from rich.markup import escape
from rich.text import Text

from pipecatcloud.__version__ import version as _cli_version
from pipecatcloud._utils import pending_login
from pipecatcloud._utils.async_utils import synchronizer
from pipecatcloud._utils.auth_utils import (
    ONBOARD_COMMAND,
    requires_login,
    requires_token,
)
from pipecatcloud._utils.console_utils import console, stdin_is_interactive
from pipecatcloud._utils.log_utils import describe_exception
from pipecatcloud._utils.onboarding_utils import (
    AccountLookupError,
    BillingStatus,
    OnboardOutcome,
    OrganizationRef,
    TrialCodeResult,
    billing_link,
    fetch_billing_status,
    list_account_organizations,
    onboarding_answer_outcome,
    redeem_trial_code,
    validate_org_name,
    validate_trial_code,
)
from pipecatcloud.api import _API
from pipecatcloud.cli import PIPECAT_CLI_NAME
from pipecatcloud.cli.api import API
from pipecatcloud.cli.config import (
    config,
    reload_user_config,
    remove_user_config,
    update_user_config,
    user_config_path,
)
from pipecatcloud.config import DEFAULT_DASHBOARD_HOST

auth_cli = typer.Typer(name="auth", help="Manage Pipecat Cloud credentials", no_args_is_help=True)

# Cloudflare blocks requests with default Python user-agent strings (error 1010).
USER_AGENT = f"PipecatCloudCLI/{_cli_version}"

# Ports to try for the localhost OAuth callback server.
# Our audience is developers who may have services running on common ports.
# We try a range and use the first available.
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORTS = [8400, 8401, 8402, 8403, 8404]
CALLBACK_PATH = "/oauth_callback"

# How long `auth login` waits for the browser to come back. Signing up takes
# longer than signing in: an email code to read, a password to choose.
LOGIN_TIMEOUT_SECONDS = 600

# How long the browser's page waits, after it comes back to a background login,
# for the sign-in to be stored, so the page can say how it went.
CALLBACK_PAGE_WAIT_SECONDS = 30.0

LOGIN_COMMAND = f"{PIPECAT_CLI_NAME} auth login"
STATUS_COMMAND = f"{PIPECAT_CLI_NAME} auth status"
# The output mode is an option of `pipecat cloud` itself, so it goes first.
STATUS_JSON_COMMAND = f"{PIPECAT_CLI_NAME} --output json auth status"


async def _fetch_oauth_config() -> dict:
    """Fetch OAuth configuration from the API server's discovery endpoint.

    The CLI doesn't hardcode any Clerk-specific values — it discovers them
    from the API server, which may differ between staging and production.
    The API server is the single source of truth (PCC-699).
    """
    config_url = f"{API.construct_api_url('auth_config_path')}"
    async with aiohttp.ClientSession() as session:
        async with session.get(config_url, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status != 200:
                raise RuntimeError(
                    f"Failed to fetch auth configuration ({resp.status}). "
                    "Is the API server reachable?"
                )
            return await resp.json()


async def _fetch_oidc_discovery(issuer: str) -> dict:
    """Fetch and validate OIDC discovery document from the OAuth issuer (RFC 8414).

    This gives us the authorization and token endpoints without
    hardcoding any provider-specific URLs.

    Validates the discovery metadata per RFC 8414 §3.1 and RFC 9207 §2.4:
    - issuer must exactly match the expected value
    - authorization_endpoint and token_endpoint must use HTTPS
    - code_challenge_methods_supported must include S256 (when present)
    - response_types_supported must include "code" (when present)
    """
    url = f"{issuer}/.well-known/openid-configuration"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status != 200:
                raise RuntimeError(f"OIDC discovery failed ({resp.status}) at {url}")
            doc = await resp.json()

    # RFC 8414 §3.1: issuer in metadata MUST exactly match the expected issuer.
    if doc.get("issuer") != issuer:
        raise RuntimeError(f"OIDC issuer mismatch: expected {issuer!r}, got {doc.get('issuer')!r}")

    # Endpoints must use HTTPS to prevent credential interception.
    for key in ("authorization_endpoint", "token_endpoint"):
        endpoint = doc.get(key, "")
        if not endpoint.startswith("https://"):
            raise RuntimeError(f"OIDC {key} must use HTTPS, got {endpoint!r}")

    # If the server advertises supported challenge methods, verify S256 is included.
    challenge_methods = doc.get("code_challenge_methods_supported")
    if challenge_methods is not None and "S256" not in challenge_methods:
        raise RuntimeError(
            f"OIDC server does not support S256 PKCE (supported: {challenge_methods})"
        )

    # If the server advertises supported response types, verify "code" is included.
    response_types = doc.get("response_types_supported")
    if response_types is not None and "code" not in response_types:
        raise RuntimeError(
            f"OIDC server does not support 'code' response type (supported: {response_types})"
        )

    return doc


# ---- Helpers ----


@contextmanager
def _output_to_nowhere() -> Iterator[None]:
    """Point this process's stdout and stderr, the files themselves, at nothing for
    a while, then back. A browser launcher inherits them: on Linux, xdg-open and
    the browser it starts write to them, ahead of a JSON answer, and hold the
    caller's pipe open for as long as the browser runs."""
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            if stream is not None:
                stream.flush()
        except (OSError, ValueError):
            pass
    saved: list[tuple[int, int]] = []
    devnull = None
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        for fd in (1, 2):
            try:
                copy = os.dup(fd)
            except OSError:
                continue  # Not open: nothing to keep from the launcher.
            saved.append((fd, copy))
            os.dup2(devnull, fd)
    except OSError:
        pass
    try:
        yield
    finally:
        for fd, copy in saved:
            os.dup2(copy, fd)
            os.close(copy)
        if devnull is not None:
            os.close(devnull)


def _open_url(url: str) -> bool:
    try:
        is_wsl = "WSL_DISTRO_NAME" in os.environ or "WSL_INTEROP" in os.environ
        has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

        if is_wsl and not has_display:
            return False

        with _output_to_nowhere():
            browser = webbrowser.get()
            if isinstance(browser, webbrowser.GenericBrowser) and browser.name not in [
                "open",
                "x-www-browser",
                "xdg-open",
            ]:
                return False

            return browser.open_new_tab(url)
    except (webbrowser.Error, ImportError, AttributeError):
        return False


async def _get_account_org(
    token: str, active_org: str | None = None
) -> tuple[str | None, str | None]:
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{API.construct_api_url('organization_path')}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                organizations = data["organizations"]

                # If active_org is specified, try to find it in the list
                if active_org:
                    for org in organizations:
                        if org["name"] == active_org:
                            return org["name"], org["verboseName"]

                # Default to first organization if active_org not found or not specified
                if organizations:
                    return organizations[0]["name"], organizations[0]["verboseName"]

                return None, None
            else:
                raise Exception(f"Failed to retrieve account organization: {resp.status}")


# ---- PKCE helpers (RFC 7636) ----


def _generate_code_verifier() -> str:
    """Generate a random code verifier (43-128 chars, RFC 7636 §4.1)."""
    return secrets.token_urlsafe(64)


def _generate_code_challenge(verifier: str) -> str:
    """S256 challenge = BASE64URL(SHA256(verifier)) per RFC 7636 §4.2."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


# How a callback page reads: it went well, it didn't, or it isn't over yet.
PageTone = Literal["success", "failure", "pending"]
_PAGE_ICONS: dict[str, tuple[str, str]] = {
    "success": ("#4ade80", '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>'),
    "failure": (
        "#f87171",
        '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
    ),
    "pending": ("#a3a3a3", '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>'),
}


def _callback_page(title: str, message: str, tone: PageTone = "success") -> str:
    """Generate a styled HTML callback page matching the Pipecat Cloud dashboard."""
    icon_color, icon_svg = _PAGE_ICONS[tone]
    # Pipecat logo SVG paths (from pipecat.daily.co/logo-light.svg), recolored for dark bg
    logo_svg = (
        '<svg width="48" height="29" viewBox="0 0 158 96" fill="none" xmlns="http://www.w3.org/2000/svg">'
        '<path d="M15.97 28.56c1.63-.62 3.47-.15 4.62 1.16l14.97 17.12h44.7l14.97-17.12c1.15-1.31 2.99-1.78 4.62-1.16'
        " 1.63.62 2.71 2.18 2.71 3.93v37.8h13.26v8.4H94.2V43.65l-8.89 10.17c-.8.91-1.94 1.43-3.15 1.43H33.67"
        'c-1.2 0-2.35-.52-3.15-1.43l-8.89-10.17v35.05H0v-8.4h13.26V32.49c0-1.75 1.08-3.31 2.71-3.93Z" fill="#e5e5e5"/>'
        '<path d="M94.2 87.1h21.63v8.4H94.2v-8.4Z" fill="#e5e5e5"/>'
        '<path d="M0 87.1h21.63v8.4H0v-8.4Z" fill="#e5e5e5"/>'
        '<path d="M44.66 73.1a5.58 5.58 0 1 1-11.16 0 5.58 5.58 0 0 1 11.16 0Z" fill="#e5e5e5"/>'
        '<path d="M82.34 73.1a5.58 5.58 0 1 1-11.17 0 5.58 5.58 0 0 1 11.17 0Z" fill="#e5e5e5"/>'
        '<path fill-rule="evenodd" clip-rule="evenodd" d="M81.03 10.18c-10.3 3.39-17.9 11.85-20.04 22.13l-.93 4.49'
        "-4.37-1.42c-6.03-1.96-12.45-.88-17.48 3.41l-5.35-6.23c6.13-5.24 13.77-7.17 21.17-5.99 3.74-11.35 12.8-20.36"
        " 24.47-24.19l.04-.01.05-.01c27.31-8.29 51.81 12.42 50.56 38.36h1.58c14.25 0 27.26 13.11 27.26 28.15"
        " 0 15.38-13.37 26.64-27.27 26.64h-7.66v-8.2h7.66c9.87 0 19.05-8.07 19.05-18.44 0-10.7-9.53-19.95-19.05-19.95"
        'h-11l.81-4.78c3.73-22.15-16.46-40.92-39.51-33.96Z" fill="#e5e5e5"/>'
        "</svg>"
    )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} - Pipecat Cloud</title>
<style>
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#0a0a0a; color:#e5e5e5;
         font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif; }}
  .card {{ text-align:center; padding:3rem; max-width:420px; }}
  .logo {{ margin:0 auto 2rem; opacity:0.5; }}
  .status {{ width:48px; height:48px; margin:0 auto 1.5rem; }}
  .status svg {{ width:48px; height:48px; stroke:{icon_color}; stroke-width:1.5; fill:none;
                 stroke-linecap:round; stroke-linejoin:round; }}
  h1 {{ font-size:1.25rem; font-weight:600; margin:0 0 0.5rem; color:#fafafa; }}
  p {{ font-size:0.875rem; color:#a3a3a3; margin:0; line-height:1.6; }}
</style></head>
<body><div class="card">
  <div class="logo">{logo_svg}</div>
  <div class="status"><svg viewBox="0 0 24 24">{icon_svg}</svg></div>
  <h1>{html.escape(title)}</h1>
  <p>{html.escape(message)}</p>
</div></body></html>"""


# ---- Localhost callback server ----


# What the callback page shows: a title, a line, and its tone.
CallbackPage = tuple[str, str, PageTone]


def _oauth_error_code(value: str) -> str:
    """An OAuth error code from the callback's query, reduced to the characters
    such codes are made of: it reaches the log and the login's state."""
    return re.sub(r"[^A-Za-z0-9_.-]", "", value)[:64] or "unknown_error"


async def _start_callback_server(
    expected_state: str,
    avoid_port: int | None = None,
    page: "asyncio.Future[CallbackPage] | None" = None,
) -> tuple[Any, int, "asyncio.Future"]:
    """Start a localhost HTTP server for the OAuth callback.

    Tries ports from CALLBACK_PORTS in order, using the first available, and
    `avoid_port` last: the port of a login just replaced, whose link may still be
    opened. Returns (runner, port, result_future); the result is (code, state,
    error), where error is the OAuth error code the browser came back with.

    Only a GET for the callback path that carries `expected_state` is the browser
    coming back (RFC 8252 §8.9), `error` included. Anything else gets a 400 or a
    404 and the login keeps waiting: a request without that state, one for
    another host name (a page reaching this port through DNS rebinding), another
    path or method.

    With `page`, the browser is shown that page once it is set (waiting up to
    CALLBACK_PAGE_WAIT_SECONDS), so it can say how the sign-in ended, not only
    that the browser came back.
    """
    from aiohttp import web

    result_future: asyncio.Future[tuple[str | None, str | None, str | None]] = (
        asyncio.get_event_loop().create_future()
    )
    bound: dict[str, int] = {}
    expected = expected_state.encode("utf-8")

    def refused(status: int, title: str, message: str) -> web.Response:
        return web.Response(
            status=status,
            text=_callback_page(title, message, "failure"),
            content_type="text/html",
        )

    async def handle_callback(request: web.Request) -> web.Response:
        port = bound.get("port")
        if (request.host or "").lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return refused(400, "Bad request", "This address answers only its own sign-in.")
        state = request.query.get("state") or ""
        if not secrets.compare_digest(state.encode("utf-8"), expected):
            return refused(
                400,
                "This isn't the sign-in that is waiting",
                "Use the newest sign-in link from the Pipecat Cloud CLI.",
            )
        code = request.query.get("code")
        error = request.query.get("error")

        if error:
            error = _oauth_error_code(error)
            logger.debug(f"OAuth callback received error: {error}")
            if not result_future.done():
                result_future.set_result((None, state, error))
        elif not result_future.done():
            result_future.set_result((code, state, None))

        if page is not None:
            try:
                title, message, tone = await asyncio.wait_for(
                    asyncio.shield(page), CALLBACK_PAGE_WAIT_SECONDS
                )
            except TimeoutError:
                title, message, tone = (
                    "Still signing in",
                    f"Run {STATUS_COMMAND} to see how it went.",
                    "pending",
                )
            return web.Response(text=_callback_page(title, message, tone), content_type="text/html")

        if error:
            return web.Response(
                text=_callback_page(
                    "Authentication failed",
                    "Something went wrong. Please try again.",
                    "failure",
                ),
                content_type="text/html",
            )
        return web.Response(
            text=_callback_page(
                "Authentication successful", "You can close this tab and return to your terminal."
            ),
            content_type="text/html",
        )

    async def not_found(_request: web.Request) -> web.Response:
        return web.Response(status=404, text="Not found")

    app = web.Application()
    app.router.add_get(CALLBACK_PATH, handle_callback, allow_head=False)
    # Everything else, HEAD on the callback path included.
    app.router.add_route("*", "/{tail:.*}", not_found)

    runner = web.AppRunner(app)
    await runner.setup()

    # Try each port in order. Developers often have services on common ports,
    # so we use a less-common range and try multiple.
    ports = [p for p in CALLBACK_PORTS if p != avoid_port]
    if avoid_port in CALLBACK_PORTS:
        ports.append(avoid_port)
    for port in ports:
        try:
            site = web.TCPSite(runner, CALLBACK_HOST, port)
            await site.start()
            bound["port"] = port
            return runner, port, result_future
        except OSError:
            continue

    await runner.cleanup()
    raise RuntimeError(
        f"Could not start local auth server on any port ({CALLBACK_PORTS[0]}-{CALLBACK_PORTS[-1]}). "
        "Are these ports all in use?"
    )


# ---- Authorization URL ----


def _redirect_uri(port: int) -> str:
    return f"http://{CALLBACK_HOST}:{port}{CALLBACK_PATH}"


def _authorize_url(
    authorize_endpoint: str,
    client_id: str,
    scopes: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
) -> str:
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scopes,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return f"{authorize_endpoint}?{params}"


# ---- Token exchange & refresh ----


class TokenExchangeError(RuntimeError):
    """The token endpoint refused the code. `status` is its HTTP status."""

    def __init__(self, status: int, body: str):
        super().__init__(f"Token exchange failed ({status}): {body}")
        self.status = status


async def _exchange_code(
    token_url: str, client_id: str, code: str, code_verifier: str, redirect_uri: str
) -> dict:
    """Exchange an authorization code for tokens at the OAuth token endpoint."""
    async with aiohttp.ClientSession() as session:
        async with session.post(
            token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": code_verifier,
            },
            headers={"User-Agent": USER_AGENT},
        ) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise TokenExchangeError(resp.status, body)
            return await resp.json()


@dataclass(frozen=True)
class RefreshEndpoint:
    """Where a token refresh is sent: the token endpoint, and the client ID."""

    token_url: str
    client_id: str


async def discover_refresh_endpoint() -> RefreshEndpoint | None:
    """Discover where a token refresh is sent, from the API server's OAuth config
    and the provider's discovery document: no hardcoded values. None on failure."""
    try:
        oauth_config = await _fetch_oauth_config()
        oidc = await _fetch_oidc_discovery(oauth_config["issuer"])
        return RefreshEndpoint(oidc["token_endpoint"], oauth_config["client_id"])
    except Exception as e:
        logger.debug(f"Token refresh config fetch failed: {describe_exception(e)}")
        return None


async def refresh_access_token(
    refresh_token: str, endpoint: RefreshEndpoint | None = None
) -> dict | None:
    """Refresh an OAuth access token. Returns new token dict or None on failure.

    Called by the API client when it detects an expired token. `endpoint` is
    where to send it (`discover_refresh_endpoint`), discovered here when not given.
    """
    if endpoint is None:
        endpoint = await discover_refresh_endpoint()
        if endpoint is None:
            return None

    async with aiohttp.ClientSession() as session:
        try:
            async with session.post(
                endpoint.token_url,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": endpoint.client_id,
                },
                headers={"User-Agent": USER_AGENT},
            ) as resp:
                if resp.status != 200:
                    logger.debug(f"Token refresh failed: {resp.status}")
                    return None
                return await resp.json()
        except (TimeoutError, aiohttp.ClientError) as e:
            logger.debug(f"Token refresh error: {describe_exception(e)}")
            return None


# ---- Login ----


def _minutes(seconds: int) -> str:
    minutes = seconds // 60
    return f"{minutes} minute{'' if minutes == 1 else 's'}"


def _fail(
    message: str,
    reason: str,
    exit_code: int = 1,
    outside: dict | None = None,
    **details: Any,
) -> NoReturn:
    """Report a failure the CLI itself found, and exit. In json mode the error
    object goes to stdout, as an API error's does, and the words to stderr.
    `details` go inside the error object; `outside` beside it."""
    if console.json_output:
        plain = Text.from_markup(message).plain
        console.output_json(
            {"error": {"error": plain, "reason": reason, **details}, **(outside or {})}
        )
    console.error(message)
    raise typer.Exit(exit_code)


def _could_not_stop(e: pending_login.PendingLoginError) -> str:
    message = (
        f"Could not stop the login waiting in the background ({escape(e.description)}), "
        "so it could still sign this computer in."
    )
    if e.untrusted_lock_file:
        return f"{message} {_untrusted_lock_file(e.untrusted_lock_file)} Delete it and try again."
    if e.lock_unsupported:
        return (
            f"{message} File locks don't work where your Pipecat Cloud config is stored. "
            f"Delete [bold]{escape(pending_login.state_path())}[/bold] and try again."
        )
    return f"{message} Try again in a moment, or check on it with [bold]{STATUS_COMMAND}[/bold]."


def _could_not_stop_after_storing(e: pending_login.PendingLoginError) -> str:
    """`_could_not_stop`, for `auth login` once its sign-in is stored: trying again
    would mean the browser again, and what keeps the sign-in is not using the
    other login's link."""
    message = (
        "Signed in, and the sign-in is stored. Could not stop the login waiting in the "
        f"background ({escape(e.description)}): if its link is used, it replaces this sign-in."
    )
    if e.untrusted_lock_file:
        return (
            f"{message} {_untrusted_lock_file(e.untrusted_lock_file)} Delete it, then check "
            f"on the other login with [bold]{STATUS_COMMAND}[/bold]."
        )
    if e.lock_unsupported:
        return (
            f"{message} File locks don't work where your Pipecat Cloud config is stored. "
            f"Delete [bold]{escape(pending_login.state_path())}[/bold] to stop it."
        )
    return f"{message} Check on it with [bold]{STATUS_COMMAND}[/bold]."


def _untrusted_lock_file(path: str) -> str:
    return (
        f"The lock file [bold]{escape(path)}[/bold] isn't a regular file you own, "
        "so it can't be used."
    )


def _stop_background_login() -> pending_login.LoginState | None:
    """Stop a login waiting in the background, before a sign-in that replaces it.
    Returns the login stopped. Exits when it can't be stopped: it could otherwise
    finish later and replace the new sign-in."""
    try:
        return pending_login.cancel_pending_login()
    except pending_login.PendingLoginError as e:
        _fail(_could_not_stop(e), "state_unavailable")


def _lookup_detail(e: AccountLookupError) -> str:
    """The end of a sentence about a failed lookup: the API's words, if any."""
    message = e.error.get("error") if isinstance(e.error, dict) else None
    return f": {escape(str(message).rstrip('.'))}." if message else "."


def _fail_account_lookup(e: AccountLookupError, signed_in: bool = False) -> NoReturn:
    """Report organizations that could not be read. `signed_in` is for `login`,
    whose sign-in is stored by then: the JSON says so beside the error."""
    if e.unauthorized and not signed_in:
        if console.json_output:
            console.output_json({"error": e.error})
        console.unauthorized()
        raise typer.Exit(1)
    detail = _lookup_detail(e)
    if not signed_in:
        _fail(f"Could not read your account's organizations{detail}", "organizations_unavailable")
    stored_token = config.get("token", use_env=False)
    _fail(
        _with_note(
            f"Signed in, but could not read your account's organizations{detail}\n"
            "Your sign-in is stored and your active organization is unchanged. Run "
            f"[bold]{PIPECAT_CLI_NAME} auth login[/bold] to try again.",
            _environment_token_note(stored_token),
        ),
        "unauthorized" if e.unauthorized else "organizations_unavailable",
        outside=_signed_in_json(stored_token),
    )


def _environment_token_in_use(stored_token: str | None) -> bool:
    """Whether commands take another token than the sign-in stored, or about to be
    stored: one given as PIPECAT_TOKEN, which the CLI reads ahead of the
    credentials file, even when it is empty."""
    token = os.environ.get("PIPECAT_TOKEN")
    return token is not None and token != stored_token


def _token_source(stored_token: str | None) -> str:
    """Where commands take their token from once a login stores its sign-in, named
    as `auth status` names it."""
    return "environment" if _environment_token_in_use(stored_token) else "stored"


def _signed_in_json(stored_token: str | None) -> dict:
    """What `auth login`'s JSON says once its sign-in is stored, whatever else."""
    return {"signed_in": True, "token_source": _token_source(stored_token)}


def _environment_token_note(
    stored_token: str | None, what: str = "this sign-in", stored_org: str | None = None
) -> str | None:
    """What to say when a sign-in is stored while PIPECAT_TOKEN is set: commands
    keep using the variable. PIPECAT_ORG set beside it would also come ahead of the
    active organization stored with the sign-in (`stored_org`, when known), which
    may not belong to it; unless it names that one."""
    if not _environment_token_in_use(stored_token):
        return None
    note = (
        f"PIPECAT_TOKEN is set, so commands in this shell keep using it, not {what}, "
        "until you unset it."
    )
    if "PIPECAT_ORG" in os.environ and (
        stored_org is None or os.environ["PIPECAT_ORG"] != stored_org
    ):
        note += " Unset PIPECAT_ORG too: commands use its organization ahead of the stored one."
    return note


def _with_note(message: str, note: str | None) -> str:
    return f"{message}\n{note}" if note else message


async def _sign_in() -> dict:
    """Run the browser sign-in (OAuth with PKCE) and return the token answer."""
    # Discover OAuth config from the API server — no hardcoded provider values.
    try:
        oauth_config = await _fetch_oauth_config()
        oidc = await _fetch_oidc_discovery(oauth_config["issuer"])
    except Exception as e:
        console.error(f"Failed to fetch authentication configuration: {e}")
        raise typer.Exit(1)

    authorize_url_base = oidc["authorization_endpoint"]
    token_url = oidc["token_endpoint"]
    client_id = oauth_config["client_id"]
    scopes = oauth_config["scopes"]

    # A login waiting in the background would otherwise finish too, as whichever
    # account its link signs in to. Its port goes last, in case its link is used.
    stopped = _stop_background_login()

    # Generate PKCE verifier + challenge, and the state the callback must carry.
    code_verifier = _generate_code_verifier()
    code_challenge = _generate_code_challenge(code_verifier)
    state = secrets.token_urlsafe(32)

    # Start callback server on the first available port.
    try:
        runner, port, result_future = await _start_callback_server(
            expected_state=state, avoid_port=stopped.port if stopped else None
        )
    except RuntimeError as e:
        console.error(str(e))
        raise typer.Exit(1)

    redirect_uri = _redirect_uri(port)

    try:
        authorize_url = _authorize_url(
            authorize_url_base, client_id, scopes, redirect_uri, code_challenge, state
        )

        # Open browser
        console.print("[dim]Opening browser for authentication...[/dim]")

        if not _open_url(authorize_url):
            console.print(
                f"\nOpen this URL in your browser to authenticate:\n[blue]{authorize_url}[/blue]\n"
            )
        console.print(
            "[dim]Sign in, or sign up for a new account, in the browser. "
            f"Waiting up to {_minutes(LOGIN_TIMEOUT_SECONDS)}...[/dim]"
        )

        # Wait for callback
        try:
            auth_code, returned_state, _error = await asyncio.wait_for(
                result_future, timeout=LOGIN_TIMEOUT_SECONDS
            )
        except TimeoutError:
            console.error(
                f"Authentication timed out after {_minutes(LOGIN_TIMEOUT_SECONDS)}. "
                f"Run [bold]{PIPECAT_CLI_NAME} auth login[/bold] to try again."
            )
            raise typer.Exit(1)

        if not auth_code:
            console.error("Authentication was cancelled or failed.")
            raise typer.Exit(1)

        # Verify state to prevent CSRF
        if returned_state != state:
            console.error("Authentication failed: state mismatch (possible CSRF attack).")
            raise typer.Exit(1)

        # Exchange code for tokens
        try:
            return await _exchange_code(
                token_url, client_id, auth_code, code_verifier, redirect_uri
            )
        except RuntimeError as e:
            console.error(f"Token exchange failed: {e}")
            raise typer.Exit(1)

    finally:
        await runner.cleanup()


@dataclass(frozen=True)
class _SignIn:
    """A browser sign-in's tokens, and the account's organizations read with them."""

    # Kept out of the repr, so no log line or traceback can show them.
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    # None when they could not be read; then `lookup_error` says why.
    organizations: list[OrganizationRef] | None
    lookup_error: AccountLookupError | None = None


async def _read_new_sign_in(tokens: dict) -> _SignIn:
    """Read the account a token answer signs in to. Stores nothing, so a
    background login can check it is still the current one before storing."""
    access_token = tokens["access_token"]
    # An answer without a refresh token must not leave the previous sign-in's in
    # place: the client would refresh with it, as whichever account it was.
    refresh_token = tokens.get("refresh_token") or ""
    expires_at = time.time() + tokens.get("expires_in", 86400)
    # A client holding only the new token. The CLI's own client refreshes the
    # stored sign-in once the expiry stored with it has passed, and would then
    # read the previous sign-in's account.
    client = _API(access_token)
    try:
        organizations = await list_account_organizations(client)
    except AccountLookupError as e:
        return _SignIn(access_token, refresh_token, expires_at, None, e)
    return _SignIn(access_token, refresh_token, expires_at, organizations)


def _store_sign_in(sign_in: _SignIn) -> OrganizationRef | None:
    """Store the sign-in, `auth login`'s and a background login's alike, with the
    active organization: the one already active if the account has it, else its
    first; none when the account has none. When the list could not be read it
    stays as it was; should it belong to another account, the API refuses it.
    Returns the organization made active."""
    # Another command may have changed the file while the browser was open.
    reload_user_config()
    previous = config.get("org")
    chosen = None
    if sign_in.organizations:
        chosen = next(
            (o for o in sign_in.organizations if o.name == previous), sign_in.organizations[0]
        )
    update_user_config(
        token=sign_in.access_token,
        refresh_token=sign_in.refresh_token,
        token_expires_at=sign_in.expires_at,
        active_org=chosen.name if chosen else None,
        clear_active_org=sign_in.organizations == [],
    )
    API.token = sign_in.access_token
    return chosen


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    moment = datetime.fromtimestamp(timestamp, tz=UTC)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _clock(timestamp: float) -> str:
    """A time of day in the local time zone, as people read it."""
    return datetime.fromtimestamp(timestamp).astimezone().strftime("%H:%M %Z").strip()


async def _start_background_login() -> None:
    """`auth login --no-wait`: hand the browser sign-in to a background process
    (see `pending_login`) and return as soon as it is waiting."""
    try:
        oauth_config = await _fetch_oauth_config()
        oidc = await _fetch_oidc_discovery(oauth_config["issuer"])
    except Exception as e:
        _fail(
            f"Failed to fetch authentication configuration: {escape(str(e))}",
            "auth_config_unavailable",
        )

    params = {
        "protocol": pending_login.WAITER_PROTOCOL,
        "authorize_endpoint": oidc["authorization_endpoint"],
        "token_endpoint": oidc["token_endpoint"],
        "client_id": oauth_config["client_id"],
        "scopes": oauth_config["scopes"],
        "timeout_seconds": LOGIN_TIMEOUT_SECONDS,
    }
    # One background login at a time: a new one replaces any still waiting.
    stopped = _stop_background_login()
    params["avoid_port"] = stopped.port if stopped else None
    with console.status("[dim]Starting the login...[/dim]", spinner="dots"):
        try:
            started: dict | pending_login.WaiterStartError = pending_login.start_waiter(params)
        except pending_login.WaiterStartError as e:
            started = e
    if isinstance(started, pending_login.WaiterStartError):
        _fail(
            f"Could not start the login in the background: {escape(started.message)}\n"
            f"To sign in here instead, run [bold]{LOGIN_COMMAND}[/bold] without --no-wait.",
            started.reason,
        )

    url = str(started["url"])
    started_at = float(started["started_at"])
    expires_at = float(started["expires_at"])
    opened = _open_url(url)
    # Said now, in the shell that started it: the background process has no
    # terminal, and `auth status` reads the variable in whichever shell runs it.
    # Nothing is stored yet, so any PIPECAT_TOKEN differs from what will be.
    note = _environment_token_note(None, "the sign-in this login stores")

    if console.json_output:
        console.output_json(
            {
                "status": "pending",
                "url": url,
                "started_at": _iso(started_at),
                "expires_at": _iso(expires_at),
                "opened_browser": opened,
                "check_command": STATUS_JSON_COMMAND,
                "token_source": _token_source(None),
            }
        )
        if note:
            console.print(note)
        return

    if opened:
        console.print(
            "Opened your browser to sign in, or sign up for a new account. "
            "If it didn't open, use this link:"
        )
    else:
        console.print("Open this link in a browser to sign in, or sign up for a new account:")
    console.print(url, markup=False, highlight=False, soft_wrap=True)
    console.print(
        f"\nThe login finishes in the background. It waits up to "
        f"{_minutes(LOGIN_TIMEOUT_SECONDS)}, until {_clock(expires_at)}. Check on it with:\n"
        f"  [bold]{STATUS_COMMAND}[/bold]"
    )
    if note:
        console.print(f"\n{note}")


@synchronizer.create_blocking
async def login(
    no_wait: bool = typer.Option(
        False,
        "--no-wait",
        help="Return at once and finish the browser sign-in in the background, for coding "
        f"agents and scripts. Check on it with '{STATUS_COMMAND}'.",
    ),
):
    if no_wait:
        await _start_background_login()
        return

    tokens = await _sign_in()

    # Read the account before storing anything, then store the sign-in and the
    # active organization together. An account with no organization yet keeps
    # its sign-in too, to set one up with.
    with console.status("[dim]Reading your account...[/dim]", spinner="dots"):
        sign_in = await _read_new_sign_in(tokens)
    # The sign-in is stored whatever PIPECAT_TOKEN holds, for once it is unset.
    # Until then commands in this shell keep using the variable, and each outcome
    # says so.
    token = sign_in.access_token
    note = _environment_token_note(token)
    # A login started in the background while the browser was open would replace
    # this sign-in if its link were used: it is stopped first, under the lock that
    # orders the store with it and with a token refresh another command may make.
    try:
        with pending_login.replacing_background_login():
            chosen = _store_sign_in(sign_in)
    except pending_login.PendingLoginError as e:
        _fail(
            _with_note(_could_not_stop_after_storing(e), note),
            "state_unavailable",
            outside=_signed_in_json(token),
        )
    if sign_in.lookup_error is not None:
        _fail_account_lookup(sign_in.lookup_error, signed_in=True)

    stored = f"[dim]Account details stored to [magenta]{user_config_path}[/magenta][/dim]"

    if chosen is not None:
        # Stored as active, but PIPECAT_ORG names another, which commands use while
        # it is set. With PIPECAT_TOKEN set too, the note says to unset both.
        note = _environment_token_note(token, stored_org=chosen.name)
        override = _org_env_override(chosen)
        overridden = (
            _active_org_overridden(chosen, override, _org_label(chosen))
            if override and not note
            else None
        )
        if console.json_output:
            console.output_json(
                {
                    "signed_in": True,
                    "organization": chosen.to_json(),
                    "next_command": None,
                    "token_source": _token_source(token),
                    "pipecat_org_override": override,
                }
            )
            for words in (overridden, note):
                if words:
                    console.print(words)
            return
        active = overridden or f"Active organization: {_org_label(chosen)}"
        console.success(_with_note(f"Authentication successful!\n{active}\n{stored}", note))
        return

    next_command = f"{ONBOARD_COMMAND} --org-name <org-id>"

    # Signed in, and the account has no organization yet: a new account. At a
    # terminal, set one up now; otherwise say what to run.
    if not console.json_output and stdin_is_interactive():
        console.success(_with_note(f"Signed in.\n{stored}", note))
        console.print(
            "\nYour account has no organization yet. Set one up now; "
            "your agents and secrets belong to it."
        )
        outcome = await _onboard_account(None, None, None, prompt=True)
        _render_onboard_outcome(outcome)
        return

    if console.json_output:
        console.output_json(
            {
                "signed_in": True,
                "organization": None,
                "next_command": next_command,
                "token_source": _token_source(token),
                "pipecat_org_override": None,
            }
        )
        if note:
            console.print(note)
        return
    console.success(
        _with_note(
            "Signed in. Your account has no organization yet. Set one up with:\n"
            f"  [bold]{next_command}[/bold]\n"
            "[dim]Leave out --org-name for a generated ID.[/dim]\n"
            f"{stored}",
            note,
        )
    )


# `signup` is the same command: the browser page that signs you in also offers
# to create an account.
auth_cli.command(
    name="login",
    help="Sign in to Pipecat Cloud. New accounts can sign up on the same browser page.",
)(login)
auth_cli.command(
    name="signup",
    help="Sign up or sign in to Pipecat Cloud. The same as login.",
)(login)


# ----- Onboard -----


def _org_label(org: OrganizationRef) -> str:
    if org.verbose_name:
        return f"[bold]{escape(org.verbose_name)}[/bold] ({org.name})"
    return f"[bold]{org.name}[/bold]"


def _uses_stored_sign_in() -> bool:
    """Whether the CLI's client holds the sign-in stored in the credentials file,
    which alone writes what the file keeps for its account."""
    return API.uses_stored_sign_in()


# Why `_store_for_sign_in` wrote nothing: the token came from PIPECAT_TOKEN, or
# the credentials file's sign-in changed while the command ran.
NOT_STORED_ENVIRONMENT_TOKEN = "environment_token"
NOT_STORED_SIGN_IN_CHANGED = "sign_in_changed"


def _store_for_sign_in(**changes: Any) -> str | None:
    """Write `changes` (`update_user_config`'s arguments) to the credentials file
    for the stored sign-in. Returns None once written, or why nothing was.

    What the file keeps beside its token belongs to that sign-in's account. A
    token given as PIPECAT_TOKEN can be another account's, and what it chose,
    stored there, would later be sent with the file's token. The file can also
    change while a command waits at a prompt (a login finishing in the
    background, `auth login` or `auth logout` in another shell), so the token is
    compared again in the same read of the file that the write starts from, under
    the lock that orders it with a background login. A browser sign-in's token
    that another command refreshed meanwhile is still this sign-in: its refresh
    token is the one this command read, unless the provider rotated it.
    """
    token = API.token
    if not token or not _uses_stored_sign_in():
        # Without the variable, the token came from the file, which has changed.
        if "PIPECAT_TOKEN" in os.environ:
            return NOT_STORED_ENVIRONMENT_TOKEN
        return NOT_STORED_SIGN_IN_CHANGED
    refresh_token = None if API._is_pat() else config.get("refresh_token", use_env=False)
    with pending_login.credentials_lock():
        if not update_user_config(
            only_for_token=token, or_refresh_token=refresh_token or None, **changes
        ):
            return NOT_STORED_SIGN_IN_CHANGED
    return None


def _store_active_org(org: OrganizationRef) -> str | None:
    """Store the organization as the active one for the stored sign-in. Returns
    None once stored, or why it wasn't (see `_store_for_sign_in`)."""
    return _store_for_sign_in(active_org=org.name)


def _sign_in_changed(what: str) -> str:
    return (
        f"{what}, because the stored sign-in changed while this command ran. Check which "
        f"account is signed in with [bold]{STATUS_COMMAND}[/bold]."
    )


def _active_org_not_stored(
    org: OrganizationRef, subject: str = "It", reason: str | None = NOT_STORED_ENVIRONMENT_TOKEN
) -> str:
    if reason == NOT_STORED_SIGN_IN_CHANGED:
        return _sign_in_changed(f"{subject} was not saved as your active organization")
    return (
        f"{subject} was not saved as your active organization, because the token came from "
        f"PIPECAT_TOKEN. Set PIPECAT_ORG={org.name} to select it."
    )


def _org_env_override(org: OrganizationRef) -> str | None:
    """The organization PIPECAT_ORG names, when it is set to another than `org`.
    Commands use PIPECAT_ORG before the credentials file's active organization."""
    name = os.environ.get("PIPECAT_ORG")
    return name if name and name != org.name else None


def _active_org_overridden(org: OrganizationRef, override: str, subject: str = "It") -> str:
    return (
        f"{subject} was saved as your active organization, but PIPECAT_ORG is set to "
        f"'{escape(override)}', and commands use that one while it is set. Unset PIPECAT_ORG, "
        f"or set PIPECAT_ORG={org.name}, to use {org.name}."
    )


# A PowerShell word that needs no quotes: it can't start a parameter, a
# variable, a splat or an expression.
_POWERSHELL_BARE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# PowerShell reads each of these as a single quote, ending a quoted string.
_POWERSHELL_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"


def _powershell_quote(value: str) -> str:
    """A value quoted for PowerShell: a single-quoted string is taken
    literally ($ and backticks included), with each single quote doubled."""
    if _POWERSHELL_BARE.fullmatch(value):
        return value
    quoted = "".join(c * 2 if c in _POWERSHELL_SINGLE_QUOTES else c for c in value)
    return f"'{quoted}'"


def _on_windows() -> bool:
    return os.name == "nt"


def _shell_quote(value: str) -> str:
    """A value quoted for the shell the command is likely run from: PowerShell
    on Windows, a POSIX shell elsewhere."""
    if _on_windows():
        return _powershell_quote(value)
    return shlex.quote(value)


def _onboard_command(org_name: str | None, display_name: str | None, trial_code: str | None) -> str:
    """This run's onboard command with its options. A trial code is shown as a
    placeholder: the output can end up in logs and transcripts."""
    parts = [ONBOARD_COMMAND]
    if org_name:
        parts += ["--org-name", _shell_quote(org_name)]
    if display_name:
        parts += ["--display-name", _shell_quote(display_name)]
    if trial_code:
        parts += ["--trial-code", "<trial-code>"]
    return " ".join(parts)


def _rerun_hint(org_name: str | None, display_name: str | None, trial_code: str | None) -> str:
    """What to do after an answer that was lost or could not be read: look
    first, and run the same command again only when no organization is listed.
    A listed organization shows membership only: a request with an ID can join
    an invitation to it as well as create it. A bare rerun is not the advice:
    without the options it could set up a different organization."""
    if org_name:
        found = f"If '{org_name}' is listed, your account belongs to it."
    else:
        found = "If an organization is listed, your account belongs to it."
    lines = [
        f"Check first with [bold]{PIPECAT_CLI_NAME} organizations list[/bold].",
        f"{found} {_choose_org_hint('it')}",
    ]
    env_org = os.environ.get("PIPECAT_ORG")
    if env_org and API.uses_stored_sign_in():
        lines.append(
            f"PIPECAT_ORG is set to '{escape(env_org)}', and commands use that organization "
            "while it is set."
        )
    if trial_code:
        if org_name:
            known = f"If you know it created '{org_name}', redeem the code on its billing page"
            where = billing_link(org_name, None, config.get("dashboard_host"))
        else:
            known = (
                "If you know it created one, redeem the code on that organization's billing "
                "page in the dashboard"
            )
            where = config.get("dashboard_host") or DEFAULT_DASHBOARD_HOST
        lines.append(
            "The trial code was not redeemed. It applies only to an organization this request "
            f"created, and the list can't show that. {known}:\n{escape(where)}"
        )
    command = _onboard_command(org_name, display_name, trial_code)
    lines.append(
        "If no organization is listed, run the same command again:\n"
        f"  [bold]{escape(command)}[/bold]"
    )
    return "\n".join(lines)


def _choose_org_hint(what: str) -> str:
    """How to choose an organization: `organizations select` stores the choice
    for the credentials file's sign-in, so a PIPECAT_TOKEN user sets PIPECAT_ORG."""
    if API.uses_stored_sign_in():
        return f"Run [bold]{PIPECAT_CLI_NAME} organizations select[/bold] to choose {what}."
    return (
        f"Run [bold]{PIPECAT_CLI_NAME} organizations list[/bold] and set PIPECAT_ORG to "
        f"choose {what}; the token came from PIPECAT_TOKEN."
    )


def _org_name_param(value: str | None) -> str | None:
    """Check --org-name against the API's rule. Typer's own wording for a bad
    value changes between releases, so the message is this CLI's."""
    if value is None:
        return value
    value = value.strip()
    problem = validate_org_name(value)
    if problem:
        raise typer.BadParameter(problem)
    return value


def _trial_code_param(value: str | None) -> str | None:
    if value is None:
        return value
    value = value.strip()
    problem = validate_trial_code(value)
    if problem:
        raise typer.BadParameter(problem)
    return value


def _validate_prompted_org_name(value: str) -> bool | str:
    value = value.strip()
    if not value:
        return True
    return validate_org_name(value) or True


async def _ask(question) -> str:
    answer = await question.ask_async()
    if answer is None:
        console.print(
            "[yellow]No organization was set up.[/yellow] "
            f"Run [bold]{ONBOARD_COMMAND}[/bold] when you're ready."
        )
        raise typer.Exit(1)
    return answer.strip()


async def _prompt_for_org_name() -> str | None:
    """Ask for the organization ID, the way the dashboard does. Blank means a
    generated one."""
    answer = await _ask(
        questionary.text(
            "Organization ID (permanent; lowercase letters, numbers and hyphens; "
            "Enter for a generated ID):",
            validate=_validate_prompted_org_name,
        )
    )
    return answer or None


async def _prompt_for_display_name() -> str | None:
    answer = await _ask(
        questionary.text("Organization name, shown in the dashboard (Enter to skip):")
    )
    return answer or None


async def _refuse_if_account_has_organization(
    trial_code: str | None = None, org_name: str | None = None
) -> None:
    """Stop when the account already belongs to an organization.

    The API creates an organization every time onboarding is asked, whatever
    the account has, so this check is what makes a second run safe: a retry
    after an answer was lost, when the first run may have created one. Such a
    retry still finishes what it safely can: when the account has exactly one
    organization and the active one is not it (none is stored, or the one
    stored is another account's, left from an earlier sign-in), that one
    becomes active, provided it can be the one asked for: no ID was given
    (`org_name`), or it has that ID. Another one is left as it is, since it
    is not what this run set out to set up. A trial code is never redeemed
    here; the billing page is where to redeem it.
    """
    try:
        with console.status("[dim]Checking your account...[/dim]", spinner="dots"):
            organizations = await list_account_organizations(API)
    except AccountLookupError as e:
        _fail_account_lookup(e)
    if not organizations:
        return

    # For the stored sign-in, the file's active organization is what this may
    # change. Commands read PIPECAT_ORG first: when it names another organization
    # than the file's, that is reported beside it, and when the file names none
    # of the account's, the one PIPECAT_ORG names is reported as active. A token
    # from PIPECAT_TOKEN has nothing stored for it, so what counts is what
    # commands would use.
    if API.uses_stored_sign_in():
        active_name = config.get("org", use_env=False)
    else:
        active_name = config.get("org")
    active_set = False
    not_stored = None
    only = organizations[0] if len(organizations) == 1 else None
    if (
        only is not None
        and active_name != only.name
        and (org_name is None or org_name == only.name)
    ):
        active_name = organizations[0].name
        not_stored = _store_active_org(organizations[0])
        active_set = not_stored is None
    active = next((o for o in organizations if o.name == active_name), None)
    if active is None:
        env_name = os.environ.get("PIPECAT_ORG")
        active = next((o for o in organizations if o.name == env_name), None)
    override = _org_env_override(active) if active and not not_stored else None
    dashboard_host = config.get("dashboard_host")
    link = billing_link(active.name, None, dashboard_host) if active else None

    names = ", ".join(_org_label(o) for o in organizations)
    lines = [
        f"Your account already belongs to an organization: {names}. "
        "Onboarding sets up a first organization only."
    ]
    if active and not_stored:
        lines.append(_active_org_not_stored(active, _org_label(active), not_stored))
    elif active and override:
        lines.append(_active_org_overridden(active, override, _org_label(active)))
    elif active and active_set:
        lines.append(f"{_org_label(active)} is now your active organization.")
    elif active is None:
        lines.append(f"[dim]{_choose_org_hint('the active one')}[/dim]")
    trial = None
    if trial_code:
        trial = TrialCodeResult(False, "has_organization")
        where = link or (dashboard_host or DEFAULT_DASHBOARD_HOST)
        lines.append(
            f"The trial code was not redeemed. Redeem it on the billing page:\n{escape(where)}"
        )
    _fail(
        "\n".join(lines),
        "has_organization",
        organizations=[o.to_json() for o in organizations],
        active_organization=active.to_json() if active else None,
        active_organization_set=active_set,
        pipecat_org_override=override,
        trial_code=trial.to_json() if trial else None,
        billing_url=link,
    )


def _refuse_personal_access_token() -> None:
    """Onboarding takes only a browser sign-in; the API refuses a PAT."""
    if (API.token or "").startswith("pcc_pat_"):
        _fail(
            "Setting up an organization needs a browser sign-in, not a Personal Access "
            f"Token. Run [bold]{PIPECAT_CLI_NAME} auth login[/bold] first.",
            "browser_sign_in_required",
        )


# A gateway's answer to the onboarding request is not the API's: the API may
# still have finished creating the organization behind it.
_GATEWAY_STATUSES = (502, 503, 504)


async def _create_or_join(
    org_name: str | None, display_name: str | None, trial_code: str | None, prompt: bool
) -> tuple[dict, str | None]:
    """POST the onboarding request, listing the account's organizations right
    before every attempt. When prompting, an ID the API refuses (taken or
    reserved) is asked for again. Returns the answer and the ID sent."""
    while True:
        await _refuse_if_account_has_organization(trial_code, org_name)
        _refuse_personal_access_token()
        with console.status("[dim]Setting up your organization...[/dim]", spinner="dots"):
            data, error = await API.bubble_error().onboarding(
                name=org_name, verbose_name=display_name
            )
        if not error:
            return data or {}, org_name
        status = API.error_status
        if status in _GATEWAY_STATUSES or (API.no_response() and not API.request_never_sent):
            what = f"failed with status {status} at a gateway" if status else "got no answer"
            _fail(
                f"The request to set up your organization {what}, so it may or may not "
                f"have created one.\n{_rerun_hint(org_name, display_name, trial_code)}",
                "no_response",
                status=status,
                retry_command=_onboard_command(org_name, display_name, trial_code),
            )
        API.print_error()
        if prompt and status == 400:
            org_name = await _prompt_for_org_name()
            continue
        raise typer.Exit(1)


async def _list_after_onboarding() -> tuple[list[OrganizationRef], AccountLookupError | None]:
    """The account's organizations, and the error when they could not be read.
    An empty list is evidence only when the error is None."""
    try:
        return await list_account_organizations(API), None
    except AccountLookupError as e:
        return [], e


def _created_organization(
    listed: list[OrganizationRef], org_name: str | None
) -> OrganizationRef | None:
    """Which listed organization this run created, or None when the list does
    not settle it. The API gives a new organization the ID it was sent, so only
    that ID counts. A generated ID can't be told from the list: a membership
    that appeared since the check (an invitation accepted meanwhile, say) could
    be the only one listed while the new organization is not yet."""
    if org_name is None:
        return None
    return next((o for o in listed if o.name == org_name), None)


def _fail_organization_unknown(
    created: bool,
    org_name: str | None,
    listed: list[OrganizationRef],
    lookup_error: AccountLookupError | None,
    trial_code: str | None,
    invitation_gone: bool,
) -> NoReturn:
    """The request succeeded, but which organization it set up can't be told.
    Nothing is stored as active and no trial code is redeemed: either could
    land on an organization this run did not set up.

    An invitation's organization is reported gone only when the answer says so,
    with an organization of null: the API sends that when none of the invited
    organizations exists. An empty list is no such evidence, since a brand-new
    account's list can read as empty (see `list_account_organizations`)."""
    hint = _choose_org_hint("it")
    names = ", ".join(_org_label(o) for o in listed)
    if created:
        lead = "Your organization was set up, but the answer did not name it"
    else:
        lead = (
            "Your account joined an organization through a pending invitation, but the "
            "answer did not name it"
        )
    if not created and invitation_gone:
        lines = [
            "Your account was invited to an organization that no longer exists, so no "
            "organization was set up. Ask for a new invitation."
        ]
        if listed:
            lines.append(f"Your account belongs to: {names}. {_choose_org_hint('one')}")
    elif lookup_error is not None:
        lines = [
            f"{lead}, and your organizations could not be listed{_lookup_detail(lookup_error)}",
            hint,
        ]
    elif not listed:
        lines = [
            f"{lead}, and your account lists no organization yet. Run "
            f"[bold]{PIPECAT_CLI_NAME} organizations list[/bold] in a minute to check again."
        ]
    elif org_name is not None:
        # Every listed organization is another than the one created: none to choose.
        lines = [
            f"{lead}, and '{org_name}' is not listed yet. Run "
            f"[bold]{PIPECAT_CLI_NAME} organizations list[/bold] in a minute to check again."
        ]
    else:
        lines = [f"{lead}, and your organizations do not show which one it is: {names}. {hint}"]
    trial = None
    if trial_code:
        # A joined organization was set up by someone else: never one to redeem on.
        reason = "organization_unknown" if created else "joined_existing_organization"
        trial = TrialCodeResult(False, reason)
    if trial and created:
        host = config.get("dashboard_host") or DEFAULT_DASHBOARD_HOST
        lines.append(
            "The trial code was not redeemed. Redeem it on the organization's billing page "
            f"in the dashboard:\n{escape(host)}"
        )
    elif trial:
        lines.append("The trial code was not redeemed.")
    _fail(
        "\n".join(lines),
        "organization_unknown",
        # Null when the account's organizations could not be listed.
        organizations=None if lookup_error else [o.to_json() for o in listed],
        trial_code=trial.to_json() if trial else None,
    )


async def _onboard_account(
    org_name: str | None,
    display_name: str | None,
    trial_code: str | None,
    prompt: bool,
) -> OnboardOutcome:
    """Set up the signed-in account's first organization, make it the active
    one, redeem a trial code on it, and read its billing status."""
    if prompt:
        # Before asking anything, so an account that can't onboard isn't asked.
        await _refuse_if_account_has_organization(trial_code, org_name)
        _refuse_personal_access_token()
        if org_name is None:
            org_name = await _prompt_for_org_name()
        if display_name is None:
            display_name = await _prompt_for_display_name()

    data, org_name = await _create_or_join(org_name, display_name, trial_code, prompt)

    outcome = onboarding_answer_outcome(data)
    if outcome is None:
        return await _onboarding_outcome_unknown(org_name, display_name, trial_code)

    created = outcome == "created"
    named = OrganizationRef.from_api(data.get("organization"))
    joined: list[OrganizationRef] = []
    listed: list[OrganizationRef] = []
    lookup_error: AccountLookupError | None = None
    if created:
        organization = named
        if organization is None:
            listed, lookup_error = await _list_after_onboarding()
            organization = _created_organization(listed, org_name)
    else:
        # The account had no organization before, so every one it has now was
        # joined through an invitation. The answer names only one of them, or
        # null when none of the invited organizations exists: then no listed
        # organization is the invitation's, whatever the list holds.
        listed, lookup_error = await _list_after_onboarding()
        if "organization" in data and data["organization"] is None:
            _fail_organization_unknown(False, org_name, listed, lookup_error, trial_code, True)
        joined = list(listed)
        if named and named.name not in {o.name for o in joined}:
            joined.insert(0, named)
        organization = named or (joined[0] if joined else None)
        if organization is not None:
            primary = organization.name
            joined.sort(key=lambda o: o.name != primary)

    if organization is None:
        _fail_organization_unknown(created, org_name, listed, lookup_error, trial_code, False)

    not_stored = _store_active_org(organization)
    active_set = not_stored is None

    trial: TrialCodeResult | None = None
    if trial_code and created:
        with console.status("[dim]Redeeming trial code...[/dim]", spinner="dots"):
            trial = await redeem_trial_code(API, organization.name, trial_code)
    elif trial_code:
        # Never on an organization someone else set up.
        trial = TrialCodeResult(False, "joined_existing_organization")

    return OnboardOutcome(
        outcome=outcome,
        organization=organization,
        joined_organizations=joined,
        trial_code=trial,
        unused_org_name=org_name if not created else None,
        unused_display_name=display_name if not created else None,
        active_organization_set=active_set,
        not_stored_reason=not_stored,
        pipecat_org_override=_org_env_override(organization) if active_set else None,
        **await _billing_for(organization),
    )


async def _billing_for(organization: OrganizationRef) -> dict:
    with console.status("[dim]Checking billing...[/dim]", spinner="dots"):
        billing = await fetch_billing_status(API, organization.name)
    return {
        "billing": billing,
        "billing_url": billing_link(organization.name, billing, config.get("dashboard_host")),
    }


async def _onboarding_outcome_unknown(
    org_name: str | None, display_name: str | None, trial_code: str | None
) -> OnboardOutcome:
    """The API answered, but not in a shape that says whether it created an
    organization or joined the account to one (a body that could not be read,
    say). Report what the account has now, without saying how it got it, and
    redeem no trial code: the organization may not be one this run created.

    Only an organization with the ID sent is reported and stored as active.
    Another listed one may be a membership that appeared meanwhile, and a
    generated ID can't be told from the list, so then nothing is stored and the
    organizations are listed to choose from."""
    unknown = (
        "The request to set up your organization was answered, but the answer could not be read"
    )
    retry = _rerun_hint(org_name, display_name, trial_code)
    retry_command = _onboard_command(org_name, display_name, trial_code)
    trial = TrialCodeResult(False, "outcome_unknown") if trial_code else None
    trial_json = trial.to_json() if trial else None
    try:
        with console.status("[dim]Checking your account...[/dim]", spinner="dots"):
            organizations = await list_account_organizations(API)
    except AccountLookupError as e:
        _fail(
            f"{unknown}, and your organizations could not be listed{_lookup_detail(e)}\n{retry}",
            "outcome_unknown",
            organizations=None,
            trial_code=trial_json,
            retry_command=retry_command,
        )
    if not organizations:
        _fail(
            f"{unknown}, and your account has no organization yet.\n{retry}",
            "outcome_unknown",
            organizations=[],
            trial_code=trial_json,
            retry_command=retry_command,
        )

    organization = next((o for o in organizations if o.name == org_name), None)
    if organization is None:
        names = ", ".join(_org_label(o) for o in organizations)
        lines = [
            f"{unknown}, so whether it created an organization or joined one you were invited "
            f"to is not known. Your account belongs to: {names}. {_choose_org_hint('one')}"
        ]
        if trial:
            host = config.get("dashboard_host") or DEFAULT_DASHBOARD_HOST
            lines.append(
                "The trial code was not redeemed. If an organization was created, redeem it "
                f"on that organization's billing page in the dashboard:\n{escape(host)}"
            )
        _fail(
            "\n".join(lines),
            "outcome_unknown",
            organizations=[o.to_json() for o in organizations],
            trial_code=trial_json,
        )
    not_stored = _store_active_org(organization)
    active_set = not_stored is None
    return OnboardOutcome(
        outcome="unknown",
        organization=organization,
        other_organizations=[o for o in organizations if o.name != organization.name],
        trial_code=trial,
        active_organization_set=active_set,
        not_stored_reason=not_stored,
        pipecat_org_override=_org_env_override(organization) if active_set else None,
        **await _billing_for(organization),
    )


_TRIAL_CODE_LINES = {
    "already_redeemed": "the organization already has an active trial.",
    "already_used": "the organization has already used this code.",
    "invalid": "the code is not valid or could not be redeemed.",
    "joined_existing_organization": (
        "you joined an existing organization, and a trial code only applies to an "
        "organization you create."
    ),
    "outcome_unknown": (
        "it isn't known whether this run created the organization, so the code was not "
        "redeemed. Redeem it on the billing page below."
    ),
}


def _trial_code_line(result: TrialCodeResult) -> str:
    if result.applied:
        return "Trial code applied."
    reason = _TRIAL_CODE_LINES.get(result.reason or "")
    if reason is None:
        detail = f": {escape(result.message)}" if result.message else ""
        reason = f"the request failed{detail}. You can redeem the code on the billing page below."
    return f"[yellow]Trial code not applied:[/yellow] {reason}"


def _billing_lines(outcome: OnboardOutcome) -> str:
    return _billing_text(outcome.billing, outcome.billing_url)


def _billing_text(billing: BillingStatus | None, billing_url: str) -> str:
    # An instruction, not a forecast: the API checks billing only for the sessions
    # that need it (those that create a Daily room, and telephony), not for every one.
    url = escape(billing_url)
    if billing is None:
        return (
            "Could not check whether billing is set up. If it isn't, add a card or redeem "
            f"a trial code before starting sessions:\n{url}"
        )
    if billing.billing_ready:
        how = "a card on file" if billing.payment_method_on_file else "an active trial"
        return f"Billing is set up ({how}).\nBilling: {url}"
    return (
        "[yellow]Billing is not set up yet.[/yellow] Add a card or redeem a trial code "
        f"before starting sessions (deploying doesn't need one):\n{url}"
    )


def _render_onboard_outcome(outcome: OnboardOutcome) -> None:
    org = outcome.organization
    override = outcome.pipecat_org_override
    if console.json_output:
        console.output_json(outcome.to_json())
        # The words go to stderr in json mode, beside the object's keys.
        if not outcome.active_organization_set:
            console.print(_active_org_not_stored(org, _org_label(org), outcome.not_stored_reason))
        elif override:
            console.print(_active_org_overridden(org, override, _org_label(org)))
        return

    if not outcome.active_organization_set:
        active = _active_org_not_stored(org, reason=outcome.not_stored_reason)
    elif override:
        active = _active_org_overridden(org, override)
    else:
        active = "It is now your active organization."
    lines = []
    if outcome.outcome == "created":
        lines.append(f"Created organization {_org_label(org)}. {active}")
    elif outcome.outcome == "unknown":
        lines.append(f"Your account now belongs to {_org_label(org)}. {active}")
        if outcome.other_organizations:
            others = ", ".join(_org_label(o) for o in outcome.other_organizations)
            lines.append(f"It also belongs to: {others}.")
        lines.append(
            "The answer to the setup request could not be read, so whether it created this "
            "organization or joined one you were invited to is not known."
        )
    else:
        lines.append(
            f"Joined organization {_org_label(org)} through a pending invitation. {active}"
        )
        others = [o for o in outcome.joined_organizations if o.name != org.name]
        if others:
            lines.append("Also joined: " + ", ".join(_org_label(o) for o in others) + ".")
        unused = []
        if outcome.unused_org_name:
            unused.append(f"the ID '{outcome.unused_org_name}'")
        if outcome.unused_display_name:
            unused.append(f"the name '{escape(outcome.unused_display_name)}'")
        not_used = (
            f", so {' and '.join(unused)} {'was' if len(unused) == 1 else 'were'} not used"
            if unused
            else ""
        )
        lines.append(f"No new organization was created{not_used}.")
    if outcome.trial_code:
        lines.append(_trial_code_line(outcome.trial_code))
    lines.append("")
    lines.append(_billing_lines(outcome))
    console.success("\n".join(lines))


@auth_cli.command(
    name="onboard",
    help="Set up your account's first organization after signing up. An account with a "
    "pending invitation joins the invited organization instead. Without --org-name, asks "
    "for the organization's ID and name at a terminal, and generates an ID elsewhere.",
)
@synchronizer.create_blocking
@requires_token
async def onboard(
    org_name: str | None = typer.Option(
        None,
        "--org-name",
        callback=_org_name_param,
        help="Organization ID, which can't be changed later: 3-63 lowercase letters, "
        "numbers and hyphens",
    ),
    display_name: str | None = typer.Option(
        None, "--display-name", help="Organization name shown in the dashboard"
    ),
    trial_code: str | None = typer.Option(
        None,
        "--trial-code",
        callback=_trial_code_param,
        help="Trial code to redeem on the new organization",
    ),
):
    if display_name is not None:
        display_name = display_name.strip() or None
    prompt = org_name is None and not console.json_output and stdin_is_interactive()
    outcome = await _onboard_account(org_name, display_name, trial_code, prompt=prompt)
    _render_onboard_outcome(outcome)


# ----- Status -----


@dataclass
class _AuthStatus:
    """What `auth status` reports: whatever is left between this machine and
    starting sessions, so a coding agent can tell the developer what to do next."""

    # The last background login (`login --no-wait`), or None when there is none.
    login: pending_login.LoginState | None
    # Whether the CLI holds a sign-in the API accepts; None when it could not tell.
    signed_in: bool | None
    auth_method: str | None  # "oauth" (a browser sign-in) or "pat"
    # "environment" when PIPECAT_TOKEN is set to anything but the stored token,
    # even to nothing: commands use it ahead of the stored sign-in, whatever a
    # login stores. None with no token at all.
    token_source: str | None
    # The organization commands act on: the active one, else the account's first.
    organization: OrganizationRef | None
    has_org: bool | None
    billing: BillingStatus | None
    billing_url: str | None
    next_command: str | None
    # Why `signed_in` or `has_org` is not what it seems: the API refused the
    # sign-in, or could not be asked.
    account_error: dict | None
    # Where `organization` comes from: "environment" (PIPECAT_ORG), "stored" (the
    # credentials file's active organization) or "default" (the account's first,
    # which commands take when neither names one).
    organization_source: str | None = None
    # The credentials file's active organization, when a token given as
    # PIPECAT_TOKEN would be sent with it and its account doesn't belong to it:
    # no organization is selected for that token until PIPECAT_ORG names one.
    unusable_stored_organization: str | None = None

    def login_json(self) -> dict:
        login = self.login
        if login is None:
            return {
                "status": "none",
                "url": None,
                "started_at": None,
                "expires_at": None,
                "finished_at": None,
                "reason": None,
                "message": None,
            }
        return {
            "status": login.status,
            "url": login.url if login.status == "pending" else None,
            "started_at": _iso(login.started_at),
            "expires_at": _iso(login.expires_at),
            "finished_at": _iso(login.finished_at),
            "reason": login.reason,
            "message": login.message,
        }

    def to_json(self) -> dict:
        return {
            "login": self.login_json(),
            "signed_in": self.signed_in,
            "auth_method": self.auth_method,
            "token_source": self.token_source,
            "organization": self.organization.to_json() if self.organization else None,
            "has_org": self.has_org,
            "billing": self.billing.to_json() if self.billing else None,
            "billing_url": self.billing_url,
            "next_command": self.next_command,
            "account_error": self.account_error,
            "organization_source": self.organization_source,
            "unusable_stored_organization": self.unusable_stored_organization,
        }


def _lookup_error_json(e: AccountLookupError) -> dict:
    if e.unauthorized:
        return {
            "reason": "unauthorized",
            "status": e.status,
            "message": "The API refused the token.",
        }
    message = e.error.get("error") if isinstance(e.error, dict) else None
    if not isinstance(message, str) or not message:
        message = f"The API answered {e.status}." if e.status else "The API could not be reached."
    return {"reason": "unavailable", "status": e.status, "message": message}


async def _read_auth_status() -> _AuthStatus:
    login = pending_login.current_login()

    # A background login may have stored a sign-in since this process started.
    reload_user_config()
    token = config.get("token") or None
    API.token = token
    # Named as `auth login` names it: "environment" while PIPECAT_TOKEN, even an
    # empty one, keeps commands from the stored sign-in.
    token_source = None
    if token or "PIPECAT_TOKEN" in os.environ:
        token_source = _token_source(config.get("token", use_env=False))
    is_pat = bool(token and token.startswith("pcc_pat_"))
    auth_method = None if not token else ("pat" if is_pat else "oauth")

    signed_in: bool | None = False
    organizations: list[OrganizationRef] | None = None
    account_error = None
    # The CLI's client refreshes an expired sign-in first. While a login waits,
    # the stored token is read as it is: a refresh could land after the waiter
    # stores the new sign-in, and put the old account's token back.
    pending = login is not None and login.status in pending_login.UNFINISHED
    client = _API(token) if pending else API
    if token and pending and API._is_token_expired():
        signed_in = None
        account_error = {
            "reason": "not_checked",
            "status": None,
            "message": "The stored sign-in has expired. It isn't refreshed while a login is "
            "waiting, which would replace it.",
        }
    elif token:
        try:
            organizations = await list_account_organizations(client)
            signed_in = True
        except AccountLookupError as e:
            account_error = _lookup_error_json(e)
            signed_in = False if e.unauthorized else None

    organization = None
    organization_source = None
    unusable_stored_organization = None
    active = config.get("org")
    active_source = "environment" if os.environ.get("PIPECAT_ORG") else "stored"
    if signed_in is not False:
        if organizations is not None:
            found = next((o for o in organizations if o.name == active), None)
            if (
                active
                and found is None
                and active_source == "stored"
                and not _uses_stored_sign_in()
            ):
                # The file's organization goes with the file's sign-in. Commands
                # would send it with this token, whose account isn't in it.
                unusable_stored_organization = active
            elif active:
                organization, organization_source = found or OrganizationRef(active), active_source
            elif organizations:
                organization, organization_source = organizations[0], "default"
        elif active:
            organization, organization_source = OrganizationRef(active), active_source
    has_org = None if organizations is None else bool(organizations)

    billing = None
    billing_url = None
    if organization is not None:
        if signed_in:
            billing = await fetch_billing_status(client, organization.name)
        billing_url = billing_link(organization.name, billing, config.get("dashboard_host"))

    next_command = None
    if login is not None and login.status in pending_login.UNFINISHED:
        pass  # The browser is the next step; `login.url` is where, once it waits.
    elif signed_in is False:
        # A token from the environment is used whatever a login stores, even one
        # that is the stored sign-in's: a new sign-in leaves the variable as it is.
        if "PIPECAT_TOKEN" not in os.environ:
            # After a background login, another: a command that waits for the
            # browser would outlast the shell of whatever runs it.
            next_command = f"{LOGIN_COMMAND} --no-wait" if login is not None else LOGIN_COMMAND
    elif signed_in and has_org is False:
        # Onboarding takes a browser sign-in only.
        next_command = LOGIN_COMMAND if is_pat else f"{ONBOARD_COMMAND} --org-name <org-id>"

    return _AuthStatus(
        login=login,
        signed_in=signed_in,
        auth_method=auth_method,
        token_source=token_source,
        organization=organization,
        has_org=has_org,
        billing=billing,
        billing_url=billing_url,
        next_command=next_command,
        account_error=account_error,
        organization_source=organization_source,
        unusable_stored_organization=unusable_stored_organization,
    )


def _render_auth_status(report: _AuthStatus) -> None:
    login = report.login
    if login is not None:
        if login.status == "pending" and login.expires_at is not None:
            console.print(
                f"[bold]Login:[/bold] waiting for the browser until {_clock(login.expires_at)}. "
                "Open this link to sign in, or sign up for a new account:"
            )
            console.print(login.url or "", markup=False, highlight=False, soft_wrap=True)
        elif login.status == "starting":
            console.print("[bold]Login:[/bold] starting in the background.")
        elif login.status == "succeeded":
            when = f" at {_clock(login.finished_at)}" if login.finished_at else ""
            console.print(f"[bold]Login:[/bold] succeeded{when}.")
        else:
            words = "expired" if login.status == "expired" else "failed"
            detail = f" {escape(login.message)}" if login.message else ""
            console.print(f"[bold]Login:[/bold] {words}.{detail}")

    method = "a Personal Access Token" if report.auth_method == "pat" else "a browser sign-in"
    source = " from PIPECAT_TOKEN" if report.token_source == "environment" else ""
    if report.signed_in:
        console.print(f"[bold]Signed in:[/bold] yes, with {method}{source}.")
    elif report.signed_in is False and report.token_source is None:
        console.print("[bold]Signed in:[/bold] no.")
    elif report.signed_in is False and report.auth_method is None:
        console.print("[bold]Signed in:[/bold] no. PIPECAT_TOKEN is set, but empty.")
    elif report.signed_in is False:
        console.print(f"[bold]Signed in:[/bold] no. The API refused {method}{source}.")
    else:
        message = (report.account_error or {}).get("message") or ""
        console.print(f"[bold]Signed in:[/bold] could not check. {escape(message)}")

    if report.signed_in is not False:
        if report.has_org is False:
            console.print("[bold]Organization:[/bold] none yet.")
        elif report.organization is not None:
            source = " (from PIPECAT_ORG)" if report.organization_source == "environment" else ""
            console.print(f"[bold]Organization:[/bold] {_org_label(report.organization)}{source}")
        elif report.unusable_stored_organization:
            console.print(
                "[bold]Organization:[/bold] none selected. Commands would use "
                f"{escape(report.unusable_stored_organization)}, the credentials file's active "
                "organization, but PIPECAT_TOKEN's account doesn't belong to it. "
                + _choose_org_hint("one")
            )
    if report.signed_in and report.organization is not None and report.billing_url:
        console.print(_billing_text(report.billing, report.billing_url))

    if report.token_source == "environment":
        console.print(
            "[dim]PIPECAT_TOKEN is set, so commands use it rather than a stored sign-in.[/dim]"
        )
    if login is not None and login.status == "pending":
        console.print(
            "\n[bold]Next:[/bold] finish the sign-in in the browser, then check again with "
            f"[bold]{STATUS_COMMAND}[/bold]."
        )
    elif login is not None and login.status == "starting":
        console.print(
            f"\n[bold]Next:[/bold] check again in a moment with [bold]{STATUS_COMMAND}[/bold]."
        )
    elif report.next_command:
        console.print(f"\n[bold]Next:[/bold] [bold]{report.next_command}[/bold]")
        if report.next_command.startswith(ONBOARD_COMMAND):
            console.print("[dim]Leave out --org-name for a generated ID.[/dim]")
    elif report.signed_in is False and "PIPECAT_TOKEN" in os.environ:
        console.print("\n[bold]Next:[/bold] replace or unset PIPECAT_TOKEN.")


@auth_cli.command(
    name="status",
    help="Show where signing in stands: a login waiting in the background (from "
    "'auth login --no-wait'), whether you are signed in, your organization, whether "
    "billing is set up, and what to run next. It exits 0 for every state it can report, "
    "and 1 only when it can't read the background login's state. For JSON, run "
    f"'{STATUS_JSON_COMMAND}'.",
)
@synchronizer.create_blocking
async def status():
    try:
        with console.status("[dim]Checking your sign-in...[/dim]", spinner="dots"):
            report = await _read_auth_status()
    except (OSError, TimeoutError) as e:
        _fail(
            f"Could not read the background login's state ({escape(describe_exception(e))}).",
            "login_state_unavailable",
        )
    if console.json_output:
        console.output_json(report.to_json())
        return
    _render_auth_status(report)


# ----- Logout -----


async def _revoke_session(refresh_token: str, token: str | None) -> bool:
    """Revoke a browser sign-in's session on the server. The /auth/logout endpoint
    proxies revocation to Clerk with the client_secret. True once it is revoked;
    otherwise it says why it couldn't be, when it knows."""
    with console.status("[dim]Revoking session...[/dim]", spinner="dots"):
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{API.construct_api_url('logout_path')}",
                    json={"refresh_token": refresh_token},
                    headers={
                        "Authorization": f"Bearer {token}",
                        "User-Agent": USER_AGENT,
                    },
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 503:
                        console.print(
                            "[yellow]Warning: Session revocation service is temporarily unavailable. "
                            "Token will expire within 24 hours.[/yellow]"
                        )
                    elif resp.ok:
                        return True
                    else:
                        logger.debug(f"Logout revocation returned {resp.status}")
        except (TimeoutError, aiohttp.ClientError) as e:
            logger.debug(f"Logout revocation failed: {describe_exception(e)}")
            console.print(
                "[yellow]Warning: Could not reach logout endpoint. "
                "Token will expire within 24 hours.[/yellow]"
            )
    return False


@auth_cli.command(
    name="logout",
    help="Logout from Pipecat Cloud. Also stops a login waiting in the background.",
)
@synchronizer.create_blocking
async def logout():
    # First, and whether or not a sign-in is stored: a login waiting in the
    # background would sign this computer back in.
    not_stopped: pending_login.PendingLoginError | None = None
    try:
        stopped = pending_login.cancel_pending_login()
    except pending_login.PendingLoginError as e:
        stopped, not_stopped = None, e
    # Logout acts on the sign-in stored in the credentials file, and on nothing a
    # token given as PIPECAT_TOKEN brings: that token can be another account's,
    # and stays in use until it is unset.
    still_set = (
        "PIPECAT_TOKEN is still set, so commands in this shell keep using it until you unset it."
        if "PIPECAT_TOKEN" in os.environ
        else None
    )
    # A background login may have stored a sign-in since this command started.
    reload_user_config()
    if config.get("token", use_env=False) is None:
        if not_stopped is not None:
            _fail(_could_not_stop(not_stopped), "state_unavailable")
        if stopped is not None:
            console.success(
                _with_note(
                    "Stopped the login waiting in the background. No sign-in was stored.",
                    still_set,
                )
            )
            return
        if still_set:
            _fail(
                "No sign-in is stored on this computer, so there is nothing to log out of. "
                "Commands use PIPECAT_TOKEN until you unset it.",
                "not_signed_in",
            )
        _fail(
            f"You are not logged in. Please run `{PIPECAT_CLI_NAME} auth login` first.",
            "not_signed_in",
        )
    if stopped is not None:
        console.print("Stopped the login waiting in the background.")

    refresh_token = config.get("refresh_token", use_env=False)
    # Whether each browser sign-in's session was revoked.
    revoked: list[bool] = []

    # If this is an OAuth session, attempt server-side token revocation (PCC-678).
    if refresh_token:
        revoked.append(await _revoke_session(refresh_token, config.get("token", use_env=False)))

    # A login started in the background during the revocation call is stopped under
    # the same lock as the removal, and so can't sign this computer back in. One
    # that finished in that time stored a sign-in, which is removed too, and
    # revoked as well.
    late: tuple[str, str | None] | None = None
    with console.status("[dim]Removing credentials...[/dim]", spinner="dots"):
        try:
            with pending_login.replacing_background_login():
                reload_user_config()
                stored_refresh = config.get("refresh_token", use_env=False)
                if stored_refresh and stored_refresh != refresh_token:
                    late = (stored_refresh, config.get("token", use_env=False))
                remove_user_config()
        except pending_login.PendingLoginError as e:
            not_stopped = not_stopped or e
    if late is not None:
        revoked.append(await _revoke_session(*late))

    if revoked and all(revoked):
        console.success(_with_note("Logged out and session revoked.", still_set))
    elif revoked:
        console.success(
            _with_note(
                "Local credentials removed. Server-side revocation could not be confirmed.\n"
                "[dim]The token will expire automatically within 24 hours.[/dim]",
                still_set,
            )
        )
    else:
        console.success(
            _with_note(
                "User credentials for Pipecat Cloud removed. Please sign out via dashboard to "
                "fully revoke session.",
                still_set,
            ),
            subtitle=f"[dim]Please visit:[/dim] {config.get('dashboard_host')}/sign-out",
        )
    if not_stopped is not None:
        _fail(_could_not_stop(not_stopped), "state_unavailable")


# ----- Use PAT -----


async def _use_pat_impl(token: str):
    """Core logic for use-pat command, extracted for testability."""
    if not token.startswith("pcc_pat_"):
        console.error("Invalid token format. PATs must start with [bold]pcc_pat_[/bold]")
        raise typer.Exit(1)

    # Verify the PAT works by fetching the user's organizations
    # Preserve the currently active org if set
    active_org = config.get("org")
    try:
        with console.status("[dim]Verifying token...[/dim]", spinner="dots"):
            account_name, account_name_verbose = await _get_account_org(token, active_org)
            if account_name is None:
                console.error(
                    "The token is valid, but its account has no organization yet. Sign in "
                    f"with [bold]{PIPECAT_CLI_NAME} auth login[/bold], then set one up with "
                    f"[bold]{ONBOARD_COMMAND}[/bold]."
                )
                raise typer.Exit(1)
    except typer.Exit:
        raise
    except Exception:
        console.error("Invalid or expired token.")
        raise typer.Exit(1)

    # A browser login waiting in the background would replace it.
    _stop_background_login()

    # Store PAT — clear OAuth-specific fields since they don't apply. Ordered
    # with a token refresh another command may be storing.
    with pending_login.credentials_lock():
        update_user_config(
            token=token,
            active_org=account_name,
            refresh_token="",
            token_expires_at=0,
        )

    note = _environment_token_note(token, "this Personal Access Token")
    # With PIPECAT_TOKEN set too, the note says to unset PIPECAT_ORG as well.
    override = None if note else _org_env_override(OrganizationRef(account_name))
    active = (
        _active_org_overridden(
            OrganizationRef(account_name), override, f"[bold]{account_name}[/bold]"
        )
        if override
        else f"Active organization: [bold]{account_name}[/bold]"
    )
    console.success(
        _with_note(
            f"Authenticated via PAT. {active}\n"
            f"[dim]Credentials stored to [magenta]{user_config_path}[/magenta][/dim]",
            note,
        )
    )


@auth_cli.command(name="use-pat", help="Authenticate with a Personal Access Token")
@synchronizer.create_blocking
async def use_pat():
    import getpass

    token = getpass.getpass("Personal Access Token: ")
    if not token:
        console.error("No token provided.")
        raise typer.Exit(1)
    await _use_pat_impl(token)


# ----- Whoami -----


@auth_cli.command(
    name="whoami",
    help="Display the current user, organization, auth method and Daily domain. Pass "
    "--show-daily-key to also print the organization's Daily API key.",
)
@synchronizer.create_blocking
@requires_login
async def whomai(
    show_daily_key: bool = typer.Option(
        False, "--show-daily-key", help="Also print the organization's Daily API key"
    ),
):
    org = config.get("org")

    try:
        with console.status("[dim]Requesting current user data...[/dim]", spinner="dots") as live:
            user_data, error = await API.whoami(live=live)

            if error:
                raise typer.Exit(1)

            live.update("[dim]Requesting user organization data...[/dim]")

            # Retrieve default user organization. The API wrapper already
            # reported the error (create_api_method calls print_error), so
            # don't report it again here — in json mode a second call would
            # put a second {"error": ...} object on stdout.
            account, error = await API.organizations_current(org=org, live=live)
            if error:
                raise typer.Exit(1)

            if not account["name"] or not account["verbose_name"]:
                raise

            # Retrieve the organization's Daily details (domain and API key).
            # Note: we don't raise an error if this fails, as it's not required for
            # the CLI to function
            live.update("[dim]Fetching Daily details...[/dim]")

            # Bubbled because this failure is non-fatal: without bubbling, the
            # API wrapper would render an error (and in json mode emit an
            # {"error": ...} object to stdout) for a command that succeeds.
            daily_api_key = None
            try:
                daily_api_key, error = await API.bubble_error().organizations_daily_key(
                    org=org, live=live
                )
            except Exception:
                pass

            live.stop()

            daily_domain = ((daily_api_key or {}).get("dailyOrganization") or {}).get("domainName")
            key_value = (daily_api_key or {}).get("apiKey")
            # The key prints only on request: whoami is run to check a login, and its
            # output lands in terminals and coding agents' transcripts.
            if daily_api_key and key_value and not show_daily_key:
                daily_api_key = {**daily_api_key, "apiKey": None}

            if console.json_output:
                console.output_json(
                    {
                        "user": user_data.get("user"),
                        "organization": account,
                        "dailyDomain": daily_domain,
                        "dailyApiKey": daily_api_key,
                    }
                )
                return

            emails = user_data.get("user", {}).get("emails", [])
            email = emails[0]["emailAddress"] if emails else user_data["user"]["userId"]

            token = config.get("token", "")
            auth_method = "PAT" if token.startswith("pcc_pat_") else "OAuth"

            not_available = "[dim]N/A[/dim]"
            rows = [
                ("User", email),
                (
                    "Active Organization",
                    f"{account['verbose_name']} [dim]({account['name']})[/dim]",
                ),
                ("Auth Method", auth_method),
                ("Daily Domain", daily_domain or not_available),
            ]
            if show_daily_key:
                rows.append(("Daily API Key", key_value or not_available))

            message = Columns(
                [
                    "\n".join(f"[bold]{label}[/bold]" for label, _ in rows),
                    "\n".join(value for _, value in rows),
                ]
            )
            console.success(message)
    except typer.Exit:
        raise
    except Exception:
        console.error("Unable to obtain user data. Please contact support")
        raise typer.Exit(1)
