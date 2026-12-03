"""Unit tests for :mod:`dmr.rsgi` — no granian, no network."""

import asyncio
import contextlib
import io
import tempfile
from collections.abc import AsyncIterator, Generator, Iterator
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import pytest
from django.core import signals
from django.dispatch import Signal
from django.http import (
    FileResponse,
    HttpRequest,
    HttpResponse,
    QueryDict,
    StreamingHttpResponse,
)
from django.test import override_settings
from django.urls import path

from dmr import rsgi as rsgi_module
from dmr.rsgi import (
    RSGIHandler,
    RSGIRequest,
    _build_headers,
    _file_path,
    _read_body,
    _send_response,
    _send_stream,
    get_rsgi_application,
)

from .conftest import (
    BoomScope,
    FakeHeaders,
    FakeScope,
    make_protocol,
    make_scope,
)

# ``request_started``/``request_finished`` run Django's
# ``close_old_connections``, which needs database access.
pytestmark = pytest.mark.django_db

# -- tiny urlconf (ROOT_URLCONF points at this module) -----------------------


def _ok_view(_request: HttpRequest) -> HttpResponse:
    return HttpResponse('ok')


def _file_view(_request: HttpRequest) -> FileResponse:
    return FileResponse(io.BytesIO(b'file-body'))


async def _stream_view(_request: HttpRequest) -> StreamingHttpResponse:
    async def _chunks() -> AsyncIterator[str | bytes]:
        yield b's1'
        yield 's2'

    return StreamingHttpResponse(_chunks())


urlpatterns = [
    path('ok/', _ok_view),
    path('file/', _file_view),
    path('stream/', _stream_view),
]

# -- helpers -----------------------------------------------------------------


@contextlib.contextmanager
def _handler_settings(**extra: Any) -> Generator[None, None, None]:
    kwargs: dict[str, Any] = {'ROOT_URLCONF': __name__, 'MIDDLEWARE': []}
    kwargs.update(extra)
    with override_settings(**kwargs):
        yield


def _spooled(data: bytes = b'') -> tempfile.SpooledTemporaryFile[bytes]:
    # The caller closes the returned file.
    body_file = tempfile.SpooledTemporaryFile(mode='w+b')  # noqa: SIM115
    body_file.write(data)
    body_file.seek(0)
    return body_file


def _patch_body(
    monkeypatch: pytest.MonkeyPatch,
    body_file: tempfile.SpooledTemporaryFile[bytes],
) -> None:
    """Make ``__rsgi__`` use a pre-tracked body file."""

    async def _fake_read_body(_protocol: Any) -> Any:
        return body_file

    monkeypatch.setattr(rsgi_module, '_read_body', _fake_read_body)


@contextlib.contextmanager
def _capture_signal(signal: Signal) -> Generator[list[Any], None, None]:
    calls: list[Any] = []

    def _receiver(*, sender: Any, **kwargs: Any) -> None:
        calls.append(sender)

    signal.connect(_receiver)
    try:
        yield calls
    finally:
        signal.disconnect(_receiver)


def _make_request(
    scope: FakeScope,
    body: bytes = b'',
) -> tuple[RSGIRequest, tempfile.SpooledTemporaryFile[bytes]]:
    body_file = _spooled(body)
    return RSGIRequest(scope, body_file), body_file


_FORM_HEADERS: list[tuple[str, str]] = [
    ('content-type', 'application/x-www-form-urlencoded'),
    ('content-length', '7'),
]


# -- RSGIRequest -------------------------------------------------------------


def test_request_meta_headers_and_scope() -> None:
    """META, scope and lazily parsed request parts are built from the scope."""
    headers = FakeHeaders([
        ('host', 'testserver'),
        ('x-dup', 'a'),
        ('x-dup', 'b'),
        ('x_bad', 'skip-me'),
        ('content-type', 'application/x-www-form-urlencoded'),
        ('content-length', '7'),
        ('cookie', 'sid=abc; theme=dark'),
    ])
    scope = make_scope(
        method='post',
        path='/thing',
        query_string='a=1&b=2',
        headers=headers,
        server='localhost:8000',
        client='127.0.0.1',
    )
    request, stream = _make_request(scope, b'a=1&b=2')
    try:
        assert request.method == 'POST'
        meta = request.META
        assert meta['REQUEST_METHOD'] == 'POST'
        assert meta['PATH_INFO'] == '/thing'
        assert not meta['SCRIPT_NAME']
        assert meta['SERVER_NAME'] == 'localhost'
        assert meta['SERVER_PORT'] == '8000'
        assert meta['REMOTE_ADDR'] == '127.0.0.1'
        assert meta['REMOTE_PORT'] == '0'
        assert meta['wsgi.multithread'] is True
        assert meta['wsgi.multiprocess'] is True
        # duplicate headers joined with ','
        assert meta['HTTP_X_DUP'] == 'a,b'
        # header names with an underscore are skipped
        assert 'HTTP_X_BAD' not in meta
        # content-type / content-length land without the HTTP_ prefix
        assert meta['CONTENT_TYPE'] == 'application/x-www-form-urlencoded'
        assert meta['CONTENT_LENGTH'] == '7'
        assert 'HTTP_CONTENT_TYPE' not in meta
        assert 'HTTP_CONTENT_LENGTH' not in meta
        assert meta['HTTP_COOKIE'] == 'sid=abc; theme=dark'
        assert meta['QUERY_STRING'] == 'a=1&b=2'

        assert request.rsgi_scope is scope
        assert request.scheme == 'http'
        assert request._get_scheme() == 'http'
        assert dict(request.GET.items()) == {'a': '1', 'b': '2'}
        assert request.COOKIES == {'sid': 'abc', 'theme': 'dark'}
        assert request.body == b'a=1&b=2'
    finally:
        request.close()
        assert stream.closed


