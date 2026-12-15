"""Allow-list and SSRF protection for post-processing source URLs.

A local HTTP server stands in for the CDN; an injected resolver maps test host
names to addresses so DNS-based protections can be exercised without network.
"""
from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from preprocessing.service.source_fetch import (
    HostRule,
    InvalidSourceUrl,
    SafeFetcher,
    SourceFetchError,
    SourceHostNotAllowed,
    UrlPolicy,
    parse_allowed_hosts,
)

BODY = b"\x89PNG fake image bytes"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _redirect(self, location: str, status: int = 302):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        port = self.server.server_address[1]
        routes = {
            "/ok.png": lambda: self._body(BODY),
            "/redirect-same": lambda: self._redirect("/ok.png"),
            "/redirect-other-allowed": lambda: self._redirect(f"http://mirror.test:{port}/ok.png", 307),
            "/redirect-outside": lambda: self._redirect("http://evil.test/ok.png"),
            "/redirect-internal": lambda: self._redirect(f"http://internal.test:{port}/ok.png"),
            "/redirect-loop": lambda: self._redirect("/redirect-loop"),
            "/redirect-no-location": lambda: self._status(302),
            "/big": lambda: self._body(b"x" * 2048),
            "/big-undeclared": lambda: self._chunked(b"x" * 2048),
            "/empty": lambda: self._body(b""),
            "/host": lambda: self._body(self.headers["Host"].encode()),
        }
        routes.get(self.path, lambda: self._status(404))()

    def _body(self, data: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _chunked(self, data: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _status(self, code: int):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()


def resolver_for(mapping: dict[str, str]):
    def resolve(host, port, type=0, **_kwargs):
        if host not in mapping:
            raise socket.gaierror(f"unknown host {host}")
        family = socket.AF_INET6 if ":" in mapping[host] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (mapping[host], port))]
    return resolve


def fetcher(port: int, *, allow_private=True, mapping=None, max_bytes=1024, hosts=None):
    policy = UrlPolicy(allowed_hosts=parse_allowed_hosts(hosts or f"cdn.test:{port} mirror.test:{port} internal.test:{port}"), allow_http=True)
    return SafeFetcher(
        policy,
        max_bytes=max_bytes,
        timeout=5,
        allow_private=allow_private,
        resolver=resolver_for(mapping if mapping is not None else {"cdn.test": "127.0.0.1", "mirror.test": "127.0.0.1", "internal.test": "127.0.0.1"}),
    )


# ---- allow-list parsing and URL policy ---------------------------------------------------


def test_parse_allowed_hosts():
    assert parse_allowed_hosts("cdn.example.com, MINIO.example.com:9000 *.assets.example.com") == (
        HostRule("cdn.example.com"),
        HostRule("minio.example.com", 9000),
        HostRule("assets.example.com", None, True),
    )
    assert parse_allowed_hosts("") == ()
    for bad in ("https://cdn.example.com", "cdn.example.com/path", "user@cdn.example.com", "cdn.example.com:99999", "bad_host!"):
        with pytest.raises(ValueError):
            parse_allowed_hosts(bad)


def test_url_policy_enforces_scheme_host_port_and_rejects_credentials():
    policy = UrlPolicy(allowed_hosts=parse_allowed_hosts("cdn.example.com *.assets.example.com minio.example.com:9000"))
    assert policy.check("https://cdn.example.com/a/SKU;frontImage.png?v=1").request_target == "/a/SKU;frontImage.png?v=1"
    assert policy.check("https://img.assets.example.com/x.png").host == "img.assets.example.com"
    assert policy.check("https://minio.example.com:9000/x.png").port == 9000
    for url in (
        "https://evil.example.com/x.png",
        "https://assets.example.com/x.png",          # wildcard excludes the apex
        "https://cdn.example.com:8443/x.png",       # non-default port not listed
        "https://minio.example.com/x.png",          # listed port only
        "https://cdn.example.com.evil.test/x.png",
        "http://cdn.example.com/x.png",             # plain HTTP disabled by default
    ):
        with pytest.raises(SourceHostNotAllowed):
            policy.check(url)
    for url in ("ftp://cdn.example.com/x.png", "https://user:pw@cdn.example.com/x.png", "https:///x.png", "not a url", "", None, "https://cdn.example.com/" + "a" * 3000):
        with pytest.raises((InvalidSourceUrl, SourceHostNotAllowed)):
            policy.check(url)


def test_empty_allow_list_allows_nothing():
    with pytest.raises(SourceHostNotAllowed):
        UrlPolicy().check("https://cdn.example.com/x.png")


# ---- fetching ---------------------------------------------------------------------------


def test_fetches_allowed_url_with_original_host_header(server):
    assert fetcher(server).fetch(f"http://cdn.test:{server}/ok.png") == BODY
    assert fetcher(server).fetch(f"http://cdn.test:{server}/host") == f"cdn.test:{server}".encode()


def test_follows_redirects_only_within_the_allow_list(server):
    assert fetcher(server).fetch(f"http://cdn.test:{server}/redirect-same") == BODY
    assert fetcher(server).fetch(f"http://cdn.test:{server}/redirect-other-allowed") == BODY
    with pytest.raises(SourceFetchError) as exc:
        fetcher(server).fetch(f"http://cdn.test:{server}/redirect-outside")
    assert exc.value.code == "SOURCE_HOST_NOT_ALLOWED" and "Redirect rejected" in str(exc.value)


