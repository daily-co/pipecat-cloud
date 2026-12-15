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
still running, and how to start one.

The state file sits beside the credentials file and is written the same way (0600,
a temp file renamed into place). It holds status only: never a token, the verifier,
or anything else that could exchange a code. While the login is pending it holds
the authorize URL, which carries `state` and the PKCE challenge (see `LoginState`).
"""

import errno
import json
import os
import re
import secrets
import site
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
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
LoginStatus = Literal["pending", "succeeded", "failed", "expired"]
LOGIN_STATUSES: tuple[LoginStatus, ...] = ("pending", "succeeded", "failed", "expired")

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


def _open_lock_file(path: str) -> int:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    return os.open(path, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)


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
    _remove(state_path())


def begin(state: LoginState) -> bool:
    """Record a waiter's login as pending, replacing any other: the newest login
    started wins. False when the CLI gave up on this waiter before it got here
    (see `abandon_start`)."""
    with state_lock():
        current = read_state()
        if current is not None and current.nonce == state.nonce:
            return False
        write_state(state)
    return True


def abandon_start(nonce: str) -> None:
    """Give up on a waiter that didn't answer in time. It may still be running:
    on Windows the process started can be a launcher, and stopping it may not stop
    the interpreter behind it. So the login is recorded as failed under its nonce,
    unless a newer one has replaced it. Then the waiter can never record itself as
    pending, nor stay pending unseen: it stops at its next check."""
    with state_lock():
        current = read_state()
        if current is not None and current.nonce != nonce:
            return
        now = time.time()
        write_state(
            LoginState(
                status="failed",
                nonce=nonce,
                started_at=now,
                finished_at=now,
                reason="start_timeout",
                message=START_TIMEOUT_MESSAGE,
            )
        )


@contextmanager
def credentials_lock() -> Iterator[None]:
    """`state_lock` for a change to the credentials outside a background login: a
    token refresh, `auth login`'s store, `use-pat`'s, `logout`'s removal.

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
    stopped responding and reads as expired.
    """
    if not os.path.exists(state_path()):
        return None  # No lock file either, for whoever never logs in this way.
    with state_lock():
        state = read_state()
        if state is None or state.status != "pending":
            return state
        now = time.time()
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
        # A lock that failed outright, not one another process held too long:
        # waiting won't help on this filesystem.
        self.lock_unsupported = isinstance(cause, OSError)


def cancel_pending_login(wait_seconds: float = SUPERSEDE_WAIT_SECONDS) -> LoginState | None:
    """Stop the background login if one is waiting, and forget how the last one
    ended: a new sign-in, or signing out, replaces it. Returns the login stopped,
    whose port the next sign-in tries last. Raises PendingLoginError when the state
    can't be changed, so no caller reports a login stopped that wasn't.

    Nothing is signalled or killed, so no process that was given a reused pid can
    be hit. The waiter checks the state file several times a second and stops once
    the file no longer names it. One that doesn't stop in time can still never
    store its sign-in: it stores only while the file names it, under the lock.
    """
    if not os.path.exists(state_path()):
        # A login that starts as this returns is simply the newer one.
        return None
    try:
        with state_lock():
            state = read_state()
            remove_state()
    except (OSError, TimeoutError) as e:
        raise PendingLoginError(e) from None
    if state is None or state.status != "pending":
        return None
    deadline = time.monotonic() + wait_seconds
    while waiter_running(state.nonce) and time.monotonic() < deadline:
        time.sleep(0.05)
    return state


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

_DETACHED_PROCESS = 0x00000008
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
    it, and it outlives this command. Its stderr goes nowhere from the start; its
    stdin and stdout only until it has answered."""
    common = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "cwd": cwd,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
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

    The CLI chooses the waiter's nonce, which is no secret, so that it can still
    stop a waiter that doesn't answer in time (`abandon_start`)."""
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
    # -P: don't put the working directory on the module path, so nothing in it can
    # stand in for this package. The waiter runs from the credentials directory.
    command = [sys.executable, "-P", "-m", WAITER_MODULE]
    try:
        process = _spawn(command, _waiter_environment(), cwd)
    except OSError as e:
        raise WaiterStartError(
            "spawn_failed", f"Could not start the background login ({describe_exception(e)})."
        ) from None

    assert process.stdin is not None and process.stdout is not None
    try:
        process.stdin.write(json.dumps(params).encode("utf-8"))
        process.stdin.close()
    except OSError:
        pass  # It has exited already; the missing answer says so.
    line = _read_line(process.stdout, timeout)

    if line is None:
        # Our own child, not yet waited for, so its pid can't have been reused.
        process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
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
