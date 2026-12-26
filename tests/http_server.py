"""An HTTP/1.1 server for an ASGI application, just enough of one to test with real sockets."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote


async def _connection(app: Any, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        method, target, _ = head[0].split(" ")
        path, _, query = target.partition("?")
        pairs = [line.split(":", 1) for line in head[1:] if line]
        headers = [(name.lower().encode(), value.strip().encode("latin-1")) for name, value in pairs]
        length = int(dict(headers).get(b"content-length", b"0"))
        unread = [await reader.readexactly(length)]

        async def receive() -> Any:
            if unread:
                return {"type": "http.request", "body": unread.pop(), "more_body": False}
            await reader.read()  # Ends when the client hangs up.
            return {"type": "http.disconnect"}

        async def send(message: Any) -> None:
            if message["type"] == "http.response.start":
                writer.write(f"HTTP/1.1 {message['status']} X\r\n".encode())
                for name, value in [*message["headers"], (b"connection", b"close")]:
                    writer.write(name + b": " + value + b"\r\n")
                writer.write(b"\r\n")
            else:
                writer.write(message.get("body", b""))
            await writer.drain()

        scope = {"type": "http", "method": method, "path": unquote(path), "raw_path": path.encode()}
        await app({**scope, "query_string": query.encode(), "headers": headers, "root_path": ""}, receive, send)
        await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


@asynccontextmanager
async def serving(app: Any, port: int = 0) -> AsyncIterator[int]:
    """Serves on 127.0.0.1 and gives the port."""
    open_now: set[asyncio.Task[None]] = set()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.ensure_future(_connection(app, reader, writer))
        open_now.add(task)
        task.add_done_callback(open_now.discard)

    server = await asyncio.start_server(accept, "127.0.0.1", port)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        for task in list(open_now):
            task.cancel()
        if open_now:
            await asyncio.wait(open_now)
