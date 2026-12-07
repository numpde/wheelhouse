"""Rejected wheels must not be published or replace an existing pool file."""

import hashlib
import io
import json
import ssl
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import wheelhouse


class Artifacts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="wheelhouse-artifacts-")

        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.pool = self.root / "wheels"

        self.pool.mkdir()
        self.lock = self.root / "wheelhouse.lock"
        self.projection = self.root / "pylock.toml"
        self.name = "fixture-1.0-py3-none-any.whl"

        metadata = (
            b"Metadata-Version: 2.3\n"
            b"Name: fixture\n"
            b"Version: 1.0\n"
            b"\n"
        )

        content = io.BytesIO()

        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("fixture-1.0.dist-info/METADATA", metadata)

        self.wheel = content.getvalue()
        self.digest = hashlib.sha256(self.wheel).hexdigest()
        self.metadata_digest = hashlib.sha256(metadata).hexdigest()

        self.envelope = {
            "wheelhouse-lock": 1,
            "target": wheelhouse.target_environment(),
            "resolution": {
                "lock-version": "1.0",
                "created-by": "wheelhouse-tests",
                "packages": [
                    {
                        "name": "fixture",
                        "version": "1.0",
                        "index": "https://publisher.example/simple",
                        "wheels": [
                            {
                                "url": (
                                    f"https://publisher.example/{self.name}"  # machine-string: The fixture lock requires an HTTPS artifact URL; expression labels would change the wheel filename.
                                ),
                                "hashes": {"sha256": self.digest},
                            }
                        ],
                    }
                ],
            },
            "metadata": {self.digest: self.metadata_digest},
        }

    def reject(self):
        original = json.dumps(self.envelope)

        self.lock.write_text(original)

        with self.assertRaises(ValueError):
            wheelhouse.consume("acquire", self.lock, self.pool, self.projection)

        self.assertEqual(original, self.lock.read_text())
        self.assertFalse(self.projection.exists())

    def test_bad_downloads_are_not_published(self) -> None:
        """Reject wrong bytes or evidence without reopening the response."""

        for rejection_kind in ("hash", "metadata"):
            with self.subTest(rejection_kind=rejection_kind):
                download_bytes = self.wheel + b"corrupt" if rejection_kind == "hash" else self.wheel

                self.envelope["metadata"][self.digest] = (
                    "0" * 64 if rejection_kind == "metadata" else self.metadata_digest
                )

                with (
                    patch("wheelhouse.urllib.request.urlopen", return_value=io.BytesIO(download_bytes)) as open_wheel,
                    patch("wheelhouse.time.sleep") as backoff,
                ):
                    self.reject()

                open_wheel.assert_called_once()
                backoff.assert_not_called()
                self.assertFalse(list(self.pool.glob("*.whl")))

    def test_transient_tunnel_open_recovers_the_same_immutable_wheel(self) -> None:
        """Retry only response opening, then publish the fully verified wheel."""

        wheel_url = self.envelope["resolution"]["packages"][0]["wheels"][0]["url"]
        original_lock = json.dumps(self.envelope)

        self.lock.write_text(original_lock)

        for tunnel_status in (502, 503, 504):
            with self.subTest(tunnel_status=tunnel_status):
                (self.pool / self.name).unlink(missing_ok=True)
                wheel_response = io.BytesIO(self.wheel)

                open_failures = [
                    wheelhouse.urllib.error.URLError(OSError(f"Tunnel connection failed: {tunnel_status} Bad Gateway"))
                    for _ in range(2)
                ]

                with (
                    patch(
                        "wheelhouse.urllib.request.urlopen",
                        side_effect=[*open_failures, wheel_response]
                    ) as open_wheel,
                    patch("wheelhouse.time.sleep") as backoff,
                ):
                    wheelhouse.consume("acquire", self.lock, self.pool, self.projection)

                self.assertEqual([wheel_url] * 3, [open_call.args[0] for open_call in open_wheel.call_args_list])
                self.assertEqual([1, 2], [backoff_call.args[0] for backoff_call in backoff.call_args_list])
                self.assertEqual(self.wheel, (self.pool / self.name).read_bytes())
                self.assertEqual(original_lock, self.lock.read_text())
                self.assertTrue(wheel_response.closed)

    def test_exhausted_tunnel_open_preserves_prior_projection(self) -> None:
        """Three refused opens retain the original cause without publishing bytes."""

        original_lock = json.dumps(self.envelope)
        open_failure = wheelhouse.urllib.error.URLError(OSError("Tunnel connection failed: 502 Bad Gateway"))

        self.lock.write_text(original_lock)
        self.projection.write_bytes(b"previous projection")

        with (
            patch("wheelhouse.urllib.request.urlopen", side_effect=open_failure) as open_wheel,
            patch("wheelhouse.time.sleep") as backoff,
            self.assertRaisesRegex(RuntimeError, "Tunnel connection failed: 502") as rejected_transfer,
        ):
            wheelhouse.consume("acquire", self.lock, self.pool, self.projection)

        self.assertEqual(3, open_wheel.call_count)
        self.assertEqual([1, 2], [backoff_call.args[0] for backoff_call in backoff.call_args_list])
        self.assertIs(open_failure, rejected_transfer.exception.__cause__)
        self.assertEqual(original_lock, self.lock.read_text())
        self.assertEqual(b"previous projection", self.projection.read_bytes())
        self.assertFalse(list(self.pool.glob("*.whl")))

        self.assertFalse(
            [
                staging_directory
                for staging_directory in self.pool.glob(".wheelhouse-*")
                if staging_directory.is_dir()
            ]
        )

    def test_non_tunnel_open_refusals_do_not_retry(self) -> None:
        """Keep HTTP, TLS, timeout and non-transient CONNECT refusals sticky."""

        wheel_url = self.envelope["resolution"]["packages"][0]["wheels"][0]["url"]
        original_lock = json.dumps(self.envelope)

        self.lock.write_text(original_lock)
        self.projection.write_bytes(b"previous projection")

        open_failures = [
            *(
                wheelhouse.urllib.error.HTTPError(wheel_url, http_status, "Refused", {}, None)
                for http_status in (403, 429, 502)
            ),
            wheelhouse.urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed")),
            wheelhouse.urllib.error.URLError(TimeoutError("open timed out")),
            wheelhouse.urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden")),
            wheelhouse.urllib.error.URLError(OSError("prefix Tunnel connection failed: 502 Bad Gateway")),
        ]

        for open_failure in open_failures:
            with (
                self.subTest(open_failure=open_failure),
                patch("wheelhouse.urllib.request.urlopen", side_effect=open_failure) as open_wheel,
                patch("wheelhouse.time.sleep") as backoff,
                self.assertRaises(RuntimeError) as rejected_transfer,
            ):
                wheelhouse.consume("acquire", self.lock, self.pool, self.projection)

            open_wheel.assert_called_once()
            backoff.assert_not_called()
            self.assertIs(open_failure, rejected_transfer.exception.__cause__)
            self.assertEqual(original_lock, self.lock.read_text())
            self.assertEqual(b"previous projection", self.projection.read_bytes())
            self.assertFalse(list(self.pool.glob("*.whl")))

    def test_stream_failure_after_open_does_not_restart_transfer(self) -> None:
        """A tunnel-shaped read error remains a single failed transfer."""

        original_lock = json.dumps(self.envelope)
        open_failure = wheelhouse.urllib.error.URLError(OSError("Tunnel connection failed: 502 Bad Gateway"))
        wheel_response = io.BytesIO(self.wheel)

        self.lock.write_text(original_lock)
        self.projection.write_bytes(b"previous projection")

        with (
            patch("wheelhouse.urllib.request.urlopen", return_value=wheel_response) as open_wheel,
            patch.object(wheel_response, "read", side_effect=[self.wheel[:16], open_failure]),
            patch("wheelhouse.time.sleep") as backoff,
            self.assertRaises(RuntimeError) as rejected_transfer,
        ):
            wheelhouse.consume("acquire", self.lock, self.pool, self.projection)

        open_wheel.assert_called_once()
        backoff.assert_not_called()
        self.assertIs(open_failure, rejected_transfer.exception.__cause__)
        self.assertTrue(wheel_response.closed)
        self.assertEqual(original_lock, self.lock.read_text())
        self.assertEqual(b"previous projection", self.projection.read_bytes())
        self.assertFalse(list(self.pool.glob("*.whl")))

        self.assertFalse(
            [
                staging_directory
                for staging_directory in self.pool.glob(".wheelhouse-*")
                if staging_directory.is_dir()
            ]
        )

    def test_cached_conflicts_are_preserved(self):
        cached = self.pool / self.name

        for case in ("hash", "metadata"):
            with self.subTest(case=case):
                content = b"conflicting bytes" if case == "hash" else self.wheel

                cached.write_bytes(content)
                self.envelope["metadata"][self.digest] = "0" * 64 if case == "metadata" else self.metadata_digest

                with patch("wheelhouse.urllib.request.urlopen") as request:
                    self.reject()

                request.assert_not_called()
                self.assertEqual(content, cached.read_bytes())
