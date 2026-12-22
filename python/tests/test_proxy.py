"""Tests for the host allowlist HTTP proxy (plain HTTP and CONNECT tunnels)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest
from hx.proxy import AllowlistProxy, parse_allow_host


class _Upstream:
    def __init__(self) -> None:
        self.requests: list[str] = []
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            text = head.decode("latin-1")
            length = 0
            for line in text.split("\r\n")[1:]:
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
            body = await reader.readexactly(length) if length else b""
            self.requests.append(text + body.decode("utf-8", "replace"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


async def _echo_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65_536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def _open_echo_server() -> tuple[asyncio.Server, int]:
    server = await asyncio.start_server(_echo_handler, "127.0.0.1", 0)
    return server, int(server.sockets[0].getsockname()[1])


async def _read_head(reader: asyncio.StreamReader) -> str:
    return (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)).decode("latin-1")


def test_parse_allow_host_rules():
    default = parse_allow_host("Example.COM")
    assert (default.host, default.port) == ("example.com", None)
    assert default.allows("example.com", 80)
    assert default.allows("example.com", 443)
    assert not default.allows("example.com", 8080)
    assert not default.allows("other.example", 443)

    exact = parse_allow_host("example.com:8443")
    assert (exact.host, exact.port) == ("example.com", 8443)
    assert exact.allows("example.com", 8443)
    assert not exact.allows("example.com", 443)

    for bad in [
        "",
        "http://example.com",
        "example.com/path",
        "example.com:0",
        "example.com:70000",
        "bad host",
        "user@example.com",
        "-bad.example",
        "example..com",
    ]:
        with pytest.raises(ValueError, match="invalid allowlist"):
            parse_allow_host(bad)


def test_proxy_allows_http_and_denies_other_hosts():
    async def scenario():
        upstream = _Upstream()
        await upstream.start()
        proxy = AllowlistProxy([f"127.0.0.1:{upstream.port}"])
        await proxy.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(
                (
                    f"POST http://127.0.0.1:{upstream.port}/pkg?x=1 HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{upstream.port}\r\n"
                    "Content-Length: 5\r\n"
                    "Connection: close\r\n\r\nhello"
                ).encode("ascii")
            )
            await writer.drain()
            response = (await asyncio.wait_for(reader.read(), 5.0)).decode("latin-1")
            writer.close()
            await writer.wait_closed()
            assert response.startswith("HTTP/1.1 200 OK"), response
            assert response.endswith("ok")
            assert len(upstream.requests) == 1
            request = upstream.requests[0]
            assert request.startswith("POST /pkg?x=1 HTTP/1.1\r\n")
            assert f"Host: 127.0.0.1:{upstream.port}" in request
            assert "Connection: close" in request
            assert request.endswith("\r\n\r\nhello")

            before = len(upstream.requests)
            reader2, writer2 = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer2.write(
                (
                    f"GET http://127.0.0.1:{upstream.port + 1}/secret HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{upstream.port + 1}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer2.drain()
            denied = (await asyncio.wait_for(reader2.read(), 5.0)).decode("latin-1")
            writer2.close()
            await writer2.wait_closed()
            assert denied.startswith("HTTP/1.1 403 Forbidden"), denied
            assert len(upstream.requests) == before

            reader3, writer3 = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer3.write(
                (
                    f"GET http://user:pass@127.0.0.1:{upstream.port}/ HTTP/1.1\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer3.drain()
            bad = (await asyncio.wait_for(reader3.read(), 5.0)).decode("latin-1")
            writer3.close()
            await writer3.wait_closed()
            assert bad.startswith("HTTP/1.1 400 Bad Request"), bad

            reader4, writer4 = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer4.write(
                (
                    f"GET http://127.0.0.1:{upstream.port}/ HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{upstream.port}\r\n"
                    "X-Injected: a\nInjected: b\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer4.drain()
            bad_header = (await asyncio.wait_for(reader4.read(), 5.0)).decode("latin-1")
            writer4.close()
            await writer4.wait_closed()
            assert bad_header.startswith("HTTP/1.1 400 Bad Request"), bad_header
            assert len(upstream.requests) == before
        finally:
            await proxy.close()
            await upstream.close()

    asyncio.run(scenario())


def test_proxy_handles_expect_continue_and_strips_expect_header():
    async def scenario():
        upstream = _Upstream()
        await upstream.start()
        proxy = AllowlistProxy([f"127.0.0.1:{upstream.port}"])
        await proxy.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(
                (
                    f"POST http://127.0.0.1:{upstream.port}/upload HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{upstream.port}\r\n"
                    "Expect: 100-continue\r\n"
                    "Content-Length: 4\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            interim = await _read_head(reader)
            assert interim.startswith("HTTP/1.1 100 Continue"), interim
            writer.write(b"data")
            await writer.drain()
            final = (await asyncio.wait_for(reader.read(), 5.0)).decode("latin-1")
            writer.close()
            await writer.wait_closed()
            assert final.startswith("HTTP/1.1 200 OK"), final
            assert len(upstream.requests) == 1
            assert "Expect:" not in upstream.requests[0]
            assert upstream.requests[0].endswith("\r\n\r\ndata")
        finally:
            await proxy.close()
            await upstream.close()

    asyncio.run(scenario())


def test_proxy_connect_tunnels_only_allowlisted_host_port_and_closes_cleanly():
    async def scenario():
        echo, echo_port = await _open_echo_server()
        events: list[dict[str, Any]] = []
        proxy = AllowlistProxy([f"127.0.0.1:{echo_port}"], on_event=events.append)
        await proxy.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(
                (
                    f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            head = await _read_head(reader)
            assert head.startswith("HTTP/1.1 200 Connection Established"), head
            writer.write(b"ping")
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(4), 5.0) == b"ping"
            assert events[-1] == {
                "event": "proxy",
                "method": "CONNECT",
                "host": "127.0.0.1",
                "port": echo_port,
                "allowed": True,
            }

            denied_reader, denied_writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            denied_writer.write(
                (
                    f"CONNECT 127.0.0.1:{echo_port + 1} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{echo_port + 1}\r\n\r\n"
                ).encode("ascii")
            )
            await denied_writer.drain()
            denied = await _read_head(denied_reader)
            assert denied.startswith("HTTP/1.1 403 Forbidden"), denied
            denied_writer.close()
            await denied_writer.wait_closed()
            assert events[-1] == {
                "event": "proxy",
                "method": "CONNECT",
                "host": "127.0.0.1",
                "port": echo_port + 1,
                "allowed": False,
            }

            # Closing with a live tunnel must not hang.
            await asyncio.wait_for(proxy.close(), 5.0)
            writer.close()
            await writer.wait_closed()
        finally:
            await proxy.close()
            echo.close()
            await asyncio.wait_for(echo.wait_closed(), 5.0)

    asyncio.run(scenario())


def test_proxy_rejects_empty_allowlist():
    with pytest.raises(ValueError, match="at least one host rule"):
        AllowlistProxy([])