def test_request_post_is_lazy_loaded() -> None:
    """Accessing POST first triggers ``_load_post_and_files``."""
    scope = make_scope(method='post', headers=_FORM_HEADERS)
    request, stream = _make_request(scope, b'a=1&b=2')
    try:
        # POST accessed first: triggers ``_load_post_and_files``
        assert request.POST['a'] == '1'
        request.POST = QueryDict('z=9', mutable=True)
        assert request.POST['z'] == '9'
    finally:
        request.close()
    assert stream.closed


def test_request_files_is_lazy_loaded() -> None:
    """Accessing FILES first triggers the same lazy body load."""
    scope = make_scope(method='post', headers=_FORM_HEADERS)
    request, stream = _make_request(scope, b'a=1&b=2')
    try:
        # FILES accessed first: triggers the load on the files side
        assert request.FILES == {}
        assert list(request.FILES.lists()) == []
        assert request.POST['a'] == '1'
    finally:
        request.close()
    assert stream.closed


def test_request_force_script_name() -> None:
    """``FORCE_SCRIPT_NAME`` splits the path into SCRIPT_NAME and PATH_INFO."""
    scope = make_scope(path='/pref/thing')
    with override_settings(FORCE_SCRIPT_NAME='/pref'):
        request, stream = _make_request(scope)
        try:
            assert request.META['SCRIPT_NAME'] == '/pref'
            assert request.META['PATH_INFO'] == '/thing'
            assert request.path_info == '/thing'
        finally:
            request.close()
    assert stream.closed


# -- _build_headers ----------------------------------------------------------


def test_build_headers_includes_set_cookie() -> None:
    """Every header plus one ``set-cookie`` entry per cookie is emitted."""
    response = HttpResponse('body')
    response['X-Trace'] = '42'
    response.set_cookie('sid', 'abc')
    headers = _build_headers(response)
    assert ('X-Trace', '42') in headers
    set_cookies = [v for name, v in headers if name == 'set-cookie']
    assert len(set_cookies) == 1
    assert 'sid=abc' in set_cookies[0]


# -- _file_path --------------------------------------------------------------


def test_file_path_resolves_real_file(tmp_path: Path) -> None:
    """A ``FileResponse`` opened from disk yields its filesystem path."""
    path = tmp_path / 'artifact.bin'
    path.write_bytes(b'disk')
    response = FileResponse(Path(str(path)).open('rb'))  # noqa: SIM115
    try:
        assert _file_path(response) == str(path)
    finally:
        response.close()


def test_file_path_none_for_memory_and_missing(tmp_path: Path) -> None:
    """In-memory files and paths that do not exist yield ``None``."""
    memory = FileResponse(io.BytesIO(b'bytes'))
    try:
        assert _file_path(memory) is None
    finally:
        memory.close()
    missing = FileResponse(io.BytesIO(b'bytes'))
    missing.filename = str(tmp_path / 'nope.bin')
    try:
        assert _file_path(missing) is None
    finally:
        missing.close()


# -- _read_body --------------------------------------------------------------


async def test_read_body_assembles_chunks() -> None:
    """Chunks streamed by the protocol are concatenated into one file."""
    chunks = [b'ab', b'cd']
    protocol = make_protocol(chunks)
    body_file = await _read_body(protocol)
    try:
        assert body_file.read() == b''.join(chunks)
    finally:
        body_file.close()


async def test_read_body_rolls_over_to_disk() -> None:
    """Chunks above the memory limit still arrive complete after spilling."""
    chunks = [b'ab', b'cd']
    with override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1):
        protocol = make_protocol(chunks)
        body_file = await _read_body(protocol)
        try:
            assert body_file.read() == b''.join(chunks)
        finally:
            body_file.close()


