"""Allow-listed, SSRF-resistant HTTP(S) fetching for post-processing sources.

Every hop (the submitted URL and each redirect target) is checked against the
host allow-list, and every DNS answer is checked against private/internal
address ranges before connecting. The connection is pinned to the vetted IP
address while TLS still verifies the certificate against the hostname, so a
DNS answer that changes between the check and the connection (DNS rebinding)
cannot redirect the request to an internal address.

Deliberately not supported: proxies (HTTP(S)_PROXY are ignored), credentials
in URLs, content encodings (identity is requested), and non-HTTP schemes.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urljoin, urlsplit

DEFAULT_PORTS = {"http": 80, "https": 443}
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_URL_LENGTH = 2048


class SourceHostNotAllowed(ValueError):
    """The URL's scheme, host or port is outside the configured allow-list."""


class InvalidSourceUrl(ValueError):
    """The URL is malformed or uses an unsupported form (credentials, etc.)."""


class SourceFetchError(Exception):
    """The source could not be downloaded; only that image fails."""

    def __init__(self, message: str, *, code: str = "SOURCE_FETCH_FAILED"):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class HostRule:
    host: str
    port: int | None = None
    subdomains: bool = False

    def matches(self, host: str, port: int, scheme: str) -> bool:
        # `*.example.com` means subdomains only, not the apex itself.
        host_ok = host.endswith("." + self.host) if self.subdomains else host == self.host
        port_ok = port == self.port if self.port is not None else port == DEFAULT_PORTS[scheme]
        return host_ok and port_ok


def parse_allowed_hosts(value: str | None) -> tuple[HostRule, ...]:
    """Parse WPA_POSTPROCESSING_ALLOWED_HOSTS.

    Comma- or whitespace-separated entries: `cdn.example.com` (default port),
    `minio.example.com:9000` (that port only) or `*.example.com` (any
    subdomain, not the apex). Schemes and paths are rejected so a mistaken
    entry fails loudly at startup instead of silently allowing nothing.
    """
    rules: list[HostRule] = []
    for raw in (value or "").replace(",", " ").split():
        entry = raw.strip().lower().rstrip(".")
        if "/" in entry or "@" in entry:
            raise ValueError(f"Invalid allowed-host entry '{raw}': use a host name, optionally with :port.")
        subdomains = entry.startswith("*.")
        if subdomains:
            entry = entry[2:]
        host, port = entry, None
        if entry.count(":") == 1:
            host, port_text = entry.split(":")
            if not port_text.isdigit() or not 0 < int(port_text) < 65536:
                raise ValueError(f"Invalid port in allowed-host entry '{raw}'.")
            port = int(port_text)
        if not host or not all(c.isalnum() or c in ".-" for c in host):
            raise ValueError(f"Invalid allowed-host entry '{raw}'.")
        rules.append(HostRule(host, port, subdomains))
    return tuple(rules)


@dataclass(frozen=True)
class SourceTarget:
    url: str
    scheme: str
    host: str
    port: int
    request_target: str


@dataclass(frozen=True)
class UrlPolicy:
    allowed_hosts: tuple[HostRule, ...] = ()
    allow_http: bool = False

    def check(self, url: str) -> SourceTarget:
        if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
            raise InvalidSourceUrl("Image URLs must be non-empty strings of at most 2048 characters.")
        if any(ord(c) < 33 for c in url):
            raise InvalidSourceUrl("Image URLs must not contain whitespace or control characters.")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise InvalidSourceUrl("The image URL is malformed.") from exc
        scheme = parts.scheme.lower()
        if scheme not in ("https", "http"):
            raise InvalidSourceUrl("Image URLs must use HTTPS.")
        if scheme == "http" and not self.allow_http:
            raise SourceHostNotAllowed("Plain HTTP image URLs are not allowed; use HTTPS.")
        if parts.username is not None or parts.password is not None:
            raise InvalidSourceUrl("Image URLs must not contain credentials.")
        host = (parts.hostname or "").rstrip(".")
        if not host:
            raise InvalidSourceUrl("The image URL has no host.")
        effective_port = port or DEFAULT_PORTS[scheme]
        if not any(rule.matches(host, effective_port, scheme) for rule in self.allowed_hosts):
            raise SourceHostNotAllowed(f"The host '{host}' is not on the post-processing source allow-list.")
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        return SourceTarget(url, scheme, host, effective_port, target)


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float, context: ssl.SSLContext):
        super().__init__(host, port, timeout=timeout, context=context)
        self._address = address
        self._ssl_context = context

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        # Certificate and hostname are verified against the requested host,
        # not the pinned address.
        self.sock = self._ssl_context.wrap_socket(sock, server_hostname=self.host)


