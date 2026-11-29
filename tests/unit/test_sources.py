"""Explicit package pages resolve through uv without fetching wheel bytes."""

import hashlib
import http.client
import io
import json
from pathlib import Path
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import tomli_w

import wheelhouse


class PackagePages(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="wheelhouse-pages-")

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.pool = self.root / "wheels"

        self.pool.mkdir()
        self.project = self.root / "pyproject.toml"
        self.lock = self.root / "wheelhouse.lock"
        self.page = "https://raw.example/commit/simple/fixture.html"
        self.resources = {}
        self.requests = []

        self.declaration = {
            "project": {"dependencies": ["fixture[api]==1.0"]},
            "tool": {
                "wheelhouse": {
                    "index": "https://publisher.example/simple/",
                    "sources": {"FiXtUrE": {"page": self.page}},
                },
            },
        }

        self.add_wheel(
            "fixture",
            self.page,
            b"Provides-Extra: api\n"
            b"Requires-Dist: dependency==1.0; extra == 'api'\n",
        )

        self.add_wheel("dependency", "https://publisher.example/simple/dependency/")
        self.project.write_text(tomli_w.dumps(self.declaration))

    def add_wheel(self, name, page, extra_metadata=b""):
        filename = name + "-1.0-py3-none-any.whl"
        url = "https://releases.example/v1.0/" + filename
        metadata = b"\n".join((b"Metadata-Version: 2.3", b"Name: " + name.encode(), b"Version: 1.0", extra_metadata, b""))
        content = io.BytesIO()

        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr(name + "-1.0.dist-info/METADATA", metadata)

        wheel = content.getvalue()
        wheel_hash = hashlib.sha256(wheel).hexdigest()
        metadata_hash = hashlib.sha256(metadata).hexdigest()
        self.resources[url] = wheel
        self.resources[url + ".metadata"] = metadata

        self.resources[page] = (
            '<a href="' + url + '#sha256=' + wheel_hash + '" data-core-metadata="sha256=' + metadata_hash + '">'
            + filename + '</a>'
        ).encode()

    def fetch(self, request, **options):
        url = request.full_url if isinstance(request, wheelhouse.urllib.request.Request) else request

        self.requests.append(url)

        if url not in self.resources:
            raise wheelhouse.urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        response = io.BytesIO(self.resources[url])
        response.geturl = lambda: url

        return response

    def test_page_extras_and_cached_metadata(self):
        with patch("wheelhouse.urllib.request.urlopen", side_effect=self.fetch):
            wheelhouse.lock_project(self.project, self.pool, self.lock)

            self.assertIn(self.page, self.requests)
            self.assertIn("https://publisher.example/simple/dependency/", self.requests)
            self.assertFalse(any(url.endswith(".whl") for url in self.requests))
            self.assertFalse(list(self.pool.glob("*.whl")))
            document = json.loads(self.lock.read_text())
            packages = {item["name"]: item for item in document["resolution"]["packages"]}

            self.assertEqual(self.page, packages["fixture"]["index"])
            self.assertEqual({"fixture", "dependency"}, set(packages))
            acquired = wheelhouse.consume("acquire", self.lock, self.pool)

            self.assertEqual(2, len(acquired["downloaded"]))
            self.requests.clear()
            wheelhouse.lock_project(self.project, self.pool, self.lock)

            self.assertFalse(any((url.endswith(".metadata") or url.endswith(".whl")) for url in self.requests))

        with patch("wheelhouse.urllib.request.urlopen") as request:
            wheelhouse.consume("check", self.lock, self.pool, self.root / "pylock.toml")

            request.assert_not_called()

    def test_bad_sidecar_preserves_existing_lock(self):
        self.lock.write_bytes(b"previous lock")
        self.resources["https://releases.example/v1.0/fixture-1.0-py3-none-any.whl.metadata"] += b"changed"

        with patch("wheelhouse.urllib.request.urlopen", side_effect=self.fetch):
            with self.assertRaisesRegex(RuntimeError, "metadata hash mismatch"):
                wheelhouse.lock_project(self.project, self.pool, self.lock)

        self.assertEqual(b"previous lock", self.lock.read_bytes())
        self.assertFalse(list(self.pool.glob("*.whl")))

    def test_wide_dependency_graph_locks_without_downloading_wheels(self):
        names = [("dependency" + str(number)) for number in range(96)]
        dependencies = "".join(("Requires-Dist: " + name + "==1.0\n") for name in names)
        thread_counts = []

        self.add_wheel("fixture", self.page, dependencies.encode())

        for name in names:
            self.add_wheel(name, "https://publisher.example/simple/" + name + "/")

        def fetch(request, **options):
            # Publisher latency keeps uv's speculative metadata requests in flight.
            thread_counts.append(threading.active_count())

            time.sleep(0.01)

            return self.fetch(request, **options)

        with patch("wheelhouse.urllib.request.urlopen", side_effect=fetch):
            wheelhouse.lock_project(self.project, self.pool, self.lock)

        packages = json.loads(self.lock.read_text())["resolution"]["packages"]

        self.assertEqual({"fixture", *names}, {item["name"] for item in packages})
        self.assertFalse(any(url.endswith(".whl") for url in self.requests))
        self.assertFalse(list(self.pool.iterdir()))
        self.assertLessEqual(max(thread_counts), 8)

    def test_retried_publisher_get_recovers_index_sidecar_and_proxy_failures(self):
        index = "https://publisher.example/simple/dependency/"
        sidecar = "https://releases.example/v1.0/fixture-1.0-py3-none-any.whl.metadata"

        cases = (
            (index, wheelhouse.urllib.error.HTTPError(index, 502, "Bad Gateway", {}, io.BytesIO(b"transient response"))),
            (sidecar, wheelhouse.urllib.error.HTTPError(sidecar, 503, "Unavailable", {}, io.BytesIO(b"transient response"))),
            (index, wheelhouse.urllib.error.URLError(OSError("Tunnel connection failed: 503 Service Unavailable"))),
            (sidecar, http.client.IncompleteRead(b"partial metadata", 100)),
        )

        for (address, error) in cases:
            with self.subTest(address=address, error=error):
                attempts = []

                def fetch(request, **options):
                    url = request.full_url if isinstance(request, wheelhouse.urllib.request.Request) else request

                    if url == address:
                        attempts.append(url)

                        if len(attempts) == 1:
                            if isinstance(error, http.client.IncompleteRead):
                                response = self.fetch(request, **options)

                                def interrupted_read():
                                    raise error

                                response.read = interrupted_read

                                return response

                            raise error

                    return self.fetch(request, **options)

                with patch("wheelhouse.urllib.request.urlopen", side_effect=fetch):
                    wheelhouse.lock_project(self.project, self.pool, self.lock)

                packages = json.loads(self.lock.read_text())["resolution"]["packages"]

                self.assertEqual({"fixture", "dependency"}, {item["name"] for item in packages})
                self.assertGreaterEqual(len(attempts), 2)
                self.assertFalse(any(url.endswith(".whl") for url in self.requests))
                self.assertFalse(list(self.pool.iterdir()))

                if isinstance(error, wheelhouse.urllib.error.HTTPError):
                    self.assertTrue(error.fp.closed)

    def test_exhausted_publisher_transport_preserves_existing_lock(self):
        address = "https://publisher.example/simple/dependency/"
        attempts = []

        self.lock.write_bytes(b"previous lock")

        def fetch(request, **options):
            url = request.full_url if isinstance(request, wheelhouse.urllib.request.Request) else request

            if url == address:
                attempts.append(url)

                raise wheelhouse.urllib.error.HTTPError(url, 503, "Unavailable", {}, None)

            return self.fetch(request, **options)

        with patch("wheelhouse.urllib.request.urlopen", side_effect=fetch):
            with self.assertRaisesRegex(RuntimeError, "503"):
                wheelhouse.lock_project(self.project, self.pool, self.lock)

        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(b"previous lock", self.lock.read_bytes())
        self.assertFalse(list(self.pool.iterdir()))

    def test_later_valid_metadata_does_not_clear_integrity_identity_schema_or_source_errors(self):
        address = "https://releases.example/v1.0/fixture-1.0-py3-none-any.whl.metadata"
        valid = self.resources[address]
        page = self.resources[self.page]
        metadata_hint = b'data-core-metadata="sha256=' + hashlib.sha256(valid).hexdigest().encode() + b'"'

        cases = (
            (valid + b"changed", "metadata hash mismatch", page),
            (valid.replace(b"Name: fixture", b"Name: impostor"), "name/version", page.replace(metadata_hint, b'data-core-metadata="true"')),
            (valid.replace(b"Metadata-Version: 2.3", b"Metadata-Version: invalid"), "invalid METADATA", page.replace(metadata_hint, b'data-core-metadata="true"')),
            (valid.replace(b"Version: 1.0\n", b"Version: 1.0\n" b"Requires-Dist: bad @ https://publisher.example/bad.whl\n"), "direct dependency URLs", page.replace(metadata_hint, b'data-core-metadata="true"')),
        )

        for (invalid, diagnostic, listing) in cases:
            with self.subTest(diagnostic=diagnostic):
                attempts = []
                self.resources[self.page] = listing

                self.lock.write_bytes(b"previous lock")

                def fetch(request, **options):
                    url = request.full_url if isinstance(request, wheelhouse.urllib.request.Request) else request
                    response = self.fetch(request, **options)

                    if url == address:
                        attempts.append(url)

                        if len(attempts) == 1:
                            response.close()
                            response = io.BytesIO(invalid)
                            response.geturl = lambda: url

                    return response

                with patch("wheelhouse.urllib.request.urlopen", side_effect=fetch):
                    with self.assertRaisesRegex(RuntimeError, diagnostic):
                        wheelhouse.lock_project(self.project, self.pool, self.lock)

                self.assertGreaterEqual(len(attempts), 2)
                self.assertEqual(b"previous lock", self.lock.read_bytes())
                self.assertFalse(list(self.pool.iterdir()))

    def test_certificate_and_authorization_errors_remain_sticky_after_retry(self):
        address = "https://publisher.example/simple/dependency/"

        cases = (
            wheelhouse.urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed")),
            wheelhouse.urllib.error.HTTPError(address, 403, "Forbidden", {}, None),
            wheelhouse.urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden")),
        )

        for error in cases:
            with self.subTest(error=error):
                attempts = []

                self.lock.write_bytes(b"previous lock")

                def fetch(request, **options):
                    url = request.full_url if isinstance(request, wheelhouse.urllib.request.Request) else request

                    if url == address:
                        attempts.append(url)

                        if len(attempts) == 1:
                            raise error

                    return self.fetch(request, **options)

                with patch("wheelhouse.urllib.request.urlopen", side_effect=fetch):
                    with self.assertRaisesRegex(RuntimeError, "certificate verify failed|403"):
                        wheelhouse.lock_project(self.project, self.pool, self.lock)

                self.assertGreaterEqual(len(attempts), 2)
                self.assertEqual(b"previous lock", self.lock.read_bytes())

    def test_unrecovered_speculative_get_fails_even_when_uv_succeeds(self):
        address = "https://publisher.example/simple/unused/"
        run = wheelhouse.subprocess.run
        results = []

        self.lock.write_bytes(b"previous lock")

        def fetch(request, **options):
            url = request.full_url if isinstance(request, wheelhouse.urllib.request.Request) else request

            if url == address:
                raise wheelhouse.urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)

            return self.fetch(request, **options)

        def resolve(arguments, **options):
            root = wheelhouse.urlsplit(arguments[arguments.index("--default-index") + 1])
            connection = http.client.HTTPConnection(root.hostname, root.port, timeout=5)

            try:
                connection.request("GET", "/all/unused/")
                response = connection.getresponse()

                response.read()
                self.assertEqual(502, response.status)
            finally:
                connection.close()

            result = run(arguments, **options)

            results.append(result.returncode)

            return result

        with patch("wheelhouse.urllib.request.urlopen", side_effect=fetch), patch("wheelhouse.subprocess.run", side_effect=resolve):
            with self.assertRaisesRegex(RuntimeError, "unused.*502"):
                wheelhouse.lock_project(self.project, self.pool, self.lock)

        self.assertEqual([0], results)
        self.assertEqual(b"previous lock", self.lock.read_bytes())
        self.assertFalse(list(self.pool.iterdir()))

    def test_missing_page_does_not_fall_back_to_default_index(self):
        default_page = "https://publisher.example/simple/fixture/"
        self.resources[default_page] = self.resources.pop(self.page)

        with patch("wheelhouse.urllib.request.urlopen", side_effect=self.fetch):
            with self.assertRaisesRegex(RuntimeError, "resolve"):
                wheelhouse.lock_project(self.project, self.pool, self.lock)

        self.assertIn(self.page, self.requests)
        self.assertNotIn(default_page, self.requests)
        self.assertFalse(self.lock.exists())

    def test_ambiguous_source_fails_before_resolution(self):
        self.declaration["tool"]["wheelhouse"]["sources"]["FiXtUrE"]["index"] = "https://publisher.example/simple/"

        self.project.write_text(tomli_w.dumps(self.declaration))

        with self.assertRaisesRegex(ValueError, "table containing only"):
            wheelhouse.read_project(self.project)
