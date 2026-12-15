#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""
What a log line may say about a request, a response or a failure.

Request and response bodies can hold secret values and credentials, under any name
and at any depth, and an exception's text can quote them. So a log line says how
much is there and what kind of thing it is, and never quotes any of it. Headers are
not logged at all: they carry the token.
"""

import errno
import socket
import ssl


def describe_url(url: str) -> str:
    """A URL without its query string, whose values are not for a log."""
    return url.split("?", 1)[0]


def describe_body(body: object) -> str:
    """How much a request or response body holds, and never what."""
    if body is None:
        return "none"
    if isinstance(body, dict | list | tuple):
        return f"{type(body).__name__} of {len(body)}"
    return type(body).__name__


def _os_error_number(exc: BaseException) -> tuple[int, bool] | None:
    """The OS error number an exception carries, or else the one it was raised
    from (aiohttp re-raises a failed write without one), and whether it is an
    errno: a failed name lookup carries the resolver's own code instead."""
    if isinstance(exc, ssl.SSLError) or isinstance(exc.__cause__, ssl.SSLError):
        # A TLS error's number is OpenSSL's kind of failure, not an errno, and
        # aiohttp copies it onto the errors it raises from one.
        return None
    for source in (exc, exc.__cause__):
        if isinstance(source, OSError) and isinstance(source.errno, int):
            lookup = isinstance(source, socket.gaierror) or isinstance(
                getattr(source, "os_error", None), socket.gaierror
            )
            return source.errno, not lookup
    return None


def describe_exception(exc: BaseException) -> str:
    """An exception's type, and its HTTP status or OS error if it has one,
    without its text."""
    name = type(exc).__name__
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return f"{name} (status {status})"
    # The error's name or number, never the message beside it: that can quote
    # the address or the request the failure was about. The name, because the
    # number differs between systems (ECONNRESET is 54 on macOS, 104 on Linux).
    number = _os_error_number(exc)
    if number is None:
        # aiohttp re-raises a write to a connection the far end reset from an
        # error that has no number.
        if not isinstance(exc, ConnectionResetError) and isinstance(
            exc.__cause__, ConnectionResetError
        ):
            return f"{name} (connection reset)"
        return name
    code, is_errno = number
    if not is_errno:
        # The resolver's code, which differs between systems and isn't an errno.
        return f"{name} (lookup error {code})"
    symbol = errno.errorcode.get(code) if code > 0 else None
    return f"{name} ({symbol})" if symbol else f"{name} (errno {code})"


def describe_api_error(error: object) -> str:
    """The code of an error body from the API, without its text."""
    code = error.get("code") if isinstance(error, dict) else None
    return f"code {code}" if code else "no code"
