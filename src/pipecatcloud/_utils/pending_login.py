#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""
A browser sign-in that finishes in the background: `auth login --no-wait`.

A detached process, the waiter (`pipecatcloud.cli.login_waiter`), owns each such
login from start to end. It makes the PKCE verifier and the OAuth `state` itself,
so neither ever leaves its memory: not in its command line, its environment, this
module's state file or any log. It binds the callback port, waits for the browser,
exchanges the code and stores the sign-in the way `auth login` does.

What the CLI and the waiter share is here: the state file that says how the login
is going, the lock that orders every change to it, how to tell whether a waiter is
still running, and how to start one. So is the lock that lets one command at a time
refresh the stored sign-in.

The state file sits beside the credentials file and is written the same way (0600,
a temp file renamed into place). It holds status only: never a token, the verifier,
or anything else that could exchange a code. While the login is pending it holds
the authorize URL, which carries `state` and the PKCE challenge (see `LoginState`).
"""

import asyncio
import errno
import json
import os
import re
import secrets
import site
import stat
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import asdict, dataclass, replace
from typing import IO, Literal, TypeGuard

from loguru import logger

import pipecatcloud
import pipecatcloud.cli.config as cli_config
from pipecatcloud._utils.log_utils import describe_exception
from pipecatcloud._utils.onboarding_utils import OrganizationRef

# The module the waiter runs as, and the version of what the CLI sends it on stdin.
WAITER_MODULE = "pipecatcloud.cli.login_waiter"
WAITER_PROTOCOL = 1

STATE_VERSION = 1
# `starting`: the CLI chose a nonce and is starting the waiter that will carry it.
# `cancelled`: stopped by a newer sign-in or a logout, where the record couldn't
# be removed; it reads as no login.
LoginStatus = Literal["starting", "pending", "succeeded", "failed", "expired", "cancelled"]
LOGIN_STATUSES: tuple[LoginStatus, ...] = (
    "starting",
    "pending",
    "succeeded",
    "failed",
    "expired",
    "cancelled",
)
# A login another sign-in, or signing out, stops.
UNFINISHED: tuple[LoginStatus, ...] = ("starting", "pending")

# How long a command waits for another to finish changing the state file.
LOCK_TIMEOUT_SECONDS = 10.0
# How long a new sign-in waits for the background login it replaces to stop.
SUPERSEDE_WAIT_SECONDS = 5.0
# How long `login --no-wait` waits for the waiter to start: Python's own start-up,
# then binding the port. It makes no request before answering.
HANDSHAKE_TIMEOUT_SECONDS = 30.0
# A waiter stops on its own at its expiry. One still running this long after it
# has stopped responding, and its login reads as expired.
EXPIRY_GRACE_SECONDS = 30.0

WAITER_EXITED_MESSAGE = "The background login stopped before it finished."
START_TIMEOUT_MESSAGE = "The background login didn't start in time."

_NONCE = re.compile(r"[0-9a-f]{32}")
# Where the OS has it: a lock or state path that is a symlink is not ours to follow.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def new_nonce() -> str:
    return secrets.token_hex(16)


def valid_nonce(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(_NONCE.fullmatch(value))


@dataclass(frozen=True)
class LoginState:
    """A background login, as the state file records it.

    `nonce` names the waiter that owns the login: a waiter acts on the login only
    while the file still names it, so a login that was replaced can no longer
    finish. `url` is the authorize URL, kept while the login is pending so that
    `auth status` can repeat it to whoever lost the first command's output. It
    carries `state` and the PKCE challenge, which travel through the browser
    anyway, and never the verifier, without which a code can't be exchanged.
    """

    status: LoginStatus
    nonce: str
    pid: int | None = None
    started_at: float | None = None
    expires_at: float | None = None
    finished_at: float | None = None
    url: str | None = None
    port: int | None = None
    # Why a login failed or expired, as a code, and in words.
    reason: str | None = None
    message: str | None = None
    # What a login that succeeded left active, and whether the account had any.
    organization: OrganizationRef | None = None
    has_org: bool | None = None

    def to_file(self) -> dict:
        return {"version": STATE_VERSION, **asdict(self)}

    @classmethod
    def from_file(cls, data: object) -> "LoginState | None":
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            return None
        status = data.get("status")
        nonce = data.get("nonce")
        if status not in LOGIN_STATUSES or not isinstance(nonce, str):
            return None
        if not _NONCE.fullmatch(nonce):
            return None

        def number(key: str) -> float | None:
            value = data.get(key)
            if isinstance(value, bool) or not isinstance(value, int | float):
                return None
            return float(value)

        def text(key: str) -> str | None:
            value = data.get(key)
            return value if isinstance(value, str) else None

        pid, port, has_org = data.get("pid"), data.get("port"), data.get("has_org")
        return cls(
            status=status,
            nonce=nonce,
            pid=pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
            started_at=number("started_at"),
            expires_at=number("expires_at"),
            finished_at=number("finished_at"),
            url=text("url"),
            port=port if isinstance(port, int) and not isinstance(port, bool) else None,
            reason=text("reason"),
            message=text("message"),
            organization=OrganizationRef.from_json(data.get("organization")),
            has_org=has_org if isinstance(has_org, bool) else None,
        )

    def finished(
        self,
        status: LoginStatus,
        reason: str | None = None,
        message: str | None = None,
        organization: OrganizationRef | None = None,
        has_org: bool | None = None,
    ) -> "LoginState":
        """How the login ended. The URL goes: it can't sign anyone in any more."""
        return replace(
            self,
            status=status,
            finished_at=time.time(),
            url=None,
            reason=reason,
            message=message,
            organization=organization,
            has_org=has_org,
        )


