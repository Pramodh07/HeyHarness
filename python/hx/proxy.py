"""Host-controlled allowlist HTTP proxy for sandbox package installs.

The bridge binds `127.0.0.1` only and permits plain HTTP requests or CONNECT
tunnels solely to configured `host` / `host:port` rules. Anything else gets a
403 without opening an upstream connection. `hxd` passes the proxy URL to a
sandbox command only when the host enabled the proxy for that session.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_RULE_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?)(?::([0-9]{1,5}))?$")
_METHOD_RE = re.compile(r"^[A-Za-z]+$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_MAX_HEADER_BYTES = 16 * 1024
_MAX_BODY_BYTES = 8 * 1024 * 1024
_CONNECT_TIMEOUT = 10.0
_HEAD_TIMEOUT = 15.0
_HOP_HEADERS = {
    "proxy-connection",
    "proxy-authorization",
    "connection",
    "keep-alive",
    "te",
    "trailer",
    "upgrade",
    "transfer-encoding",
}


@dataclass(frozen=True, slots=True)
class AllowRule:
    host: str
    port: int | None = None

    def allows(self, host: str, port: int) -> bool:
        if host.lower() != self.host:
            return False
        if self.port is not None:
            return self.port == port
        return port in (80, 443)


def parse_allow_host(raw: str) -> AllowRule:
    """Parse `host` (default ports 80/443) or `host:port` (exact port)."""
    entry = raw.strip()
    match = _RULE_RE.fullmatch(entry)
    if match is None:
        raise ValueError(
            f"invalid allowlist host: {raw!r} (expected host or host:port, no scheme/path)"
        )
    host = match.group(1).lower()
    if ".." in host:
        raise ValueError(f"invalid allowlist host: {raw!r}")
    port_s = match.group(2)
    if port_s is None:
        return AllowRule(host, None)
    port = int(port_s)
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid allowlist port: {raw!r}")
    return AllowRule(host, port)


def _split_hostport(value: str, *, require_port: bool, default_port: int = 0) -> tuple[str, int]:
    if not value or any(c in value for c in " /\t\r\n@[]:"):
        if ":" in value and value.count(":") == 1 and not value.startswith(":"):
            host_part, port_part = value.split(":", 1)
            if host_part and port_part.isdigit():
                port = int(port_part)
                if 1 <= port <= 65535:
                    return host_part.lower(), port
        raise ValueError(f"invalid host:port: {value!r}")
    if require_port:
        raise ValueError(f"missing port in {value!r}")
    if default_port <= 0:
        raise ValueError(f"invalid port for {value!r}")
    return value.lower(), default_port


def _parse_head(raw: str) -> tuple[tuple[str, str, str], list[tuple[str, str]]] | None:
    lines = raw.split("\r\n")
    if not lines:
        return None
    parts = lines[0].split(" ")
    if len(parts) != 3:
        return None
    method, target, version = parts
    if not _METHOD_RE.fullmatch(method) or version not in ("HTTP/1.1", "HTTP/1.0"):
        return None
    if not target or any(ord(c) < 0x20 or ord(c) == 0x7F for c in target):
        return None
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in " \t" or ":" not in line:
            return None
        name, value = line.split(":", 1)
        if not _HEADER_NAME_RE.fullmatch(name):
            return None
        value = value.strip()
        if any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in value):
            return None
        headers.append((name, value))
    return (method, target, version), headers


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65_536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def _tunnel(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    up_reader: asyncio.StreamReader,
    up_writer: asyncio.StreamWriter,
) -> None:
    tasks = [
        asyncio.create_task(_pipe(client_reader, up_writer)),
        asyncio.create_task(_pipe(up_reader, client_writer)),
    ]
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class AllowlistProxy:
    """Loopback HTTP proxy with an explicit host[:port] allowlist."""

    def __init__(
        self,
        rules: Iterable[AllowRule | str],
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        parsed = [parse_allow_host(r) if isinstance(r, str) else r for r in rules]
        if not parsed:
            raise ValueError("allowlist proxy needs at least one host rule")
        self.rules = tuple(parsed)
        self._on_event = on_event
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self.port = 0

    @property
    def url(self) -> str:
        if self.port == 0:
            raise RuntimeError("proxy is not started")
        return f"http://127.0.0.1:{self.port}"

    def allows(self, host: str, port: int) -> bool:
        return any(rule.allows(host, port) for rule in self.rules)

    def _event(self, event: dict[str, Any]) -> None:
        if self._on_event is not None:
            with contextlib.suppress(Exception):
                self._on_event(event)

    def _spawn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def start(self) -> str:
        if self._server is not None:
            return self.url
        self._server = await asyncio.start_server(
            self._spawn, "127.0.0.1", 0, limit=_MAX_HEADER_BYTES
        )
        server = self._server
        sockets = server.sockets
        if not sockets:
            await self.close()
            raise RuntimeError("proxy did not bind a socket")
        self.port = int(sockets[0].getsockname()[1])
        return self.url

    async def close(self) -> None:
        server, self._server = self._server, None
        self.port = 0
        if server is not None:
            server.close()
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        writers = list(self._writers)
        self._writers.clear()
        for writer in writers:
            self._close(writer)
        if server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), 2.0)

    async def __aenter__(self) -> AllowlistProxy:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @staticmethod
    def _close(writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            writer.close()

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter, status: int, reason: str, body: bytes = b""
    ) -> None:
        if writer.is_closing():
            return
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head + body)
        await writer.drain()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        wrote_error = False
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT)
            parsed = _parse_head(raw[: -len(b"\r\n\r\n")].decode("latin-1"))
            if parsed is None:
                wrote_error = True
                await self._respond(writer, 400, "Bad Request", b"proxy: bad request\n")
                return
            (method, target, _version), headers = parsed
            if method.upper() == "CONNECT":
                await self._handle_connect(writer, reader, target)
            else:
                await self._handle_http(writer, reader, method, target, headers)
        except asyncio.LimitOverrunError:
            wrote_error = True
            await self._respond(writer, 431, "Request Header Fields Too Large")
        except TimeoutError:
            pass
        except asyncio.IncompleteReadError:
            pass
        except (ConnectionError, OSError):
            pass
        except Exception:
            if not wrote_error:
                with contextlib.suppress(Exception):
                    await self._respond(writer, 502, "Bad Gateway", b"proxy: upstream error\n")
        finally:
            self._writers.discard(writer)
            self._close(writer)
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _handle_connect(
        self, writer: asyncio.StreamWriter, reader: asyncio.StreamReader, target: str
    ) -> None:
        try:
            host, port = _split_hostport(target, require_port=True)
        except ValueError:
            await self._respond(writer, 400, "Bad Request", b"proxy: CONNECT needs host:port\n")
            return
        allowed = self.allows(host, port)
        self._event(
            {"event": "proxy", "method": "CONNECT", "host": host, "port": port, "allowed": allowed}
        )
        if not allowed:
            await self._respond(writer, 403, "Forbidden", b"proxy: host not allowlisted\n")
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), _CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError):
            await self._respond(writer, 502, "Bad Gateway", b"proxy: cannot reach host\n")
            return
        self._writers.add(up_writer)
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await _tunnel(reader, writer, up_reader, up_writer)
        finally:
            self._writers.discard(up_writer)
            self._close(up_writer)

    async def _handle_http(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
    ) -> None:
        try:
            parsed = urlsplit(target)
            if parsed.scheme.lower() != "http":
                raise ValueError("proxy plain requests must use an absolute http:// URL")
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("proxy does not accept URLs with embedded credentials")
            host = (parsed.hostname or "").lower()
            if not host:
                raise ValueError("proxy request URL has no host")
            port = parsed.port if parsed.port is not None else 80
            if not 1 <= port <= 65535:
                raise ValueError("proxy request URL has an invalid port")
        except ValueError:
            await self._respond(
                writer, 400, "Bad Request", b"proxy: absolute http:// URL required\n"
            )
            return
        allowed = self.allows(host, port)
        self._event(
            {"event": "proxy", "method": method, "host": host, "port": port, "allowed": allowed}
        )
        if not allowed:
            await self._respond(writer, 403, "Forbidden", b"proxy: host not allowlisted\n")
            return

        if any(name.lower() == "transfer-encoding" for name, _ in headers):
            await self._respond(writer, 501, "Not Implemented", b"proxy: chunked body\n")
            return
        content_lengths = [value for name, value in headers if name.lower() == "content-length"]
        if len(set(content_lengths)) > 1:
            await self._respond(writer, 400, "Bad Request", b"proxy: conflicting content-length\n")
            return
        try:
            content_length = int(content_lengths[0]) if content_lengths else 0
        except ValueError:
            await self._respond(writer, 400, "Bad Request", b"proxy: bad content-length\n")
            return
        if content_length < 0 or content_length > _MAX_BODY_BYTES:
            await self._respond(
                writer, 413, "Payload Too Large", b"proxy: request body too large\n"
            )
            return

        origin = parsed.path or "/"
        if parsed.query:
            origin = f"{origin}?{parsed.query}"
        if any(ord(c) < 0x20 or c == " " or ord(c) == 0x7F for c in origin):
            await self._respond(writer, 400, "Bad Request", b"proxy: bad request target\n")
            return

        lines = [f"{method} {origin} HTTP/1.1"]
        has_host = False
        sends_continue = any(
            name.lower() == "expect" and value.lower() == "100-continue" for name, value in headers
        )
        for name, value in headers:
            low = name.lower()
            if low == "host":
                has_host = True
            if low in _HOP_HEADERS or low == "expect":
                continue
            lines.append(f"{name}: {value}")
        if not has_host:
            default = "" if port == 80 else f":{port}"
            lines.append(f"Host: {host}{default}")
        lines.append("Connection: close")
        upstream_head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), _CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError):
            await self._respond(writer, 502, "Bad Gateway", b"proxy: cannot reach host\n")
            return
        self._writers.add(up_writer)
        try:
            if sends_continue:
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await writer.drain()
            up_writer.write(upstream_head)
            remaining = content_length
            while remaining > 0:
                chunk = await reader.read(min(65_536, remaining))
                if not chunk:
                    return
                up_writer.write(chunk)
                remaining -= len(chunk)
            await up_writer.drain()
            while True:
                chunk = await up_reader.read(65_536)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self._writers.discard(up_writer)
            self._close(up_writer)
