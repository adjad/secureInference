from __future__ import annotations

import hashlib
import http.client
import json
import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


CLIENT_KEY = "client-test-key-1234567890123456789012"
UPSTREAM_KEY = "upstream-test-key"


class MockUpstreamServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address):
        self.requests = []
        self.slow_stream = False
        self.stream_release = threading.Event()
        super().__init__(address, MockUpstreamHandler)


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def _authorized(self):
        if self.headers.get("Authorization") != f"Bearer {UPSTREAM_KEY}":
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return False
        return True

    def do_GET(self):
        if self.path == "/running" and self._authorized():
            body = json.dumps(
                {"running": [{"model": "model-a", "name": "Model A", "state": "ready"}]}
            ).encode()
            self.server.requests.append({"method": "GET", "path": self.path})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return
        if self.path != "/v1/models" or not self._authorized():
            if self.path != "/v1/models":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            return
        body = json.dumps({"data": [{"id": "model-a"}, {"id": "model-b"}]}).encode()
        self.server.requests.append({"method": "GET", "path": self.path})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_POST(self):
        if self.path != "/v1/chat/completions" or not self._authorized():
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        self.server.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "payload": payload,
            }
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        chunks = (
            b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":" world"}}]}\n\n',
            b"data: [DONE]\n\n",
        )
        if self.server.slow_stream:
            self.wfile.write(chunks[0])
            self.wfile.flush()
            self.server.stream_release.wait(timeout=2)
            chunks = chunks[1:]
        for chunk in chunks:
            self.wfile.write(chunk)
            self.wfile.flush()
        self.close_connection = True


class ServerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.upstream = MockUpstreamServer(("127.0.0.1", 0))
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        config = server.Config(
            client_key=CLIENT_KEY,
            upstream_key=UPSTREAM_KEY,
            upstream_host="127.0.0.1",
            upstream_port=self.upstream.server_address[1],
            listen_port=0,
            rate_limit_per_minute=100,
            request_timeout=0.5,
        )
        self.app = server.InferenceServer(("127.0.0.1", 0), config)
        self.app_thread = threading.Thread(target=self.app.serve_forever, daemon=True)
        self.app_thread.start()

    def tearDown(self):
        self.upstream.stream_release.set()
        self.app.shutdown()
        self.app.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.app_thread.join(timeout=2)
        self.upstream_thread.join(timeout=2)

    def request(self, method, path, payload=None, key=CLIENT_KEY, headers=None, raw_body=None):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.app.server_address[1], timeout=5
        )
        request_headers = dict(headers or {})
        if key is not None:
            request_headers["Authorization"] = f"Bearer {key}"
        body = raw_body
        if payload is not None:
            body = json.dumps(payload).encode()
            request_headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            return response.status, data, dict(response.getheaders())
        finally:
            connection.close()

    def chat_payload(self, **overrides):
        payload = {
            "model": "model-a",
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": True,
            "max_tokens": 32,
        }
        payload.update(overrides)
        return payload

    def test_health_requires_auth_and_identifies_service(self):
        status, _, _ = self.request("GET", "/api/health", key=None)
        self.assertEqual(status, 401)
        status, body, _ = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["service"], "local-inference")

    def test_models_uses_upstream_key_without_exposing_it(self):
        status, body, _ = self.request("GET", "/api/models")
        self.assertEqual(status, 200)
        self.assertEqual(
            [item["id"] for item in json.loads(body)["data"]], ["model-a", "model-b"]
        )
        self.assertNotIn(UPSTREAM_KEY.encode(), body)

    def test_chat_streams_and_forces_streaming(self):
        status, body, headers = self.request("POST", "/api/chat", self.chat_payload())
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/event-stream"))
        self.assertIn(b"Hello", body)
        self.assertIn(b" world", body)
        self.assertIn(b"[DONE]", body)
        chat_requests = [item for item in self.upstream.requests if item["method"] == "POST"]
        self.assertEqual(len(chat_requests), 1)
        self.assertIs(chat_requests[0]["payload"]["stream"], True)
        self.assertEqual(chat_requests[0]["payload"]["max_tokens"], 32)
        self.assertNotIn(UPSTREAM_KEY.encode(), body)

    def test_chat_slots_are_released_after_completion(self):
        self.app.chat_slots = threading.BoundedSemaphore(1)
        for _ in range(2):
            status, _, _ = self.request("POST", "/api/chat", self.chat_payload())
            self.assertEqual(status, 200)

    def test_rejects_cross_site_requests_and_unavailable_models(self):
        status, _, _ = self.request(
            "GET",
            "/api/models",
            headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/chat", self.chat_payload(model="not-configured"))
        self.assertEqual(status, 403)
        self.assertFalse(any(item["method"] == "POST" for item in self.upstream.requests))

    def test_rejects_unsupported_fields_and_large_bodies(self):
        status, _, _ = self.request(
            "POST", "/api/chat", self.chat_payload(tools=[{"type": "function"}])
        )
        self.assertEqual(status, 400)
        status, _, _ = self.request(
            "POST",
            "/api/chat",
            raw_body=b"",
            headers={"Content-Length": str(server.MAX_BODY_BYTES + 1)},
        )
        self.assertEqual(status, 413)

    def test_does_not_serve_arbitrary_files(self):
        status, _, _ = self.request("GET", "/../server.py", key=None)
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/", key=None)
        self.assertEqual(status, 404)

    def test_environment_configuration_fails_closed(self):
        base = {"LOCAL_INFERENCE_API_KEY": CLIENT_KEY}
        with patch.dict(
            os.environ,
            {**base, "LOCAL_INFERENCE_UPSTREAM_URL": "http://192.0.2.1:8080"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                server.Config.from_env()
        with patch.dict(
            os.environ,
            {**base, "LOCAL_INFERENCE_LISTEN_HOST": "0.0.0.0"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                server.Config.from_env()
        with patch.dict(os.environ, {"LOCAL_INFERENCE_API_KEY": "short"}, clear=True):
            with self.assertRaises(ValueError):
                server.Config.from_env()
        with patch.dict(os.environ, base, clear=True):
            config = server.Config.from_env()
            self.assertEqual(config.listen_host, "127.0.0.1")

    def test_slow_body_times_out_before_chat_slot_is_used(self):
        self.app.chat_slots = threading.BoundedSemaphore(1)
        payload = json.dumps(self.chat_payload()).encode()
        connection = socket.create_connection(
            ("127.0.0.1", self.app.server_address[1]), timeout=2
        )
        try:
            request_headers = (
                "POST /api/chat HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.app.server_address[1]}\r\n"
                f"Authorization: Bearer {CLIENT_KEY}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload) + 20}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            connection.sendall(request_headers + payload[:12])
            response = b""
            while True:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                response += chunk
            self.assertIn(b" 408 ", response.split(b"\r\n", 1)[0])
        finally:
            connection.close()
        self.assertFalse(any(item["method"] == "POST" for item in self.upstream.requests))
        status, _, _ = self.request("POST", "/api/chat", self.chat_payload())
        self.assertEqual(status, 200)

    def test_slow_headers_are_bounded(self):
        connection = socket.create_connection(
            ("127.0.0.1", self.app.server_address[1]), timeout=2
        )
        try:
            connection.sendall(
                b"POST /api/chat HTTP/1.1\r\n"
                + f"Host: 127.0.0.1:{self.app.server_address[1]}\r\n".encode()
            )
            try:
                self.assertEqual(connection.recv(1), b"")
            except ConnectionResetError:
                pass
        finally:
            connection.close()
        self.assertFalse(any(item["method"] == "POST" for item in self.upstream.requests))
        status, _, _ = self.request("POST", "/api/chat", self.chat_payload())
        self.assertEqual(status, 200)

    def test_first_sse_chunk_is_not_buffered_until_upstream_closes(self):
        self.upstream.slow_stream = True
        self.upstream.stream_release = threading.Event()
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.app.server_address[1], timeout=2
        )
        try:
            body = json.dumps(self.chat_payload()).encode()
            connection.request(
                "POST",
                "/api/chat",
                body=body,
                headers={
                    "Authorization": f"Bearer {CLIENT_KEY}",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            started = time.monotonic()
            first = response.read1(1024)
            elapsed = time.monotonic() - started
            self.assertIn(b"Hello", first)
            self.assertLess(elapsed, 1.0)
            self.upstream.stream_release.set()
            remainder = response.read()
            self.assertIn(b"[DONE]", first + remainder)
        finally:
            self.upstream.stream_release.set()
            connection.close()

    def test_rejects_duplicate_keys_and_lone_surrogates(self):
        duplicate = (
            b'{"model":"model-a","model":"model-b",'
            b'"messages":[{"role":"user","content":"Hello"}],"stream":true}'
        )
        status, _, _ = self.request("POST", "/api/chat", raw_body=duplicate)
        self.assertEqual(status, 400)
        surrogate = (
            b'{"model":"model-a","messages":[{"role":"user","content":"\\ud800"}],'
            b'"stream":true}'
        )
        status, _, _ = self.request("POST", "/api/chat", raw_body=surrogate)
        self.assertEqual(status, 400)

    def test_port_and_upstream_credential_validation(self):
        for value in (0, True, 1.5, "0", " 8080", "8080.0", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    server._port(value, "test port")
        self.assertEqual(server._port("8080", "test port"), 8080)
        with patch.dict(
            os.environ,
            {"LOCAL_INFERENCE_API_KEY": CLIENT_KEY, "LLM_API_KEY": "bad\nkey"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                server.Config.from_env()
        config = server.Config(
            client_key=CLIENT_KEY,
            upstream_key="bad\nkey",
            upstream_host="127.0.0.1",
            upstream_port=self.upstream.server_address[1],
        )
        with self.assertRaises(server.UpstreamError):
            server.UpstreamClient(config).open_chat(self.chat_payload())

    def test_catalog_single_flight_and_rate_limit(self):
        class BlockingUpstream:
            def __init__(self):
                self.calls = 0
                self.started = threading.Event()
                self.release = threading.Event()

            def models(self):
                self.calls += 1
                self.started.set()
                self.release.wait(timeout=2)
                return ["model-a"]

        class StaticUpstream:
            def models(self):
                return ["model-a"]

        upstream = BlockingUpstream()
        catalog = server.ModelCatalog(upstream, frozenset(), rate_limit_per_minute=10)
        results = []
        errors = []

        def fetch():
            try:
                results.append(catalog.list())
            except Exception as error:  # surfaced by assertions below
                errors.append(error)

        first = threading.Thread(target=fetch)
        second = threading.Thread(target=fetch)
        first.start()
        self.assertTrue(upstream.started.wait(timeout=1))
        second.start()
        time.sleep(0.05)
        self.assertEqual(upstream.calls, 1)
        self.assertTrue(catalog._lock.acquire(blocking=False))
        catalog._lock.release()
        upstream.release.set()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result == ["model-a"] for result in results))

        limited = server.ModelCatalog(
            StaticUpstream(), frozenset(), rate_limit_per_minute=1
        )
        limited.list()
        limited._expires_at = 0
        with self.assertRaises(server.CatalogRateLimited):
            limited.list()

    def test_metrics_include_running_models_and_chat_timing(self):
        status, _, _ = self.request("GET", "/api/metrics", key=None)
        self.assertEqual(status, 401)
        status, _, _ = self.request("POST", "/api/chat", self.chat_payload())
        self.assertEqual(status, 200)
        status, body, _ = self.request("GET", "/api/metrics")
        self.assertEqual(status, 200)
        metrics = json.loads(body)
        self.assertTrue(metrics["modelsAvailable"])
        self.assertEqual(metrics["models"][0]["id"], "model-a")
        self.assertIsNone(metrics["gpuPercent"])
        self.assertGreaterEqual(metrics["performance"]["requests"], 1)
        self.assertIsNotNone(metrics["performance"]["ttftMS"])
        self.assertIsNotNone(metrics["performance"]["latencyMS"])
        self.assertNotIn(UPSTREAM_KEY.encode(), body)

    def test_admin_download_requires_confirmation_and_returns_metadata(self):
        artifact_bytes = b"approved-model-artifact"
        digest = hashlib.sha256(artifact_bytes).hexdigest()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.app.download_directory = str(root)
            self.app.registration_directory = str(root / "registrations")

            class FakeDownloader:
                def __init__(self):
                    self.calls = []

                def download(self, url, directory, expected_sha256=None, filename=None):
                    self.calls.append((url, expected_sha256, filename))
                    target = Path(directory) / (filename or "model.bin")
                    target.write_bytes(artifact_bytes)
                    return target

            fake = FakeDownloader()
            self.app.downloader = fake
            payload = {
                "url": "https://approved.example/model.bin",
                "filename": "model.bin",
                "sha256": digest,
                "confirm": True,
            }
            status, _, _ = self.request(
                "POST", "/api/admin/downloads", payload, key=None
            )
            self.assertEqual(status, 401)
            status, _, _ = self.request(
                "POST",
                "/api/admin/downloads",
                {**payload, "confirm": False},
            )
            self.assertEqual(status, 400)
            self.assertEqual(fake.calls, [])
            status, body, _ = self.request("POST", "/api/admin/downloads", payload)
            self.assertEqual(status, 200)
            metadata = json.loads(body)
            self.assertEqual(metadata["filename"], "model.bin")
            self.assertEqual(metadata["sha256"], digest)
            self.assertEqual(metadata["bytes"], len(artifact_bytes))
            self.assertNotIn(b"https://", body)
            self.assertEqual(len(fake.calls), 1)

    def test_registration_is_separate_confirmed_and_pending(self):
        artifact_bytes = b"registered-model-artifact"
        digest = hashlib.sha256(artifact_bytes).hexdigest()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.app.download_directory = str(root)
            self.app.registration_directory = str(root / "registrations")
            (root / "model.bin").write_bytes(artifact_bytes)
            payload = {
                "model": "model-a",
                "filename": "model.bin",
                "sha256": digest,
                "confirm": True,
            }
            status, _, _ = self.request(
                "POST", "/api/admin/register", {**payload, "confirm": False}
            )
            self.assertEqual(status, 400)
            status, body, _ = self.request("POST", "/api/admin/register", payload)
            self.assertEqual(status, 200)
            result = json.loads(body)
            self.assertIs(result["applied"], False)
            self.assertEqual(result["status"], "pending_operator_review")
            manifests = list((root / "registrations").glob("*.json"))
            self.assertEqual(len(manifests), 1)
            manifest = json.loads(manifests[0].read_text())
            self.assertEqual(manifest["model"], "model-a")
            self.assertIs(manifest["applied"], False)
            self.assertNotIn("url", manifest)
            status, _, _ = self.request(
                "POST",
                "/api/admin/register",
                {**payload, "sha256": "0" * 64},
            )
            self.assertEqual(status, 409)
            status, _, _ = self.request(
                "POST",
                "/api/admin/register",
                {**payload, "filename": "../escape.bin"},
            )
            self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