# ---- Where it lives


def _base_path() -> str:
    # Beside the credentials file, named after it: a login started for one
    # credentials file (PIPECAT_CONFIG_PATH) is not another's.
    root, _ = os.path.splitext(os.path.abspath(cli_config.user_config_path))
    return root


def state_path() -> str:
    return f"{_base_path()}.login.json"


def _lock_path() -> str:
    return f"{_base_path()}.login.lock"


def _liveness_path(nonce: str) -> str:
    return f"{_base_path()}.login-{nonce}.lock"


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ---- File locks
#
# An OS lock is let go of when the process that holds it ends, however it ends.
# That makes it the test of whether a waiter is running, too: unlike a pid, it
# can't be mistaken for an unrelated process that was given the same number.


class UntrustedLockFileError(PermissionError):
    """A lock file that isn't a regular file this user owns. Its `filename` is
    the file's path."""

    def __init__(self, path: str):
        super().__init__(errno.EPERM, "not a regular file this user owns", path)


def _untrusted(info: os.stat_result) -> bool:
    getuid = getattr(os, "getuid", None)  # POSIX only
    return not stat.S_ISREG(info.st_mode) or (getuid is not None and info.st_uid != getuid())


def _open_lock_file(path: str) -> int:
    """Open a lock file, made 0600 if it is new. Raises UntrustedLockFileError for
    one that isn't a regular file, or that another user owns (POSIX): in a
    directory others can write to, they could make it and hold its lock to keep
    this user waiting. The caller then goes on as where locks don't work, at once.
    Other failures to open it raise OSError."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
    except OSError:
        # A symlink, a directory, or a file this user can't open, such as one
        # a command run with sudo made.
        try:
            untrusted = _untrusted(os.lstat(path))
        except OSError:
            untrusted = False
        if untrusted:
            raise UntrustedLockFileError(path) from None
        raise
    try:
        if _untrusted(os.fstat(fd)):
            raise UntrustedLockFileError(path)
    except BaseException:
        os.close(fd)
        raise
    return fd


# `_try_lock` is False only when another holder has the lock. Any other failure,
# such as a filesystem without locks (some network home directories), raises at
# once: waiting would not make the lock work.

if sys.platform == "win32":
    import msvcrt

    # A locking violation: the byte is locked by another handle.
    _HELD = {errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)}

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as e:
            if e.errno in _HELD:
                return False
            raise
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass

else:
    import fcntl

    _HELD = {errno.EWOULDBLOCK, errno.EAGAIN}

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in _HELD:
                return False
            raise
        return True

    def _unlock(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def state_lock(timeout: float | None = None) -> Iterator[None]:
    """Hold the lock that orders every read and change of the state file, and every
    store of a sign-in that could race another: the waiter's, `auth login`'s, and a
    token refresh's. Not reentrant: never nest it. Raises TimeoutError when another
    holder keeps it too long, and OSError when it can't be taken at all."""
    fd = _open_lock_file(_lock_path())
    try:
        deadline = time.monotonic() + (LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for the background login's lock")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


class WaiterLiveness:
    """A lock the waiter holds for as long as it runs."""

    def __init__(self, nonce: str):
        self.nonce = nonce
        self._fd: int | None = None

    def acquire(self) -> None:
        path = _liveness_path(self.nonce)
        fd = _open_lock_file(path)
        try:
            locked = _try_lock(fd)
        except OSError:
            os.close(fd)
            _remove(path)
            raise
        if not locked:
            os.close(fd)
            _remove(path)
            raise OSError("could not lock the background login's liveness file")
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        _unlock(self._fd)
        os.close(self._fd)
        self._fd = None
        _remove(_liveness_path(self.nonce))


def waiter_running(nonce: str) -> bool:
    """Whether the waiter named `nonce` is still running."""
    path = _liveness_path(nonce)
    try:
        fd = os.open(path, os.O_RDWR | _NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError as e:
        if e.errno == errno.ELOOP:
            return False  # A symlink: no waiter of ours made it.
        # Can't tell. Its expiry still ends the login.
        return True
    try:
        running = not _try_lock(fd)
        if not running:
            _unlock(fd)
    except OSError:
        running = True  # Can't tell, as above.
    finally:
        os.close(fd)
    if not running:
        _remove(path)
    return running


# ---- The state file


def _owned_by_another_user(fd: int) -> bool:
    getuid = getattr(os, "getuid", None)  # POSIX only
    return getuid is not None and os.fstat(fd).st_uid != getuid()


def read_state() -> LoginState | None:
    """The recorded login, or None. Call it holding `state_lock`. A file that
    can't be read is no login: the next one replaces it. So is one another user
    owns: in a directory others can write to, it could name their link."""
    try:
        fd = os.open(state_path(), os.O_RDONLY | _NOFOLLOW)
        with open(fd, encoding="utf-8") as f:
            if _owned_by_another_user(f.fileno()):
                logger.debug("Background login state belongs to another user; ignored")
                return None
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.debug(f"Background login state unreadable: {describe_exception(e)}")
        return None
    return LoginState.from_file(data)


def write_state(state: LoginState) -> None:
    """Record the login. Call it holding `state_lock`."""
    cli_config.write_private_file(state_path(), json.dumps(state.to_file(), indent=2) + "\n")


def remove_state() -> None:
    """Remove the state file, if there is one. Raises OSError when it is there and
    can't be removed: on Windows, while another program (an antivirus scanner,
    an indexer) has it open."""
    try:
        os.remove(state_path())
    except FileNotFoundError:
        pass


def _forget(state: LoginState | None) -> None:
    """Forget the recorded login, under `state_lock`. A record that can't be
    removed is overwritten with a cancelled one, so it can't go on naming a login
    as pending or starting. Raises OSError when neither can be done."""
    try:
        remove_state()
    except OSError as e:
        logger.debug(f"Background login state not removed: {describe_exception(e)}")
        nonce = state.nonce if state is not None else new_nonce()
        write_state(LoginState(status="cancelled", nonce=nonce, finished_at=time.time()))


def record_start(nonce: str) -> None:
    """Record that the CLI is starting the waiter named `nonce`, before it starts
    it, replacing any other login: the newest login started wins. Only this record
    lets the waiter begin (see `begin`). Raises OSError or TimeoutError when the
    state can't be changed."""
    with state_lock():
        write_state(LoginState(status="starting", nonce=nonce, started_at=time.time()))


def begin(state: LoginState) -> bool:
    """Record a waiter's login as pending. Only a waiter the CLI is still starting
    may: the state must still say `starting` under the waiter's own nonce. False
    otherwise, when a newer login replaced it, a sign-in or a logout stopped it, or
    the CLI gave up on it (see `abandon_start`), however long ago."""
    with state_lock():
        current = read_state()
        if current is None or current.nonce != state.nonce or current.status != "starting":
            return False
        write_state(state)
    return True


def abandon_start(nonce: str) -> None:
    """Give up on a waiter that didn't answer in time. It may still be running:
    on Windows the process started can be a launcher, and stopping it may not stop
    the interpreter behind it. So the login, if it is still this one, is recorded
    as failed. Then the waiter can never record itself as pending (`begin`), nor
    stay pending unseen: it stops at its next check."""
    with state_lock():
        current = read_state()
        if current is None or current.nonce != nonce or current.status not in UNFINISHED:
            return
        now = time.time()
        write_state(
            LoginState(
                status="failed",
                nonce=nonce,
                started_at=current.started_at or now,
                finished_at=now,
                reason="start_timeout",
                message=START_TIMEOUT_MESSAGE,
            )
        )


def withdraw_start(nonce: str) -> None:
    """Forget a login the CLI failed to start, and has said so, if it is still this
    one: its waiter, should it run on, stops, and `auth status` doesn't report it."""
    try:
        with state_lock():
            current = read_state()
            if current is not None and current.nonce == nonce and current.status in UNFINISHED:
                _forget(current)
    except (OSError, TimeoutError) as e:
        logger.debug(f"Could not withdraw the failed start: {describe_exception(e)}")


@contextmanager
def credentials_lock() -> Iterator[None]:
    """`state_lock` for a change to the credentials outside a background login: a
    token refresh's store, `auth login`'s, `use-pat`'s, `logout`'s removal.

    Only while a background login is recorded: a waiter stores a sign-in only
    after recording its login, so without the state file there is nothing to
    order against, and nothing is locked or created. When the lock can't be
    taken, the change goes ahead as it always has, unordered."""
    held = ExitStack()
    if os.path.exists(state_path()):
        try:
            held.enter_context(state_lock())
        except (OSError, TimeoutError) as e:
            logger.debug(f"Changing the credentials without the lock: {describe_exception(e)}")
    with held:
        yield


@contextmanager
def replacing_background_login() -> Iterator[None]:
    """`credentials_lock` for storing a sign-in that replaces any background
    login: one started while `auth login` waited for the browser is stopped, under
    the same lock, before the sign-in is stored. Its link can then no longer
    replace the sign-in.

    Raises PendingLoginError, after the body, when the background login couldn't
    be stopped. The sign-in is stored all the same: it is what was asked for, and
    leaving it unstored would not stop the other login either."""
    failure: BaseException | None = None
    held = ExitStack()
    if os.path.exists(state_path()):
        try:
            held.enter_context(state_lock())
            _forget(read_state())
        except (OSError, TimeoutError) as e:
            failure = e
    with held:
        yield
    if failure is not None:
        raise PendingLoginError(failure)


def is_current(nonce: str) -> bool:
    """Whether the login named `nonce` is still pending and still the recorded one."""
    with state_lock():
        state = read_state()
    return state is not None and state.nonce == nonce and state.status == "pending"


@contextmanager
def owned_by(nonce: str) -> Iterator[LoginState | None]:
    """Hold the lock, and give the recorded login if it is still pending and named
    `nonce`, or None when it was replaced or cancelled. Whatever the waiter stores
    and records inside it can't cross a new sign-in's start."""
    with state_lock():
        state = read_state()
        if state is not None and state.nonce == nonce and state.status == "pending":
            yield state
        else:
            yield None


def current_login() -> LoginState | None:
    """The last background login, as it stands now.

    A pending login whose waiter is gone reads as failed, or expired past its
    expiry, and is recorded so; one whose waiter runs on well past its expiry has
    stopped responding and reads as expired. A login still starting long after
    the CLI would have given up on it never started, and reads as failed. A
    cancelled one is no login.
    """
    if not os.path.exists(state_path()):
        return None  # No lock file either, for whoever never logs in this way.
    with state_lock():
        state = read_state()
        if state is None or state.status == "cancelled":
            return None
        now = time.time()
        if state.status == "starting":
            started_at = state.started_at if state.started_at is not None else now
            if now <= started_at + HANDSHAKE_TIMEOUT_SECONDS + EXPIRY_GRACE_SECONDS:
                return state
            ended = state.finished("failed", "start_timeout", START_TIMEOUT_MESSAGE)
            write_state(ended)
            return ended
        if state.status != "pending":
            return state
        expires_at = state.expires_at if state.expires_at is not None else now
        if waiter_running(state.nonce):
            if now <= expires_at + EXPIRY_GRACE_SECONDS:
                return state
            ended = state.finished("expired", "timed_out", "The login expired.")
        else:
            ended = state.finished(
                "expired" if now >= expires_at else "failed",
                "waiter_exited",
                WAITER_EXITED_MESSAGE,
            )
        write_state(ended)
        return ended


class PendingLoginError(Exception):
    """The background login's state could not be read or changed."""

    def __init__(self, cause: BaseException):
        super().__init__(describe_exception(cause))
        self.description = describe_exception(cause)
        # The lock file there isn't this user's own: deleting it lets the next
        # command make one that is.
        self.untrusted_lock_file: str | None = (
            str(cause.filename) if isinstance(cause, UntrustedLockFileError) else None
        )
        # A lock that failed outright on this filesystem, where waiting won't
        # help. Not one another process held too long (TimeoutError, an OSError
        # too), nor an untrusted lock file.
        self.lock_unsupported = (
            isinstance(cause, OSError)
            and not isinstance(cause, TimeoutError)
            and self.untrusted_lock_file is None
        )


def cancel_pending_login(wait_seconds: float = SUPERSEDE_WAIT_SECONDS) -> LoginState | None:
    """Stop the background login if one is waiting or starting, and forget how the
    last one ended: a new sign-in, or signing out, replaces it. Returns the login
    stopped, whose port the next sign-in tries last. Raises PendingLoginError when
    the state can't be changed, so no caller reports a login stopped that wasn't.

    Nothing is signalled or killed, so no process that was given a reused pid can
    be hit. The waiter checks the state file several times a second and stops once
    the file no longer names it as pending. One that doesn't stop in time can
    still never store its sign-in: it stores only while the file names it, under
    the lock.
    """
    if not os.path.exists(state_path()):
        # A login that starts as this returns is simply the newer one.
        return None
    try:
        with state_lock():
            state = read_state()
            _forget(state)
    except (OSError, TimeoutError) as e:
        raise PendingLoginError(e) from None
    if state is None or state.status not in UNFINISHED:
        return None
    deadline = time.monotonic() + wait_seconds
    while waiter_running(state.nonce) and time.monotonic() < deadline:
        time.sleep(0.05)
    return state


# ---- Refreshing the stored sign-in
#
# A provider that rotates refresh tokens takes each one once, and may revoke the
# sign-in when one comes back. So one command at a time refreshes it, and one
# that waited uses what the one before it stored. This lock has a file of its
# own: a refresh holds it across its token request, which `state_lock` is never
# held for, so a background login is never kept waiting on a slow token endpoint.
# Where to send the request is found before the lock is taken.

# The longest a token refresh waits for the token endpoint's answer, and so, but
# for a moment's file I/O and `credentials_lock`, the longest it holds the lock.
REFRESH_TIMEOUT_SECONDS = 15.0
# How long a refresh waits for another command's. Longer than a refresh holds
# the lock, so it goes ahead without the lock only when the holder is stuck.
REFRESH_LOCK_WAIT_SECONDS = REFRESH_TIMEOUT_SECONDS + LOCK_TIMEOUT_SECONDS + 5.0


def _refresh_lock_path() -> str:
    return f"{_base_path()}.refresh.lock"


@asynccontextmanager
async def refresh_lock() -> AsyncIterator[bool]:
    """Hold the lock that lets one command at a time refresh the stored sign-in,
    and give whether it is held. Not reentrant: never nest it, nor take it holding
    `state_lock`, which a refresh takes inside it (`credentials_lock`).

    Where file locks don't work (some network home directories), or the lock
    file can't be opened, the refresh goes ahead without it at once, as it always
    has: waiting would not make the lock work. It also goes ahead without it once
    another holder has kept it for REFRESH_LOCK_WAIT_SECONDS."""
    try:
        fd: int | None = _open_lock_file(_refresh_lock_path())
    except OSError as e:
        logger.debug(f"Refreshing the sign-in without the lock: {describe_exception(e)}")
        fd = None
    if fd is None:
        yield False
        return
    held = False
    try:
        try:
            deadline = time.monotonic() + REFRESH_LOCK_WAIT_SECONDS
            while not (held := _try_lock(fd)):
                if time.monotonic() >= deadline:
                    logger.debug("Another command held the refresh lock too long; going ahead")
                    break
                await asyncio.sleep(0.02)
        except OSError as e:
            logger.debug(f"Refreshing the sign-in without the lock: {describe_exception(e)}")
        try:
            yield held
        finally:
            if held:
                _unlock(fd)
    finally:
        os.close(fd)


# ---- Starting a waiter


class WaiterStartError(Exception):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


# The CLI runs only as an extension of the Pipecat CLI, which has no command to
# start just this. So the waiter is a module the same interpreter runs, which
# holds wherever this package is installed: a tool environment, a virtualenv, a
# source checkout. Indirection for the tests, which watch what it is given.
_popen = subprocess.Popen

# Windows process creation flags, by value: the tests check them on any platform.
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _same_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _site_directories() -> set[str]:
    directories: set[str] = set()
    try:
        directories.update(site.getsitepackages())
        directories.add(site.getusersitepackages())
    except AttributeError:
        pass  # An environment whose `site` lacks them; PYTHONPATH then decides.
    return {_same_path(d) for d in directories if isinstance(d, str)}


def _waiter_environment() -> dict[str, str]:
    """The CLI's environment (proxies, certificates, PIPECAT_* settings), plus the
    credentials file by its full path, and this package's own location when the
    interpreter would not find it by itself (a source checkout). A site-packages
    directory is never added: on PYTHONPATH it would come before the standard
    library."""
    env = dict(os.environ)
    env["PIPECAT_CONFIG_PATH"] = os.path.abspath(cli_config.user_config_path)
    # An empty entry means the working directory, which -P keeps off the path.
    entries = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(pipecatcloud.__file__)))
    # Compared by real path: a site directory reached through a symlink is still one.
    if _same_path(package_root) not in _site_directories():
        entries.insert(0, package_root)
    if entries:
        env["PYTHONPATH"] = os.pathsep.join(entries)
    else:
        env.pop("PYTHONPATH", None)
    return env