# -- _send_response ----------------------------------------------------------


class _FakeStreamingResponse:
    streaming = True
    status_code = 206

    def __init__(
        self,
        chunks: list[str | bytes],
        *,
        is_async: bool,
    ) -> None:
        """Store the chunks and whether iteration is async."""
        self._chunks = chunks
        self.is_async = is_async
        self.cookies = SimpleCookie()

    def items(self) -> list[tuple[str, str]]:
        return [('content-type', 'text/plain')]

    def __iter__(self) -> Iterator[str | bytes]:
        return iter(self._chunks)

    async def __aiter__(self) -> AsyncIterator[str | bytes]:
        for chunk in self._chunks:
            yield chunk


async def test_send_response_buffered() -> None:
    """A plain response is sent via ``response_bytes`` with status and body."""
    protocol = make_protocol()
    await _send_response(HttpResponse('hello'), protocol)
    call = protocol.calls[0]
    assert call[0] == 'response_bytes'
    assert call[1] == 200
    assert call[3] == b'hello'


async def test_send_response_streaming_async() -> None:
    """Async streaming goes via ``response_stream``, chunk types kept."""
    protocol = make_protocol()
    response = _FakeStreamingResponse([b'a', 'b'], is_async=True)
    # the fake is a duck-typed streaming response, not ``HttpResponseBase``:
    await _send_response(response, protocol)  # type: ignore[arg-type]
    assert protocol.calls[0][0] == 'response_stream'
    assert protocol.calls[0][1] == 206
    assert protocol.transport.sent_bytes == [b'a']
    assert protocol.transport.sent_str == ['b']


async def test_send_response_streaming_sync() -> None:
    """A sync streaming response is iterated and sent through the transport."""
    protocol = make_protocol()
    response = _FakeStreamingResponse([b'a', 'b'], is_async=False)
    # the fake is a duck-typed streaming response, not ``HttpResponseBase``:
    await _send_response(response, protocol)  # type: ignore[arg-type]
    assert protocol.calls[0][0] == 'response_stream'
    assert protocol.transport.sent_bytes == [b'a']
    assert protocol.transport.sent_str == ['b']


class _HangingTransport:
    """Transport whose first ``send_bytes`` blocks until cancelled."""

    def __init__(self) -> None:
        """Start with a fresh send-started signal."""
        self.started = asyncio.Event()

    async def send_bytes(self, data: bytes) -> None:
        """Signal the first send, then hang until cancelled."""
        self.started.set()
        await asyncio.Event().wait()


async def _tracked_chunks(closed: list[bool]) -> AsyncIterator[bytes]:
    """Yield one chunk and record ``finally`` execution in ``closed``."""
    try:
        yield b'a'
    finally:
        closed.append(True)


async def _pump_until_cancelled(closed: list[bool]) -> None:
    """Cancel the async pump while its first send hangs mid-stream."""
    transport = _HangingTransport()
    task = asyncio.ensure_future(
        _send_stream(transport, _tracked_chunks(closed), is_async=True),
    )
    await transport.started.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_send_stream_async_closes_generator() -> None:
    """The async pump ``aclose``s the generator: its ``finally`` runs."""
    closed: list[bool] = []
    await _pump_until_cancelled(closed)
    assert closed


async def test_send_response_empty_body() -> None:
    """A buffered response with no body goes via ``response_empty``."""
    protocol = make_protocol()
    await _send_response(HttpResponse(), protocol)
    (call,) = protocol.calls
    assert call[0] == 'response_empty'
    assert call[1] == 200
    assert len(call) == 3
    assert protocol.transport.sent_bytes == []
    assert protocol.transport.sent_str == []


async def test_send_response_file_path(tmp_path: Path) -> None:
    """A ``FileResponse`` backed by a real file goes via ``response_file``."""
    path = tmp_path / 'payload.bin'
    path.write_bytes(b'on-disk')
    protocol = make_protocol()
    handle = Path(str(path)).open('rb')  # noqa: ASYNC230, SIM115
    response = FileResponse(handle)
    try:
        await _send_response(response, protocol)
    finally:
        response.close()
    (call,) = protocol.calls
    assert call[0] == 'response_file'
    assert call[1] == 200
    assert call[3] == str(path)
    assert protocol.transport.sent_bytes == []
    assert protocol.transport.sent_str == []


