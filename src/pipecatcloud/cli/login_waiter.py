#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""
The background process behind `pipecat cloud auth login --no-wait`.

The CLI starts it as `python -P -m pipecatcloud.cli.login_waiter`, detached from
the terminal (`pending_login.start_waiter`). It reads the OAuth endpoints from
stdin, binds the callback port, makes the PKCE verifier and the `state` itself,
records the login as pending, and writes the authorize URL back on stdout. Then it
lets go of stdin and stdout and waits for the browser, as `auth login` does,
stores the sign-in the same way, and records how the login ended. It never
prompts and never writes to the terminal.

It stops early when the state file stops naming it: a new sign-in, or signing
out, has replaced its login.
"""

import asyncio
import json
import os
import secrets
import sys
import time
from collections.abc import Callable

from loguru import logger

from pipecatcloud._utils import pending_login
from pipecatcloud._utils.log_utils import describe_exception
from pipecatcloud._utils.onboarding_utils import OrganizationRef
from pipecatcloud._utils.pending_login import LoginState, WaiterLiveness
from pipecatcloud.cli.commands import auth
from pipecatcloud.exception import ConfigError

# How often the waiter checks that its login is still the recorded one.
SUPERSEDE_POLL_SECONDS = 0.25

Answer = Callable[[dict], None]

# What the browser shows when no sign-in can come of its visit. A page never
# shows a local path: it can be read by whatever reaches the port.
_REPLACED_PAGE: auth.CallbackPage = (
    "This sign-in link is out of date",
    "A newer sign-in was started, or you signed out. Use the newest link.",
    "failure",
)
_EXPIRED_PAGE: auth.CallbackPage = (
    "This sign-in link has expired",
    f"Start a new sign-in with {auth.LOGIN_COMMAND}.",
    "failure",
)
_ENDED_PAGE: auth.CallbackPage = (
    "This sign-in link is no longer valid",
    f"Start a new sign-in with {auth.LOGIN_COMMAND}.",
    "failure",
)
_EXPIRED = "expired"
_REDACTED = "[redacted]"


def _signed_in_page(
    organization: OrganizationRef | None, has_org: bool | None
) -> auth.CallbackPage:
    # Naming the organization lets the developer notice a sign-in to an account
    # that isn't theirs: one finished by whoever else had the link.
    if organization is not None:
        label = (
            f"{organization.verbose_name} ({organization.name})"
            if organization.verbose_name
            else organization.name
        )
        message = (
            f"Your active organization is {label}. If you don't recognize it, sign out "
            f"with {auth.PIPECAT_CLI_NAME} auth logout. You can close this tab."
        )
    elif has_org is False:
        message = (
            "Your account has no organization yet. You can close this tab; "
            f"{auth.ONBOARD_COMMAND} sets one up."
        )
    else:
        message = "You can close this tab."
    return ("Signed in to Pipecat Cloud", message, "success")


class _Login:
    """One background login: what it was given, and the secrets it made."""

    def __init__(self, params: dict):
        self.authorize_endpoint = str(params["authorize_endpoint"])
        self.token_endpoint = str(params["token_endpoint"])
        self.client_id = str(params["client_id"])
        self.scopes = str(params["scopes"])
        self.timeout_seconds = float(params["timeout_seconds"])
        avoid_port = params.get("avoid_port")
        self.avoid_port = avoid_port if isinstance(avoid_port, int) else None
        # Chosen by the CLI, which recorded the start under it: only that record
        # lets this waiter begin (`pending_login.begin`).
        nonce = params["nonce"]
        if not pending_login.valid_nonce(nonce):
            raise ValueError("not a nonce")
        self.nonce = nonce
        # Made here and kept here: never sent to the CLI, written or logged.
        self.verifier = auth._generate_code_verifier()
        self.state = secrets.token_urlsafe(32)


def describe_failure(e: BaseException, *secret_values: str | None) -> str:
    """An exception, for the recorded reason a login failed: its type and status
    only, and none of the login's secrets, even should a type's name hold one."""
    text = describe_exception(e)
    for value in secret_values:
        if value:
            text = text.replace(value, _REDACTED)
    return text


def _record(login: _Login, status: pending_login.LoginStatus, reason: str, message: str) -> bool:
    """Record how the login ended, if it is still this waiter's to record."""
    with pending_login.owned_by(login.nonce) as current:
        if current is None:
            return False
        pending_login.write_state(current.finished(status, reason, message))
    return True


