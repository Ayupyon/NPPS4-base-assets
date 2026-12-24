"""Thread-local HTTP/1.1 connections for preview requests."""
from __future__ import annotations

import base64
import http.client
import ipaddress
import re
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, TypeVar

Result = TypeVar('Result')
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 10
MAX_REDIRECT_BODY = 64 * 1024
class IncompleteResponse(ValueError):
    """The peer closed or failed to complete an HTTP response."""


_RETRYABLE_ERRORS = (
    http.client.BadStatusLine,
    http.client.IncompleteRead,
    http.client.CannotSendRequest,
    http.client.ResponseNotReady,
    IncompleteResponse,
    ConnectionError,
    TimeoutError,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)


class _Redirect:
    __slots__ = ('status', 'headers')

    def __init__(self, status: int, headers):
        self.status = status
        self.headers = headers


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Proxy:
    scheme: str
    host: str
    port: int
    authorization: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Target:
    scheme: str
    host: str
    port: int
    authority: str
    path: str
    absolute_url: str


def parse_target(url: str) -> Target:
    """Separate the origin and the HTTP request target."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None:
        raise ValueError(f'Invalid HTTP URL: {url!r}')
    explicit_port = parsed.port
    if explicit_port == 0:
        raise ValueError(f'Invalid HTTP port in {url!r}')
    port = explicit_port if explicit_port is not None else (443 if parsed.scheme == 'https' else 80)
    host = parsed.hostname
    authority = f'[{host}]' if ':' in host else host
    if explicit_port is not None:
        authority += f':{port}'
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    absolute_url = urllib.parse.urlunsplit((parsed.scheme, authority, parsed.path or '/', parsed.query, ''))
    return Target(parsed.scheme, host, port, authority, path, absolute_url)


def _ipv6_proxy_bypass(host: str, port: int, no_proxy: str | None) -> bool:
    if not no_proxy:
        return False
    if no_proxy.strip() == '*':
        return True
    try:
        target_ip = ipaddress.IPv6Address(host)
    except ValueError:
        return False
    for raw_entry in no_proxy.split(','):
        entry = raw_entry.strip()
        if not entry:
            continue
        if entry == '*':
            return True
        if entry.startswith('['):
            match = re.fullmatch(r'\[([^\]]+)\](?::(\d+))?', entry)
            if match is None:
                continue
            addr, entry_port = match.groups()
            if entry_port is not None and int(entry_port) != port:
                continue
            try:
                if target_ip == ipaddress.IPv6Address(addr):
                    return True
            except ValueError:
                continue
        elif '/' in entry:
            try:
                if target_ip in ipaddress.IPv6Network(entry, strict=False):
                    return True
            except ValueError:
                continue
        else:
            try:
                if target_ip == ipaddress.IPv6Address(entry):
                    return True
            except ValueError:
                continue
    return False


def select_proxy(target: Target) -> tuple[Proxy | None, bool]:
    """Resolve environment proxies and flag schemes that require urllib."""
    proxies = urllib.request.getproxies()
    value = proxies.get(target.scheme)
    if not value or urllib.request.proxy_bypass(target.authority) or (
        ':' in target.host and _ipv6_proxy_bypass(target.host, target.port, proxies.get('no'))
    ):
        return None, False
    try:
        parsed = urllib.parse.urlsplit(value if '://' in value else f'http://{value}')
        if not parsed.hostname or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            return None, True
        scheme = parsed.scheme.lower()
        if scheme not in ('http', 'https') or (scheme == 'https' and target.scheme == 'https'):
            return None, True
        authorization = None
        if parsed.username is not None:
            username = urllib.parse.unquote(parsed.username)
            password = urllib.parse.unquote(parsed.password or '')
            token = base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')
            authorization = f'Basic {token}'
        port = parsed.port
        if port == 0:
            return None, True
        return Proxy(scheme, parsed.hostname, port if port is not None else (443 if scheme == 'https' else 80), authorization), False
    except ValueError:
        return None, True


def http_error(url: str, status: int, reason: str, headers) -> urllib.error.HTTPError:
    error = urllib.error.HTTPError(url, status, reason, headers, None)
    error.close()
    return error


def _apply_redirect(
    current_url: str,
    target: Target,
    status: int,
    headers,
    method: str,
    data: bytes | None,
    request_headers: dict[str, str],
    redirects: int,
) -> tuple[str, str, bytes | None, dict[str, str], int]:
    location = (headers.get('Location') or '').strip()
    if not location:
        raise http_error(current_url, status, 'Redirect missing Location', headers)
    if redirects >= MAX_REDIRECTS:
        raise http_error(current_url, status, 'Too many redirects', headers)
    next_url = urllib.parse.urljoin(current_url, location.replace(' ', '%20'))
    next_target = parse_target(next_url)
    if (target.scheme, target.host, target.port) != (next_target.scheme, next_target.host, next_target.port):
        request_headers = {
            name: value
            for name, value in request_headers.items()
            if name.lower() not in ('authorization', 'cookie', 'host')
        }
    if (status in (301, 302) and method == 'POST') or (status == 303 and method != 'HEAD'):
        method, data = 'GET', None
        request_headers = {
            name: value
            for name, value in request_headers.items()
            if name.lower() not in ('content-type', 'content-length', 'transfer-encoding')
        }
    return next_url, method, data, request_headers, redirects + 1


class HTTPPool:
    """Own connections per thread and close all of them at the end of a job."""

    def __init__(self):
        self._local = threading.local()
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._connections: set[http.client.HTTPConnection] = set()
        self._active = 0
        self._closing = False
        self._closed = False

    def _new_connection(self, target: Target, proxy: Proxy | None, timeout: float) -> http.client.HTTPConnection:
        if proxy is None:
            connection_type = http.client.HTTPSConnection if target.scheme == 'https' else http.client.HTTPConnection
            return connection_type(target.host, target.port, timeout=timeout)
        if target.scheme == 'https':
            connection = http.client.HTTPSConnection(proxy.host, proxy.port, timeout=timeout)
            tunnel_host = f'[{target.host}]' if ':' in target.host else target.host
            headers = {'Host': f'{tunnel_host}:{target.port}'}
            if proxy.authorization:
                headers['Proxy-Authorization'] = proxy.authorization
            connection.set_tunnel(target.host, target.port, headers=headers)
            return connection
        connection_type = http.client.HTTPSConnection if proxy.scheme == 'https' else http.client.HTTPConnection
        return connection_type(proxy.host, proxy.port, timeout=timeout)

    def _connection(self, target: Target, proxy: Proxy | None, timeout: float):
        key = (target.scheme, target.host, target.port, proxy)
        if not hasattr(self._local, 'connections'):
            self._local.connections = {}
        with self._lock:
            if self._closed:
                raise RuntimeError('HTTP connection pool is closed')
            connection = self._local.connections.get(key)
            if connection is None:
                connection = self._new_connection(target, proxy, timeout)
                self._local.connections[key] = connection
                self._connections.add(connection)
        connection.timeout = timeout
        if connection.sock is not None:
            try:
                connection.sock.settimeout(timeout)
            except OSError:
                self._discard(key, connection)
                return self._connection(target, proxy, timeout)
        return key, connection

    def _discard(self, key, connection: http.client.HTTPConnection) -> None:
        connections = getattr(self._local, 'connections', {})
        if connections.get(key) is connection:
            del connections[key]
        with self._lock:
            self._connections.discard(connection)
        connection.close()

    def close(self) -> None:
        """Close connections created by every worker thread."""
        if getattr(self._local, 'active', 0):
            raise RuntimeError('Cannot close an HTTP pool during an active request')
        with self._idle:
            while self._closing and not self._closed:
                self._idle.wait()
            if self._closed:
                return
            self._closing = True
            try:
                while self._active:
                    self._idle.wait()
            except BaseException:
                self._closing = False
                self._idle.notify_all()
                raise
            self._closed = True
            connections = list(self._connections)
            self._connections.clear()
            self._idle.notify_all()
        self._local.connections = {}
        first_error: Exception | None = None
        for connection in connections:
            try:
                connection.close()
            except Exception as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def _fallback(self, url: str, method: str, data: bytes | None, headers: dict[str, str],
                  timeout: float, consume: Callable[..., Result]) -> Result | _Redirect:
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(_NoRedirectHandler())
        for attempt in range(2):
            try:
                with opener.open(request, timeout=timeout) as response:
                    status = getattr(response, 'status', 200)
                    if status in REDIRECT_STATUSES:
                        return _Redirect(status, response.headers)
                    return consume(response)
            except urllib.error.HTTPError as error:
                if error.code in REDIRECT_STATUSES:
                    status = error.code
                    response_headers = error.headers
                    error.close()
                    return _Redirect(status, response_headers)
                error.close()
                raise
            except urllib.error.URLError as error:
                reason = error.reason
                if isinstance(reason, ssl.SSLCertVerificationError) or not isinstance(reason, _RETRYABLE_ERRORS):
                    raise
                if attempt:
                    if isinstance(reason, http.client.IncompleteRead):
                        raise IncompleteResponse('Incomplete HTTP response') from error
                    raise
            except _RETRYABLE_ERRORS as error:
                if attempt:
                    if isinstance(error, http.client.IncompleteRead):
                        raise IncompleteResponse('Incomplete HTTP response') from error
                    raise
        raise AssertionError('unreachable')

    def request(self, url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None,
                timeout: float = 30, consume: Callable[..., Result] | None = None):
        """Follow bounded redirects and consume each response before reuse."""
        with self._idle:
            if self._closing or self._closed:
                raise RuntimeError('HTTP connection pool is closed')
            self._active += 1
            self._local.active = getattr(self._local, 'active', 0) + 1
        try:
            return self._request(url, data=data, headers=headers, timeout=timeout, consume=consume)
        finally:
            with self._idle:
                self._active -= 1
                self._local.active -= 1
                if not self._active:
                    self._idle.notify_all()

    def _request(self, url: str, *, data: bytes | None, headers: dict[str, str] | None,
                 timeout: float, consume: Callable[..., Result] | None):
        reader = consume if consume is not None else lambda response: response.read()
        request_headers = {name: value for name, value in (headers or {}).items() if name.lower() != 'proxy-authorization'}
        method = 'POST' if data is not None else 'GET'
        current_url = url
        redirects = 0
        while True:
            target = parse_target(current_url)
            proxy, fallback = select_proxy(target)
            if fallback:
                outcome = self._fallback(current_url, method, data, request_headers, timeout, reader)
                if isinstance(outcome, _Redirect):
                    current_url, method, data, request_headers, redirects = _apply_redirect(
                        current_url, target, outcome.status, outcome.headers, method, data, request_headers, redirects
                    )
                    continue
                return outcome
            destination = target.absolute_url if proxy and target.scheme == 'http' else target.path
            outgoing = dict(request_headers)
            if not any(name.lower() == 'host' for name in outgoing):
                outgoing['Host'] = target.authority
            if proxy and target.scheme == 'http' and proxy.authorization:
                outgoing['Proxy-Authorization'] = proxy.authorization
            for attempt in range(2):
                key, connection = self._connection(target, proxy, timeout)
                response = None
                try:
                    connection.request(method, destination, body=data, headers=outgoing)
                    response = connection.getresponse()
                    status = response.status
                    if status in REDIRECT_STATUSES:
                        location = (response.headers.get('Location') or '').strip()
                        if not location:
                            raise http_error(current_url, status, 'Redirect missing Location', response.headers)
                        if redirects >= MAX_REDIRECTS:
                            raise http_error(current_url, status, 'Too many redirects', response.headers)
                        response.read(MAX_REDIRECT_BODY + 1)
                        if response.will_close or not response.isclosed():
                            self._discard(key, connection)
                        current_url, method, data, request_headers, redirects = _apply_redirect(
                            current_url, target, status, response.headers, method, data, request_headers, redirects
                        )
                        break
                    if status >= 300:
                        raise http_error(current_url, status, response.reason, response.headers)
                    result = reader(response)
                    if response.length not in (None, 0) or (not response.will_close and not response.isclosed()):
                        raise IncompleteResponse('HTTP response body was not fully consumed')
                    if response.will_close:
                        self._discard(key, connection)
                    return result
                except _RETRYABLE_ERRORS as error:
                    self._discard(key, connection)
                    if attempt:
                        if isinstance(error, http.client.IncompleteRead):
                            raise IncompleteResponse('Incomplete HTTP response') from error
                        raise
                except BaseException:
                    self._discard(key, connection)
                    raise
                finally:
                    if response is not None:
                        response.close()