async def test_send_response_file_falls_back_to_stream() -> None:
    """A ``FileResponse`` over a ``BytesIO`` streams through the transport."""
    protocol = make_protocol()
    response = FileResponse(io.BytesIO(b'in-memory'))
    try:
        await _send_response(response, protocol)
    finally:
        response.close()
    (call,) = protocol.calls
    assert call[0] == 'response_stream'
    assert b''.join(protocol.transport.sent_bytes) == b'in-memory'


# -- RSGIHandler (always driven end-to-end through ``__rsgi__``) -------------


async def test_handler_rejects_non_http_proto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-http scope raises ``ValueError`` and sends no response."""
    protocol = make_protocol()
    body = _spooled()
    _patch_body(monkeypatch, body)
    try:
        with _handler_settings():
            handler = RSGIHandler()
            with pytest.raises(ValueError, match='websocket'):
                await handler.__rsgi__(
                    make_scope(proto='websocket'),
                    protocol,
                )
        assert protocol.calls == []
    finally:
        body.close()


async def test_handle_unicode_decode_error_closes_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An undecodable query string yields 400 and closes the body file."""
    protocol = make_protocol()
    body = _spooled(b'body')
    _patch_body(monkeypatch, body)
    with _handler_settings():
        handler = RSGIHandler()
        await handler.__rsgi__(BoomScope(), protocol)
    assert protocol.calls == [
        ('response_bytes', 400, [], b'400 Bad Request'),
    ]
    assert body.closed


@pytest.mark.parametrize('debug', [True, False])
async def test_handle_server_error(
    *,
    debug: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view error gives 500; the traceback appears only with ``DEBUG``."""
    protocol = make_protocol([b''])
    body = _spooled()
    _patch_body(monkeypatch, body)
    with _handler_settings(DEBUG=debug):
        handler = RSGIHandler()

        async def _raise_value_error(_request: HttpRequest) -> HttpResponse:
            raise ValueError('boom from handler')

        monkeypatch.setattr(handler, 'get_response_async', _raise_value_error)
        await handler.__rsgi__(make_scope(path='/ok/'), protocol)
    (call,) = protocol.calls
    assert call[0] == 'response_bytes'
    assert call[1] == 500
    assert call[3] != b''
    assert (b'ValueError' in call[3]) is debug
    assert body.closed


async def test_handle_file_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``FileResponse`` is streamed out with the file's contents."""
    protocol = make_protocol([b''])
    body = _spooled()
    _patch_body(monkeypatch, body)
    with _handler_settings():
        handler = RSGIHandler()
        await handler.__rsgi__(make_scope(path='/file/'), protocol)
    assert protocol.calls[0][0] == 'response_stream'
    assert b''.join(protocol.transport.sent_bytes) == b'file-body'
    assert body.closed


async def test_handle_async_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An async streaming view is chunked through ``response_stream``."""
    protocol = make_protocol([b''])
    body = _spooled()
    _patch_body(monkeypatch, body)
    with _handler_settings():
        handler = RSGIHandler()
        await handler.__rsgi__(make_scope(path='/stream/'), protocol)
    assert protocol.calls[0][0] == 'response_stream'
    assert protocol.transport.sent_bytes == [b's1', b's2']
    assert body.closed


async def test_rsgi_ok_sends_response_and_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A normal request sends 200 and fires started/finished signals."""
    protocol = make_protocol([b''])
    body = _spooled()
    _patch_body(monkeypatch, body)
    with (
        _handler_settings(),
        _capture_signal(signals.request_finished) as finished,
        _capture_signal(signals.request_started) as started,
    ):
        handler = RSGIHandler()
        await handler.__rsgi__(make_scope(path='/ok/'), protocol)

    (call,) = protocol.calls
    assert call[0] == 'response_bytes'
    assert call[1] == 200
    assert call[3] == b'ok'
    assert body.closed
    assert started == [RSGIHandler]
    # ``request_finished`` also fires from ``HttpResponse.close()``,
    # always with the RSGI handler as the sender.
    assert finished
    assert set(finished) == {RSGIHandler}


async def test_rsgi_disconnect_cancels_without_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client disconnect cancels the view: no response, body still closed."""
    protocol = make_protocol([b''], disconnect='now')
    body = _spooled(b'dangling')
    _patch_body(monkeypatch, body)
    with (
        _handler_settings(),
        _capture_signal(signals.request_finished) as finished,
    ):
        handler = RSGIHandler()
        await handler.__rsgi__(make_scope(path='/ok/'), protocol)

    assert protocol.calls == []
    assert protocol.transport.sent_bytes == []
    assert body.closed
    assert finished == [RSGIHandler]


# -- get_rsgi_application ----------------------------------------------------


def test_get_rsgi_application() -> None:
    """The factory returns an ``RSGIHandler`` instance."""
    with _handler_settings():
        app = get_rsgi_application()
    assert isinstance(app, RSGIHandler)
