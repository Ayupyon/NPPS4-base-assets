import base64
import hashlib
import http.client
import io
import json
import os
import socket
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from PIL import Image

from scripts.previews import extract_official as extractor, http_pool, range_zip, unit_compositor

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / 'build'
BUILD.mkdir(exist_ok=True)


def png(color=(23, 45, 67, 255), size=(8, 8)):
    stream = io.BytesIO()
    Image.new('RGBA', size, color).save(stream, format='PNG')
    return stream.getvalue()


class LocalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), LocalHTTPHandler)
        self.accepted = 0
        self.requests = []
        self.lock = threading.Lock()
        self.stale_closed = threading.Event()
        self.slow_started = threading.Event()
        self.slow_release = threading.Event()
        self.truncated = False
        self.range_truncated = False
        self.cross_origin_url = None
        self.data = b'abcdefghijklmnopqrstuvwxyz'

    def get_request(self):
        connection, address = super().get_request()
        with self.lock:
            self.accepted += 1
        return connection, address

    @property
    def url(self):
        return f'http://127.0.0.1:{self.server_address[1]}'


class LocalHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            pass

    def do_GET(self):
        self.respond()

    def do_POST(self):
        self.respond()

    def respond(self):
        length = int(self.headers.get('Content-Length', '0'))
        body = self.rfile.read(length) if length else b''
        with self.server.lock:
            self.server.requests.append((self.command, self.path, dict(self.headers), body))
        if self.path.startswith('/redirect/') or self.path == '/loop':
            status = 302 if self.path == '/loop' else int(self.path.rsplit('/', 1)[1])
            self.send_body(status, b'redirect', {'Location': '/loop' if self.path == '/loop' else '/final'})
            return
        if self.path == '/range-redirect':
            self.send_body(302, b'', {'Location': '/range'})
            return
        if self.path == '/blank-redirect':
            self.send_body(302, b'', {'Location': '   '})
            return
        if self.path == '/cross-origin':
            target = self.server.cross_origin_url or f'http://localhost:{self.server.server_address[1]}/final'
            self.send_body(302, b'', {'Location': target})
            return
        if self.path == '/slow':
            self.server.slow_started.set()
            self.server.slow_release.wait(timeout=5)
        if self.path in ('/range', '/truncated-range'):
            value = self.headers.get('Range', '')
            start, end = value.removeprefix('bytes=').split('-', 1)
            first = int(start) if start else max(0, len(self.server.data) - int(end))
            last = int(end) if start else len(self.server.data) - 1
            data = self.server.data[first:last + 1]
            with self.server.lock:
                truncate = self.path == '/truncated-range' and not self.server.range_truncated
                if truncate:
                    self.server.range_truncated = True
            if truncate:
                self.send_response(206)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Content-Range', f'bytes {first}-{last}/{len(self.server.data)}')
                self.end_headers()
                self.wfile.write(data[:2])
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.send_body(206, data, {'Content-Range': f'bytes {first}-{last}/{len(self.server.data)}'})
            return
        if self.path == '/truncated':
            with self.server.lock:
                truncate = not self.server.truncated
                self.server.truncated = True
            if truncate:
                self.send_response(200)
                self.send_header('Content-Length', '10')
                self.end_headers()
                self.wfile.write(b'short')
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
        if self.path == '/close':
            self.send_body(200, b'ok', {'Connection': 'close'})
            self.close_connection = True
            return
        if self.path == '/stale':
            self.send_body(200, b'ok')
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            self.server.stale_closed.set()
            return
        self.send_body(200, b'ok')

    def send_body(self, status, data, headers=None):
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()


