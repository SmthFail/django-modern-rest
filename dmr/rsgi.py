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
    HttpResponseBadRequest,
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

#: Size in bytes to chunk response bodies into for multiple messages
#: (64 KiB), exposed on ``RSGIHandler`` as ``chunk_size``:
_CHUNK_SIZE = 65536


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
    try:
        async for chunk in protocol:
            body_file.write(chunk)
        body_file.seek(0)
    except BaseException:
        # the caller only ever owns the file it gets back: on an
        # aborted read nothing else can reach this spool, so release
        # it before the exception or cancellation propagates:
        body_file.close()
        raise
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
            # The case-insensitive comparison is kept as defence: the
            # adapter must not depend on granian normalising header
            # names (granian 2.8.9 was verified to lowercase them).
            lowered = name.lower()
            if lowered == 'content-length':
                self.META['CONTENT_LENGTH'] = joined
            elif lowered == 'content-type':
                self.META['CONTENT_TYPE'] = joined
            else:
                flat = name.upper().replace('-', '_')
                self.META[f'HTTP_{flat}'] = joined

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
    # measured: ~6.6us here against 205-248us for a full ``__rsgi__``
    # request (~0.3%), and a ``sync_to_async`` hop costs more than the
    # call; assumes a local fs -- revisit if files live on network storage.
    candidates = (
        getattr(response, 'filename', ''),
        getattr(getattr(response, 'file_to_stream', None), 'name', None),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and pathlib.Path(candidate).is_file():
            return candidate
    return None


def _drain(chunks: Any) -> list[Any]:
    """Materialize a sync chunk iterator into a plain list.

    Runs under ``sync_to_async(thread_sensitive=False)`` so blocking
    generators never stall the event loop; the named module-level
    function also sidesteps the ``list`` call-arg overloads in mypy.
    """
    return list(chunks)


async def _send_chunk(transport: Any, chunk: Any) -> None:
    """Send one streaming chunk over an RSGI response stream.

    Chunk types are ``bytes`` or ``str`` at runtime, whatever the
    response's own annotation says, and each has its transport call.
    """
    if isinstance(chunk, bytes):
        await transport.send_bytes(chunk)
    else:
        await transport.send_str(str(chunk))


async def _send_stream(
    transport: Any,
    chunks: Any,
    *,
    is_async: bool,
) -> None:
    """Pump streaming response chunks into an RSGI response stream.

    The transport is dropped before returning: granian ends the chunked
    body only once that object is released, and the frame of a finished
    coroutine may outlive this call.
    """
    try:
        if is_async:
            async with contextlib.aclosing(aiter(chunks)) as stream:
                async for chunk in stream:
                    await _send_chunk(transport, chunk)
        else:
            # iterate the sync generator off the event loop, as
            # ``HttpResponseBase.__aiter__`` does; ``thread_sensitive=False``
            # keeps concurrent streams from serializing on one thread:
            drain = sync_to_async(_drain, thread_sensitive=False)
            for chunk in await drain(chunks):
                await _send_chunk(transport, chunk)
    finally:
        # granian finalizes the RSGI response stream when the transport is
        # deallocated: keep this, the last reference must not outlive the
        # call -- a finished coroutine's frame can survive it.
        transport = None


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
        # granian ends the response when the transport is released, so no
        # reference to it may outlive the pump: it is passed straight
        # through, and ``_send_stream`` clears its own slot when done.
        await _send_stream(
            protocol.response_stream(response.status_code, headers),
            # streaming chunks may be ``str`` or ``bytes`` at runtime:
            response,
            is_async=getattr(response, 'is_async', False),
        )
        return
    # only buffered responses reach this branch in practice:
    body = response.content  # type: ignore[attr-defined]
    if not body:
        protocol.response_empty(response.status_code, headers)
        return
    protocol.response_bytes(response.status_code, headers, body)


class _Lifecycle:
    """Tracks whether a response's ``close()`` has been initiated.

    ``close()`` is the sole ``request_finished`` source on the success
    paths (``HttpResponseBase.close``, response.py:333-342); ``closed``
    is set before the close is awaited, so a cancellation landing
    inside it can neither duplicate nor lose the signal that
    ``__rsgi__`` pairs.
    """

    __slots__ = ('closed',)

    def __init__(self) -> None:
        """Start with the response not yet closed."""
        self.closed = False


async def _close_response(
    response: HttpResponseBase,
    lifecycle: _Lifecycle,
) -> None:
    """Run ``response.close()`` off-loop, exactly once per request.

    The shield keeps cleanup running to completion once it has been
    scheduled: the owning task may be cancelled at this await (server
    shutdown, ``__rsgi__``'s own ``process.cancel()``), and such a
    cancellation must detach the close, never skip it. The signal is
    then owned by the close, so ``__rsgi__`` must pair none.

    A streaming response may have closed itself while its chunks were
    being pumped (``dmr.streaming.stream.StreamingResponse`` does it in
    the generator's ``finally``), and Django's ``close()`` is not
    idempotent: it sends ``request_finished`` every time it is called,
    so a second call would pair a second signal with this request.
    """
    lifecycle.closed = True
    if response.closed:
        # already closed by the stream: its ``close()`` sent the signal:
        return
    with contextlib.suppress(asyncio.CancelledError):
        # the close runs on its own shielded task, so it survives a
        # cancellation delivered at this very await point:
        await asyncio.shield(
            sync_to_async(response.close, thread_sensitive=False)(),
        )


class RSGIHandler(BaseHandler):
    """Handler for RSGI protocol (granian)."""

    request_class = RSGIRequest
    # Size to chunk response bodies into for multiple response messages.
    chunk_size = _CHUNK_SIZE

    def __init__(self) -> None:
        """Load the middleware stack in async mode."""
        super().__init__()
        self.load_middleware(is_async=True)

    async def _reject(
        self,
        protocol: Any,
        lifecycle: _Lifecycle,
    ) -> None:
        """Send and close Django's 400 for an undecodable request.

        Mirrors the ``create_request`` failure path of
        ``django.core.handlers.asgi`` (asgi.py:182-186): the error
        response's ``close()`` sends the paired ``request_finished``
        with ``sender=None``, since ``_handler_class`` stays unset
        (response.py:134,342).
        """
        error_response = HttpResponseBadRequest()
        await _send_response(error_response, protocol)
        await _close_response(error_response, lifecycle)

    async def _handle(
        self,
        scope: Any,
        body_file: Any,
        protocol: Any,
        lifecycle: _Lifecycle,
    ) -> None:
        """Produce, send and close the response for one request.

        Closing is owned here for every response this frame creates:
        a cancellation arriving inside ``_send_response`` must still
        close it, or a ``FileResponse`` would leak its file descriptor
        and the cookies and resource closers would never run.
        """
        try:
            request = self.request_class(scope, body_file)
        except UnicodeDecodeError:
            logger.warning(
                'Bad Request (UnicodeDecodeError)',
                exc_info=True,
                extra={'status_code': 400},
            )
            await self._reject(protocol, lifecycle)
            return
        response: HttpResponseBase | None = None
        try:
            async with ThreadSensitiveContext():
                response = await self._produce_response(request, scope)
            if isinstance(response, FileResponse):
                response.block_size = self.chunk_size
            await _send_response(response, protocol)
        finally:
            if response is not None:
                await _close_response(response, lifecycle)

    async def _produce_response(
        self,
        request: Any,
        scope: Any,
    ) -> HttpResponseBase:
        """Run middleware, mapping any error to a 500 response."""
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
        # set by Django's handlers to unwind middleware, missing in
        # stubs; private Django attribute by design:
        response._handler_class = self.__class__  # type: ignore[attr-defined]  # noqa: SLF001
        return response

    async def _await_with_watchdog(
        self,
        process: asyncio.Future[None],
        watcher: asyncio.Future[None],
    ) -> None:
        """Await ``process`` until ``watcher`` completes, then cancel it."""
        await asyncio.wait(
            {process, watcher},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if process.done():
            await process
            return
        process.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await process

    async def __rsgi__(self, scope: Any, protocol: Any) -> None:  # noqa: PLW3201
        """Handle one RSGI connection, cancelling on client disconnect."""
        if scope.proto != 'http':
            reason = 'DMR in RSGI mode can only handle RSGI/HTTP connections,'
            raise ValueError(f'{reason} not {scope.proto}.')

        set_script_prefix(settings.FORCE_SCRIPT_NAME or '')
        # RSGI has no disconnect messages on the body stream:
        # A client abort looks like a short body and fails later validation
        body_file = await _read_body(protocol)
        # sent after reading the body and before the request exists, as
        # ``ASGIHandler.handle`` does -- and before any cancellable task
        # is created, so exactly one started fires per request:
        await signals.request_started.asend(sender=self.__class__, scope=scope)
        lifecycle = _Lifecycle()
        process = asyncio.ensure_future(
            self._handle(scope, body_file, protocol, lifecycle),
        )
        # granian returns a future (``PyFutureAwaitable``), not a
        # coroutine, so ``create_task`` would raise here:
        watcher = asyncio.ensure_future(protocol.client_disconnect())
        try:
            await self._await_with_watchdog(process, watcher)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                # a failed watcher has nothing to tell the server that
                # is not already in the disconnect it reports; here it
                # would only replace the process exception in flight:
                await watcher
            # ``asyncio.wait`` does not cancel children: this frame may have
            # been cancelled externally while ``_handle`` runs on, and a
            # no-op when the task already finished:
            process.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                # the exception (if any) was already surfaced by
                # ``_await_with_watchdog`` when ``process`` completed first,
                # so re-raising it here would only replace it:
                await process
            # the body is closed only once ``_handle`` is finished, so a
            # response closing in its ``finally`` cannot read from an
            # already-closed file, and cleanup cannot be lost to a late
            # cancellation:
            body_file.close()
            # pair ``request_finished`` in this (never cancelled by the
            # watcher) frame only when ``_handle`` never closed a
            # response: cancellation before one existed, or external
            # cancellation of this frame; a closed response already
            # sent the signal from ``HttpResponseBase.close()``:
            if not lifecycle.closed:
                await signals.request_finished.asend(sender=self.__class__)


def get_rsgi_application() -> RSGIHandler:
    """Set up Django and return the RSGI handler as the application."""
    django.setup(set_prefix=False)
    return RSGIHandler()
