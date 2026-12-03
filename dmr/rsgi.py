import asyncio
import contextlib
import logging
import pathlib
import tempfile
import traceback
from typing import Any

import django
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.conf import settings
from django.core import signals
from django.core.handlers.base import BaseHandler
from django.http import (
    FileResponse,
    HttpRequest,
    HttpResponseBase,
    HttpResponseServerError,
    QueryDict,
    parse_cookie,
)
from django.urls import set_script_prefix
from django.utils.datastructures import MultiValueDict
from django.utils.functional import cached_property
from typing_extensions import override

logger = logging.getLogger('django.request')


def _split_host_port(value: str) -> tuple[str, int]:
    # RSGI handle {address}:{port}
    host, _, port = value.rpartition(':')
    if not host:
        return value, 0
    return host, int(port)


async def _read_body(protocol: Any) -> tempfile.SpooledTemporaryFile[bytes]:
    """Read the whole request body into a spooled temporary file.

    The caller owns the returned file and must close it.
    Waiting for a chunk is bounded by the server: there is no
    application level timeout here.
    """
    # closed by ``RSGIRequest.close()`` or the handler, not here:
    body_file = tempfile.SpooledTemporaryFile(  # noqa: SIM115
        max_size=settings.FILE_UPLOAD_MAX_MEMORY_SIZE,
        mode='w+b',
    )
    async for chunk in protocol:
        body_file.write(chunk)
    body_file.seek(0)
    return body_file


class RSGIRequest(HttpRequest):
    """Decode an RSGI scope into a request and wrap its body handling.

    Mirrors ``django.core.handlers.asgi.ASGIRequest``: ``GET``, ``POST``,
    ``FILES`` and ``COOKIES`` are lazy accessors, so ``super().__init__()``
    must not be called.
    """

    # populated lazily by ``HttpRequest._load_post_and_files()``:
    _files: MultiValueDict[Any, Any]

    def __init__(self, scope: Any, body_file: Any) -> None:
        """Build the request from an RSGI scope and its spooled body file."""
        self.method = scope.method.upper()
        self.path = scope.path
        self.script_name = settings.FORCE_SCRIPT_NAME or ''
        self.path_info = scope.path.removeprefix(self.script_name)
        self._read_started = False
        self._post_parse_error = False
        self.resolver_match = None

        server_name, server_port = _split_host_port(scope.server)
        client_name, client_port = _split_host_port(scope.client)

        #: Raw granian RSGI scope: attribute access only, not a mapping.
        #: This is the RSGI counterpart of ``WSGIRequest.environ``.
        self.rsgi_scope = scope

        self.META: dict[str, Any] = {
            'REQUEST_METHOD': self.method,
            'QUERY_STRING': scope.query_string,
            'SCRIPT_NAME': self.script_name,
            'PATH_INFO': self.path_info,
            'SERVER_NAME': server_name,
            'SERVER_PORT': str(server_port),
            'REMOTE_ADDR': client_name,
            'REMOTE_HOST': client_name,
            'REMOTE_PORT': str(client_port),
            'wsgi.multithread': True,
            'wsgi.multiprocess': True,
        }
        # ``granian Headers`` is not a ``dict``, ``keys()`` is the API:
        for name in scope.headers.keys():  # noqa: SIM118
            # Prevent spoofing via ambiguity between underscores and
            # hyphens; same rule as django's ASGIRequest (asgi.py:90-92).
            # Such headers are invisible to the application.
            if '_' in name:
                continue
            joined = ','.join(scope.headers.get_all(name))
            if name == 'content-length':
                self.META['CONTENT_LENGTH'] = joined
            elif name == 'content-type':
                self.META['CONTENT_TYPE'] = joined
            else:
                self.META['HTTP_' + name.upper().replace('-', '_')] = joined

        # missing in stubs, hence ignore:
        self._set_content_type_params(self.META)  # type: ignore[attr-defined]
        self._stream = body_file

    def _get_scheme(self) -> str:
        scheme: str = self.rsgi_scope.scheme
        return scheme

    @cached_property
    @override
    def GET(self) -> QueryDict:  # type: ignore[override]
        """Parsed query string."""
        return QueryDict(self.META['QUERY_STRING'])

    @cached_property
    @override
    def COOKIES(self) -> dict[str, str]:  # type: ignore[override]
        """Cookies parsed from the raw header."""
        return parse_cookie(self.META.get('HTTP_COOKIE', ''))

    def _get_post(self) -> QueryDict:
        if not hasattr(self, '_post'):
            self._load_post_and_files()
        return self._post

    def _set_post(self, post: QueryDict) -> None:
        self._post = post

    def _get_files(self) -> MultiValueDict[Any, Any]:
        if not hasattr(self, '_files'):
            self._load_post_and_files()
        return self._files

    POST: QueryDict = property(_get_post, _set_post)  # type: ignore[assignment]
    FILES: MultiValueDict[Any, Any] = property(  # type: ignore[assignment]
        _get_files,
    )

    @override
    def close(self) -> None:
        """Close the request and its underlying body stream."""
        super().close()
        self._stream.close()


