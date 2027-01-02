from __future__ import annotations

import hashlib
import http.client
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import downloader  # noqa: E402


HF_TOKEN_ENV = "HF_TOKEN"
FAKE_HF_TOKEN = "fake-test-token-not-a-secret"
HF_URL = "https://huggingface.co/acme/model/resolve/main/model.bin"
CDN_URL = "https://cdn-lfs.huggingface.co/signed/model.bin?signature=test"
GENERIC_URL = "https://example.com/files/model.bin"
PUBLIC_TEST_ADDRESS = "93.184.216.34"
PAYLOAD = b"model-weights-for-local-test"


class FakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # The fake servers must not emit request headers or other credentials.
        return

    def do_GET(self):
        self.server.requests.append(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
            }
        )
        route = self.server.routes.get(self.path)
        if route is None:
            status, headers, body = 404, {}, b"not found"
            delay = 0
        else:
            status, headers, body = route[:3]
            delay = route[3] if len(route) > 3 else 0
        if delay:
            # Used only by the timeout regression test.
            import time

            time.sleep(delay)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # A timeout test intentionally closes the client side.
                pass
        self.close_connection = True


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        super().__init__(("127.0.0.1", 0), FakeHandler)


class ConnectionResponse:
    """Keep an HTTPResponse and its loopback connection alive together."""

    def __init__(self, response, connection):
        self._response = response
        self._connection = connection

    @property
    def status(self):
        return self._response.status

    @property
    def headers(self):
        return self._response.headers

    def read(self, *args):
        return self._response.read(*args)

    def getcode(self):
        return self._response.status

    def close(self):
        try:
            self._response.close()
        finally:
            self._connection.close()


class LocalTransport:
    """Map logical approved HTTPS URLs to explicit loopback fake servers.

    Policy still sees the logical HTTPS URL and the fake resolver sees public
    test addresses.  Only this test transport performs the loopback rewrite;
    it never uses DNS, proxies, or an external network.
    """

    def __init__(self):
        self.servers = {}

    def map(self, hostname, server):
        self.servers[hostname] = server

    def __call__(self, request, timeout):
        parts = urlsplit(request.full_url)
        if parts.scheme != "https":
            raise AssertionError("test transport received a non-HTTPS logical URL")
        server = self.servers.get(parts.hostname)
        if server is None:
            raise AssertionError("unexpected logical host in test transport")
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        headers = {
            name: value
            for name, value in request.header_items()
            if name.lower() != "host"
        }
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1], timeout=timeout
        )
        try:
            connection.request("GET", target, headers=headers)
            response = connection.getresponse()
        except Exception:
            connection.close()
            raise
        return ConnectionResponse(response, connection)


def fake_resolver(host, port):
    """Return a public documentation-independent test address, never DNS."""

    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (PUBLIC_TEST_ADDRESS, port),
        )
    ]


class DownloaderRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.destination = Path(self.temporary_directory.name) / "downloads"
        self.transport = LocalTransport()
        self.running_servers = []

    def tearDown(self):
        for server, thread in self.running_servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        self.temporary_directory.cleanup()

    def start_server(self, hostname, routes):
        server = FakeServer(routes)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.running_servers.append((server, thread))
        self.transport.map(hostname, server)
        return server

    def make_downloader(self, sources, **overrides):
        options = {
            "timeout": 1,
            "max_bytes": 4096,
            "max_redirects": 5,
            "opener": self.transport,
            "resolver": fake_resolver,
            # Supplying a mapping avoids reading any real environment secret.
            "environment": {},
        }
        options.update(overrides)
        return downloader.Downloader(sources, **options)

    @staticmethod
    def digest(data=PAYLOAD):
        return hashlib.sha256(data).hexdigest()

    def test_approval_and_generic_sha256_are_required(self):
        server = self.start_server(
            "example.com", {"/files/model.bin": (200, {}, PAYLOAD)}
        )
        client = self.make_downloader([GENERIC_URL])

        with self.assertRaises(downloader.ApprovalError):
            client.download(GENERIC_URL, self.destination)
        with self.assertRaises(downloader.ApprovalError):
            client.download(
                "https://example.com/files/not-approved.bin",
                self.destination,
                expected_sha256=self.digest(),
            )
        self.assertEqual(server.requests, [])

        installed = client.download(
            GENERIC_URL, self.destination, expected_sha256=self.digest()
        )
        self.assertEqual(installed.read_bytes(), PAYLOAD)
        self.assertEqual(len(server.requests), 1)

    def test_hash_mismatch_preserves_existing_file_and_removes_temporary_file(self):
        self.start_server("example.com", {"/files/model.bin": (200, {}, PAYLOAD)})
        client = self.make_downloader([GENERIC_URL])
        self.destination.mkdir()
        final = self.destination / "model.bin"
        final.write_bytes(b"previous-good-file")

        with self.assertRaises(downloader.HashMismatchError):
            client.download(
                GENERIC_URL,
                self.destination,
                expected_sha256=self.digest(b"different-expected-content"),
            )

        self.assertEqual(final.read_bytes(), b"previous-good-file")
        self.assertEqual(list(self.destination.glob(".downloader-*")), [])

    def test_filename_and_encoded_url_traversal_are_rejected_before_request(self):
        server = self.start_server(
            "example.com", {"/files/model.bin": (200, {}, PAYLOAD)}
        )
        client = self.make_downloader([GENERIC_URL])

        with self.assertRaises(downloader.DestinationError):
            client.download(
                GENERIC_URL,
                self.destination,
                expected_sha256=self.digest(),
                filename="../escape.bin",
            )
        with self.assertRaises(downloader.URLPolicyError):
            client.download(
                "https://example.com/files/%2e%2e%2fescape.bin",
                self.destination,
                expected_sha256=self.digest(),
            )
        with self.assertRaises(downloader.URLPolicyError):
            client.download(
                "https://example.com/files/%2e%2e",
                self.destination,
                expected_sha256=self.digest(),
            )

        self.assertEqual(server.requests, [])
        self.assertFalse((Path(self.temporary_directory.name) / "escape.bin").exists())

    def test_gated_hf_token_is_same_origin_and_stripped_on_cdn_redirect(self):
        hf_server = self.start_server(
            "huggingface.co",
            {"/acme/model/resolve/main/model.bin": (302, {"Location": CDN_URL}, b"")},
        )
        cdn_server = self.start_server(
            "cdn-lfs.huggingface.co",
            {"/signed/model.bin?signature=test": (200, {}, PAYLOAD)},
        )
        client = self.make_downloader(
            [HF_URL], environment={HF_TOKEN_ENV: FAKE_HF_TOKEN}
        )

        installed = client.download(
            HF_URL, self.destination, expected_sha256=self.digest()
        )

        self.assertEqual(installed.read_bytes(), PAYLOAD)
        self.assertEqual(len(hf_server.requests), 1)
        self.assertEqual(len(cdn_server.requests), 1)
        # Compare without printing either header value on a failure.
        self.assertTrue(
            hf_server.requests[0]["authorization"]
            == "Bearer " + FAKE_HF_TOKEN
        )
        self.assertIsNone(cdn_server.requests[0]["authorization"])

    def test_public_hf_download_does_not_require_a_token(self):
        hf_server = self.start_server(
            "huggingface.co",
            {"/acme/model/resolve/main/model.bin": (200, {}, PAYLOAD)},
        )
        client = self.make_downloader([HF_URL], environment={})

        installed = client.download(
            HF_URL, self.destination, expected_sha256=self.digest()
        )

        self.assertEqual(installed.read_bytes(), PAYLOAD)
        self.assertIsNone(hf_server.requests[0]["authorization"])

    def test_hf_redirect_cannot_forward_token_to_unapproved_host(self):
        hf_server = self.start_server(
            "huggingface.co",
            {
                "/acme/model/resolve/main/model.bin": (
                    302,
                    {"Location": "https://evil.example/collect"},
                    b"",
                )
            },
        )
        evil_server = self.start_server(
            "evil.example", {"/collect": (200, {}, b"should-not-be-requested")}
        )
        client = self.make_downloader(
            [HF_URL], environment={HF_TOKEN_ENV: FAKE_HF_TOKEN}
        )

        with self.assertRaises(downloader.ApprovalError):
            client.download(
                HF_URL, self.destination, expected_sha256=self.digest()
            )

        self.assertEqual(len(hf_server.requests), 1)
        self.assertEqual(evil_server.requests, [])

    def test_approved_private_redirect_is_still_blocked_by_ssrf_guard(self):
        private_url = "https://127.0.0.1/private.bin"
        self.start_server(
            "example.com",
            {"/files/model.bin": (302, {"Location": private_url}, b"")},
        )
        client = self.make_downloader([GENERIC_URL, private_url])

        with self.assertRaises(downloader.SSRFError):
            client.download(
                GENERIC_URL, self.destination, expected_sha256=self.digest()
            )

        self.assertFalse((self.destination / "model.bin").exists())

    def test_declared_size_limit_fails_without_installing_file(self):
        self.start_server("example.com", {"/files/model.bin": (200, {}, PAYLOAD)})
        client = self.make_downloader([GENERIC_URL], max_bytes=4)

        with self.assertRaises(downloader.DownloadSizeError):
            client.download(
                GENERIC_URL, self.destination, expected_sha256=self.digest()
            )

        self.assertFalse((self.destination / "model.bin").exists())
        self.assertEqual(list(self.destination.glob(".downloader-*")), [])

    def test_total_download_deadline_bounds_slow_response(self):
        self.start_server(
            "example.com",
            {"/files/model.bin": (200, {}, PAYLOAD, 0.2)},
        )
        client = self.make_downloader(
            [GENERIC_URL], timeout=1, total_timeout=0.05
        )
        with self.assertRaises(downloader.DownloadTimeoutError):
            client.download(
                GENERIC_URL, self.destination, expected_sha256=self.digest()
            )
        self.assertFalse((self.destination / "model.bin").exists())

    def test_network_timeout_has_a_clear_error(self):
        self.start_server(
            "example.com",
            {"/files/model.bin": (200, {}, PAYLOAD, 0.2)},
        )
        client = self.make_downloader([GENERIC_URL], timeout=0.05)

        with self.assertRaises(downloader.DownloadTimeoutError):
            client.download(
                GENERIC_URL, self.destination, expected_sha256=self.digest()
            )

        self.assertFalse((self.destination / "model.bin").exists())


if __name__ == "__main__":
    unittest.main()