def test_redirect_to_allowed_name_resolving_to_private_address_is_blocked(server):
    # internal.test is on the allow-list but resolves to an internal address:
    # with private networks disallowed the redirect target is refused before connecting.
    mapping = {"cdn.test": "8.8.8.8", "internal.test": "10.0.0.5"}
    guarded = fetcher(server, allow_private=False, mapping=mapping)
    with pytest.raises(SourceFetchError) as exc:
        guarded._resolve(guarded.policy.check(f"http://internal.test:{server}/ok.png"))
    assert exc.value.code == "SOURCE_HOST_NOT_ALLOWED"


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "fd00::1", "::ffff:127.0.0.1", "224.0.0.1"])
def test_private_and_internal_addresses_are_blocked(server, address):
    guarded = fetcher(server, allow_private=False, mapping={"cdn.test": address})
    with pytest.raises(SourceFetchError) as exc:
        guarded.fetch(f"http://cdn.test:{server}/ok.png")
    assert exc.value.code == "SOURCE_HOST_NOT_ALLOWED"


def test_public_address_passes_the_resolution_check(server):
    guarded = fetcher(server, allow_private=False, mapping={"cdn.test": "93.184.216.34"})
    assert guarded._resolve(guarded.policy.check(f"http://cdn.test:{server}/ok.png")) == "93.184.216.34"


def test_mixed_public_and_private_answers_are_blocked(server):
    def resolve(host, port, type=0, **_):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port))]
    policy = UrlPolicy(allowed_hosts=parse_allowed_hosts(f"cdn.test:{server}"), allow_http=True)
    guarded = SafeFetcher(policy, max_bytes=1024, allow_private=False, resolver=resolve)
    with pytest.raises(SourceFetchError):
        guarded.fetch(f"http://cdn.test:{server}/ok.png")


@pytest.mark.parametrize("path,needle", [
    ("/missing", "HTTP 404"),
    ("/redirect-loop", "Too many redirects"),
    ("/redirect-no-location", "Location"),
    ("/empty", "empty"),
])
def test_fetch_failures_are_source_fetch_failed(server, path, needle):
    with pytest.raises(SourceFetchError) as exc:
        fetcher(server).fetch(f"http://cdn.test:{server}{path}")
    assert exc.value.code == "SOURCE_FETCH_FAILED"
    assert needle in str(exc.value)


@pytest.mark.parametrize("path", ["/big", "/big-undeclared"])
def test_size_limit_applies_to_declared_and_streamed_bodies(server, path):
    with pytest.raises(SourceFetchError) as exc:
        fetcher(server, max_bytes=1024).fetch(f"http://cdn.test:{server}{path}")
    assert exc.value.code == "FILE_LIMIT_EXCEEDED"


def test_unresolvable_host_and_refused_connection(server):
    with pytest.raises(SourceFetchError):
        fetcher(server, mapping={}).fetch(f"http://cdn.test:{server}/ok.png")
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    with pytest.raises(SourceFetchError) as exc:
        fetcher(server, hosts=f"cdn.test:{port}").fetch(f"http://cdn.test:{port}/ok.png")
    assert exc.value.code == "SOURCE_FETCH_FAILED"


# ---- staging configuration (minio.clouddeploy.in via deployment env only) ----------


@pytest.fixture
def staging_manager(tmp_path, monkeypatch):
    from preprocessing.service.app import build_postprocessing_manager_from_env

    for name in ("WPA_POSTPROCESSING_ALLOW_HTTP", "WPA_POSTPROCESSING_ALLOW_PRIVATE_NETWORKS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WPA_POSTPROCESSING_ALLOWED_HOSTS", "minio.clouddeploy.in")
    monkeypatch.setenv("WPA_POSTPROCESSING_DATA_DIR", str(tmp_path / "jobs"))
    manager = build_postprocessing_manager_from_env()
    yield manager
    manager.close()


def test_staging_allow_list_accepts_only_https_minio_objects(staging_manager):
    policy = staging_manager.url_policy
    target = policy.check("https://minio.clouddeploy.in/testing/48213_edited.png")
    assert (target.host, target.port, target.scheme) == ("minio.clouddeploy.in", 443, "https")
    with pytest.raises(SourceHostNotAllowed, match="HTTP"):
        policy.check("http://minio.clouddeploy.in/testing/a.png")            # HTTP stays disabled
    for url in (
        "https://cdn.example.com/testing/a.png",                              # not listed
        "https://evil.minio.clouddeploy.in/testing/a.png",                    # no wildcard was configured
        "https://minio.clouddeploy.in.evil.com/testing/a.png",                # look-alike suffix
        "https://clouddeploy.in/testing/a.png",                               # parent domain
        "https://minio.clouddeploy.in:9000/testing/a.png",                    # other port
    ):
        with pytest.raises(SourceHostNotAllowed):
            policy.check(url)


def test_staging_keeps_private_network_protection(staging_manager):
    fetcher = staging_manager.fetcher.__self__
    assert fetcher.allow_private is False and fetcher.policy.allow_http is False
    # Even the allow-listed staging host is refused if DNS points it inward.
    fetcher.resolver = lambda host, port, **_: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]
    with pytest.raises(SourceFetchError) as exc:
        fetcher.fetch("https://minio.clouddeploy.in/testing/a.png")
    assert exc.value.code == "SOURCE_HOST_NOT_ALLOWED"


def test_staging_host_is_not_hardcoded():
    # The staging host must come from deployment configuration only.
    from pathlib import Path

    service = Path(__file__).resolve().parents[1]
    for path in [*service.glob("*.py"), service / "Dockerfile"]:
        assert "clouddeploy" not in path.read_text(encoding="utf-8"), path
