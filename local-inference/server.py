#!/usr/bin/env python3
"""Loopback-only authenticated proxy for a local llama-swap service.

The proxy intentionally supports a small, text-only API surface. It never logs
prompts, responses, authorization headers, or upstream credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import math
import os
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from http.client import HTTPConnection, HTTPException, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import downloader as model_downloader


MAX_BODY_BYTES = 1024 * 1024
MAX_UPSTREAM_RESPONSE_BYTES = 1024 * 1024
MAX_STREAM_BYTES = 32 * 1024 * 1024
MAX_STREAM_SECONDS = 600
MAX_MODEL_ID_LENGTH = 256
MAX_MESSAGES = 64
MAX_MESSAGE_CHARS = 100_000
UPSTREAM_MODELS_TIMEOUT = 30
UPSTREAM_CHAT_TIMEOUT = 120
UPSTREAM_STREAM_IDLE_TIMEOUT = 30
CATALOG_RATE_LIMIT_PER_MINUTE = 6
DEFAULT_MAX_CONNECTIONS = 16
DEFAULT_REQUEST_TIMEOUT = 10.0
DEFAULT_DOWNLOAD_MAX_BYTES = 10 * 1024**3
MAX_DOWNLOAD_MAX_BYTES = 100 * 1024**3
ADMIN_BODY_BYTES = 16 * 1024
ADMIN_RATE_LIMIT_PER_MINUTE = 10
METRICS_RATE_LIMIT_PER_MINUTE = 60


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class UpstreamError(Exception):
    """An upstream failure whose details must not be exposed to clients."""


class ModelNotAllowed(Exception):
    pass


class CatalogRateLimited(Exception):
    pass


def _valid_client_key(value: str) -> bool:
    # Printable ASCII avoids header ambiguity and keeps comparison consistent.
    return (
        isinstance(value, str)
        and 32 <= len(value) <= 1024
        and all(33 <= ord(char) <= 126 for char in value)
    )


def _valid_upstream_key(value: str) -> bool:
    # Upstream tokens may be shorter than client keys, but must be header-safe.
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 1024
        and all(33 <= ord(char) <= 126 for char in value)
    )


def _contains_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _valid_model_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= MAX_MODEL_ID_LENGTH
        and value == value.strip()
        and not _contains_surrogate(value)
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _port(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a valid TCP port")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str) and value and value.isascii() and value.isdigit():
        port = int(value)
    else:
        raise ValueError(f"{name} must be a valid TCP port")
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} must be between 1 and 65535")
    return port


def _positive_integer(value: Any, name: str, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value and value.isascii() and value.isdigit():
        number = int(value)
    else:
        raise ValueError(f"{name} must be a positive integer")
    if not 1 <= number <= maximum:
        raise ValueError(f"{name} is outside the allowed range")
    return number


def _positive_seconds(value: Any, name: str, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{name} must be a positive number")
    if isinstance(value, str) and (not value or value.strip() != value):
        raise ValueError(f"{name} must be a positive number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be a positive number") from None
    if not math.isfinite(number) or not 0 < number <= maximum:
        raise ValueError(f"{name} is outside the allowed range")
    return number


def _valid_download_filename(value: Any) -> bool:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        return False
    if any(character in value for character in ("/", "\\", "\0")):
        return False
    if _contains_surrogate(value) or any(
        ord(character) < 32 or ord(character) == 127 for character in value
    ):
        return False
    try:
        return len(value.encode("utf-8")) <= 255
    except UnicodeEncodeError:
        return False


def _valid_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _resolved_artifact(root_value: str, filename: str) -> Path:
    root = Path(root_value).resolve(strict=True)
    artifact = (root / filename).resolve(strict=True)
    if artifact.parent != root or not artifact.is_file():
        raise ValueError("artifact is outside the model directory")
    return artifact


def _write_registration_manifest(
    root_value: str, model: str, filename: str, sha256: str
) -> None:
    root = Path(root_value)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink():
        raise ValueError("registration directory must not be a symlink")
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("registration path is not a directory")
    os.chmod(root, 0o700)
    manifest = {
        "model": model,
        "filename": filename,
        "sha256": sha256.lower(),
        "status": "pending_operator_review",
        "applied": False,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    destination = root / (hashlib.sha256(model.encode("utf-8")).hexdigest() + ".json")
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=root, prefix=".registration-", delete=False, encoding="utf-8"
        ) as temporary:
            temporary_name = temporary.name
            json.dump(manifest, temporary, separators=(",", ":"), ensure_ascii=True)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass


def _loopback_address(value: str) -> bool:
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _response_socket(
    connection: HTTPConnection, response: HTTPResponse | None = None
):
    sock = connection.sock
    if sock is None and response is not None:
        raw = getattr(getattr(response, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
    return sock


def _parse_upstream_url(value: str) -> tuple[str, int]:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else 80
    except ValueError:
        raise ValueError("LOCAL_INFERENCE_UPSTREAM_URL is invalid") from None
    if (
        parsed.scheme != "http"
        or not host
        or not _loopback_address(host)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "LOCAL_INFERENCE_UPSTREAM_URL must be an HTTP loopback URL without a path"
        )
    return host, _port(port, "upstream port")


@dataclass(frozen=True)
class Config:
    client_key: str = field(repr=False)
    upstream_key: str = field(default="", repr=False)
    upstream_host: str = "127.0.0.1"
    upstream_port: int = 8080
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    max_body_bytes: int = MAX_BODY_BYTES
    max_concurrent_chats: int = 2
    max_connections: int = DEFAULT_MAX_CONNECTIONS
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    rate_limit_per_minute: int = 30
    allowed_models: frozenset[str] = field(default_factory=frozenset)
    download_sources: frozenset[str] = field(default_factory=frozenset)
    download_directory: str = ""
    download_max_bytes: int = DEFAULT_DOWNLOAD_MAX_BYTES
    download_timeout: float = 3600.0
    hf_token_env: str = "HF_TOKEN"
    registration_directory: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        client_key = os.environ.get("LOCAL_INFERENCE_API_KEY", "")
        if not _valid_client_key(client_key):
            raise ValueError(
                "LOCAL_INFERENCE_API_KEY must be 32–1024 printable ASCII characters"
            )

        upstream_url = os.environ.get(
            "LOCAL_INFERENCE_UPSTREAM_URL", "http://127.0.0.1:8080"
        )
        upstream_host, upstream_port = _parse_upstream_url(upstream_url)
        upstream_key = os.environ.get("LLM_API_KEY") or os.environ.get(
            "LLAMA_SWAP_API_KEY", ""
        )
        if upstream_key and not _valid_upstream_key(upstream_key):
            raise ValueError("The upstream API key contains invalid header characters")

        listen_host = os.environ.get("LOCAL_INFERENCE_LISTEN_HOST", "127.0.0.1")
        if listen_host != "127.0.0.1":
            raise ValueError("The app listener must remain on 127.0.0.1")
        listen_port = _port(
            os.environ.get("LOCAL_INFERENCE_PORT", "8765"), "listen port"
        )

        allowed_models = frozenset(
            item.strip()
            for item in os.environ.get("LOCAL_INFERENCE_ALLOWED_MODELS", "").split(",")
            if item.strip()
        )
        if any(not _valid_model_id(item) for item in allowed_models):
            raise ValueError("LOCAL_INFERENCE_ALLOWED_MODELS contains an invalid model ID")

        max_concurrent_chats = _port(
            os.environ.get("LOCAL_INFERENCE_MAX_CONCURRENT_CHATS", "2"),
            "maximum concurrent chats",
        )
        if max_concurrent_chats > 8:
            raise ValueError("LOCAL_INFERENCE_MAX_CONCURRENT_CHATS cannot exceed 8")
        max_connections = _port(
            os.environ.get("LOCAL_INFERENCE_MAX_CONNECTIONS", str(DEFAULT_MAX_CONNECTIONS)),
            "maximum connections",
        )
        if max_connections > 64:
            raise ValueError("LOCAL_INFERENCE_MAX_CONNECTIONS cannot exceed 64")
        rate_limit = _port(
            os.environ.get("LOCAL_INFERENCE_RATE_LIMIT_PER_MINUTE", "30"),
            "rate limit",
        )
        if rate_limit > 1000:
            raise ValueError("LOCAL_INFERENCE_RATE_LIMIT_PER_MINUTE cannot exceed 1000")

        raw_sources = os.environ.get("LOCAL_INFERENCE_DOWNLOAD_SOURCES", "").strip()
        download_sources: frozenset[str] = frozenset()
        if raw_sources:
            try:
                parsed_sources = json.loads(
                    raw_sources,
                    parse_constant=_reject_json_constant,
                    object_pairs_hook=_unique_object,
                )
            except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError):
                raise ValueError("LOCAL_INFERENCE_DOWNLOAD_SOURCES must be a JSON array") from None
            if (
                not isinstance(parsed_sources, list)
                or not parsed_sources
                or any(
                    not isinstance(item, str)
                    or not item
                    or _contains_surrogate(item)
                    for item in parsed_sources
                )
            ):
                raise ValueError("LOCAL_INFERENCE_DOWNLOAD_SOURCES must contain source URLs")
            download_sources = frozenset(parsed_sources)
        download_directory = os.environ.get(
            "LOCAL_INFERENCE_MODEL_DIR",
            os.path.expanduser("~/.local/share/local-inference/models"),
        )
        registration_directory = os.environ.get(
            "LOCAL_INFERENCE_REGISTRATION_DIR",
            os.path.expanduser("~/.config/local-inference/registrations"),
        )
        for name, value in (
            ("LOCAL_INFERENCE_MODEL_DIR", download_directory),
            ("LOCAL_INFERENCE_REGISTRATION_DIR", registration_directory),
        ):
            if not value.startswith("/") or "\0" in value or "\n" in value or "\r" in value:
                raise ValueError(f"{name} must be an absolute path without control characters")
        download_max_bytes = _positive_integer(
            os.environ.get("LOCAL_INFERENCE_DOWNLOAD_MAX_BYTES", str(DEFAULT_DOWNLOAD_MAX_BYTES)),
            "download size",
            MAX_DOWNLOAD_MAX_BYTES,
        )
        download_timeout = _positive_seconds(
            os.environ.get("LOCAL_INFERENCE_DOWNLOAD_TIMEOUT", "3600"),
            "download timeout",
            86_400,
        )

        return cls(
            client_key=client_key,
            upstream_key=upstream_key,
            upstream_host=upstream_host,
            upstream_port=upstream_port,
            listen_host=listen_host,
            listen_port=listen_port,
            max_concurrent_chats=max_concurrent_chats,
            max_connections=max_connections,
            rate_limit_per_minute=rate_limit,
            allowed_models=allowed_models,
            download_sources=download_sources,
            download_directory=download_directory,
            download_max_bytes=download_max_bytes,
            download_timeout=download_timeout,
            hf_token_env=os.environ.get("LOCAL_INFERENCE_HF_TOKEN_ENV", "HF_TOKEN"),
            registration_directory=registration_directory,
        )


class UpstreamClient:
    def __init__(self, config: Config):
        self.config = config

    @staticmethod
    def _set_timeout(
        connection: HTTPConnection,
        deadline: float,
        maximum: float,
        response: HTTPResponse | None = None,
    ) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpstreamError
        sock = _response_socket(connection, response)
        if sock is not None:
            sock.settimeout(min(maximum, remaining))

    def _headers(self, *, body: bytes | None = None, stream: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "text/event-stream" if stream else "application/json",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if self.config.upstream_key:
            if not _valid_upstream_key(self.config.upstream_key):
                raise UpstreamError
            headers["Authorization"] = f"Bearer {self.config.upstream_key}"
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        return headers

    def _get_json(self, path: str) -> dict[str, Any]:
        connection = HTTPConnection(
            self.config.upstream_host,
            self.config.upstream_port,
            timeout=UPSTREAM_MODELS_TIMEOUT,
        )
        deadline = time.monotonic() + UPSTREAM_MODELS_TIMEOUT
        response: HTTPResponse | None = None
        try:
            self._set_timeout(connection, deadline, UPSTREAM_MODELS_TIMEOUT)
            connection.request("GET", path, headers=self._headers())
            self._set_timeout(connection, deadline, UPSTREAM_MODELS_TIMEOUT)
            response = connection.getresponse()
            self._set_timeout(
                connection, deadline, UPSTREAM_MODELS_TIMEOUT, response=response
            )
            raw = response.read(MAX_UPSTREAM_RESPONSE_BYTES + 1)
            if response.status != 200 or len(raw) > MAX_UPSTREAM_RESPONSE_BYTES:
                raise UpstreamError
            payload = json.loads(
                raw.decode("utf-8"),
                parse_constant=_reject_json_constant,
                object_pairs_hook=_unique_object,
            )
            if not isinstance(payload, dict):
                raise UpstreamError
            return payload
        except UpstreamError:
            raise
        except (OSError, HTTPException, UnicodeError, ValueError, TypeError, RecursionError):
            raise UpstreamError from None
        finally:
            if response is not None:
                response.close()
            connection.close()

    def models(self) -> list[str]:
        payload = self._get_json("/v1/models")
        if not isinstance(payload.get("data"), list) or len(payload["data"]) > 1000:
            raise UpstreamError
        models: list[str] = []
        for item in payload["data"]:
            if not isinstance(item, dict) or not _valid_model_id(item.get("id")):
                raise UpstreamError
            model_id = item["id"]
            if model_id not in models:
                models.append(model_id)
        return models

    def running(self) -> list[dict[str, str]]:
        payload = self._get_json("/running")
        items = payload.get("running")
        if not isinstance(items, list) or len(items) > 100:
            raise UpstreamError
        result: list[dict[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                raise UpstreamError
            model_id = item.get("model", item.get("id"))
            name = item.get("name", model_id)
            state = item.get("state", "unknown")
            if (
                not _valid_model_id(model_id)
                or not isinstance(name, str)
                or len(name) > 512
                or _contains_surrogate(name)
                or not isinstance(state, str)
                or len(state) > 64
                or _contains_surrogate(state)
            ):
                raise UpstreamError
            result.append({"id": model_id, "name": name, "state": state})
        return result

    def open_chat(self, payload: dict[str, Any]) -> tuple[HTTPConnection, HTTPResponse]:
        connection = HTTPConnection(
            self.config.upstream_host,
            self.config.upstream_port,
            timeout=UPSTREAM_CHAT_TIMEOUT,
        )
        deadline = time.monotonic() + UPSTREAM_CHAT_TIMEOUT
        response: HTTPResponse | None = None
        try:
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            self._set_timeout(connection, deadline, UPSTREAM_CHAT_TIMEOUT)
            connection.request(
                "POST",
                "/v1/chat/completions",
                body=body,
                headers=self._headers(body=body, stream=True),
            )
            self._set_timeout(connection, deadline, UPSTREAM_CHAT_TIMEOUT)
            response = connection.getresponse()
            self._set_timeout(
                connection, deadline, UPSTREAM_CHAT_TIMEOUT, response=response
            )
            if response.status != 200:
                raise UpstreamError
            content_type = response.getheader("Content-Type", "").split(";", 1)[0]
            content_encoding = response.getheader("Content-Encoding", "identity")
            if (
                content_type.strip().lower() != "text/event-stream"
                or content_encoding.strip().lower() not in ("", "identity")
            ):
                raise UpstreamError
            return connection, response
        except UpstreamError:
            if response is not None:
                response.close()
            connection.close()
            raise
        except (OSError, HTTPException, UnicodeError, ValueError, TypeError, RecursionError):
            if response is not None:
                response.close()
            connection.close()
            raise UpstreamError from None


@dataclass
class _CatalogFlight:
    event: threading.Event = field(default_factory=threading.Event)
    models: list[str] | None = None
    failed: bool = False


class ModelCatalog:
    def __init__(
        self,
        upstream: UpstreamClient,
        configured: frozenset[str],
        rate_limit_per_minute: int = CATALOG_RATE_LIMIT_PER_MINUTE,
    ):
        self.upstream = upstream
        self.configured = configured
        self._cache: list[str] | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()
        self._flight: _CatalogFlight | None = None
        self.rate_limiter = RateLimiter(rate_limit_per_minute)

    def list(self) -> list[str]:
        if self.configured:
            return sorted(self.configured)
        with self._lock:
            now = time.monotonic()
            if self._cache is not None and now < self._expires_at:
                return list(self._cache)
            flight = self._flight
            owner = flight is None
            if owner:
                if not self.rate_limiter.allow():
                    raise CatalogRateLimited
                flight = _CatalogFlight()
                self._flight = flight
        assert flight is not None

        if not owner:
            if not flight.event.wait(timeout=UPSTREAM_MODELS_TIMEOUT + 5):
                raise UpstreamError
            if flight.failed or flight.models is None:
                raise UpstreamError
            return list(flight.models)

        try:
            models = self.upstream.models()
        except BaseException as error:
            with self._lock:
                flight.failed = True
                self._flight = None
                flight.event.set()
            if isinstance(error, Exception):
                raise UpstreamError from None
            raise
        with self._lock:
            flight.models = models
            self._cache = models
            self._expires_at = time.monotonic() + 60
            self._flight = None
            flight.event.set()
        return list(models)

    def validate(self, model_id: str) -> None:
        if model_id not in self.list():
            raise ModelNotAllowed


class RateLimiter:
    def __init__(self, limit: int):
        self.limit = limit
        self._events: list[float] = []
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._events = [event for event in self._events if event > now - 60]
            if len(self._events) >= self.limit:
                return False
            self._events.append(now)
            return True


class MetricsCollector:
    def __init__(self):
        self._lock = threading.Lock()
        self._last_cpu: tuple[int, int] | None = None
        self._records: list[dict[str, Any]] = []

    @staticmethod
    def _cpu_sample() -> tuple[int, int]:
        with open("/proc/stat", "rb") as source:
            fields = source.readline(4096).split()
        if len(fields) < 4 or fields[0] != b"cpu":
            raise ValueError("invalid CPU sample")
        values = [int(value) for value in fields[1:8]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return sum(values), idle

    @staticmethod
    def _memory_sample() -> tuple[float, float, float]:
        values: dict[str, int] = {}
        with open("/proc/meminfo", "rb") as source:
            for _ in range(100):
                line = source.readline(1024)
                if not line:
                    break
                parts = line.split()
                if len(parts) >= 2 and parts[0] in (b"MemTotal:", b"MemAvailable:"):
                    values[parts[0]] = int(parts[1])
        total = values.get(b"MemTotal:", 0)
        available = values.get(b"MemAvailable:", 0)
        if total <= 0 or available < 0 or available > total:
            raise ValueError("invalid memory sample")
        used = total - available
        return (
            round(used * 100 / total, 1),
            round(used / 1024**2, 1),
            round(total / 1024**2, 1),
        )

    def record_chat(
        self,
        model: str,
        started: float,
        first_byte: float | None,
        ended: float,
        chunks: int,
    ) -> None:
        ttft = first_byte - started if first_byte is not None else None
        latency = max(0.0, ended - started)
        decode = None
        if first_byte is not None and chunks > 1 and ended >= first_byte:
            decode = (ended - first_byte) * 1000 / (chunks - 1)
        record = {
            "model": model,
            "prefillMS": round(ttft * 1000, 1) if ttft is not None else None,
            "decodeMS": round(decode, 1) if decode is not None else None,
            "ttftMS": round(ttft * 1000, 1) if ttft is not None else None,
            "latencyMS": round(latency * 1000, 1),
        }
        with self._lock:
            self._records.append(record)
            if len(self._records) > 20:
                del self._records[0]

    def snapshot(self) -> dict[str, Any]:
        cpu_percent = None
        cpu_detail = "N/A"
        try:
            sample = self._cpu_sample()
            with self._lock:
                if self._last_cpu is not None:
                    total_delta = sample[0] - self._last_cpu[0]
                    idle_delta = sample[1] - self._last_cpu[1]
                    if total_delta > 0 and 0 <= idle_delta <= total_delta:
                        cpu_percent = round((total_delta - idle_delta) * 100 / total_delta, 1)
                self._last_cpu = sample
            cpu_detail = f"{os.cpu_count() or '?'} cores"
        except (OSError, ValueError, IndexError):
            pass
        memory_percent = memory_used = memory_total = None
        try:
            memory_percent, memory_used, memory_total = self._memory_sample()
        except (OSError, ValueError, IndexError):
            pass
        with self._lock:
            records = list(self._records)
        latest = records[-1] if records else {}
        return {
            "cpuPercent": cpu_percent,
            "cpuDetail": cpu_detail,
            "gpuPercent": None,
            "gpuDetail": "N/A",
            "memoryPercent": memory_percent,
            "memoryUsedGB": memory_used,
            "memoryTotalGB": memory_total,
            "performance": {
                "prefillMS": latest.get("prefillMS"),
                "decodeMS": latest.get("decodeMS"),
                "ttftMS": latest.get("ttftMS"),
                "latencyMS": latest.get("latencyMS"),
                "requests": len(records),
                "model": latest.get("model"),
            },
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }


class InferenceServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], config: Config):
        if not 1 <= config.max_connections <= 64:
            raise ValueError("max_connections must be between 1 and 64")
        if not 1 <= config.max_concurrent_chats <= 8:
            raise ValueError("max_concurrent_chats must be between 1 and 8")
        if not 1 <= config.rate_limit_per_minute <= 1000:
            raise ValueError("rate_limit_per_minute must be between 1 and 1000")
        if config.max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")
        if not math.isfinite(config.request_timeout) or not 0.05 <= config.request_timeout <= 60:
            raise ValueError("request_timeout must be between 0.05 and 60 seconds")
        self.config = config
        self.upstream = UpstreamClient(config)
        self.catalog = ModelCatalog(self.upstream, config.allowed_models)
        self.rate_limiter = RateLimiter(config.rate_limit_per_minute)
        self.chat_slots = threading.BoundedSemaphore(config.max_concurrent_chats)
        self.connection_slots = threading.BoundedSemaphore(config.max_connections)
        self.download_slots = threading.BoundedSemaphore(1)
        self.admin_rate_limiter = RateLimiter(ADMIN_RATE_LIMIT_PER_MINUTE)
        self.metrics = MetricsCollector()
        self.metrics_rate_limiter = RateLimiter(METRICS_RATE_LIMIT_PER_MINUTE)
        self.download_directory = config.download_directory
        self.registration_directory = config.registration_directory
        self.downloader = None
        if config.download_sources:
            if not self.download_directory or not self.registration_directory:
                raise ValueError("download and registration directories are required")
            try:
                self.downloader = model_downloader.Downloader(
                    config.download_sources,
                    hf_token_env=config.hf_token_env,
                    max_bytes=config.download_max_bytes,
                    total_timeout=config.download_timeout,
                    environment=os.environ,
                )
            except (ValueError, model_downloader.DownloadError):
                raise ValueError("Invalid download configuration") from None
        super().__init__(address, InferenceHandler)

    def process_request(self, request, client_address):
        if not self.connection_slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connection_slots.release()
            request.close()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()

    def handle_error(self, request, client_address):
        # Upstream/header errors can contain credentials; never print tracebacks.
        return


class InferenceHandler(BaseHTTPRequestHandler):
    server_version = "LocalInference/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    @property
    def app_server(self) -> InferenceServer:
        return self.server  # type: ignore[return-value]

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self.app_server.config.request_timeout)
        self._header_timer = threading.Timer(
            self.app_server.config.request_timeout, self._expire_header_connection
        )
        self._header_timer.daemon = True
        self._header_timer.start()

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            timer = getattr(self, "_header_timer", None)
            if timer is not None:
                timer.cancel()
                self._header_timer = None

    def _expire_header_connection(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        # In particular, do not log request paths, headers, prompts, or responses.
        return

    def _start_response(
        self,
        status: int,
        content_type: str,
        length: int | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.connection.settimeout(self.app_server.config.request_timeout)
        except OSError:
            pass
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        self.send_header("Connection", "close")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True

    def send_json(
        self, status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._start_response(status, "application/json; charset=utf-8", len(body), extra_headers)
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.send_json(code, {"error": {"message": "Request failed"}})

    def _browser_request_allowed(self) -> bool:
        fetch_sites = self.headers.get_all("Sec-Fetch-Site", [])
        if len(fetch_sites) > 1:
            return False
        if fetch_sites and fetch_sites[0].lower() in ("cross-site", "same-site"):
            return False
        if len(self.headers.get_all("Host", [])) > 1:
            return False
        origins = self.headers.get_all("Origin", [])
        if len(origins) > 1:
            return False
        if not origins:
            return True
        origin = origins[0]
        hosts = self.headers.get_all("Host", [])
        if origin == "null" or len(hosts) != 1:
            return False
        try:
            origin_parts = urlsplit(origin)
            host_parts = urlsplit("//" + hosts[0])
            origin_port = origin_parts.port or 80
            host_port = host_parts.port or 80
        except ValueError:
            return False
        expected_port = self.server.server_address[1]
        return (
            origin_parts.scheme.lower() == "http"
            and bool(origin_parts.hostname)
            and bool(host_parts.hostname)
            and origin_parts.username is None
            and origin_parts.password is None
            and host_parts.username is None
            and host_parts.password is None
            and not origin_parts.path
            and not origin_parts.query
            and not origin_parts.fragment
            and not host_parts.path
            and not host_parts.query
            and not host_parts.fragment
            and host_parts.hostname == self.app_server.config.listen_host
            and origin_parts.hostname.lower() == host_parts.hostname.lower()
            and origin_port == host_port == expected_port
        )

    def _authenticated(self) -> bool:
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1:
            self.send_json(401, {"error": {"message": "Authentication required"}})
            return False
        scheme, separator, supplied = values[0].partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not _valid_client_key(supplied)
            or not hmac.compare_digest(
                supplied.encode("utf-8"), self.app_server.config.client_key.encode("utf-8")
            )
        ):
            self.send_json(401, {"error": {"message": "Invalid client key"}})
            return False
        return True

    def _path(self) -> str:
        try:
            return urlsplit(self.path).path
        except ValueError:
            return ""

    def do_GET(self) -> None:
        if not self._browser_request_allowed():
            self.send_json(403, {"error": {"message": "Cross-site requests are not allowed"}})
            return
        path = self._path()
        if path not in ("/api/health", "/api/models", "/api/metrics"):
            self.send_json(404, {"error": {"message": "Not found"}})
            return
        if not self._authenticated():
            return
        if path == "/api/health":
            self.send_json(
                200, {"ok": True, "service": "local-inference", "version": 1}
            )
            return
        if path == "/api/metrics":
            if not self.app_server.metrics_rate_limiter.allow():
                self.send_json(
                    429,
                    {"error": {"message": "Too many metrics requests"}},
                    {"Retry-After": "1"},
                )
                return
            snapshot = self.app_server.metrics.snapshot()
            try:
                snapshot["models"] = self.app_server.upstream.running()
                snapshot["modelsAvailable"] = True
            except UpstreamError:
                snapshot["models"] = []
                snapshot["modelsAvailable"] = False
            self.send_json(200, snapshot)
            return
        try:
            models = self.app_server.catalog.list()
        except CatalogRateLimited:
            self.send_json(
                429,
                {"error": {"message": "The local model catalog is rate limited"}},
                {"Retry-After": "1"},
            )
            return
        except UpstreamError:
            self.send_json(
                503, {"error": {"message": "The local model catalog is unavailable"}}
            )
            return
        self.send_json(200, {"data": [{"id": model} for model in models]})

    def do_POST(self) -> None:
        path = self._path()
        if path not in ("/api/chat", "/api/admin/downloads", "/api/admin/register"):
            self.send_json(404, {"error": {"message": "Not found"}})
            return
        if not self._browser_request_allowed():
            self.send_json(403, {"error": {"message": "Cross-site requests are not allowed"}})
            return
        if not self._authenticated():
            return
        if path == "/api/chat":
            self._handle_chat()
        elif path == "/api/admin/downloads":
            self._handle_download()
        else:
            self._handle_register()

    def _method_not_allowed(self) -> None:
        self.send_json(
            405,
            {"error": {"message": "Method not allowed"}},
            {"Allow": "GET, POST"},
        )

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_OPTIONS = _method_not_allowed

    def _read_body(self, length: int) -> bytes:
        deadline = time.monotonic() + self.app_server.config.request_timeout
        chunks: list[bytes] = []
        remaining = length
        try:
            while remaining:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    raise RequestError(408, "Request body timed out")
                self.connection.settimeout(timeout)
                chunk = self.rfile.read(min(remaining, 16_384))
                if not chunk:
                    raise RequestError(400, "Incomplete request body")
                chunks.append(chunk)
                remaining -= len(chunk)
        except RequestError:
            raise
        except (OSError, ValueError, HTTPException):
            raise RequestError(408, "Request body timed out") from None
        return b"".join(chunks)

    def _read_json_body(self, max_bytes: int | None = None) -> Any:
        if self.headers.get_all("Transfer-Encoding", []):
            raise RequestError(400, "Transfer encoding is not accepted")
        content_encodings = self.headers.get_all("Content-Encoding", [])
        if len(content_encodings) > 1 or (
            content_encodings and content_encodings[0].lower() != "identity"
        ):
            raise RequestError(415, "Compressed request bodies are not accepted")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1:
            raise RequestError(411, "A single Content-Length header is required")
        if not lengths[0].isascii() or not lengths[0].isdigit():
            raise RequestError(400, "Invalid Content-Length")
        length = int(lengths[0])
        if length < 0:
            raise RequestError(400, "Invalid Content-Length")
        body_limit = self.app_server.config.max_body_bytes if max_bytes is None else max_bytes
        if length > body_limit:
            raise RequestError(413, "Request body is too large")
        body = self._read_body(length)
        if len(body) != length:
            raise RequestError(400, "Incomplete request body")
        try:
            return json.loads(
                body.decode("utf-8"),
                parse_constant=_reject_json_constant,
                object_pairs_hook=_unique_object,
            )
        except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError):
            raise RequestError(400, "Invalid JSON body") from None

    def _clean_chat_payload(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise RequestError(400, "Expected a JSON object")
        allowed_keys = {
            "model",
            "messages",
            "stream",
            "max_tokens",
            "temperature",
            "top_p",
            "top_k",
            "min_p",
        }
        if set(payload) - allowed_keys:
            raise RequestError(400, "The request contains unsupported fields")
        model = payload.get("model")
        if not _valid_model_id(model):
            raise RequestError(400, "Invalid model")
        if payload.get("stream", True) is not True:
            raise RequestError(400, "Streaming is required")

        raw_messages = payload.get("messages")
        if not isinstance(raw_messages, list) or not 1 <= len(raw_messages) <= MAX_MESSAGES:
            raise RequestError(400, "Invalid messages")
        messages: list[dict[str, str]] = []
        for message in raw_messages:
            if not isinstance(message, dict) or set(message) != {"role", "content"}:
                raise RequestError(400, "Invalid message")
            role = message.get("role")
            content = message.get("content")
            if role not in ("system", "user", "assistant"):
                raise RequestError(400, "Invalid message role")
            if (
                not isinstance(content, str)
                or not content
                or len(content) > MAX_MESSAGE_CHARS
                or _contains_surrogate(content)
            ):
                raise RequestError(400, "Invalid message content")
            messages.append({"role": role, "content": content})

        clean: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
            "max_tokens": self._integer_option(payload, "max_tokens", 1024, 1, 4096),
        }
        numeric_options = {
            "temperature": (0.0, 2.0),
            "top_p": (0.0, 1.0),
            "min_p": (0.0, 1.0),
        }
        for name, (minimum, maximum) in numeric_options.items():
            if name in payload:
                value = payload[name]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise RequestError(400, f"Invalid {name}")
                if not minimum <= value <= maximum or not math.isfinite(value):
                    raise RequestError(400, f"Invalid {name}")
                clean[name] = value
        if "top_k" in payload:
            clean["top_k"] = self._integer_option(payload, "top_k", 0, 0, 100_000)

        try:
            self.app_server.catalog.validate(model)
        except ModelNotAllowed:
            raise RequestError(403, "Model is not available") from None
        except CatalogRateLimited:
            raise RequestError(429, "The local model catalog is rate limited") from None
        return clean

    @staticmethod
    def _integer_option(
        payload: dict[str, Any], name: str, default: int, minimum: int, maximum: int
    ) -> int:
        value = payload.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise RequestError(400, f"Invalid {name}")
        if not minimum <= value <= maximum:
            raise RequestError(400, f"Invalid {name}")
        return value

    def _admin_rate_allowed(self) -> bool:
        if self.app_server.admin_rate_limiter.allow():
            return True
        self.send_json(
            429,
            {"error": {"message": "Too many administrative requests"}},
            {"Retry-After": "1"},
        )
        return False

    def _admin_payload(self, allowed_keys: set[str]) -> dict[str, Any]:
        payload = self._read_json_body(ADMIN_BODY_BYTES)
        if not isinstance(payload, dict) or set(payload) - allowed_keys:
            raise RequestError(400, "The administrative request is invalid")
        return payload

    def _send_download_error(self, error: Exception) -> None:
        if isinstance(error, (model_downloader.ApprovalError, model_downloader.URLPolicyError)):
            status, message = 403, "Download source was rejected"
        elif isinstance(error, model_downloader.HashMismatchError):
            status, message = 409, "Downloaded artifact hash did not match"
        elif isinstance(error, model_downloader.DownloadSizeError):
            status, message = 413, "Download exceeded the size limit"
        elif isinstance(error, model_downloader.DownloadTimeoutError):
            status, message = 504, "Download timed out"
        elif isinstance(error, model_downloader.DownloadHTTPError):
            status, message = 502, "Download source returned an error"
        elif isinstance(error, model_downloader.DownloadIOError):
            status, message = 500, "Could not store the downloaded artifact"
        elif isinstance(error, model_downloader.DownloadError):
            status, message = 400, "Download was rejected"
        else:
            status, message = 502, "Download could not be completed"
        self.send_json(status, {"error": {"message": message}})

    def _handle_download(self) -> None:
        if not self._admin_rate_allowed():
            return
        if self.app_server.downloader is None:
            self.send_json(503, {"error": {"message": "Downloads are not configured"}})
            return
        acquired = False
        response_payload = None
        try:
            payload = self._admin_payload({"url", "filename", "sha256", "confirm"})
            if payload.get("confirm") is not True:
                raise RequestError(400, "Explicit download confirmation is required")
            url = payload.get("url")
            filename = payload.get("filename")
            sha256 = payload.get("sha256")
            if not isinstance(url, str) or not url or _contains_surrogate(url):
                raise RequestError(400, "Invalid download URL")
            if filename is not None and not _valid_download_filename(filename):
                raise RequestError(400, "Invalid download filename")
            if not _valid_sha256(sha256):
                raise RequestError(400, "A valid SHA-256 digest is required for every download")
            if not self.app_server.download_slots.acquire(blocking=False):
                self.send_json(409, {"error": {"message": "A download is already running"}})
                return
            acquired = True
            downloaded = self.app_server.downloader.download(
                url,
                self.app_server.download_directory,
                expected_sha256=sha256,
                filename=filename,
            )
            returned = Path(downloaded).resolve(strict=True)
            artifact = _resolved_artifact(self.app_server.download_directory, returned.name)
            if returned != artifact:
                raise ValueError("download returned an unexpected path")
            digest = _file_sha256(artifact)
            response_payload = {
                "ok": True,
                "filename": artifact.name,
                "bytes": artifact.stat().st_size,
                "sha256": digest,
            }
        except RequestError as error:
            self.send_json(error.status, {"error": {"message": error.message}})
        except Exception as error:
            self._send_download_error(error)
        finally:
            if acquired:
                self.app_server.download_slots.release()
        if response_payload is not None:
            self.send_json(200, response_payload)

    def _handle_register(self) -> None:
        if not self._admin_rate_allowed():
            return
        if not self.app_server.download_directory or not self.app_server.registration_directory:
            self.send_json(503, {"error": {"message": "Registration is not configured"}})
            return
        response_payload = None
        try:
            payload = self._admin_payload({"model", "filename", "sha256", "confirm"})
            if payload.get("confirm") is not True:
                raise RequestError(400, "Explicit registration confirmation is required")
            model = payload.get("model")
            filename = payload.get("filename")
            sha256 = payload.get("sha256")
            if not _valid_model_id(model):
                raise RequestError(400, "Invalid model ID")
            if not _valid_download_filename(filename):
                raise RequestError(400, "Invalid artifact filename")
            if not _valid_sha256(sha256):
                raise RequestError(400, "Invalid SHA-256 digest")
            artifact = _resolved_artifact(self.app_server.download_directory, filename)
            actual = _file_sha256(artifact)
            if not hmac.compare_digest(actual, sha256.lower()):
                raise RequestError(409, "Artifact hash does not match")
            _write_registration_manifest(
                self.app_server.registration_directory, model, filename, actual
            )
            response_payload = {
                "ok": True,
                "model": model,
                "filename": filename,
                "sha256": actual,
                "status": "pending_operator_review",
                "applied": False,
            }
        except RequestError as error:
            self.send_json(error.status, {"error": {"message": error.message}})
        except (OSError, ValueError, RuntimeError):
            self.send_json(502, {"error": {"message": "Registration could not be prepared"}})
        if response_payload is not None:
            self.send_json(200, response_payload)

    def _handle_chat(self) -> None:
        if not self.app_server.rate_limiter.allow():
            self.send_json(
                429,
                {"error": {"message": "Too many requests"}},
                {"Retry-After": "1"},
            )
            return
        acquired = False
        try:
            # Validate and bound the body before consuming a chat slot.
            payload = self._clean_chat_payload(self._read_json_body())
            if not self.app_server.chat_slots.acquire(blocking=False):
                self.send_json(
                    503,
                    {"error": {"message": "The local model is busy"}},
                    {"Retry-After": "1"},
                )
                return
            acquired = True
            request_started = time.monotonic()
            connection, response = self.app_server.upstream.open_chat(payload)
            try:
                self._stream_response(
                    connection, response, model=payload["model"], started=request_started
                )
            finally:
                response.close()
                connection.close()
        except RequestError as error:
            self.send_json(error.status, {"error": {"message": error.message}})
        except UpstreamError:
            self.send_json(
                502, {"error": {"message": "The local model service could not complete the request"}}
            )
        except (ValueError, UnicodeError):
            self.send_json(
                502, {"error": {"message": "The local model service could not complete the request"}}
            )
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        finally:
            if acquired:
                self.app_server.chat_slots.release()

    def _stream_response(
        self,
        connection: HTTPConnection,
        response: HTTPResponse,
        *,
        model: str,
        started: float,
    ) -> None:
        total_bytes = 0
        first_byte = None
        chunks = 0
        deadline = started + MAX_STREAM_SECONDS
        try:
            self._start_response(
                200,
                "text/event-stream; charset=utf-8",
                extra_headers={"X-Accel-Buffering": "no"},
            )
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or total_bytes >= MAX_STREAM_BYTES:
                    break
                self.app_server.upstream._set_timeout(
                    connection,
                    deadline,
                    UPSTREAM_STREAM_IDLE_TIMEOUT,
                    response=response,
                )
                chunk = response.read1(16_384)
                if not chunk:
                    break
                if first_byte is None:
                    first_byte = time.monotonic()
                chunks += 1
                total_bytes += len(chunk)
                if total_bytes > MAX_STREAM_BYTES or time.monotonic() >= deadline:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (UpstreamError, BrokenPipeError, ConnectionResetError, OSError, HTTPException, ValueError):
            # The client may disconnect; there is no safe way to send an error
            # after streaming headers have already been written.
            self.close_connection = True
        finally:
            self.app_server.metrics.record_chat(
                model=model,
                started=started,
                first_byte=first_byte,
                ended=time.monotonic(),
                chunks=chunks,
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Private local inference proxy")
    parser.add_argument("--port", type=int, help="loopback TCP port (default: 8765)")
    args = parser.parse_args(argv)
    try:
        config = Config.from_env()
        if args.port is not None:
            config = replace(config, listen_port=_port(args.port, "listen port"))
    except ValueError as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 2

    try:
        server = InferenceServer((config.listen_host, config.listen_port), config)
    except ValueError as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 2
    except OSError:
        print("Could not bind the loopback listener", file=sys.stderr)
        return 1
    print(
        f"Local Inference listening on {config.listen_host}:{config.listen_port}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