@contextmanager
def local_http_server():
    server = LocalHTTPServer()
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class ExtractorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=BUILD)
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_downloader_and_range_reads_reuse_one_tcp_connection(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            with extractor.Downloader(server.url, self.root) as downloader:
                self.assertEqual(downloader.request(server.url + '/first'), b'ok')
                self.assertEqual(downloader.request(server.url + '/second'), b'ok')
                self.assertEqual(range_zip.read_range(server.url + '/range', 2, 5, pool=downloader.pool), (b'cdefg', 26))
                connections = list(downloader.pool._connections)
                self.assertEqual(server.accepted, 1)
                self.assertEqual(len(connections), 1)
                self.assertIsNotNone(connections[0].sock)
            self.assertTrue(all(connection.sock is None for connection in connections))
            with self.assertRaisesRegex(RuntimeError, 'closed'):
                downloader.request(server.url + '/after-close')

    def test_reconnects_when_server_closes_idle_or_explicitly_closes(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            with extractor.Downloader(server.url, self.root) as downloader:
                self.assertEqual(downloader.request(server.url + '/stale'), b'ok')
                self.assertTrue(server.stale_closed.wait(timeout=5))
                self.assertEqual(downloader.request(server.url + '/after-stale'), b'ok')
                self.assertEqual(server.accepted, 2)
                self.assertEqual(downloader.request(server.url + '/close'), b'ok')
                self.assertEqual(downloader.request(server.url + '/after-close'), b'ok')
                self.assertEqual(server.accepted, 3)

    def test_incomplete_response_is_retried_on_a_fresh_socket(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            with extractor.Downloader(server.url, self.root) as downloader:
                self.assertEqual(downloader.request(server.url + '/truncated'), b'ok')
                self.assertEqual(server.accepted, 2)
                self.assertEqual([request[1] for request in server.requests], ['/truncated', '/truncated'])

    def test_incomplete_range_is_retried_and_redirect_preserves_range(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            with extractor.Downloader(server.url, self.root) as downloader:
                self.assertEqual(range_zip.read_range(server.url + '/truncated-range', 0, 5, pool=downloader.pool), (b'abcde', 26))
                self.assertEqual(server.accepted, 2)
                self.assertEqual(range_zip.read_range(server.url + '/range-redirect', 5, 3, pool=downloader.pool), (b'fgh', 26))
                self.assertEqual(server.requests[-1][2]['Range'], 'bytes=5-7')
                self.assertEqual(server.accepted, 2)

    def test_range_rejects_full_body_and_reopens_connection(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            with extractor.Downloader(server.url, self.root) as downloader:
                with self.assertRaisesRegex(ValueError, 'did not honor'):
                    range_zip.read_range(server.url + '/not-a-range', 0, 2, pool=downloader.pool)
                self.assertEqual(range_zip.read_range(server.url + '/range', 0, 2, pool=downloader.pool), (b'ab', 26))
                self.assertEqual(server.accepted, 2)

    def test_range_zip_standalone_reader_reuses_tcp_connection(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as archive:
            archive.writestr('external/assets/image/fixture.png', b'fixture data')
        range_zip.close_connections()
        try:
            with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
                server.data = stream.getvalue()
                members = range_zip.scan_zip(server.url + '/range')
                self.assertEqual(range_zip.extract_member(members['assets/image/fixture.png']), b'fixture data')
                self.assertEqual(server.accepted, 1)
                self.assertEqual(len(server.requests), 4)
                self.assertTrue(all(request[2].get('Accept-Encoding') == 'identity' for request in server.requests))
        finally:
            range_zip.close_connections()

    def test_thread_local_connections_are_closed_across_workers(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            barrier = threading.Barrier(4)
            with extractor.Downloader(server.url, self.root) as downloader:
                def read(_):
                    first = downloader.request(server.url + '/worker')
                    barrier.wait(timeout=5)
                    return first, downloader.request(server.url + '/worker')
                with ThreadPoolExecutor(max_workers=4) as executor:
                    results = list(executor.map(read, range(4)))
                self.assertEqual(results, [(b'ok', b'ok')] * 4)
                connections = list(downloader.pool._connections)
                self.assertEqual(server.accepted, 4)
                self.assertEqual(len(connections), 4)
            self.assertTrue(all(connection.sock is None for connection in connections))

    def test_close_waits_for_active_requests_to_finish(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            downloader = extractor.Downloader(server.url, self.root)
            close_started = threading.Event()
            def close():
                close_started.set()
                downloader.close()
            try:
                with ThreadPoolExecutor(max_workers=2) as executor:
                    request = executor.submit(downloader.request, server.url + '/slow')
                    self.assertTrue(server.slow_started.wait(timeout=5))
                    closing_pool = executor.submit(close)
                    self.assertTrue(close_started.wait(timeout=5))
                    deadline = time.monotonic() + 5
                    with downloader.pool._idle:
                        while not downloader.pool._closing and time.monotonic() < deadline:
                            downloader.pool._idle.wait(timeout=0.01)
                        self.assertTrue(downloader.pool._closing)
                    self.assertFalse(closing_pool.done())
                    with self.assertRaisesRegex(RuntimeError, 'closed'):
                        downloader.request(server.url + '/while-closing')
                    server.slow_release.set()
                    self.assertEqual(request.result(timeout=5), b'ok')
                    closing_pool.result(timeout=5)
                with self.assertRaisesRegex(RuntimeError, 'closed'):
                    downloader.request(server.url + '/after-close')
            finally:
                server.slow_release.set()
                downloader.close()

    def test_close_interruption_recovers_and_concurrent_close_isolates_errors(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            pool = http_pool.HTTPPool()
            try:
                with ThreadPoolExecutor(max_workers=3) as executor:
                    active = executor.submit(pool.request, server.url + '/slow')
                    self.assertTrue(server.slow_started.wait(timeout=5))
                    original_wait = pool._idle.wait
                    interrupted = threading.Event()
                    def interrupt_once(timeout=None):
                        if not interrupted.is_set():
                            interrupted.set()
                            raise KeyboardInterrupt('interrupted')
                        return original_wait(timeout)
                    with patch.object(pool._idle, 'wait', side_effect=interrupt_once):
                        with self.assertRaises(KeyboardInterrupt):
                            pool.close()
                    self.assertFalse(pool._closing)
                    self.assertFalse(pool._closed)
                    self.assertEqual(pool.request(server.url + '/after-interrupt'), b'ok')
                    first_close = executor.submit(pool.close)
                    second_close = executor.submit(pool.close)
                    deadline = time.monotonic() + 5
                    with pool._idle:
                        while not pool._closing and time.monotonic() < deadline:
                            pool._idle.wait(timeout=0.01)
                        self.assertTrue(pool._closing)
                    server.slow_release.set()
                    self.assertEqual(active.result(timeout=5), b'ok')
                    first_close.result(timeout=5)
                    second_close.result(timeout=5)
                with self.assertRaisesRegex(RuntimeError, 'closed'):
                    pool.request(server.url + '/after-close')
            finally:
                server.slow_release.set()
                pool.close()

        error_pool = http_pool.HTTPPool()
        broken = Mock()
        broken.close.side_effect = OSError('socket close failed')
        healthy = Mock()
        error_pool._connections = {broken, healthy}
        with self.assertRaisesRegex(OSError, 'socket close failed'):
            error_pool.close()
        broken.close.assert_called_once()
        healthy.close.assert_called_once()
        self.assertTrue(error_pool._closed)

    def test_redirect_methods_are_preserved_or_changed_as_required(self):
        with local_http_server() as server, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            with extractor.Downloader(server.url, self.root) as downloader:
                for status in (301, 302, 303, 307, 308):
                    with self.subTest(status=status):
                        start = len(server.requests)
                        self.assertEqual(downloader.request(server.url + f'/redirect/{status}', {'a': 1}), b'ok')
                        first, second = server.requests[start:]
                        self.assertEqual(first[0], 'POST')
                        self.assertEqual(second[0], 'POST' if status in (307, 308) else 'GET')
                        self.assertEqual(second[3], b'{"a": 1}' if status in (307, 308) else b'')
                self.assertEqual(server.accepted, 1)
                with self.assertRaisesRegex(urllib.error.HTTPError, 'Too many redirects'):
                    downloader.pool.request(server.url + '/loop')
                with self.assertRaisesRegex(urllib.error.HTTPError, 'Redirect missing Location'):
                    downloader.pool.request(server.url + '/blank-redirect')

    def test_stale_tls_errors_retry_once_but_cert_errors_do_not(self):
        class Response:
            status = 200
            reason = 'OK'
            headers = {}
            length = 0
            will_close = False
            def isclosed(self): return True
            def read(self): return b'tls-ok'
            def close(self): pass
        for error in (ssl.SSLEOFError('eof'), ssl.SSLZeroReturnError('closed')):
            with self.subTest(error=type(error).__name__):
                first = Mock(sock=None, timeout=30)
                first.request.side_effect = error
                second = Mock(sock=None, timeout=30)
                second.getresponse.return_value = Response()
                with (patch.object(http_pool.urllib.request, 'getproxies', return_value={}),
                      http_pool.HTTPPool() as pool,
                      patch.object(pool, '_new_connection', side_effect=[first, second])):
                    self.assertEqual(pool.request('https://origin.invalid/path'), b'tls-ok')
                first.close.assert_called_once()
                second.request.assert_called_once()
        cert_connection = Mock(sock=None, timeout=30)
        cert_connection.request.side_effect = ssl.SSLCertVerificationError('bad cert')
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={}),
              http_pool.HTTPPool() as pool,
              patch.object(pool, '_new_connection', return_value=cert_connection) as new_connection):
            with self.assertRaises(ssl.SSLCertVerificationError):
                pool.request('https://origin.invalid/path')
        new_connection.assert_called_once()

    def test_cross_origin_redirect_does_not_forward_credentials(self):
        with local_http_server() as origin, local_http_server() as other, patch.object(http_pool.urllib.request, 'getproxies', return_value={}):
            origin.cross_origin_url = other.url + '/final'
            with http_pool.HTTPPool() as pool:
                self.assertEqual(pool.request(origin.url + '/cross-origin', headers={'Authorization': 'secret', 'Cookie': 'secret'}), b'ok')
            self.assertEqual(origin.requests[0][2]['Authorization'], 'secret')
            self.assertNotIn('Authorization', other.requests[0][2])
            self.assertNotIn('Cookie', other.requests[0][2])

    def test_http_proxy_authentication_and_bypass(self):
        with local_http_server() as server:
            proxy = f'http://user%40name:pass%3Aword@127.0.0.1:{server.server_address[1]}'
            with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': proxy}),
                  patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False) as bypass):
                with extractor.Downloader(server.url, self.root) as downloader:
                    for _ in range(2):
                        self.assertEqual(downloader.request('http://origin.invalid:8080/path?q=1'), b'ok')
                    self.assertEqual(server.accepted, 1)
                    self.assertEqual(server.requests[0][1], 'http://origin.invalid:8080/path?q=1')
                    self.assertEqual(server.requests[0][2]['Host'], 'origin.invalid:8080')
                    token = base64.b64encode(b'user@name:pass:word').decode('ascii')
                    self.assertEqual(server.requests[0][2]['Proxy-Authorization'], 'Basic ' + token)
                    bypass.return_value = True
                    self.assertEqual(downloader.request(server.url + '/direct'), b'ok')
                    self.assertNotIn('Proxy-Authorization', server.requests[-1][2])
                    self.assertEqual(server.accepted, 2)

    def test_environment_no_proxy_bypasses_http_proxy(self):
        with local_http_server() as proxy, local_http_server() as target:
            with patch.dict(os.environ, {'HTTP_PROXY': proxy.url, 'NO_PROXY': '127.0.0.1'}, clear=True):
                with extractor.Downloader(target.url, self.root) as downloader:
                    self.assertEqual(downloader.request(target.url + '/direct'), b'ok')
            self.assertEqual(proxy.accepted, 0)
            self.assertEqual(target.accepted, 1)

    def test_bare_ipv6_no_proxy_bypasses_bracketed_authority(self):
        target = http_pool.parse_target('http://[::1]:8080/path')
        with (patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:3128', 'NO_PROXY': '::1'}, clear=True),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False) as bypass):
            self.assertEqual(http_pool.select_proxy(target), (None, False))
            bypass.assert_called_once_with('[::1]:8080')
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:3128', 'NO_PROXY': '0:0:0:0:0:0:0:1'}, clear=True):
            self.assertEqual(http_pool.select_proxy(target), (None, False))
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:3128', 'NO_PROXY': '::1/128'}, clear=True):
            self.assertEqual(http_pool.select_proxy(target), (None, False))
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:3128', 'NO_PROXY': '[::1]:9999'}, clear=True):
            proxy, fallback = http_pool.select_proxy(target)
            self.assertFalse(fallback)
            self.assertIsNotNone(proxy)

    def test_https_proxy_uses_authenticated_connect_tunnel(self):
        target = http_pool.parse_target('https://origin.invalid:8443/path')
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'https': 'http://user:pass@proxy.invalid:3128'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.http.client, 'HTTPSConnection') as connection_type):
            proxy, fallback = http_pool.select_proxy(target)
            self.assertFalse(fallback)
            with http_pool.HTTPPool() as pool:
                connection = pool._new_connection(target, proxy, 20)
                connection_type.assert_called_once_with('proxy.invalid', 3128, timeout=20)
                connection.set_tunnel.assert_called_once_with('origin.invalid', 8443, headers={
                    'Host': 'origin.invalid:8443', 'Proxy-Authorization': 'Basic dXNlcjpwYXNz'})

    def test_unsupported_proxy_uses_urllib_fallback(self):
        class Response:
            status = 200
            headers = http.client.HTTPMessage()
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return b'fallback'
        opener = Mock()
        opener.open.return_value = Response()
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.urllib.request, 'build_opener', return_value=opener) as build_opener):
            with extractor.Downloader('http://fixture.invalid', self.root) as downloader:
                self.assertEqual(downloader.request('http://fixture.invalid/path'), b'fallback')
            self.assertIsInstance(build_opener.call_args.args[0], http_pool._NoRedirectHandler)
            self.assertEqual(opener.open.call_args.args[0].full_url, 'http://fixture.invalid/path')
            self.assertEqual(opener.open.call_args.kwargs['timeout'], 30)

    def test_fallback_enforces_redirects_and_error_handling(self):
        class Response:
            status = 200
            headers = http.client.HTTPMessage()
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return b'ok'

        def redirect_error(url, code, location):
            headers = http.client.HTTPMessage()
            headers['Location'] = location
            error = urllib.error.HTTPError(url, code, 'redirect', headers, None)
            return error

        opener = Mock()
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                opener.open.reset_mock()
                opener.open.side_effect = [
                    redirect_error('http://origin.invalid/start', status, 'http://other.invalid/end'),
                    Response(),
                ]
                with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
                      patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
                      patch.object(http_pool.urllib.request, 'build_opener', return_value=opener),
                      http_pool.HTTPPool() as pool):
                    result = pool.request(
                        'http://origin.invalid/start',
                        data=b'payload',
                        headers={'Authorization': 'secret', 'Cookie': 'sid=1', 'Content-Type': 'text/plain'},
                    )
                self.assertEqual(result, b'ok')
                second_req = opener.open.call_args_list[1].args[0]
                self.assertEqual(second_req.full_url, 'http://other.invalid/end')
                self.assertEqual(second_req.get_method(), 'POST' if status in (307, 308) else 'GET')
                self.assertEqual(second_req.data, b'payload' if status in (307, 308) else None)
                self.assertNotIn('Authorization', second_req.headers)
                self.assertNotIn('Cookie', second_req.headers)

        opener.open.reset_mock()
        opener.open.side_effect = redirect_error('http://origin.invalid/start', 302, 'file:///etc/passwd')
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.urllib.request, 'build_opener', return_value=opener),
              http_pool.HTTPPool() as pool):
            with self.assertRaisesRegex(ValueError, 'Invalid HTTP URL'):
                pool.request('http://origin.invalid/start')

        opener.open.reset_mock()
        opener.open.side_effect = [redirect_error('http://origin.invalid/loop', 302, '/loop') for _ in range(http_pool.MAX_REDIRECTS + 1)]
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.urllib.request, 'build_opener', return_value=opener),
              http_pool.HTTPPool() as pool):
            with self.assertRaisesRegex(urllib.error.HTTPError, 'Too many redirects'):
                pool.request('http://origin.invalid/loop')

        opener.open.reset_mock()
        opener.open.side_effect = http.client.IncompleteRead(b'part', 10)
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.urllib.request, 'build_opener', return_value=opener),
              http_pool.HTTPPool() as pool):
            with self.assertRaises(http_pool.IncompleteResponse):
                pool.request('http://origin.invalid/short')
        self.assertEqual(opener.open.call_count, 2)

        opener.open.reset_mock()
        opener.open.side_effect = urllib.error.URLError(ssl.SSLCertVerificationError('bad cert'))
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.urllib.request, 'build_opener', return_value=opener),
              http_pool.HTTPPool() as pool):
            with self.assertRaises(urllib.error.URLError):
                pool.request('http://origin.invalid/cert')
        self.assertEqual(opener.open.call_count, 1)

        opener.open.reset_mock()
        opener.open.side_effect = [urllib.error.URLError(ConnectionResetError('reset')), Response()]
        with (patch.object(http_pool.urllib.request, 'getproxies', return_value={'http': 'socks5://proxy.invalid:1080'}),
              patch.object(http_pool.urllib.request, 'proxy_bypass', return_value=False),
              patch.object(http_pool.urllib.request, 'build_opener', return_value=opener),
              http_pool.HTTPPool() as pool):
            self.assertEqual(pool.request('http://origin.invalid/reset'), b'ok')
        self.assertEqual(opener.open.call_count, 2)

    def test_downloader_does_not_retry_cert_or_non_transient_4xx(self):
        with extractor.Downloader('https://origin.invalid', self.root) as downloader:
            with patch.object(downloader.pool, 'request', side_effect=ssl.SSLCertVerificationError('bad cert')) as req:
                with self.assertRaises(ssl.SSLCertVerificationError):
                    downloader.request('https://origin.invalid/cert')
                self.assertEqual(req.call_count, 1)
            not_found = http_pool.http_error('https://origin.invalid/missing', 404, 'Not Found', http.client.HTTPMessage())
            with patch.object(downloader.pool, 'request', side_effect=not_found) as req:
                with self.assertRaises(urllib.error.HTTPError):
                    downloader.request('https://origin.invalid/missing')
                self.assertEqual(req.call_count, 1)
            rate_limited = http_pool.http_error('https://origin.invalid/limit', 429, 'Too Many Requests', http.client.HTTPMessage())
            with (patch.object(downloader.pool, 'request', side_effect=[rate_limited, b'ok']) as req,
                  patch.object(extractor.time, 'sleep')):
                self.assertEqual(downloader.request('https://origin.invalid/limit'), b'ok')
                self.assertEqual(req.call_count, 2)

    def test_range_rejects_multiple_or_mixed_content_encoding_headers(self):
        for header_values, should_pass in (
            ([], True),
            (['identity'], True),
            (['identity', 'identity'], True),
            (['identity', 'gzip'], False),
            (['identity, gzip'], False),
            (['gzip, identity'], False),
            ([''], False),
        ):
            with self.subTest(encodings=header_values):
                headers = http.client.HTTPMessage()
                headers['Content-Range'] = 'bytes 0-1/26'
                for value in header_values:
                    headers.add_header('Content-Encoding', value)
                response = SimpleNamespace(status=206, headers=headers, read=lambda n: b'ab')
                pool = Mock()
                pool.request.side_effect = lambda url, **kwargs: kwargs['consume'](response)
                if should_pass:
                    self.assertEqual(range_zip.read_range('http://origin.invalid/r', 0, 2, pool=pool), (b'ab', 26))
                else:
                    with self.assertRaisesRegex(ValueError, 'did not honor'):
                        range_zip.read_range('http://origin.invalid/r', 0, 2, pool=pool)

    def test_http_exception_falls_back_in_sources_and_fails_cleanly_in_main(self):
        virtual = 'assets/image/test.png'
        class Downloader:
            base_url = 'https://fixture.invalid'
            def raw(self, name, url, metadata): raise http.client.BadStatusLine('bad')
            def archive_file(self, member): return png((0, 255, 0, 255))
        member = range_zip.Member('https://fixture.invalid/a.zip', virtual, 0, 1, 1, 0, 0)
        source = extractor.ImageSources(Downloader(), {virtual: {}}, {virtual: [member]}, None)
        self.assertEqual(source.image(virtual).getpixel((0, 0)), (0, 255, 0, 255))

        ref_virtual = 'assets/image/ref.texb'
        class RefDownloader:
            base_url = 'https://fixture.invalid'
            def raw(self, name, url, metadata):
                if name == ref_virtual:
                    return b'raw'
                raise http.client.BadStatusLine('bad ref')
        ref_source = extractor.ImageSources(RefDownloader(), {ref_virtual: {}, 'assets/image/other.png': {}}, {}, None)
        with (patch.object(extractor.klab_images, 'decrypt', side_effect=lambda name, data: data),
              patch.object(extractor.klab_images, 'decode_members', side_effect=lambda name, data, refs: (list(refs('assets/image/other.png')), SimpleNamespace(width=1, height=1, pixels=b'\x00\x00\x00\xff'))[1])):
            self.assertEqual(ref_source.image(ref_virtual).size, (1, 1))

        with (patch.object(extractor, 'extract', side_effect=http.client.HTTPException('wire error')),
              patch.object(extractor.sys, 'argv', ['extract_official.py', '--unit-db', 'u', '--item-db', 'i', '--live-db', 'l', '--out-dir', 'o', '--audio-index-out', 'a']),
              patch('builtins.print') as output):
            self.assertEqual(extractor.main(), 1)
            self.assertIn('wire error', output.call_args.args[0])

        class FailingSources:
            def image(self, path): raise http.client.HTTPException('boom')
        with self.assertRaisesRegex(ValueError, 'boom'):
            extractor.acquire_images(FailingSources(), self.root, {'assets/image/a.png'}, 1)

    def test_extraction_closes_downloader_when_metadata_fails(self):
        downloader = SimpleNamespace(base_url='https://fixture.invalid', metadata=Mock(side_effect=ValueError('bad metadata')), close=Mock())
        args = SimpleNamespace(workers=1, dlapi_url=downloader.base_url, cache_dir=self.root/'cache', out_dir=self.root/'out')
        with patch.object(extractor, 'Downloader', return_value=downloader):
            with self.assertRaisesRegex(ValueError, 'bad metadata'):
                extractor.extract(args)
        downloader.close.assert_called_once_with()

    def test_protected_unit_3989_and_missing_key(self):
        key, iv = b'a' * 16, b'b' * 16
        payload = {'unit_id': 3989, 'normal_card_id': 9983, 'name': 'unit'}
        ciphertext = iv + AES.new(key, AES.MODE_CBC, iv=iv).encrypt(pad(json.dumps(payload).encode(), 16))
        row = {'unit_id': 3989, '_encryption_release_id': 1873, 'release_tag': base64.b64encode(ciphertext).decode()}
        self.assertEqual(extractor.decrypt_row(row, {'1873': base64.b64encode(key).decode()})['normal_card_id'], 9983)
        with self.assertRaisesRegex(ValueError, 'Missing release key 1873'):
            extractor.decrypt_row(row, {})
        with self.assertRaisesRegex(ValueError, 'Invalid encrypted'):
            extractor.decrypt_row({**row, 'release_tag': 'bad'}, {'1873': base64.b64encode(key).decode()})

    def test_card_database_deserializes_in_memory(self):
        db = sqlite3.connect(':memory:')
        db.execute('create table card_m (card_id integer)')
        db.execute('insert into card_m values (9983)')
        data = db.serialize()
        with closing(extractor.card_database(data)) as copy:
            self.assertEqual(copy.execute('select card_id from card_m').fetchone()[0], 9983)
        db.close()

    def test_verified_raw_cache_resumes_and_refetches_corruption(self):
        client = extractor.Downloader('https://fixture.invalid', self.root)
        data = b'raw texture'
        info = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'md5': hashlib.md5(data).hexdigest()}
        with patch.object(client, 'request', return_value=data) as request:
            self.assertEqual(client.raw('asset', 'https://fixture.invalid/x', info), data)
            self.assertEqual(client.raw('asset', 'https://fixture.invalid/x', info), data)
            self.assertEqual(request.call_count, 1)
            next((client.cache / 'raw').rglob('*/*')).write_bytes(b'corrupt')
            self.assertEqual(client.raw('asset', 'https://fixture.invalid/x', info), data)
            self.assertEqual(request.call_count, 2)
        with patch.object(client, 'request', return_value=b'bad'):
            with self.assertRaisesRegex(ValueError, 'checksum'):
                client.raw('other', 'https://fixture.invalid/x', info)

    def test_sources_prioritize_microdl_then_archive_then_local(self):
        virtual = 'assets/image/test.png'
        archive = self.root / 'common.zip'
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('external/' + virtual, png((0, 0, 255, 255)))
        class Downloader:
            base_url = 'https://fixture.invalid'
            def raw(self, name, url, metadata): return metadata['payload']
            def archive_file(self, member): return png((0, 255, 0, 255))
        member = range_zip.Member('https://fixture.invalid/a.zip', virtual, 0, 1, 1, 0, 0)
        info = {virtual: {'payload': png((255, 0, 0, 255))}}
        source = extractor.ImageSources(Downloader(), info, {virtual: [member]}, archive)
        self.assertEqual(source.image(virtual).getpixel((0, 0)), (255, 0, 0, 255))
        source.microdl[virtual]['payload'] = b'corrupt'
        self.assertEqual(source.image(virtual).getpixel((0, 0)), (0, 255, 0, 255))
        source.archives.clear()
        self.assertEqual(source.image(virtual).getpixel((0, 0)), (0, 0, 255, 255))
        with self.assertRaisesRegex(ValueError, 'not found'):
            source.image('assets/image/missing.png')
        source.close()

    def test_common_archive_reads_are_serialized_across_workers(self):
        archive = self.root / 'common.zip'
        with zipfile.ZipFile(archive, 'w') as bundle:
            bundle.writestr('assets/image/test.png', png())
        source = extractor.ImageSources(SimpleNamespace(base_url='https://fixture.invalid'), {}, {}, archive)
        original = source.bundle.read
        state = {'active': 0, 'maximum': 0}
        state_lock = threading.Lock()
        barrier = threading.Barrier(8)

        def monitored(name):
            with state_lock:
                state['active'] += 1
                state['maximum'] = max(state['maximum'], state['active'])
            try:
                time.sleep(0.005)
                return original(name)
            finally:
                with state_lock:
                    state['active'] -= 1

        def read(_):
            barrier.wait(timeout=5)
            return source.image('assets/image/test.png').getpixel((0, 0))

        try:
            with patch.object(source.bundle, 'read', side_effect=monitored):
                with ThreadPoolExecutor(max_workers=8) as executor:
                    pixels = list(executor.map(read, range(8)))
            self.assertEqual(state['maximum'], 1)
            self.assertEqual(pixels, [(23, 45, 67, 255)] * 8)
        finally:
            source.close()

    def test_package_urls_include_batch_one_in_priority_order(self):
        downloader = extractor.Downloader('https://fixture.invalid', self.root)
        def api(endpoint, payload):
            if endpoint.endswith('/update'):
                return [{'version': '59.3', 'url': '/old.zip'}, {'version': '59.4', 'url': '/new.zip'}]
            self.assertEqual(endpoint, 'api/v1/batch')
            if payload['package_type'] == 0:
                return [{'url': '/zero.zip'}, {'url': '/new.zip'}]
            self.assertEqual(payload['package_type'], 1)
            return [{'url': '/one.zip'}, {'url': 'http://fixture.invalid/zero.zip'}]
        with patch.object(downloader, 'api', side_effect=api) as request:
            self.assertEqual(downloader.package_urls(), [
                'https://fixture.invalid/new.zip', 'https://fixture.invalid/old.zip',
                'https://fixture.invalid/zero.zip', 'https://fixture.invalid/one.zip'])
        self.assertEqual([call.args[1].get('package_type') for call in request.call_args_list], [None, 0, 1])

    def test_batch_one_audio_is_indexed_without_changing_package_priority(self):
        tracks = [f'assets/sound/music/fixture_{number:03}.mp3' for number in range(400)]
        shared, batch_one = tracks[0], tracks[237]
        def api(endpoint, payload):
            if endpoint.endswith('/update'):
                return [{'version': '59.4', 'url': '/update.zip'}]
            return [{'url': f"/batch{payload['package_type']}.zip"}]
        def archive_members(url):
            if url.endswith('/update.zip'):
                time.sleep(0.02)
                paths = tracks[:100]
            elif url.endswith('/batch0.zip'):
                paths = tracks[100:237]
            else:
                paths = [shared, *tracks[237:]]
            return {path: range_zip.Member(url, path, 0, 10, 10, 0, 1) for path in paths}
        class Sources:
            def __init__(self, *args): pass
            def image(self, path): return Image.new('RGBA', (8, 8))
            def close(self): pass
        image = 'assets/image/item.png'
        args = SimpleNamespace(workers=3, dlapi_url='https://fixture.invalid', cache_dir=self.root/'cache',
            out_dir=self.root/'raw', unit_db=self.root/'unit', item_db=self.root/'item', live_db=self.root/'live',
            common_assets=None, relationships=self.root/'relationships.json', audio_index_out=self.root/'audio.json')
        args.relationships.write_text('{"duos": []}')
        with (patch.object(extractor.Downloader, 'api', side_effect=api),
              patch.object(extractor.Downloader, 'metadata', side_effect=lambda name, url: b'{}' if name.endswith('.json') else b'card'),
              patch.object(extractor.Downloader, 'archive_members', side_effect=archive_members),
              patch.object(extractor, 'ImageSources', Sources),
              patch.object(extractor, 'load_inputs', return_value=({}, {}, {}, [], {image}, {image})),
              patch.object(extractor, 'render_outputs', return_value={})):
            extractor.extract(args)
        entries = json.loads(args.audio_index_out.read_bytes())['entries']
        self.assertEqual(len(entries), 400)
        self.assertEqual(entries[shared]['url'], 'https://fixture.invalid/update.zip')
        self.assertEqual(entries[batch_one]['url'], 'https://fixture.invalid/batch1.zip')

    def test_large_extraction_reports_package_and_download_progress(self):
        class Downloader:
            def __init__(self, base_url, cache): self.base_url = base_url
            def close(self): pass
            def metadata(self, name, url): return b'{}' if name.endswith('.json') else b'card'
            def package_urls(self): return ['https://fixture.invalid/one.zip', 'https://fixture.invalid/two.zip']
            def archive_members(self, url): return {}
        class Sources:
            def __init__(self, *args): pass
            def image(self, path): return Image.new('RGBA', (4, 4))
            def close(self): pass
        targets = {f'assets/image/{number}.png' for number in range(500)}
        args = SimpleNamespace(workers=4, dlapi_url='https://fixture.invalid', cache_dir=self.root/'cache',
            out_dir=self.root/'raw', unit_db=self.root/'unit', item_db=self.root/'item', live_db=self.root/'live',
            common_assets=None, relationships=self.root/'relationships.json', audio_index_out=self.root/'audio.json')
        args.relationships.write_text('{"duos": []}')
        with (patch.object(extractor, 'Downloader', Downloader), patch.object(extractor, 'ImageSources', Sources),
              patch.object(extractor, 'load_inputs', return_value=({}, {}, {}, [], targets, targets)),
              patch.object(extractor, 'render_outputs', return_value={}), patch('builtins.print') as output):
            extractor.extract(args)
        self.assertEqual([call.args[0] for call in output.call_args_list],
            ['Scanning packages: 0/2', 'Scanning packages: 2/2', 'Acquiring images: 0/500', 'Acquiring images: 500/500'])
        self.assertTrue(all(call.kwargs == {'flush': True} for call in output.call_args_list))

    def test_large_unit_rendering_reports_progress(self):
        template = {'rank_min': 1, 'unit_type_id': 1, 'normal_card_id': 1, 'rank_max_card_id': 1}
        units = {number: {**template, 'unit_id': number} for number in range(1, 501)}
        with (patch.object(unit_compositor, 'render_card', return_value=Image.new('RGBA', (1, 1))),
              patch.object(unit_compositor, 'unit_virtual_paths', return_value={}),
              patch.object(unit_compositor, 'frame_preview_paths', return_value={}),
              patch.object(extractor, 'save_png'), patch('builtins.print') as output):
            extractor.render_outputs(self.root, units, {1: {}}, {1: {'name_image_asset': 'name'}}, [], {})
        self.assertEqual([call.args[0] for call in output.call_args_list],
                         ['Rendering units: 0/500', 'Rendering units: 500/500'])
        self.assertTrue(all(call.kwargs == {'flush': True} for call in output.call_args_list))

    def test_range_zip_reads_directory_member_and_crc(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr('external/assets/image/test.png', b'fixture payload')
        blob = data.getvalue()
        def read_range(url, start, size):
            first = max(0, len(blob) - size) if start < 0 else start
            return blob[first:first + size], len(blob)
        with patch.object(range_zip, 'read_range', side_effect=read_range):
            members = range_zip.scan_zip('https://fixture.invalid/archive.zip')
            member = members['assets/image/test.png']
            self.assertEqual(range_zip.extract_member(member), b'fixture payload')
            with self.assertRaises(zipfile.BadZipFile):
                range_zip.extract_member(range_zip.Member(**{**member.__dict__, 'crc32': 0}))

    def test_music_members_are_index_only(self):
        member = range_zip.Member('https://fixture.invalid/archive.zip', 'assets/sound/music/song.mp3', 0, 1, 1, 0, 0)
        with self.assertRaisesRegex(ValueError, 'not a preview image'):
            range_zip.extract_member(member)

    def test_load_inputs_includes_english_item_and_song_images(self):
        unit = {'unit_id': 1, 'unit_type_id': 1, 'normal_card_id': 1, 'rank_max_card_id': 1,
                'normal_icon_asset': 'assets/image/icon.png', 'rank_max_icon_asset': 'assets/image/max.png',
                'rarity': 1, 'attribute_id': 1, 'rank_min': 1, 'disable_rank_up': 1}
        tables = {'unit_m': [unit], 'unit_type_m': [{'unit_type_id': 1, 'name_image_asset': 'assets/image/name.png'}],
                  'unit_navi_asset_m': [], 'multi_unit_asset_m': [],
                  'card_m': [{'card_id': 1, 'flash_asset': 'assets/image/card.png'}],
                  'kg_item_m': [{'image_asset_en': 'en/assets/image/item.png'}],
                  'recovery_item_m': [{'small_asset_en': 'en/assets/image/recovery.png'}],
                  'live_track_m': [{'title_asset_en': 'en/assets/image/title.png'}],
                  'live_setting_m': [{'live_icon_asset_en': 'en/assets/image/cover.png'}]}
        class Database:
            def close(self):
                pass
        with (patch.object(extractor.common, 'open_read_only', side_effect=lambda _: Database()),
              patch.object(extractor, 'card_database', return_value=Database()),
              patch.object(extractor, 'rows', side_effect=lambda db, table, info: tables[table])):
            _, _, _, _, images, published = extractor.load_inputs(self.root/'u', self.root/'i', self.root/'l', b'card', {})
        self.assertTrue({'en/assets/image/item.png', 'en/assets/image/recovery.png',
                         'en/assets/image/title.png', 'en/assets/image/cover.png'} <= images)
        self.assertTrue({'en/assets/image/item.png', 'en/assets/image/recovery.png',
                         'en/assets/image/title.png', 'en/assets/image/cover.png'} <= published)

    def test_commented_and_malformed_zip_directory_reads(self):
        for comment in (b'', b'comment containing PK\x05\x06 marker', b'x' * 65535):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as archive:
                archive.writestr('test.png', b'data')
                archive.comment = comment
            blob = stream.getvalue()
            requests = []
            def read_range(url, start, size):
                requests.append((start, size))
                first = max(0, len(blob) - size) if start < 0 else start
                return blob[first:first + size], len(blob)
            with self.subTest(comment_size=len(comment)), patch.object(range_zip, 'read_range', side_effect=read_range):
                self.assertIn('test.png', range_zip.scan_zip('https://fixture.invalid/archive.zip'))
                self.assertEqual(requests[0], (-1, range_zip.EOCD.size))
                if comment:
                    self.assertEqual(requests[1], (-1, min(len(blob), 65557)))
                else:
                    self.assertNotIn((-1, min(len(blob), 65557)), requests[1:])
                damaged = bytearray(blob)
                offset = len(blob) - len(comment) - range_zip.EOCD.size
                damaged[offset + 20:offset + 22] = (len(comment) - 1 if comment else 1).to_bytes(2, 'little')
                blob = bytes(damaged)
                with self.assertRaises(zipfile.BadZipFile):
                    range_zip.scan_zip('https://fixture.invalid/archive.zip')
                damaged[offset + 20:offset + 22] = len(comment).to_bytes(2, 'little')
                damaged[offset + 16:offset + 20] = (0).to_bytes(4, 'little')
                blob = bytes(damaged)
                with self.assertRaises(zipfile.BadZipFile):
                    range_zip.scan_zip('https://fixture.invalid/archive.zip')

    def test_corrupt_metadata_cache_is_replaced(self):
        client = extractor.Downloader('https://fixture.invalid', self.root)
        path = client.cache / 'release_info.json'
        path.write_bytes(b'not json')
        with patch.object(client, 'request', return_value=b'{"1873":"key"}') as request:
            self.assertEqual(json.loads(client.metadata('release_info.json', 'https://fixture.invalid/info')), {'1873': 'key'})
            self.assertEqual(json.loads(path.read_bytes()), {'1873': 'key'})
            request.assert_called_once()

    def test_missing_assets_fail_closed_with_all_paths(self):
        class Downloader:
            def __init__(self, base_url, cache): self.base_url = base_url
            def close(self): pass
            def metadata(self, name, url): return b'{}' if name.endswith('.json') else b'card'
            def package_urls(self): return []
            def archive_members(self, url): return {}
        class Sources:
            def __init__(self, *args): pass
            def image(self, path): raise ValueError('not found')
            def close(self): pass
        output = self.root / 'out'
        args = SimpleNamespace(workers=2, dlapi_url='https://fixture.invalid', cache_dir=self.root/'cache', out_dir=output,
                               unit_db=self.root/'unit', item_db=self.root/'item', live_db=self.root/'live',
                               common_assets=None, relationships=self.root/'relationships.json', audio_index_out=self.root/'audio.json')
        with patch.object(extractor, 'Downloader', Downloader), patch.object(extractor, 'ImageSources', Sources), patch.object(extractor, 'load_inputs', return_value=({}, {}, {}, [], {'missing/a.png', 'missing/b.png'}, set())):
            with self.assertRaises(ValueError) as caught:
                extractor.extract(args)
        self.assertIn('missing/a.png', str(caught.exception))
        self.assertIn('missing/b.png', str(caught.exception))
        self.assertFalse((output / 'index.json').exists())
        self.assertFalse(args.audio_index_out.exists())

    def test_missing_intermediate_texture_aborts_before_export(self):
        class Downloader:
            def __init__(self, base_url, cache): self.base_url = base_url
            def close(self): pass
            def metadata(self, name, url): return b'{}' if name.endswith('.json') else b'card'
            def package_urls(self): return []
        class Sources:
            def __init__(self, *args): pass
            def image(self, path):
                if path == 'assets/image/cards/background/missing.png':
                    raise ValueError('not found')
                return Image.new('RGBA', (4, 4))
            def close(self): pass
        published = {'assets/image/item.png'}
        targets = published | {'assets/image/cards/background/missing.png'}
        args = SimpleNamespace(workers=2, dlapi_url='https://fixture.invalid', cache_dir=self.root/'cache',
            out_dir=self.root/'raw', unit_db=self.root/'unit', item_db=self.root/'item', live_db=self.root/'live',
            common_assets=None, relationships=self.root/'relationships.json', audio_index_out=self.root/'audio.json')
        with (patch.object(extractor, 'Downloader', Downloader), patch.object(extractor, 'ImageSources', Sources),
              patch.object(extractor, 'load_inputs', return_value=({}, {}, {}, [], targets, published)),
              patch.object(extractor, 'render_outputs') as render):
            with self.assertRaisesRegex(ValueError, 'cards/background/missing.png'):
                extractor.extract(args)
            render.assert_not_called()
        self.assertFalse((args.out_dir/'index.json').exists())
        self.assertFalse((args.out_dir/'assets/image/item.png').exists())
        self.assertFalse(args.audio_index_out.exists())

    def test_outputs_index_duo_still_and_rank_two_aliases(self):
        unit = {'unit_id': 1767, 'rarity': 3, 'attribute_id': 1, 'rank_min': 2, 'disable_rank_up': 0, 'unit_type_id': 1,
                'normal_card_id': 10, 'rank_max_card_id': 11, 'normal_icon_asset': 'assets/image/normal.png', 'rank_max_icon_asset': 'assets/image/max.png'}
        cards = {10: {'flash_asset': 'assets/image/left.png'}, 11: {'flash_asset': 'assets/image/right.png'}}
        types = {1: {'name_image_asset': 'assets/image/name.png'}}
        paths = set(unit_compositor.frame_preview_paths().values())
        for awakened, card in ((False, cards[10]), (True, cards[11])):
            paths.update(unit_compositor.layer_paths(unit, card, types[1]['name_image_asset'], awakened).values())
        for path in paths:
            extractor.save_png(self.root / path, Image.new('RGBA', unit_compositor.CARD_SIZE))
        for path in ('assets/image/normal.png', 'assets/image/max.png'):
            extractor.save_png(self.root / path, Image.new('RGBA', unit_compositor.AVATAR_SIZE))
        still = 'assets/image/multi_unit/still/still_1.png'
        extractor.save_png(self.root / still, Image.new('RGBA', unit_compositor.STILL_SIZE))
        relationships = {'duos': [[{'ids': [1767], 'path': 'pair/v4/10/11.png'}, {'ids': [1767], 'path': 'pair/v4/11/10.png'}], [{'ids': [999], 'path': 'asset/' + still}]]}
        index = extractor.render_outputs(self.root, {1767: unit}, cards, types, [{'still_asset': still}], relationships)
        self.assertIn('units/official/1767/normal.png', index)
        self.assertIn('units/official/1767/rank_max.png', index)
        self.assertEqual(index['units/official/1767/avatar_normal.png'], index['units/official/1767/avatar_rank_max.png'])
        self.assertEqual(index['units/official/1767/pair.png'], 'units/official/1767/pair.png')
        self.assertEqual(index['units/official/1767/pair_rank_max.png'], 'units/official/1767/pair_rank_max.png')
        self.assertNotIn('asset/' + still, index)
        self.assertNotIn('pair/v4/10/11.png', index)
        self.assertEqual(index['units/official/999/pair_rank_max.png'], still)

    def test_offline_extraction_build_and_validation(self):
        from scripts import common
        from scripts.previews import build_previews, validate_previews

        unit = {'unit_id': 1767, 'rarity': 3, 'attribute_id': 1, 'rank_min': 2, 'disable_rank_up': 0, 'unit_type_id': 1,
                'normal_card_id': 10, 'rank_max_card_id': 11, 'normal_icon_asset': 'assets/image/normal.png', 'rank_max_icon_asset': 'assets/image/max.png',
                'normal_icon_asset_en': 'en/assets/image/normal.png'}
        party_unit = {**unit, 'unit_id': 999, 'normal_card_id': 10, 'rank_max_card_id': 10,
                      'normal_icon_asset': 'assets/image/party-normal.png', 'rank_max_icon_asset': 'assets/image/party-max.png',
                      'normal_icon_asset_en': None}
        units = {1767: unit, 999: party_unit}
        cards = {10: {'flash_asset': 'assets/image/left.png'}, 11: {'flash_asset': 'assets/image/right.png'}}
        types = {1: {'name_image_asset': 'assets/image/name.png'}}
        still = 'assets/image/multi_unit/still/still_1.png'
        stills = [{'still_asset': still}]
        icons = {'assets/image/normal.png', 'assets/image/max.png', 'assets/image/party-normal.png',
                 'assets/image/party-max.png', 'en/assets/image/normal.png'}
        item = 'en/assets/image/item.png'
        cover = 'assets/image/cover.png'
        published = icons | {still, item, cover}
        intermediate = 'assets/image/unit_navi/intermediate.png'
        targets = published | set(unit_compositor.frame_preview_paths().values()) | {intermediate}
        for awakened, card in ((False, cards[10]), (True, cards[11])):
            targets.update(unit_compositor.layer_paths(unit, card, types[1]['name_image_asset'], awakened).values())
        member = range_zip.Member('https://fixture.invalid/archive.zip', 'assets/sound/music/song.mp3', 100, 200, 200, 0, 123)
        class Downloader:
            def __init__(self, base_url, cache): self.base_url = base_url
            def close(self): pass
            def metadata(self, name, url): return b'{}' if name.endswith('.json') else b'card'
            def package_urls(self): return ['https://fixture.invalid/archive.zip']
            def archive_members(self, url): return {member.member: member}
        loaded = []
        class Sources:
            def __init__(self, *args): pass
            def image(self, path):
                loaded.append(path)
                size = unit_compositor.AVATAR_SIZE if path in icons else unit_compositor.STILL_SIZE if path == still else unit_compositor.CARD_SIZE
                return Image.new('RGBA', size, (90, 20, 50, 255))
            def close(self): pass
        relations = self.root/'relationships.json'
        relations.write_text(json.dumps({'duos': [
            [{'ids': [1767], 'path': 'pair/v4/10/11.png'}, {'ids': [1767], 'path': 'pair/v4/11/10.png'}],
            [{'ids': [999], 'path': 'asset/' + still}]]}))
        output = self.root/'raw'
        args = SimpleNamespace(workers=2, dlapi_url='https://fixture.invalid', cache_dir=self.root/'cache', out_dir=output,
                               unit_db=self.root/'unit', item_db=self.root/'item', live_db=self.root/'live',
                               common_assets=None, relationships=relations, audio_index_out=self.root/'audio.json')
        with patch.object(extractor, 'Downloader', Downloader), patch.object(extractor, 'ImageSources', Sources), patch.object(extractor, 'load_inputs', return_value=(units, cards, types, stills, targets, published)), patch('builtins.print') as progress_output:
            index = extractor.extract(args)
        progress_output.assert_not_called()
        self.assertEqual(set(loaded), targets)
        self.assertEqual(set(index.values()), {path.relative_to(output).as_posix() for path in output.rglob('*.png')})
        for path in targets - published:
            self.assertNotIn(path, index)
            self.assertFalse((output / path).exists())
        for virtual in unit_compositor.frame_preview_paths():
            self.assertEqual(index[virtual], virtual)
            self.assertTrue((output / virtual).is_file())
        self.assertIn('units/official/1767/normal.png', index)
        self.assertNotIn('units/official/999/normal.png', index)
        self.assertEqual(index['units/official/999/pair.png'], still)
        self.assertEqual(index['units/official/999/pair_rank_max.png'], still)
        audio = json.loads(args.audio_index_out.read_bytes())
        self.assertEqual(audio['entries'][member.member]['member'], member.member)
        sources = {virtual: common.contained_path(output, source) for virtual, source in index.items()}
        release = self.root/'release'
        built = build_previews.build(sources, release)
        self.assertEqual(validate_previews.validate(release), built)
        self.assertEqual(built['items']['units/official/1767/avatar_normal.png'], built['items']['assets/image/max.png'])
        self.assertEqual(built['items']['units/official/1767/avatar_normal.png'], built['items']['units/official/1767/avatar_rank_max.png'])
        self.assertEqual(built['items']['units/official/999/pair.png'], built['items'][still])
        self.assertIn('units/official/1767/pair.png', built['items'])
        self.assertNotIn('pair/v4/10/11.png', built['items'])

    def test_local_navi_card_composition(self):
        scratch = Path('/Users/rin/.gemini/antigravity-cli/brain/a7859f48-07a5-4e5b-ad19-9c0caf7cd179/scratch')
        paths = [ROOT.parent/'server/data/db/59.4'/f'{name}.db_' for name in ('unit', 'item', 'live')]
        archive = ROOT.parent/'tmp/assets/common-assets.zip'
        if not all(path.is_file() for path in paths + [scratch/'card.db_', scratch/'release_info.json', archive]):
            self.skipTest('Local official fixtures unavailable')
        units, cards, types, _, _, _ = extractor.load_inputs(*paths, (scratch/'card.db_').read_bytes(), json.loads((scratch/'release_info.json').read_bytes()))
        class Offline:
            base_url = 'https://unused.invalid'
        source = extractor.ImageSources(Offline(), {}, {}, archive)
        try:
            unit = units[9]
            card = cards[unit['normal_card_id']]
            image = unit_compositor.render_card(unit, card, types[unit['unit_type_id']]['name_image_asset'], False, source.image)
            self.assertEqual(image.size, (512, 720))
            self.assertEqual(image.getbbox(), (0, 0, 512, 720))
        finally:
            source.close()

    def test_local_official_inputs_include_protected_unit(self):
        scratch = Path('/Users/rin/.gemini/antigravity-cli/brain/a7859f48-07a5-4e5b-ad19-9c0caf7cd179/scratch')
        paths = [ROOT.parent/'server/data/db/59.4'/f'{name}.db_' for name in ('unit', 'item', 'live')]
        if not all(path.is_file() for path in paths + [scratch/'card.db_', scratch/'release_info.json']):
            self.skipTest('Local cached official database fixtures unavailable')
        units, cards, types, stills, targets, published = extractor.load_inputs(*paths, (scratch/'card.db_').read_bytes(), json.loads((scratch/'release_info.json').read_bytes()))
        self.assertEqual(len(units), 4003)
        self.assertEqual(units[3989]['rank_max_card_id'], 9983)
        self.assertIn(9983, cards)
        self.assertEqual(len(extractor.collect_unit_images(units, cards, types, stills)), 12480)
        self.assertEqual(len(targets), 15607)
        self.assertTrue(published < targets)
        from scripts import common
        from scripts.previews import coverage
        from scripts.units import build_units
        build = self.root / 'build'
        build_units.build(build, paths[0], ROOT/'metadata/units')
        with (closing(common.open_read_only(paths[0])) as native_units,
              closing(common.open_read_only(paths[1])) as native_items,
              closing(common.open_read_only(paths[2])) as native_live,
              closing(common.open_read_only(build/'units/unit_catalog.sqlite')) as catalog):
            required, _ = coverage.required_paths(native_units, native_items, native_live, catalog)
        expected = set(published) | set(unit_compositor.frame_preview_paths())
        for unit in units.values():
            expected.update(unit_compositor.unit_virtual_paths(unit))
            prefix = f"units/official/{unit['unit_id']}"
            expected.add(f'{prefix}/rank_max.png')
            if unit_compositor.include_normal(unit):
                expected.add(f'{prefix}/normal.png')
        relationships = json.loads((ROOT/'metadata/units/relationships.json').read_bytes())
        for views in relationships['duos']:
            for view in views:
                for identity in view['ids']:
                    expected.update((f'units/official/{identity}/pair.png', f'units/official/{identity}/pair_rank_max.png'))
        self.assertEqual(required, expected)
