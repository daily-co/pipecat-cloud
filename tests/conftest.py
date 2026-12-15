"""
Global test fixtures.

Sets PIPECAT_CONFIG_PATH to an isolated temp file so tests never
read or corrupt the real user credentials. Provides a fake token
and org so @requires_login passes through.
"""

import os
import tempfile

# Must be set before any pipecatcloud module is imported, since
# config.py reads the credentials file at module load time.
_tmp = tempfile.NamedTemporaryFile(suffix=".toml", delete=False, mode="w")
_tmp.write('token = "test-token"\norg = "test-org"\n')
_tmp.close()
os.environ["PIPECAT_CONFIG_PATH"] = _tmp.name

# Rich decides is_terminal from the environment before ever asking the file:
# TTY_COMPATIBLE and FORCE_COLOR (any non-empty value) both make a console
# writing to a plain buffer claim to be a terminal. Developer shells commonly
# export FORCE_COLOR, which flipped every auto-detection console into rich
# mode locally and failed the plain-mode tests that pass in CI. The console
# singleton holds a live reference to os.environ, so scrubbing here (before
# any pipecatcloud import, like the config path above) makes detection depend
# only on the file handed to the console — for the singleton and for every
# console a test constructs.
os.environ.pop("FORCE_COLOR", None)
os.environ.pop("TTY_COMPATIBLE", None)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_console_output_mode():
    """The output mode mutates the console singleton (e.g. `spend-limit show
    --json` or the global --output callback); restore it so one test's mode
    can't leak into the next. Save the private `_file` (normally None =
    resolve sys.stdout dynamically), not the `file` property — pinning the
    resolved object back would bypass CliRunner capture in later tests."""
    from pipecatcloud._utils.console_utils import console

    explicit = console._explicit_output_mode
    file = console._file
    yield
    console._explicit_output_mode = explicit
    console._file = file


# ----- Local stand-ins for the storage a build context is uploaded to

import asyncio  # noqa: E402
import re  # noqa: E402
import socket  # noqa: E402
import ssl  # noqa: E402
import struct  # noqa: E402
import sys  # noqa: E402
from dataclasses import dataclass  # noqa: E402

import pytest_asyncio  # noqa: E402
from aiohttp import web  # noqa: E402


@dataclass
class StorageAnswer:
    """How a `storage.answering` server answers one POST: with `status` and, for
    an error, an S3 error document carrying `code`, after `delay` seconds. With
    `never`, it reads the request and never answers."""

    status: int = 204
    code: str | None = None
    delay: float = 0.0
    never: bool = False


@dataclass
class ReceivedUpload:
    path: str
    query: str
    headers: dict
    field_names: list
    fields: dict
    file: bytes
    file_name: str | None = None
    file_type: str | None = None


