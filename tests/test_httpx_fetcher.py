"""Tests for the production HttpxManifestFetcher without the real httpx.

A tiny in-process stub implementing only the ``httpx.Client`` surface the
fetcher uses is injected into ``sys.modules`` before the fetcher imports
it, so the *production* request/response handling (status codes, ETag,
If-None-Match, Docker-Content-Digest, error mapping) runs against a real
localhost HTTP server using nothing but the standard library.
"""

import hashlib
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.admission.config import Settings  # noqa: E402
from app.admission.images import parse_image_reference  # noqa: E402
from app.admission.registry import (  # noqa: E402
    HttpxManifestFetcher,
    ManifestNotFound,
    RegistryError,
)

OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def canonical(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


INDEX_BODY = {
    "schemaVersion": 2,
    "mediaType": OCI_INDEX,
    "manifests": [],
}
INDEX_DIGEST = digest_of(canonical(INDEX_BODY))
INDEX_ETAG = '"' + INDEX_DIGEST + '"'


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        reference = parts[-1] if parts else ""
        inm = self.headers.get("If-None-Match")
        if reference == "boom":
            self.send_response(500)
            self.end_headers()
            return
        if reference != "v1":
            self.send_response(404)
            self.end_headers()
            return
        if inm == INDEX_ETAG:
            self.send_response(304)
            self.send_header("ETag", INDEX_ETAG)
            self.end_headers()
            return
        body = canonical(INDEX_BODY)
        self.send_response(200)
        self.send_header("Content-Type", OCI_INDEX)
        self.send_header("Docker-Content-Digest", INDEX_DIGEST)
        self.send_header("ETag", INDEX_ETAG)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _install_httpx_stub() -> types.ModuleType:
    """Build a minimal httpx-compatible module over urllib."""
    import urllib.error
    import urllib.request

    class HTTPError(Exception):
        pass

    class _Response:
        def __init__(self, status_code, headers, data):
            self.status_code = status_code
            self.headers = headers
            self._data = data

        def json(self):
            return json.loads(self._data.decode("utf-8"))

    class Client:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            req = urllib.request.Request(url, headers=headers or {})
            try:
                conn_resp = urllib.request.urlopen(req, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                data = exc.read()
                return _Response(exc.code, dict(exc.headers.items()), data)
            except OSError as exc:  # transport failure
                raise HTTPError(str(exc)) from exc
            with conn_resp:
                data = conn_resp.read()
                return _Response(
                    conn_resp.status, dict(conn_resp.headers.items()), data
                )

    stub = types.ModuleType("httpx")
    stub.Client = Client
    stub.HTTPError = HTTPError
    sys.modules["httpx"] = stub
    return stub


class HttpxFetcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls._saved_httpx = sys.modules.get("httpx")
        _install_httpx_stub()
        cls.settings = Settings(
            allowed_registries=("localhost:5000",),
            registry_upstream=f"http://127.0.0.1:{cls.port}",
            request_timeout=5.0,
            index_cache_size=4,
        )

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        if cls._saved_httpx is not None:
            sys.modules["httpx"] = cls._saved_httpx
        else:
            sys.modules.pop("httpx", None)

    def setUp(self):
        self.fetcher = HttpxManifestFetcher(self.settings)
        self.ref = parse_image_reference("localhost:5000/apps/demo:v1")

    def test_unconditional_fetch_returns_body_digest_and_strong_etag(self):
        result = self.fetcher(self.ref, "v1")
        self.assertFalse(result.not_modified)
        self.assertEqual(result.digest, INDEX_DIGEST)
        self.assertEqual(result.etag, INDEX_ETAG)
        self.assertEqual(result.manifest["mediaType"], OCI_INDEX)

    def test_conditional_hit_returns_304_without_body(self):
        result = self.fetcher(self.ref, "v1", INDEX_ETAG)
        self.assertTrue(result.not_modified)
        self.assertEqual(result.etag, INDEX_ETAG)
        self.assertIsNone(result.manifest)
        self.assertIsNone(result.digest)

    def test_conditional_miss_returns_full_body(self):
        result = self.fetcher(self.ref, "v1", '"sha256:stale"')
        self.assertFalse(result.not_modified)
        self.assertEqual(result.digest, INDEX_DIGEST)

    def test_404_maps_to_manifest_not_found(self):
        with self.assertRaises(ManifestNotFound):
            self.fetcher(self.ref, "missing")

    def test_500_maps_to_registry_error(self):
        with self.assertRaises(RegistryError):
            self.fetcher(self.ref, "boom")

    def test_transport_error_maps_to_registry_error(self):
        bad_settings = Settings(
            allowed_registries=("localhost:5000",),
            registry_upstream="http://127.0.0.1:1",  # nothing listens here
            request_timeout=1.0,
            index_cache_size=4,
        )
        with self.assertRaises(RegistryError) as ctx:
            HttpxManifestFetcher(bad_settings)(self.ref, "v1")
        self.assertIn("访问仓库失败", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