def _spawn(command: list[str], env: dict[str, str], cwd: str) -> subprocess.Popen:
    """Start the waiter detached from this terminal: no Ctrl-C or hang-up reaches
    it, and it outlives this command and the terminal. Its stderr goes nowhere
    from the start; its stdin and stdout only until it has answered.

    On Windows it gets a console of its own that has no window (CREATE_NO_WINDOW),
    not none at all (DETACHED_PROCESS). In a virtualenv or a `uv tool` install,
    `sys.executable` is a launcher that starts the interpreter as its own child.
    A launcher started without a console starts that child with a console of the
    child's own, in a window that stays open while the login waits; one started
    with a windowless console passes that console on. A console of its own also
    keeps the waiter out of the terminal's, whose closing ends what is attached
    to it. The pipes are handed over as standard handles either way."""
    common = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "cwd": cwd,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # Not with DETACHED_PROCESS, which would make Windows ignore CREATE_NO_WINDOW.
        flags = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
        try:
            # Out of the job this console runs in, which may end its processes
            # when it closes.
            return _popen(command, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB, **common)
        except OSError:
            # The job doesn't allow it. Most terminals' jobs let child processes
            # leave without asking, so this one probably outlives it anyway.
            return _popen(command, creationflags=flags, **common)
    return _popen(command, start_new_session=True, **common)