def _build_headers(response: HttpResponseBase) -> list[tuple[str, str]]:
    """Flatten response headers and cookies into RSGI header pairs."""
    headers = [
        # values may hold non-str at runtime, like in the WSGI handler:
        (name, str(value))  # pyrefly: ignore[unnecessary-type-conversion]
        for name, value in response.items()
    ]
    headers.extend(
        ('set-cookie', value.OutputString())
        for value in response.cookies.values()
    )
    return headers


def _file_path(response: HttpResponseBase) -> str | None:
    """Return a real filesystem path behind a ``FileResponse``, if any."""
    candidates = (
        getattr(response, 'filename', ''),
        getattr(getattr(response, 'file_to_stream', None), 'name', None),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and pathlib.Path(candidate).is_file():
            return candidate
    return None


async def _send_stream(
    transport: Any,
    chunks: Any,
    *,
    is_async: bool,
) -> None:
    """Pump streaming response chunks into an RSGI response stream."""
    if is_async:
        async with contextlib.aclosing(aiter(chunks)) as stream:
            async for chunk in stream:
                if isinstance(chunk, bytes):
                    await transport.send_bytes(chunk)
                else:
                    await transport.send_str(str(chunk))
    else:
        for chunk in chunks:
            if isinstance(chunk, bytes):
                await transport.send_bytes(chunk)
            else:
                await transport.send_str(str(chunk))


async def _send_response(response: HttpResponseBase, protocol: Any) -> None:
    """Send a buffered or streaming response over the RSGI protocol."""
    headers = _build_headers(response)
    if response.streaming:
        path = (
            _file_path(response) if isinstance(response, FileResponse) else None
        )
        if path is not None:
            # RSGI delegates header correctness to the application;
            # ``FileResponse`` has already set them.
            protocol.response_file(response.status_code, headers, path)
            return
        transport = protocol.response_stream(response.status_code, headers)
        # streaming chunks are typed ``str`` in stubs, may be bytes:
        chunks: Any = response
        await _send_stream(
            transport,
            chunks,
            is_async=getattr(response, 'is_async', False),
        )
        return
    # only buffered responses reach this branch in practice:
    body = response.content  # type: ignore[attr-defined]
    if not body:
        protocol.response_empty(response.status_code, headers)
        return
    protocol.response_bytes(response.status_code, headers, body)


class RSGIHandler(BaseHandler):
    """Handler for RSGI protocol (granian)."""

    request_class = RSGIRequest
    # Size to chunk response bodies into for multiple response messages.
    chunk_size = 2**16

    def __init__(self) -> None:
        """Load the middleware stack in async mode."""
        super().__init__()
        self.load_middleware(is_async=True)

    async def _handle(self, scope: Any, body_file: Any, protocol: Any) -> None:
        try:
            request = self.request_class(scope, body_file)
        except UnicodeDecodeError:
            logger.warning(
                'Bad Request (UnicodeDecodeError)',
                exc_info=True,
                extra={'status_code': 400},
            )
            protocol.response_bytes(400, [], b'400 Bad Request')
            return

        await signals.request_started.asend(sender=self.__class__, scope=scope)
        async with ThreadSensitiveContext():
            try:
                response = await self.get_response_async(request)
            except Exception:
                logger.exception('Internal Server Error: %s', scope.path)
                response = HttpResponseServerError(
                    traceback.format_exc()
                    if settings.DEBUG
                    else 'Internal Server Error',
                    content_type='text/plain',
                )
        # Cancellation at ``get_response_async`` raises ``CancelledError``,
        # which ``except Exception`` does not catch: it escapes the block
        # above, so ``response`` is always set here.
        try:
            # set by Django's handlers to unwind middleware, missing in stubs;
            # private Django attribute by design:
            response._handler_class = self.__class__  # type: ignore[attr-defined]  # noqa: SLF001
            if isinstance(response, FileResponse):
                response.block_size = self.chunk_size
            await _send_response(response, protocol)
        finally:
            await sync_to_async(response.close, thread_sensitive=False)()

    async def __rsgi__(self, scope: Any, protocol: Any) -> None:  # noqa: PLW3201
        """Handle one RSGI connection, cancelling on client disconnect."""
        if scope.proto != 'http':
            reason = 'DMR in RSGI mode can only handle RSGI/HTTP connections,'
            raise ValueError(f'{reason} not {scope.proto}.')

        set_script_prefix(settings.FORCE_SCRIPT_NAME or '')
        # RSGI has no disconnect messages on the body stream:
        # A client abort looks like a short body and fails later validation
        body_file = await _read_body(protocol)
        process = asyncio.ensure_future(
            self._handle(scope, body_file, protocol),
        )
        # granian returns a future (``PyFutureAwaitable``), not a
        # coroutine, so ``create_task`` would raise here:
        watcher = asyncio.ensure_future(protocol.client_disconnect())
        try:
            await asyncio.wait(
                {process, watcher},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if process.done():
                await process
            else:
                process.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await process
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            await signals.request_finished.asend(sender=self.__class__)
            body_file.close()


def get_rsgi_application() -> RSGIHandler:
    """Set up Django and return the RSGI handler as the application."""
    django.setup(set_prefix=False)
    return RSGIHandler()