async def _wait_for_callback(login: _Login, result: asyncio.Future, deadline: float):
    """The callback's (code, state, error); `_EXPIRED` at the deadline (on the
    monotonic clock, which no clock change moves); None as soon as the login is
    no longer this waiter's."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _EXPIRED
        done, _ = await asyncio.wait({result}, timeout=min(SUPERSEDE_POLL_SECONDS, remaining))
        if done:
            return result.result()
        if not pending_login.is_current(login.nonce):
            return None


def _failed(login: _Login, reason: str, message: str) -> auth.CallbackPage:
    if not _record(login, "failed", reason, message):
        return _REPLACED_PAGE
    return ("Sign-in failed", message, "failure")


async def _complete(
    login: _Login, result: asyncio.Future, redirect_uri: str, deadline: float
) -> auth.CallbackPage:
    """Wait for the browser and finish the login. Returns the page the browser
    is shown."""
    callback = await _wait_for_callback(login, result, deadline)
    if callback is None:
        return _REPLACED_PAGE
    if callback == _EXPIRED:
        minutes = auth._minutes(int(login.timeout_seconds))
        _record(
            login, "expired", "timed_out", f"The browser sign-in wasn't finished within {minutes}."
        )
        return _EXPIRED_PAGE
    # Replaced between two checks: the newer login decides, whatever came back.
    if not pending_login.is_current(login.nonce):
        return _REPLACED_PAGE

    # The callback server passes on only a callback that carries this login's state.
    code, returned_state, error = callback
    if not secrets.compare_digest(
        (returned_state or "").encode("utf-8"), login.state.encode("utf-8")
    ):
        return _failed(login, "state_mismatch", "The sign-in was refused (state mismatch).")
    if error:
        if error == "access_denied":
            return _failed(login, "cancelled", "The sign-in was cancelled in the browser.")
        return _failed(
            login, "authorization_error", f"The sign-in page returned an error ({error})."
        )
    if not code:
        return _failed(
            login, "missing_code", "The browser came back without an authorization code."
        )

    try:
        tokens = await auth._exchange_code(
            login.token_endpoint, login.client_id, code, login.verifier, redirect_uri
        )
    except auth.TokenExchangeError as e:
        return _failed(
            login,
            "exchange_failed",
            f"Exchanging the authorization code for a token failed (status {e.status}).",
        )
    except Exception as e:
        described = describe_failure(e, login.verifier, login.state, code)
        return _failed(
            login,
            "exchange_failed",
            f"Exchanging the authorization code for a token failed ({described}).",
        )

    try:
        sign_in = await auth._read_new_sign_in(tokens)
        with pending_login.owned_by(login.nonce) as current:
            if current is None:
                return _REPLACED_PAGE
            try:
                chosen = auth._store_sign_in(sign_in)
            except ConfigError as e:
                # The path in it is for `auth status`, not the browser's page.
                pending_login.write_state(
                    current.finished(
                        "failed",
                        "storing_failed",
                        f"Signed in, but the sign-in could not be stored: {e}",
                    )
                )
                return (
                    "Sign-in failed",
                    "Signed in, but the sign-in could not be stored on this computer. "
                    f"Run {auth.STATUS_COMMAND} for details.",
                    "failure",
                )
            has_org = None if sign_in.organizations is None else bool(sign_in.organizations)
            message = None
            if sign_in.lookup_error is not None:
                message = "Signed in, but your account's organizations could not be read."
            pending_login.write_state(
                current.finished("succeeded", None, message, organization=chosen, has_org=has_org)
            )
    except Exception as e:
        token_values = [tokens.get(k) for k in ("access_token", "refresh_token", "id_token")]
        secret_values = [login.verifier, login.state, code]
        secret_values += [v for v in token_values if isinstance(v, str)]
        logger.debug(f"Background login failed: {describe_failure(e, *secret_values)}")
        message = (
            f"The background login failed unexpectedly ({describe_failure(e, *secret_values)})."
        )
        if not _record(login, "failed", "internal_error", message):
            return _REPLACED_PAGE
        return ("Sign-in failed", "The sign-in failed unexpectedly.", "failure")
    return _signed_in_page(chosen, has_org)


async def _serve(login: _Login, answer: Answer) -> int:
    page: asyncio.Future[auth.CallbackPage] = asyncio.get_running_loop().create_future()
    try:
        runner, port, result = await auth._start_callback_server(
            expected_state=login.state, avoid_port=login.avoid_port, page=page
        )
    except RuntimeError as e:
        answer({"ok": False, "reason": "no_port", "error": str(e)})
        return 1

    try:
        redirect_uri = auth._redirect_uri(port)
        url = auth._authorize_url(
            login.authorize_endpoint,
            login.client_id,
            login.scopes,
            redirect_uri,
            auth._generate_code_challenge(login.verifier),
            login.state,
        )
        # The recorded times are the wall clock's; the wait runs on the monotonic one.
        started_at = time.time()
        expires_at = started_at + login.timeout_seconds
        deadline = time.monotonic() + login.timeout_seconds
        try:
            begun = pending_login.begin(
                LoginState(
                    status="pending",
                    nonce=login.nonce,
                    pid=os.getpid(),
                    started_at=started_at,
                    expires_at=expires_at,
                    url=url,
                    port=port,
                )
            )
        except (OSError, TimeoutError) as e:
            answer(
                {
                    "ok": False,
                    "reason": "state_unavailable",
                    "error": f"Could not record the login ({describe_exception(e)}).",
                }
            )
            return 1
        if not begun:
            answer(
                {
                    "ok": False,
                    "reason": "start_abandoned",
                    "error": "The login was replaced or stopped before it started.",
                }
            )
            return 1
        answer(
            {
                "ok": True,
                "url": url,
                "port": port,
                "started_at": started_at,
                "expires_at": expires_at,
            }
        )

        try:
            shown = await _complete(login, result, redirect_uri, deadline)
        except Exception as e:
            described = describe_failure(e, login.verifier, login.state)
            logger.debug(
                f"Background login failed: {describe_failure(e, login.verifier, login.state)}"
            )
            message = f"The background login failed unexpectedly ({described})."
            _record(login, "failed", "internal_error", message)
            shown = ("Sign-in failed", "The sign-in failed unexpectedly.", "failure")
        if not page.done():
            page.set_result(shown)
        return 0
    finally:
        if not page.done():
            page.set_result(_ENDED_PAGE)
        # The browser's page has what it waits for, so this is quick.
        await runner.cleanup()


async def run(params: dict, answer: Answer) -> int:
    """Run one background login. `answer` is called once: with the URL once the
    login is waiting, or with why it could not start."""
    answered = False

    def answer_once(message: dict) -> None:
        nonlocal answered
        if not answered:
            answered = True
            answer(message)

    if params.get("protocol") != pending_login.WAITER_PROTOCOL:
        answer_once(
            {
                "ok": False,
                "reason": "protocol_mismatch",
                "error": "The CLI and its background login are different versions.",
            }
        )
        return 2
    try:
        login = _Login(params)
    except (KeyError, TypeError, ValueError):
        answer_once({"ok": False, "reason": "bad_request", "error": "The login was not started."})
        return 2

    liveness = WaiterLiveness(login.nonce)
    try:
        liveness.acquire()
    except OSError as e:
        answer_once(
            {
                "ok": False,
                "reason": "state_unavailable",
                "error": f"Could not record the login ({describe_exception(e)}).",
            }
        )
        return 1
    try:
        return await _serve(login, answer_once)
    except Exception as e:
        logger.debug(f"Background login failed: {describe_exception(e)}")
        answer_once(
            {"ok": False, "reason": "internal_error", "error": "The login failed to start."}
        )
        return 1
    finally:
        liveness.release()


def _answer_on_stdout(message: dict) -> None:
    """Answer the CLI on stdout, then point stdout at nothing: the pipe closes,
    and nothing written later can reach a terminal."""
    try:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()
    except OSError:
        pass  # The CLI is gone; the state file still has the URL.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())
    os.close(devnull)


def main() -> int:
    logger.remove()
    try:
        params = json.loads(sys.stdin.buffer.read() or b"null")
    except (OSError, ValueError):
        params = None
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, sys.stdin.fileno())
    os.close(devnull)
    if not isinstance(params, dict):
        _answer_on_stdout({"ok": False, "reason": "bad_request", "error": "No login to start."})
        return 2
    return asyncio.run(run(params, _answer_on_stdout))


if __name__ == "__main__":
    sys.exit(main())
