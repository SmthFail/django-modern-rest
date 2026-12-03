"""Hermetic fakes for the granian RSGI transport objects.

No granian install, no network: the RSGI ``scope``, ``headers`` and
``protocol`` objects are plain Python fakes recording every call.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

DEFAULT_HEADERS: list[tuple[str, str]] = [('host', 'testserver')]

DEFAULT_SCOPE: dict[str, Any] = {
    'proto': 'http',
    'http_version': '1.1',
    'rsgi_version': '0.1',
    'scheme': 'http',
    'method': 'get',
    'path': '/ok/',
    'query_string': '',
    'authority': 'testserver',
    'server': 'localhost:8000',
    'client': '127.0.0.1:54321',
}


class FakeHeaders:
    """Mimics granian's Headers: unique ``keys()`` + ``get_all()``."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        """Store the raw header pairs to serve from."""
        self._pairs = list(pairs)

    def keys(self) -> list[str]:
        """Return header names, deduplicated, in first-seen order."""
        seen: list[str] = []
        for name, _ in self._pairs:
            if name not in seen:
                seen.append(name)
        return seen

    def get_all(self, name: str) -> list[str]:
        """Return every value stored under ``name``."""
        return [value for key, value in self._pairs if key == name]


class FakeScope:
    """RSGI scope built from ``DEFAULT_SCOPE`` plus keyword overrides."""

    def __init__(self, **overrides: Any) -> None:
        """Apply overrides onto the defaults, skipping property fields."""
        headers: Any = overrides.pop('headers', DEFAULT_HEADERS)
        values = {**DEFAULT_SCOPE, **overrides}
        for name, value in values.items():
            if isinstance(getattr(type(self), name, None), property):
                continue
            setattr(self, name, value)
        self.headers = (
            headers
            if isinstance(headers, FakeHeaders)
            else FakeHeaders(headers)
        )


class BoomScope(FakeScope):
    """Scope whose ``query_string`` access raises ``UnicodeDecodeError``."""

    @property
    def query_string(self) -> str:
        """Raise ``UnicodeDecodeError`` instead of returning the string."""
        raise UnicodeDecodeError('utf-8', b'', 0, 1, 'fake decode error')


class FakeTransport:
    """Streaming transport recording everything sent through it."""

    def __init__(self) -> None:
        """Start with empty byte and string send logs."""
        self.sent_bytes: list[bytes] = []
        self.sent_str: list[str] = []

    async def send_bytes(self, data: bytes) -> None:
        """Record ``data`` in ``sent_bytes``."""
        self.sent_bytes.append(data)

    async def send_str(self, data: str) -> None:
        """Record ``data`` in ``sent_str``."""
        self.sent_str.append(data)


class FakeProtocol:
    """Records every response call; iterates ``chunks`` as the body."""

    def __init__(
        self,
        chunks: list[bytes] | None = None,
        disconnect: str = 'never',
    ) -> None:
        """Store body chunks, the disconnect mode, and a fresh transport."""
        self._chunks = list(chunks or [])
        self.calls: list[Any] = []
        self.transport = FakeTransport()
        self._disconnect = disconnect

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """Iterate the stored chunks as the incoming request body."""
        for chunk in self._chunks:
            yield chunk

    def response_bytes(
        self,
        status: int,
        headers: list[tuple[str, str]],
        body: bytes,
    ) -> None:
        """Record a buffered ``response_bytes`` call."""
        self.calls.append(('response_bytes', status, headers, body))

    def response_empty(
        self,
        status: int,
        headers: list[tuple[str, str]],
    ) -> None:
        """Record an empty ``response_empty`` call."""
        self.calls.append(('response_empty', status, headers))

    def response_file(
        self,
        status: int,
        headers: list[tuple[str, str]],
        path: str,
    ) -> None:
        """Record a ``response_file`` call with the filesystem ``path``."""
        self.calls.append(('response_file', status, headers, path))

    def response_stream(
        self,
        status: int,
        headers: list[tuple[str, str]],
    ) -> FakeTransport:
        """Record a ``response_stream`` call and hand out the transport."""
        self.calls.append(('response_stream', status, headers))
        return self.transport

    async def client_disconnect(self) -> None:
        """Return right away when disconnecting, otherwise block forever."""
        if self._disconnect == 'now':
            await asyncio.sleep(0)
            return
        await asyncio.Event().wait()


def make_scope(**overrides: Any) -> FakeScope:
    """Build a ``FakeScope`` with the given field overrides."""
    return FakeScope(**overrides)


def make_protocol(
    chunks: list[bytes] | None = None,
    disconnect: str = 'never',
) -> FakeProtocol:
    """Build a ``FakeProtocol`` streaming ``chunks``."""
    return FakeProtocol(chunks, disconnect)
