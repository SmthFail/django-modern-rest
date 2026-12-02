from typing import Any
import io
import django
from django.conf import settings
from django.core.handlers.base import BaseHandler
from django.http import (
    HttpRequest,
    QueryDict
)
from django.utils.datastructures import MultiValueDict
from django.utils.functional import cached_property

def _split_host_port(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(':')
    if not host:
        return value, 0
    return host, int(port)



class RSGIRequest(HttpRequest):
    def __init__(self, scope: Any, body: bytes) -> None:
        self.method = scope.method.upper()
        self.path = scope.path
        self.script_name = settings.FORCE_SCRIPT_NAME or ''
        self.path_info = scope.path.removeprefix(self.script_name)
        self.GET = QueryDict(scope.query_string)
        self._read_started = False
        self._post_parse_error = False
        self.resolver_match = None


        server_name, server_port = _split_host_port(scope.server)
        client_name, client_port = _split_host_port(scope.client)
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
        for name in scope.headers.keys():
            if '_' in name:
                continue
            joined = ','.join(scope.headers.get_all(name))
            if name == 'content-length':
                self.META['CONTENT_LENGTH'] = joined
            elif name == 'content-type':
                self.META['CONTENT_TYPE'] = joined
            else:
                self.META['HTTP_' + name.upper().replace('-', '_')] = joined

        self._set_content_type_params(self.META)
        # `HttpRequest.body` skips this check when `_body` is preset.
        self._check_data_too_big(len(body))
        self._body = body
        self._stream = io.BytesIO(body)

    def _get_scheme(self):
        return self.scope.scheme

    @cached_property
    def GET(self) -> QueryDict:  # noqa: N802
        """Parsed query string."""
        return QueryDict(self.META['QUERY_STRING'])

    @cached_property
    def COOKIES(self) -> dict[str, str]:  # noqa: N802
        """Cookies parsed from the raw header."""
        return parse_cookie(self.META.get('HTTP_COOKIE', ''))

    def _get_post(self) -> QueryDict:
        if not hasattr(self, '_post'):
            self._load_post_and_files()
        return self._post

    def _set_post(self, post: QueryDict) -> None:
        self._post = post

    def _get_files(self) -> MultiValueDict:
        if not hasattr(self, '_files'):
            self._load_post_and_files()
        return self._files

    POST: QueryDict = property(_get_post, _set_post)  # noqa: N815
    FILES: MultiValueDict = property(_get_files)  # noqa: N815

    def _get_scheme(self) -> str:
        return self.scope.scheme

    def close(self) -> None:
        super().close()
        self._stream.close()




class RSGIHandler(BaseHandler):

    request_class = RSGIRequest

    def __init__(self):
        super().__init__()
        self.load_middleware(is_async=True)


    async def __rsgi__(self, scope: Any, protocol: Any) -> None:
        if scope.proto != "http":
            raise ValueError(
                "DMR in RSGI mode can only handle RSGI/HTTP connections, not %s." % scope.proto
            )

        body = await protocol()
        request = self.request_class(scope, body)
        response = await self.get_response_async(request)
        protocol.response_bytes(
            response.status_code,
            [(name, str(value)) for name, value in response.items()],
            response.content,
        )


def get_rsgi_application() -> RSGIHandler:
    django.setup(set_prefix=False)
    return RSGIHandler()