def _read_line(stream: IO[bytes], timeout: float) -> bytes | None:
    """One line from the stream; b"" when it closed first, None on timeout. A
    thread, because `select` can't wait on a pipe on Windows."""
    lines: list[bytes] = []
    reader = threading.Thread(target=lambda: lines.append(stream.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return lines[0] if lines else None


def start_waiter(params: dict, timeout: float = HANDSHAKE_TIMEOUT_SECONDS) -> dict:
    """Start a waiter with `params` (no secrets: the OAuth endpoints, the client
    ID and scopes, how long to wait) and return its answer: the authorize URL, the
    port and the login's times. By then the login is recorded as pending.

    The CLI chooses the waiter's nonce, which is no secret, and records the start
    under it before the waiter runs (`record_start`). The waiter may begin only on
    that record, so the CLI can still stop a waiter that doesn't answer in time
    (`abandon_start`), and of two logins started at once the later one wins."""
    if getattr(sys, "frozen", False) or not sys.executable:
        raise WaiterStartError(
            "unsupported", "This installation can't start a process in the background."
        )
    nonce = new_nonce()
    params = {**params, "nonce": nonce}
    cwd = os.path.dirname(os.path.abspath(cli_config.user_config_path))
    try:
        os.makedirs(cwd, mode=0o700, exist_ok=True)
    except OSError as e:
        raise WaiterStartError(
            "state_unavailable",
            f"Could not create the directory for the login's state ({describe_exception(e)}).",
        ) from None
    # Before the waiter runs: only this record lets it begin.
    try:
        record_start(nonce)
    except UntrustedLockFileError as e:
        raise WaiterStartError(
            "state_unavailable",
            f"The lock file {e.filename} isn't a regular file you own, so it can't be used. "
            "Delete it and try again.",
        ) from None
    except (OSError, TimeoutError) as e:
        raise WaiterStartError(
            "state_unavailable", f"Could not record the login ({describe_exception(e)})."
        ) from None
    process: subprocess.Popen | None = None
    try:
        process = _spawn_waiter(cwd)
        return _handshake(process, nonce, params, timeout)
    except WaiterStartError as e:
        # The CLI says the start failed, so no waiter may go on with it. One the
        # CLI gave up waiting for is recorded as failed instead (`abandon_start`).
        if e.reason != "start_timeout":
            withdraw_start(nonce)
        raise
    except BaseException:
        # Anything unexpected part way through: the CLI reports no link, so no
        # login may go on with one. Its child is stopped, and its start forgotten
        # for the interpreter a launcher may leave behind.
        #
        # Not a Ctrl-C in the CLI: `auth login` runs on synchronicity's event-loop
        # thread, and SIGINT reaches only the main thread. A first Ctrl-C is
        # ignored: the start finishes and the link is shown. A second abandons the
        # start part way, and the login it leaves expires on its own
        # (LOGIN_TIMEOUT_SECONDS in auth.py).
        if process is not None:
            _stop_own_child(process)
        withdraw_start(nonce)
        raise


def _stop_own_child(process: subprocess.Popen) -> None:
    """Stop a waiter this command started. Our own child, not yet waited for, so
    its pid can't have been reused by another process."""
    process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _spawn_waiter(cwd: str) -> subprocess.Popen:
    # -P: don't put the working directory on the module path, so nothing in it can
    # stand in for this package. The waiter runs from the credentials directory.
    command = [sys.executable, "-P", "-m", WAITER_MODULE]
    try:
        return _spawn(command, _waiter_environment(), cwd)
    except OSError as e:
        raise WaiterStartError(
            "spawn_failed", f"Could not start the background login ({describe_exception(e)})."
        ) from None


def _handshake(process: subprocess.Popen, nonce: str, params: dict, timeout: float) -> dict:
    """Send the waiter its login and read its answer."""
    assert process.stdin is not None and process.stdout is not None
    try:
        process.stdin.write(json.dumps(params).encode("utf-8"))
        process.stdin.close()
    except OSError:
        pass  # It has exited already; the missing answer says so.
    line = _read_line(process.stdout, timeout)

    if line is None:
        _stop_own_child(process)
        # Killing it may not stop the interpreter behind a launcher; this does.
        try:
            abandon_start(nonce)
        except (OSError, TimeoutError) as e:
            logger.debug(f"Could not record the abandoned start: {describe_exception(e)}")
        raise WaiterStartError(
            "start_timeout", f"The background login did not start within {int(timeout)} seconds."
        )
    process.stdout.close()
    if not line:
        code = process.poll()
        detail = f" (exit code {code})" if code is not None else ""
        raise WaiterStartError(
            "waiter_exited", f"The background login exited before it started{detail}."
        )
    try:
        answer = json.loads(line)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise WaiterStartError("bad_answer", "The background login gave an answer it can't read.")
    if not answer.get("ok"):
        message = answer.get("error")
        raise WaiterStartError(
            str(answer.get("reason") or "waiter_failed"),
            message if isinstance(message, str) and message else "The background login failed.",
        )
    return answer
