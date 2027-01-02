"""Small, fail-closed HTTP downloader for approved model artifacts.

The public entry point is :class:`Downloader`.  It deliberately does not know
about the inference server or any client API.  All network URLs are HTTPS and
must be approved by exact URL (after only case normalization of the scheme and
network location).  In particular, HTTP, URL user-info, fragments, and
non-default ports are rejected rather than silently normalized.

Hugging Face repository URLs have the form::

    https://huggingface.co/<namespace>/<repo>/resolve/<revision>/<path>

The initial URL must still be explicitly approved.  A Hugging Face response may
redirect to the known Hugging Face CDN hosts listed below because their signed
redirect URLs cannot be known when the initial source is approved.  Redirects
to other hosts are rejected for Hugging Face downloads.  Generic downloads
require a SHA-256 digest and every redirect target must also be explicitly
approved.

The optional ``opener``, ``resolver``, and ``environment`` arguments are
dependency-injection hooks for deterministic local tests.  They are trusted
code/configuration, not a way for an untrusted client to relax URL policy.  A
custom opener must not follow redirects automatically; the downloader handles
redirects itself.  Production callers should normally leave these at defaults.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import math
import os
import re
import socket
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping


HF_HOST = "huggingface.co"
# These are redirect destinations, not sources that receive the HF token.
HF_CDN_HOSTS = frozenset(
    {"cdn-lfs.huggingface.co", "cas-bridge.xethub.hf.co"}
)
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_BYTES = 10 * 1024**3
DEFAULT_MAX_REDIRECTS = 5
_CHUNK_SIZE = 64 * 1024
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class DownloadError(Exception):
    """Base class for errors safe to return to a caller."""


class ApprovalError(DownloadError):
    """The source or redirect was not explicitly approved."""


class URLPolicyError(DownloadError):
    """A URL violated the HTTPS, path, or redirect policy."""


class SSRFError(URLPolicyError):
    """A URL resolved to a non-public address."""


class HashMismatchError(DownloadError):
    """The downloaded bytes did not match the required SHA-256 digest."""


class DownloadSizeError(DownloadError):
    """The response exceeded the configured byte limit."""


class DownloadTimeoutError(DownloadError):
    """A network operation exceeded the configured timeout."""


class DownloadHTTPError(DownloadError):
    """The upstream returned a non-success HTTP status."""

    def __init__(self, status: int):
        self.status = status
        super().__init__(f"upstream returned HTTP {status}")


class DestinationError(DownloadError):
    """The destination directory or filename is unsafe or unusable."""


class DownloadIOError(DownloadError):
    """A local temporary file could not be written or installed."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Make urllib return redirect responses instead of following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection to a validated IP, verifying the TLS name as the host.

    Connecting to the IP validated by ``_check_ssrf`` (instead of letting the
    HTTP stack resolve the hostname again) closes the DNS-rebinding window
    between the SSRF check and the actual connection.
    """

    def __init__(self, connect_host, port, *, sni_hostname, timeout, context):
        super().__init__(connect_host, port=port, timeout=timeout, context=context)
        self._sni_hostname = sni_hostname

    def connect(self):
        sock = socket.create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        self.sock = self._context.wrap_socket(
            sock, server_hostname=self._sni_hostname
        )


def _decode_path(path: str) -> str:
    """Return a repeatedly decoded path, rejecting traversal and ambiguity.

    Encoded slashes and backslashes are rejected because different URL and
    filesystem decoders can disagree about them.  Repeated decoding also
    catches double-encoded dot segments.  This is intentionally conservative:
    ordinary percent-encoded filenames such as spaces still work.
    """

    current = path
    for _ in range(5):
        if "\x00" in current or "\\" in current:
            raise URLPolicyError("URL path contains an unsafe character")
        if any(part in {".", ".."} for part in current.split("/")):
            raise URLPolicyError("URL path contains a dot segment")
        try:
            decoded = urllib.parse.unquote(current, errors="strict")
        except (UnicodeDecodeError, ValueError):
            raise URLPolicyError("URL path has invalid percent encoding") from None
        if decoded == current:
            return current
        if "\x00" in decoded or "\\" in decoded:
            raise URLPolicyError("URL path contains an unsafe character")
        if decoded.count("/") != current.count("/"):
            raise URLPolicyError("encoded URL path separators are not allowed")
        if any(part in {".", ".."} for part in decoded.split("/")):
            raise URLPolicyError("URL path contains a dot segment")
        current = decoded
    raise URLPolicyError("URL path has excessive percent encoding")


def _canonical_url(url: str) -> str:
    """Validate and canonicalize an approved HTTPS URL without following it."""

    if not isinstance(url, str) or not url:
        raise URLPolicyError("source URL must be a non-empty string")
    if any(character.isspace() or ord(character) < 32 for character in url):
        raise URLPolicyError("source URL contains whitespace or control characters")
    try:
        parts = urllib.parse.urlsplit(url)
        # Accessing these properties also validates malformed ports and IPv6.
        hostname = parts.hostname
        port = parts.port
        username = parts.username
        password = parts.password
    except ValueError:
        raise URLPolicyError("source URL is malformed") from None
    if parts.scheme.lower() != "https":
        raise URLPolicyError("only HTTPS source URLs are allowed")
    if not parts.netloc or not hostname:
        raise URLPolicyError("source URL must include a host")
    if username is not None or password is not None:
        raise URLPolicyError("URL user-info is not allowed")
    if parts.fragment:
        raise URLPolicyError("URL fragments are not allowed")
    if port not in (None, 443):
        raise URLPolicyError("only HTTPS port 443 is allowed")
    if "\\" in parts.netloc or "%" in parts.netloc:
        raise URLPolicyError("source URL host is malformed")
    _decode_path(parts.path)
    # Keep path and query byte-for-byte.  In particular, do not normalize dot
    # segments or query ordering: approval is an exact source decision.
    return urllib.parse.urlunsplit(
        ("https", parts.netloc.lower(), parts.path, parts.query, "")
    )


def _is_hf_repository_url(url: str) -> bool:
    """Whether *url* is the supported Hugging Face resolve URL shape."""

    parts = urllib.parse.urlsplit(url)
    if parts.hostname != HF_HOST:
        return False
    # Do not decode these segments for classification.  An encoded "resolve"
    # is not treated as the special Hugging Face repository form.
    segments = parts.path.split("/")
    return (
        len(segments) >= 6
        and segments[0] == ""
        and bool(segments[1])
        and bool(segments[2])
        and segments[3] == "resolve"
        and bool(segments[4])
        and all(bool(segment) for segment in segments[5:])
    )


def _validate_filename(filename: str) -> None:
    """Require one safe basename, independent of the host OS."""

    if not isinstance(filename, str) or not filename:
        raise DestinationError("filename must be a non-empty string")
    if filename in {".", ".."}:
        raise DestinationError("filename must not be a dot segment")
    if any(character in filename for character in ("/", "\\", "\x00")):
        raise DestinationError("filename must not contain path separators")
    if any(ord(character) < 32 or ord(character) == 127 for character in filename):
        raise DestinationError("filename contains control characters")
    try:
        filename_size = len(filename.encode("utf-8"))
    except UnicodeEncodeError:
        raise DestinationError("filename is not valid Unicode") from None
    if filename_size > 255:
        raise DestinationError("filename is too long")


def _filename_from_url(url: str) -> str:
    path = _decode_path(urllib.parse.urlsplit(url).path)
    filename = path.rsplit("/", 1)[-1]
    _validate_filename(filename)
    return filename


def _normalize_sha256(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise DownloadError("expected_sha256 must be 64 hexadecimal characters")
    return value.lower()


def _response_status(response: Any) -> int:
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", None)
    if status is None and hasattr(response, "getcode"):
        status = response.getcode()
    if not isinstance(status, int):
        raise DownloadError("upstream returned an invalid HTTP response")
    return status


def _close_response(response: Any) -> None:
    if response is None:
        return
    try:
        response.close()
    except Exception:
        # Closing is best-effort and must not hide the original download error.
        pass


def _content_length(response: Any) -> int | None:
    headers = response.headers
    get_all = getattr(headers, "get_all", None)
    values = get_all("Content-Length", []) if get_all is not None else []
    if not values:
        value = headers.get("Content-Length")
        values = [] if value is None else [value]
    if not values:
        return None
    if len(values) != 1:
        raise DownloadError("upstream returned ambiguous Content-Length headers")
    value = str(values[0]).strip()
    if not value.isdigit():
        raise DownloadError("upstream returned an invalid Content-Length header")
    if headers.get("Transfer-Encoding"):
        raise DownloadError("upstream returned ambiguous response framing")
    return int(value)


class Downloader:
    """Download explicitly approved files with fail-closed network policy.

    ``approved_sources`` is required and contains exact canonical HTTPS URLs.
    Every download, including Hugging Face sources, requires
    ``expected_sha256``; the digest is always verified before installation.
    ``destination_dir`` is a trusted local directory; the filename
    is always a single basename derived from the URL or supplied explicitly.

    The token is read only from ``hf_token_env`` (default ``HF_TOKEN``) when an
    approved Hugging Face repository request is made to ``huggingface.co``.
    It is sent as a Bearer header only on that same origin, never on CDN or
    cross-origin redirects, and is never included in errors or logs.  If the
    variable is absent or empty, public Hugging Face downloads remain possible.

    ``timeout`` applies to connection and individual socket reads.  The
    independent ``total_timeout`` bounds the complete download, including
    redirects and trickled response bodies.  ``max_bytes`` limits both declared
    and actual bytes.
    Temporary files are created in the destination directory and installed with
    ``os.replace`` only after the response and optional digest are verified.
    """

    def __init__(
        self,
        approved_sources: Iterable[str],
        *,
        hf_token_env: str = "HF_TOKEN",
        timeout: float = DEFAULT_TIMEOUT,
        total_timeout: float = 3600.0,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        opener: Callable[[urllib.request.Request, float], Any] | None = None,
        resolver: Callable[[str, int], Iterable[Any]] | None = None,
        environment: Mapping[str, str] | None = None,
    ):
        if isinstance(approved_sources, (str, bytes)):
            raise ValueError("approved_sources must be an iterable of URLs")
        try:
            sources = tuple(approved_sources)
        except TypeError:
            raise ValueError("approved_sources must be an iterable of URLs") from None
        if not sources:
            raise ValueError("approved_sources must not be empty")
        canonical_sources = set()
        for source in sources:
            canonical = _canonical_url(source)
            if urllib.parse.urlsplit(canonical).hostname == HF_HOST and not _is_hf_repository_url(
                canonical
            ):
                raise ValueError("Hugging Face approvals must use repository resolve URLs")
            canonical_sources.add(canonical)
        self._approved_sources = frozenset(canonical_sources)
        if not isinstance(hf_token_env, str) or not _ENV_NAME_RE.fullmatch(hf_token_env):
            raise ValueError("hf_token_env must be a valid environment variable name")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be a positive number")
        try:
            timeout_value = float(timeout)
        except (OverflowError, ValueError):
            raise ValueError("timeout must be a positive number") from None
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError("timeout must be a positive number")
        if isinstance(total_timeout, bool) or not isinstance(total_timeout, (int, float)):
            raise ValueError("total_timeout must be a positive number")
        try:
            total_timeout_value = float(total_timeout)
        except (OverflowError, ValueError):
            raise ValueError("total_timeout must be a positive number") from None
        if not math.isfinite(total_timeout_value) or total_timeout_value <= 0:
            raise ValueError("total_timeout must be a positive number")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        if (
            isinstance(max_redirects, bool)
            or not isinstance(max_redirects, int)
            or max_redirects < 0
        ):
            raise ValueError("max_redirects must be a non-negative integer")
        self.hf_token_env = hf_token_env
        self.timeout = timeout_value
        self.total_timeout = total_timeout_value
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self._environment = os.environ if environment is None else environment
        self._resolver = resolver or self._default_resolver
        # Custom openers are test hooks; production downloads dial the IP
        # validated by _check_ssrf so DNS cannot rebind between check and
        # connect.
        self._pinned = opener is None
        if opener is None:
            self._opener = None
        else:
            self._opener = opener

    @staticmethod
    def _default_resolver(host: str, port: int) -> Iterable[Any]:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)

    def _check_ssrf(self, url: str) -> None:
        """Resolve every address and fail closed unless all are public."""

        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        if not host:
            raise URLPolicyError("source URL has no host")
        port = parts.port or 443
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            addresses = [literal]
        else:
            # localhost names are rejected even if a test/custom resolver is
            # accidentally configured to return a public address for them.
            normalized_host = host.rstrip(".").lower()
            if normalized_host == "localhost" or normalized_host.endswith(".localhost"):
                raise SSRFError("loopback source hosts are not allowed")
            try:
                infos = self._resolver(host, port)
                raw_addresses = [info[4][0] for info in infos]
            except (OSError, TypeError, IndexError, KeyError):
                raise URLPolicyError("approved source host could not be resolved") from None
            if not raw_addresses:
                raise URLPolicyError("approved source host did not resolve")
            addresses = []
            for raw_address in raw_addresses:
                try:
                    # IPv6 scoped addresses are not needed for this downloader.
                    addresses.append(
                        ipaddress.ip_address(str(raw_address).split("%", 1)[0])
                    )
                except ValueError:
                    raise URLPolicyError("approved source host resolved invalidly") from None
        for address in addresses:
            if not address.is_global:
                raise SSRFError("source host resolves to a non-public address")

    def _validate_redirect(self, target: str, hf_initial: bool) -> None:
        """Apply source approval rules to one manually followed redirect."""

        parts = urllib.parse.urlsplit(target)
        if hf_initial:
            if parts.hostname == HF_HOST:
                if not _is_hf_repository_url(target) or target not in self._approved_sources:
                    raise ApprovalError("Hugging Face redirect target is not approved")
                return
            if parts.hostname in HF_CDN_HOSTS and parts.path not in {"", "/"}:
                # Signed CDN URLs are necessarily dynamic.  The initial HF URL
                # was approved, and no authorization header is sent to CDN hosts.
                return
            raise ApprovalError("Hugging Face redirect left the approved HF trust boundary")
        if target not in self._approved_sources:
            raise ApprovalError("redirect target is not explicitly approved")

    def _headers_for(self, url: str, hf_initial: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/octet-stream",
            "User-Agent": "local-inference-downloader/1.0",
        }
        if not hf_initial or urllib.parse.urlsplit(url).hostname != HF_HOST:
            return headers
        token = self._environment.get(self.hf_token_env)
        if token is None or token == "":
            return headers
        if not isinstance(token, str) or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in token
        ):
            # Do not include the token or its value in this error.
            raise DownloadError("Hugging Face token environment variable is invalid")
        headers["Authorization"] = f"Bearer {token}"
        return headers

    def _open_pinned(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        """Open *url* against the first address validated by _check_ssrf."""
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        if not host:
            raise URLPolicyError("source URL has no host")
        port = parts.port or 443
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            address = str(literal)
        else:
            try:
                infos = self._resolver(host, port)
            except (OSError, TypeError, IndexError, KeyError):
                raise URLPolicyError("approved source host could not be resolved") from None
            if not infos:
                raise URLPolicyError("approved source host did not resolve")
            try:
                address = str(infos[0][4][0]).split("%", 1)[0]
            except (IndexError, KeyError, TypeError, ValueError):
                raise URLPolicyError("approved source host resolved invalidly") from None
            try:
                if not ipaddress.ip_address(address).is_global:
                    raise SSRFError("source host resolves to a non-public address")
            except ValueError:
                raise URLPolicyError("approved source host resolved invalidly") from None
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        connection = _PinnedHTTPSConnection(
            address,
            port,
            sni_hostname=host,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        try:
            connection.request(
                "GET",
                path,
                headers={**headers, "Host": host_header, "Connection": "close"},
            )
            response = connection.getresponse()
        except (socket.timeout, TimeoutError):
            connection.close()
            raise DownloadTimeoutError("network connection or read timed out") from None
        except (ssl.SSLError, http.client.HTTPException, OSError, ValueError):
            connection.close()
            raise DownloadError("network request failed") from None
        status = _response_status(response)
        if status not in REDIRECT_STATUSES and status != 200:
            _close_response(response)
            raise DownloadHTTPError(status)
        return response

    def _open(self, url: str, headers: dict[str, str], timeout: float) -> Any:
        if self._pinned:
            return self._open_pinned(url, headers, timeout)
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            return self._opener(request, timeout)
        except urllib.error.HTTPError as error:
            if error.code in REDIRECT_STATUSES:
                return error
            _close_response(error)
            raise DownloadHTTPError(error.code) from None
        except (socket.timeout, TimeoutError):
            raise DownloadTimeoutError("network connection or read timed out") from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, (socket.timeout, TimeoutError)):
                raise DownloadTimeoutError("network connection or read timed out") from None
            raise DownloadError("network request failed") from None
        except (http.client.HTTPException, OSError, ValueError):
            raise DownloadError("network request failed") from None

    def _prepare_destination(
        self, destination_dir: str | os.PathLike[str], url: str, filename: str | None
    ) -> tuple[Path, Path]:
        if filename is None:
            filename = _filename_from_url(url)
        _validate_filename(filename)
        try:
            root = Path(destination_dir).expanduser()
            if root.is_symlink():
                raise DestinationError("destination directory must not be a symlink")
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            root = root.resolve(strict=True)
            if root.is_symlink():
                raise DestinationError("destination directory must not be a symlink")
            root.chmod(0o700)
        except DestinationError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError):
            raise DestinationError("destination directory could not be prepared") from None
        if not root.is_dir():
            raise DestinationError("destination path is not a directory")
        final = root / filename
        # The basename check above makes this a lexical containment check too;
        # retain it as a guard against future changes to filename handling.
        if final.parent != root or final.name != filename:
            raise DestinationError("destination escapes the approved directory")
        if final.exists() and final.is_dir():
            raise DestinationError("destination filename refers to a directory")
        return root, final

    def _receive(
        self,
        response: Any,
        root: Path,
        final: Path,
        expected_sha256: str | None,
        deadline: float,
    ) -> Path:
        declared_length = _content_length(response)
        if declared_length is not None and declared_length > self.max_bytes:
            raise DownloadSizeError("response exceeds the configured size limit")
        hasher = hashlib.sha256() if expected_sha256 is not None else None
        received = 0
        temporary_name: str | None = None
        try:
            try:
                output = tempfile.NamedTemporaryFile(
                    mode="wb", dir=root, prefix=".downloader-", delete=False
                )
            except OSError:
                raise DownloadIOError("could not create a temporary download file") from None
            temporary_name = output.name
            with output:
                while True:
                    if time.monotonic() >= deadline:
                        raise DownloadTimeoutError("total download deadline exceeded")
                    remaining = self.max_bytes - received
                    try:
                        chunk = response.read(min(_CHUNK_SIZE, remaining + 1))
                    except (socket.timeout, TimeoutError):
                        raise DownloadTimeoutError("network read timed out") from None
                    except urllib.error.URLError as error:
                        if isinstance(error.reason, (socket.timeout, TimeoutError)):
                            raise DownloadTimeoutError("network read timed out") from None
                        raise DownloadError("network response failed") from None
                    except (http.client.HTTPException, OSError, ValueError):
                        raise DownloadError("network response was incomplete") from None
                    if time.monotonic() >= deadline:
                        raise DownloadTimeoutError("total download deadline exceeded")
                    if chunk is None:
                        raise DownloadError("upstream returned no response data")
                    if not chunk:
                        break
                    if not isinstance(chunk, bytes):
                        raise DownloadError("upstream returned a non-binary response")
                    if len(chunk) > remaining:
                        raise DownloadSizeError("response exceeds the configured size limit")
                    if declared_length is not None and received + len(chunk) > declared_length:
                        raise DownloadError("response exceeds its declared Content-Length")
                    try:
                        output.write(chunk)
                    except OSError:
                        raise DownloadIOError("could not write the temporary download") from None
                    if hasher is not None:
                        hasher.update(chunk)
                    received += len(chunk)
                if declared_length is not None and received != declared_length:
                    raise DownloadError("response ended before Content-Length bytes arrived")
                try:
                    output.flush()
                    os.fsync(output.fileno())
                except OSError:
                    raise DownloadIOError("could not flush the temporary download") from None
            if hasher is not None and hasher.hexdigest() != expected_sha256:
                raise HashMismatchError("SHA-256 mismatch; download was not installed")
            try:
                os.replace(temporary_name, final)
            except OSError:
                raise DownloadIOError("could not atomically install the download") from None
            temporary_name = None
            return final
        finally:
            if temporary_name is not None:
                try:
                    os.unlink(temporary_name)
                except OSError:
                    pass

    def download(
        self,
        url: str,
        destination_dir: str | os.PathLike[str],
        *,
        expected_sha256: str | None = None,
        filename: str | None = None,
    ) -> Path:
        """Download *url* into *destination_dir* and return the installed path.

        No response is installed on approval, redirect, HTTP, size, timeout,
        hash, or local I/O failure.  Existing destination files are left
        untouched until the final atomic replacement.
        """

        current_url = _canonical_url(url)
        if current_url not in self._approved_sources:
            raise ApprovalError("source URL is not in the explicit allowlist")
        hf_initial = _is_hf_repository_url(current_url)
        if expected_sha256 is None:
            raise ApprovalError("an explicit SHA-256 digest is required for every download")
        expected = _normalize_sha256(expected_sha256)
        root, final = self._prepare_destination(destination_dir, current_url, filename)
        seen: set[str] = set()
        redirects_followed = 0
        deadline = time.monotonic() + self.total_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DownloadTimeoutError("total download deadline exceeded")
            if current_url in seen:
                raise URLPolicyError("redirect loop detected")
            seen.add(current_url)
            self._check_ssrf(current_url)
            response = None
            try:
                response = self._open(
                    current_url,
                    self._headers_for(current_url, hf_initial),
                    min(self.timeout, remaining),
                )
                status = _response_status(response)
                if status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise URLPolicyError("redirect response has no Location header")
                    target = _canonical_url(urllib.parse.urljoin(current_url, location))
                    self._validate_redirect(target, hf_initial)
                    if redirects_followed >= self.max_redirects:
                        raise DownloadError("too many redirects")
                    if target in seen:
                        raise URLPolicyError("redirect loop detected")
                    redirects_followed += 1
                    current_url = target
                    continue
                if status != 200:
                    raise DownloadHTTPError(status)
                return self._receive(response, root, final, expected, deadline)
            except DownloadError:
                raise
            except (socket.timeout, TimeoutError):
                raise DownloadTimeoutError("network connection or read timed out") from None
            except urllib.error.URLError as error:
                if isinstance(error.reason, (socket.timeout, TimeoutError)):
                    raise DownloadTimeoutError("network connection or read timed out") from None
                raise DownloadError("network request failed") from None
            except (http.client.HTTPException, OSError, ValueError):
                raise DownloadError("network request failed") from None
            finally:
                _close_response(response)


__all__ = [
    "ApprovalError",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_REDIRECTS",
    "DEFAULT_TIMEOUT",
    "DestinationError",
    "DownloadError",
    "DownloadHTTPError",
    "DownloadIOError",
    "DownloadSizeError",
    "DownloadTimeoutError",
    "Downloader",
    "HashMismatchError",
    "SSRFError",
    "URLPolicyError",
]