def _listening_socket() -> socket.socket:
    """A listening socket with a small receive buffer, so a client's data backs
    up after a few hundred kilobytes rather than after the kernel's default."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    sock.setblocking(False)
    return sock


class FakeStorage:
    Answer = StorageAnswer

    def __init__(self):
        self._closers = []

    async def answering(self, *answers: StorageAnswer) -> tuple[str, list[ReceivedUpload]]:
        """A server that answers each POST with the next of `answers`, the last
        one repeated, and records what each POST carried."""
        received: list[ReceivedUpload] = []

        async def handle(request: web.Request) -> web.StreamResponse:
            form = await request.post()
            file = form.get("file")
            received.append(
                ReceivedUpload(
                    path=request.path,
                    query=request.query_string,
                    headers={k.lower(): v for k, v in request.headers.items()},
                    field_names=list(form.keys()),
                    fields={k: v for k, v in form.items() if isinstance(v, str)},
                    file=file.file.read() if isinstance(file, web.FileField) else b"",
                    file_name=file.filename if isinstance(file, web.FileField) else None,
                    file_type=file.content_type if isinstance(file, web.FileField) else None,
                )
            )
            answer = answers[min(len(received), len(answers)) - 1]
            if answer.never:
                await asyncio.Event().wait()
            await asyncio.sleep(answer.delay)
            document = (
                f"<Error><Code>{answer.code}</Code><Message>echoes "
                f"{received[-1].fields}</Message></Error>"
                if answer.code
                else ""
            )
            return web.Response(status=answer.status, text=document)

        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/{tail:.*}", handle)
        runner = web.AppRunner(app, shutdown_timeout=0.1, handler_cancellation=True)
        await runner.setup()
        site = web.SockSite(runner, _listening_socket())
        await site.start()
        self._closers.append(runner.cleanup)
        port = runner.addresses[0][1]
        return f"http://127.0.0.1:{port}", received

    async def _raw(self, handle, limit: int = 64 * 1024, tls: ssl.SSLContext | None = None) -> str:
        release = asyncio.Event()
        writers = []
        handlers = []

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            writers.append(writer)
            if (task := asyncio.current_task()) is not None:
                handlers.append(task)
            try:
                await handle(reader, writer, release)
            finally:
                writer.close()

        server = await asyncio.start_server(serve, sock=_listening_socket(), limit=limit, ssl=tls)

        async def close():
            release.set()
            server.close()
            # Dropped at once, unsent data and all, so no handler is left waiting on
            # its connection; then waited for, so none runs on past the test.
            for writer in writers:
                writer.transport.abort()
            await asyncio.gather(*handlers, return_exceptions=True)

        self._closers.append(close)
        scheme = "https" if tls else "http"
        return f"{scheme}://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    async def stalling(self, tls: ssl.SSLContext | None = None) -> str:
        """A server that accepts the connection (over TLS with `tls`) and never
        reads from it: the data stops going anywhere, as on a path that has
        stopped carrying it."""

        async def handle(reader, writer, release):
            await release.wait()

        return await self._raw(handle, tls=tls)

    async def slow(self, slice_size: int, pause: float) -> str:
        """A server that reads the body `slice_size` bytes at a time with `pause`
        seconds between reads, then answers 204: slow, but always progressing."""

        async def handle(reader, writer, release):
            head = await reader.readuntil(b"\r\n\r\n")
            length = re.search(rb"(?i)\r\ncontent-length: *(\d+)", head)
            remaining = int(length[1]) if length else 0
            while remaining:
                remaining -= len(await reader.readexactly(min(slice_size, remaining)))
                await asyncio.sleep(pause)
            writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()

        return await self._raw(handle)

    async def refusing_early(self, after: int) -> str:
        """A server that reads `after` bytes of the body, then answers 403
        AccessDenied and closes the connection, as S3 can refuse an upload before
        it has all of it."""

        async def handle(reader, writer, release):
            await reader.readuntil(b"\r\n\r\n")
            await reader.readexactly(after)
            document = b"<Error><Code>AccessDenied</Code></Error>"
            writer.write(
                b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(document), document)
            )
            await writer.drain()

        return await self._raw(handle)

    async def refusing_unreadably(self, stall: bool = False) -> str:
        """A server that reads the whole upload and answers 403 with an error
        document that never arrives in full: the connection closes part way
        through it, or (with `stall`) the rest of it never comes."""

        async def handle(reader, writer, release):
            head = await reader.readuntil(b"\r\n\r\n")
            length = re.search(rb"(?i)\r\ncontent-length: *(\d+)", head)
            await reader.readexactly(int(length[1]) if length else 0)
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 1000\r\n\r\n<Error><Code>Acc")
            await writer.drain()
            if stall:
                await release.wait()

        return await self._raw(handle)

    async def resetting(self, after: int) -> str:
        """A server that reads `after` bytes of the body, then resets the
        connection without answering."""

        async def handle(reader, writer, release):
            await reader.readuntil(b"\r\n\r\n")
            await reader.readexactly(after)
            # A zero linger makes the close a reset. `struct linger` is two ints,
            # or two u_shorts on Windows.
            linger = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            writer.transport.abort()

        return await self._raw(handle)

    async def close(self):
        for close in reversed(self._closers):
            await close()


@pytest_asyncio.fixture
async def storage():
    fake = FakeStorage()
    yield fake
    await fake.close()
