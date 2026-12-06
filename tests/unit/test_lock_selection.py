"""Exercise issued constraints and prior preferences with the installed uv resolver."""

import hashlib
import io
import json
import os
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import tomli_w

import wheelhouse


class LockSelection(unittest.TestCase):
    def setUp(self) -> None:
        fixture_directory = tempfile.TemporaryDirectory(prefix="wheelhouse-lock_selection-")

        self.addCleanup(fixture_directory.cleanup)
        self.root = Path(fixture_directory.name)
        self.pool = self.root / "wheels"

        self.pool.mkdir()
        self.project = self.root / "pyproject.toml"
        self.output = self.root / "wheelhouse.lock"
        self.constraints = self.root / "issued.txt"
        self.seed_envelope = self.root / "previous.lock"
        self.resources: dict[str, bytes] = {}
        self.requests: list[str] = []
        self.hashes: dict[tuple[str, str], str] = {}

        self.declaration = {
            "project": {"dependencies": ["fixture>=1", "sibling>=1"]},
            "tool": {"wheelhouse": {"index": "https://publisher.example/simple/"}},
        }

        for package_name in ("fixture", "sibling"):
            for package_version in ("1.0", "2.0"):
                self.add_wheel(package_name=package_name, package_version=package_version)

        self.write_project()

    def write_project(self) -> None:
        self.project.write_text(tomli_w.dumps(self.declaration))

    def add_wheel(self, *, package_name: str, package_version: str, additional_metadata: bytes = b"") -> None:
        wheel_name = f"{package_name}-{package_version}-py3-none-any.whl"  # machine-string: Python wheel wheel_names require exact distribution and version components.
        publisher_url = "https://releases.example/" + wheel_name

        metadata_bytes = (
            (
                f"Metadata-Version: 2.3\n"
                f"Name: {package_name}\n"
                f"Version: {package_version}\n"  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
            ).encode()
            + additional_metadata
            + b"\n"
        )

        wheel_archive = io.BytesIO()

        with zipfile.ZipFile(wheel_archive, "w") as archive_writer:
            archive_writer.writestr(
                f"{package_name}-{package_version}.dist-info/METADATA",  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
                metadata_bytes,
            )

        wheel_digest = hashlib.sha256(wheel_archive.getvalue()).hexdigest()
        self.hashes[package_name, package_version] = wheel_digest
        self.resources[publisher_url] = wheel_archive.getvalue()
        self.resources[publisher_url + ".metadata"] = metadata_bytes
        index_url = "https://publisher.example/simple/" + package_name + "/"

        self.resources[index_url] = (
            self.resources.get(index_url, b"")
            + (
                f'<a href="{publisher_url}#sha256={wheel_digest}" '
                f'data-core-metadata="sha256={hashlib.sha256(metadata_bytes).hexdigest()}">{wheel_name}</a>'  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
            ).encode()
        )

    def fetch(self, publisher_request: str | wheelhouse.urllib.request.Request, **_options: object) -> io.BytesIO:
        publisher_url = (
            publisher_request.full_url
            if isinstance(publisher_request, wheelhouse.urllib.request.Request)
            else publisher_request
        )

        self.requests.append(publisher_url)

        if publisher_url.endswith(".whl"):
            raise AssertionError("Resolution requested wheel bytes")

        if not (publisher_url in self.resources):
            raise wheelhouse.urllib.error.HTTPError(publisher_url, 404, "Not Found", {}, None)

        publisher_response = io.BytesIO(self.resources[publisher_url])
        publisher_response.geturl = lambda: publisher_url

        return publisher_response

    def resolve(self, **lock_selection: object) -> dict[str, str]:
        with patch("wheelhouse.urllib.request.urlopen", side_effect=self.fetch):
            wheelhouse.lock_project(self.project, self.pool, self.output, **lock_selection)

        self.assertEqual([], list(self.pool.iterdir()))

        return {
            selected_package["name"]: selected_package["version"]
            for selected_package in json.loads(self.output.read_bytes())["resolution"]["packages"]
        }

    def create_seed(self) -> None:
        self.declaration["project"]["dependencies"] = ["fixture==1.0", "sibling==1.0"]

        self.write_project()
        self.resolve()
        self.output.rename(self.seed_envelope)
        self.declaration["project"]["dependencies"] = ["fixture>=1", "sibling>=1"]

        self.write_project()

    def test_constraints_select_exact_issued_hashes_without_wheel_downloads(self) -> None:
        first_hash = self.hashes["fixture", "1.0"]

        self.constraints.write_text(
            f"# Issued requirements, including multiple permitted artifact hashes.\n"
            f"fixture==1.0 \\\n"
            f"    --hash=sha256:{first_hash} \\\n"
            f"    --hash=sha256:{'a' * 64}\n"
            f"sibling==1.0; python_version < '1' --hash=sha256:{'b' * 64}\n"  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
        )

        previous_constraints = self.constraints.read_bytes()

        self.assertEqual({"fixture": "1.0", "sibling": "2.0"}, self.resolve(constraints=self.constraints))
        self.assertEqual(previous_constraints, self.constraints.read_bytes())
        locked_packages = json.loads(self.output.read_bytes())["resolution"]["packages"]

        selected_lock = next(
            selected_package
            for selected_package in locked_packages
            if selected_package["name"] == "fixture"
        )

        self.assertEqual({"sha256": first_hash}, selected_lock["wheels"][0]["hashes"])

    def test_unselected_constraint_does_not_add_an_unrelated_target_restriction(self) -> None:
        self.constraints.write_text(
            "unselected==1.0; platform_release == 'a-different-kernel' --hash=sha256:" + "0" * 64 + "\n"
        )

        self.assertEqual({"fixture": "2.0", "sibling": "2.0"}, self.resolve(constraints=self.constraints))
        self.assertEqual(wheelhouse.target_environment(), json.loads(self.output.read_bytes())["target"])

    def test_wrong_hash_or_incompatible_version_preserves_previous_output(self) -> None:
        self.output.write_bytes(b"previous lock_selection")

        for (requirement_text, wheel_digest) in (
            ("fixture==1.0", "0" * 64),
            ("fixture==3.0", self.hashes["fixture", "1.0"]),
        ):
            with self.subTest(requirement_text=requirement_text, wheel_digest=wheel_digest):
                self.constraints.write_text(
                    f"{requirement_text} --hash=sha256:{wheel_digest}\n"  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
                )

                with self.assertRaisesRegex(RuntimeError, "uv could not resolve"):
                    self.resolve(constraints=self.constraints)

                self.assertEqual(b"previous lock_selection", self.output.read_bytes())
                self.assertEqual([], list(self.pool.iterdir()))

    def test_constraint_directives_and_unhashed_requirements_refuse_before_resolution(self) -> None:
        for constraint_text in (
            "--index-url https://other.example/",
            "-r another-file",
            "fixture==1.0",
            f"fixture @ https://other.example/fixture.whl --hash=sha256:{'a' * 64}",  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
            f"fixture==1.0; extra == 'api' --hash=sha256:{'a' * 64}",  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
            f"--hash=sha256:{'a' * 64}",  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
            f"fixture==1.0 --hash=sha256:{'a' * 64}\n"
            f"fixture==2.0 --hash=sha256:{'b' * 64}",  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
            "fixture==1.0 \\\n",
        ):
            with self.subTest(constraint_text=constraint_text):
                self.constraints.write_text(constraint_text)

                with patch.object(wheelhouse.subprocess, "run", side_effect=AssertionError("resolver dispatched")):
                    with self.assertRaises(ValueError):
                        wheelhouse.lock_project(self.project, self.pool, self.output, constraints=self.constraints)

                self.assertFalse(self.output.exists())

    def test_seed_preferences_and_selected_upgrade_use_current_metadata(self) -> None:
        self.create_seed()
        seed_before = self.seed_envelope.read_bytes()

        self.assertEqual({"fixture": "1.0", "sibling": "1.0"}, self.resolve(seed_lock=self.seed_envelope))

        self.assertEqual(
            {"fixture": "2.0", "sibling": "1.0"},
            self.resolve(seed_lock=self.seed_envelope, upgrade_packages=("FiXtUrE",)),
        )

        self.assertEqual(seed_before, self.seed_envelope.read_bytes())
        selected_lock = json.loads(self.output.read_bytes())

        for selected_package in selected_lock["resolution"]["packages"]:
            self.assertEqual("https://publisher.example/simple/", selected_package["index"])

            for selected_wheel in selected_package["wheels"]:
                self.assertTrue(selected_wheel["url"].startswith("https://releases.example/"))

                self.assertEqual(
                    self.hashes[selected_package["name"], selected_package["version"]],
                    selected_wheel["hashes"]["sha256"],
                )

                self.assertIn(selected_wheel["hashes"]["sha256"], selected_lock["metadata"])

    def test_incompatible_seed_is_a_preference_not_a_pin(self) -> None:
        self.create_seed()
        self.declaration["project"]["dependencies"] = ["fixture==2.0", "sibling>=1"]

        self.write_project()
        self.assertEqual({"fixture": "2.0", "sibling": "1.0"}, self.resolve(seed_lock=self.seed_envelope))

    def test_group_changes_keep_compatible_preferences_and_follow_current_roots(self) -> None:
        self.declaration["project"]["dependencies"] = ["fixture==1.0"]

        self.write_project()
        self.resolve()
        self.output.rename(self.seed_envelope)
        self.declaration["project"]["dependencies"] = ["fixture>=1"]
        self.declaration["dependency-groups"] = {"scientific": ["sibling>=1"]}

        self.write_project()

        self.assertEqual(
            {"fixture": "1.0", "sibling": "2.0"},
            self.resolve(seed_lock=self.seed_envelope, groups=("scientific",)),
        )

        self.assertEqual(["scientific"], json.loads(self.output.read_bytes())["groups"])
        self.output.replace(self.seed_envelope)
        previous_selection = self.seed_envelope.read_bytes()

        self.assertEqual({"fixture": "1.0"}, self.resolve(seed_lock=self.seed_envelope))
        self.assertEqual(previous_selection, self.seed_envelope.read_bytes())

    def test_existing_output_can_seed_its_atomic_replacement(self) -> None:
        self.create_seed()
        self.output.write_bytes(self.seed_envelope.read_bytes())

        self.assertEqual(
            {"fixture": "2.0", "sibling": "1.0"},
            self.resolve(seed_lock=self.output, upgrade_packages=("fixture",)),
        )

        previous_output = self.output.read_bytes()

        self.constraints.write_text("fixture==9 --hash=sha256:" + "0" * 64 + "\n")

        with self.assertRaisesRegex(RuntimeError, "uv could not resolve"):
            self.resolve(seed_lock=self.output, constraints=self.constraints)

        self.assertEqual(previous_output, self.output.read_bytes())

    def test_cli_combines_constraints_and_repeatable_selected_upgrades(self) -> None:
        self.create_seed()
        self.constraints.write_text("fixture==2.0 --hash=sha256:" + self.hashes["fixture", "2.0"] + "\n")

        with (
            patch("wheelhouse.urllib.request.urlopen", side_effect=self.fetch),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            exit_status = wheelhouse.main(
                [
                    "lock",
                    "--project",
                    str(self.project),
                    "--pool",
                    str(self.pool),
                    "--lock",
                    str(self.output),
                    "--constraints",
                    str(self.constraints),
                    "--seed-lock",
                    str(self.seed_envelope),
                    "--upgrade-package",
                    "FiXtUrE",
                    "--upgrade-package",
                    "sibling",
                ]
            )

        self.assertEqual(0, exit_status)
        selected_packages = json.loads(self.output.read_bytes())["resolution"]["packages"]

        self.assertEqual(
            {"fixture": "2.0", "sibling": "2.0"},
            {
                selected_package["name"]: selected_package["version"]
                for selected_package in selected_packages
            },
        )

        self.assertEqual([], list(self.pool.iterdir()))

    def test_seed_target_and_artifacts_do_not_override_current_selection(self) -> None:
        self.create_seed()
        prior_envelope = json.loads(self.seed_envelope.read_bytes())
        prior_envelope["target"]["python_full_version"] = "0.1.0"
        prior_envelope["resolution"]["requires-python"] = ">=0.1,<0.2"

        self.seed_envelope.write_text(json.dumps(prior_envelope))

        self.assertEqual({"fixture": "1.0", "sibling": "1.0"}, self.resolve(seed_lock=self.seed_envelope))
        self.assertEqual(wheelhouse.target_environment(), json.loads(self.output.read_bytes())["target"])
        previous_output = self.output.read_bytes()
        prior_envelope["metadata"] = {}

        self.seed_envelope.write_text(json.dumps(prior_envelope))

        with self.assertRaisesRegex(ValueError, "metadata evidence is absent"):
            self.resolve(seed_lock=self.seed_envelope)

        self.assertEqual(previous_output, self.output.read_bytes())

    def test_seed_does_not_reuse_old_artifact_identity(self) -> None:
        self.create_seed()

        # A version preference must not reuse its previous wheel evidence.
        self.resources["https://publisher.example/simple/fixture/"] = b""

        self.add_wheel(
            package_name="fixture",
            package_version="1.0",
            additional_metadata=b"Summary: current publisher metadata_bytes\n",
        )

        self.assertEqual({"fixture": "1.0", "sibling": "1.0"}, self.resolve(seed_lock=self.seed_envelope))
        current_lock = json.loads(self.output.read_bytes())

        fixture_package = next(
            selected_package
            for selected_package in current_lock["resolution"]["packages"]
            if selected_package["name"] == "fixture"
        )

        self.assertEqual(self.hashes["fixture", "1.0"], fixture_package["wheels"][0]["hashes"]["sha256"])
        self.assertNotEqual(json.loads(self.seed_envelope.read_bytes())["metadata"], current_lock["metadata"])

    def test_invalid_upgrade_selection_does_not_publish(self) -> None:
        self.create_seed()
        self.output.write_bytes(b"previous lock_selection")

        for lock_selection in (
            {"upgrade_packages": ("fixture",)},
            {"seed_lock": self.seed_envelope, "upgrade_packages": ("absent",)},
            {"seed_lock": self.seed_envelope, "upgrade_packages": ("fixture", "FIXTURE")},
            {"seed_lock": self.seed_envelope, "upgrade_packages": ("invalid@package_name",)},
        ):
            with self.subTest(lock_selection=lock_selection):
                with patch.object(wheelhouse.subprocess, "run", side_effect=AssertionError("resolver dispatched")):
                    with self.assertRaises(ValueError):
                        wheelhouse.lock_project(self.project, self.pool, self.output, **lock_selection)

                self.assertEqual(b"previous lock_selection", self.output.read_bytes())

    def test_input_links_special_files_and_output_aliases_refuse(self) -> None:
        regular_constraints = self.root / "regular_constraints.txt"

        regular_constraints.write_text(
            f"fixture==1.0 --hash=sha256:{self.hashes['fixture', '1.0']}\n"  # machine-string: This fixture emits exact wheel metadata, HTML or hashed requirements syntax.
        )

        self.constraints.symlink_to(regular_constraints)

        with self.assertRaises(OSError):
            self.resolve(constraints=self.constraints)

        self.constraints.unlink()
        self.constraints.mkdir()

        with self.assertRaises(ValueError):
            self.resolve(constraints=self.constraints)

        self.constraints.rmdir()
        os.mkfifo(self.constraints)

        fifo_command = [
            sys.executable,
            "-B",
            "-c",
            "from pathlib import Path; import sys, wheelhouse; wheelhouse.read_constraints(Path(sys.argv[1]))",
            str(self.constraints),
        ]

        fifo_refusal = subprocess.run(fifo_command, timeout=5, capture_output=True, text=True, check=False)

        self.assertNotEqual(0, fifo_refusal.returncode)
        self.assertIn("expected a regular file", fifo_refusal.stderr)
        self.constraints.unlink()
        self.constraints.write_bytes(regular_constraints.read_bytes())
        os.link(self.constraints, self.output)

        with self.assertRaisesRegex(ValueError, "hard link"):
            self.resolve(constraints=self.constraints)

        self.assertEqual(regular_constraints.read_bytes(), self.output.read_bytes())


if __name__ == "__main__":
    unittest.main()
