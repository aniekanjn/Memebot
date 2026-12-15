"""Tiny network helpers using only Python's standard library, so the bot installs anywhere
(Android/Termux, Windows, Mac, Linux) with no extra packages."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import ssl
import struct
from typing import AsyncIterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

USER_AGENT = "Mozilla/5.0 (memebot/0.2)"


def _request(method: str, url: str, body: dict | None, timeout: float) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None
    except (URLError, TimeoutError, OSError, ValueError):
        return 0, None


def _get_bytes(url: str, timeout: float) -> tuple[int, bytes]:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
    try:
        with urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except HTTPError as e:
        return e.code, b""
    except (URLError, TimeoutError, OSError):
        return 0, b""


async def get_bytes(url: str, timeout: float = 30) -> tuple[int, bytes]:
    return await asyncio.to_thread(_get_bytes, url, timeout)


async def get_json(url: str, timeout: float = 10) -> tuple[int, object]:
    """Returns (status, parsed_json). status 0 means a network error."""
    return await asyncio.to_thread(_request, "GET", url, None, timeout)


async def post_json(url: str, body: dict, timeout: float = 10) -> tuple[int, object]:
    return await asyncio.to_thread(_request, "POST", url, body, timeout)


# ---------------- minimal WebSocket client (RFC 6455) ----------------

class WebSocketClosed(Exception):
    pass


class WebSocket:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    @classmethod
    async def connect(cls, url: str, timeout: float = 15) -> "WebSocket":
        u = urlparse(url)
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        ctx = ssl.create_default_context() if secure else None
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(u.hostname, port, ssl=ctx, server_hostname=u.hostname if secure else None),
            timeout,
        )
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        writer.write(
            (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: {USER_AGENT}\r\n\r\n").encode()
        )
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        status_line = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line + b" ":
            writer.close()
            raise WebSocketClosed(f"handshake failed: {status_line.decode(errors='replace')}")
        return cls(reader, writer)

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack("!H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack("!Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.writer.write(header + mask + masked)
        await self.writer.drain()

    async def send(self, text: str) -> None:
        await self._send_frame(0x1, text.encode())

    async def ping(self) -> None:
        await self._send_frame(0x9, b"")

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        b1, b2 = await self.reader.readexactly(2)
        fin, opcode = bool(b1 & 0x80), b1 & 0x0F
        masked, n = bool(b2 & 0x80), b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", await self.reader.readexactly(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", await self.reader.readexactly(8))[0]
        mask = await self.reader.readexactly(4) if masked else None
        payload = await self.reader.readexactly(n)
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    async def recv(self, idle_timeout: float | None = None) -> str:
        """Return the next text message. Answers pings; raises WebSocketClosed on close.
        idle_timeout applies to ANY frame (including pong replies to our keepalive pings),
        so quiet periods with no messages do not drop a healthy connection."""
        parts: list[bytes] = []
        while True:
            try:
                fin, opcode, payload = await asyncio.wait_for(self._read_frame(), idle_timeout)
            except asyncio.TimeoutError as e:
                raise WebSocketClosed(f"no data for {idle_timeout:.0f}s") from e
            except (asyncio.IncompleteReadError, ConnectionError) as e:
                raise WebSocketClosed(str(e) or "connection lost") from e
            if opcode == 0x8:
                raise WebSocketClosed("server closed the connection")
            if opcode == 0x9:
                await self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2, 0x0):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode(errors="replace")

    async def messages(self, idle_timeout: float = 60, ping_every: float = 15) -> AsyncIterator[str]:
        async def keepalive():
            while True:
                await asyncio.sleep(ping_every)
                await self.ping()

        task = asyncio.create_task(keepalive())
        try:
            while True:
                yield await self.recv(idle_timeout)
        finally:
            task.cancel()
            self.close()

    def close(self) -> None:
        try:
            self.writer.close()
        except Exception:
            pass