Resolver = Callable[..., list]


class SafeFetcher:
    def __init__(
        self,
        policy: UrlPolicy,
        *,
        max_bytes: int,
        timeout: float = 30.0,
        max_redirects: int = 5,
        allow_private: bool = False,
        resolver: Resolver = socket.getaddrinfo,
        ssl_context: ssl.SSLContext | None = None,
    ):
        self.policy = policy
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.max_redirects = max_redirects
        self.allow_private = allow_private
        self.resolver = resolver
        self.ssl_context = ssl_context or ssl.create_default_context()

    def _resolve(self, target: SourceTarget) -> str:
        try:
            answers = self.resolver(target.host, target.port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise SourceFetchError(f"Could not resolve '{target.host}'.") from exc
        addresses = [answer[4][0] for answer in answers]
        if not addresses:
            raise SourceFetchError(f"Could not resolve '{target.host}'.")
        if not self.allow_private:
            try:
                blocked = [a for a in addresses if not _is_public(a)]
            except ValueError as exc:
                raise SourceFetchError(f"'{target.host}' resolved to an invalid address.") from exc
            if blocked:
                # Any non-public answer blocks the host: picking only the
                # public answers would still let an attacker race the choice.
                raise SourceFetchError(f"'{target.host}' resolves to a private or internal network address.", code="SOURCE_HOST_NOT_ALLOWED")
        return addresses[0]

    def fetch(self, url: str) -> bytes:
        deadline = time.monotonic() + self.timeout * 2
        current = url
        for hop in range(self.max_redirects + 1):
            try:
                target = self.policy.check(current)
            except SourceHostNotAllowed as exc:
                raise SourceFetchError(f"Redirect rejected: {exc}" if hop else str(exc), code="SOURCE_HOST_NOT_ALLOWED") from exc
            except InvalidSourceUrl as exc:
                raise SourceFetchError(f"Redirect rejected: {exc}" if hop else str(exc)) from exc
            address = self._resolve(target)
            connection: http.client.HTTPConnection
            if target.scheme == "https":
                connection = _PinnedHTTPSConnection(target.host, target.port, address, self.timeout, self.ssl_context)
            else:
                connection = _PinnedHTTPConnection(target.host, target.port, address, self.timeout)
            try:
                connection.request("GET", target.request_target, headers={
                    "User-Agent": "wpa-postprocessing/1",
                    "Accept": "image/png,image/jpeg,image/webp,*/*;q=0.1",
                    "Accept-Encoding": "identity",
                })
                response = connection.getresponse()
                if response.status in REDIRECT_STATUSES:
                    location = response.getheader("Location")
                    if not location:
                        raise SourceFetchError(f"HTTP {response.status} redirect without a Location header.")
                    current = urljoin(current, location)
                    continue
                if response.status != 200:
                    raise SourceFetchError(f"HTTP {response.status} from the source host.")
                declared = response.getheader("Content-Length")
                if declared and declared.isdigit() and int(declared) > self.max_bytes:
                    raise SourceFetchError(f"The source is larger than the {self.max_bytes}-byte limit.", code="FILE_LIMIT_EXCEEDED")
                chunks: list[bytes] = []
                total = 0
                while True:
                    if time.monotonic() > deadline:
                        raise SourceFetchError("Timed out while downloading the source.")
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise SourceFetchError(f"The source is larger than the {self.max_bytes}-byte limit.", code="FILE_LIMIT_EXCEEDED")
                    chunks.append(chunk)
                if total == 0:
                    raise SourceFetchError("The source returned an empty body.")
                return b"".join(chunks)
            except SourceFetchError:
                raise
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                raise SourceFetchError(f"Could not download the source ({exc.__class__.__name__}).") from exc
            finally:
                connection.close()
        raise SourceFetchError(f"Too many redirects (more than {self.max_redirects}).")
