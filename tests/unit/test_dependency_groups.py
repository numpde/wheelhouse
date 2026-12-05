"""Resolve selected scientific profiles through packaging's PEP 735 owner."""

import hashlib
import io
import json
from contextlib import redirect_stderr, redirect_stdout
import unittest
from unittest.mock import patch

from packaging.dependency_groups import CyclicDependencyGroup

from unit import test_offline_resolver as fixtures
import wheelhouse


class DependencyGroupLocks(fixtures.OfflineResolver):
    """Use real uv and exact local wheels without any publisher access."""

    def setUp(self) -> None:
        super().setUp()

        self.declaration["dependency-groups"] = {
            "shared": ["shared-dependency==1.0"],
            "cpu-profile": [{"include-group": "shared"}, "cpu-dependency==1.0"],
            "benchmark": ["benchmark-only==1.0"],
        }

        for package_name in ("shared-dependency", "cpu-dependency", "benchmark-only"):
            wheel_name = package_name.replace("-", "_") + "-1.0-py3-none-any.whl"

            (self.pool / wheel_name).write_bytes(self.wheel(package_name))

        self.write_project()

    def selected_versions(self) -> dict[str, str]:
        selected_packages = json.loads(self.lock.read_text())["resolution"]["packages"]

        return {locked_package["name"]: locked_package["version"] for locked_package in selected_packages}

    def test_base_and_selected_group_expand_includes_and_exclude_other_profile(self) -> None:
        pool_before = {wheel.name: hashlib.sha256(wheel.read_bytes()).hexdigest() for wheel in self.pool.iterdir()}
        project_before = self.project.read_bytes()

        with patch.object(wheelhouse.urllib.request, "urlopen", side_effect=AssertionError("publisher requested")):
            wheelhouse.lock_project(self.project, self.pool, self.lock, offline=True, groups=("CPU_profile",))
            wheelhouse.consume("check", self.lock, self.pool)

        self.assertEqual({"fixture", "shared-dependency", "cpu-dependency"}, set(self.selected_versions()))
        self.assertEqual(["cpu-profile"], json.loads(self.lock.read_text())["groups"])
        self.assertEqual(project_before, self.project.read_bytes())

        self.assertEqual(
            pool_before,
            {
                wheel.name: hashlib.sha256(wheel.read_bytes()).hexdigest()
                for wheel in self.pool.iterdir()
            }
        )

    def test_multiple_groups_are_explicit_and_base_only_remains_separate(self) -> None:
        with patch.object(wheelhouse.urllib.request, "urlopen", side_effect=AssertionError("publisher requested")):
            wheelhouse.lock_project(self.project, self.pool, self.lock, offline=True)
            self.assertEqual({"fixture"}, set(self.selected_versions()))
            self.assertNotIn("groups", json.loads(self.lock.read_text()))
            wheelhouse.lock_project(self.project, self.pool, self.lock, offline=True, groups=("shared", "benchmark"))

        self.assertEqual({"fixture", "shared-dependency", "benchmark-only"}, set(self.selected_versions()))

    def test_missing_or_cyclic_group_cannot_replace_existing_lock(self) -> None:
        self.lock.write_bytes(b"previous lock")
        self.declaration["dependency-groups"]["cycle"] = [{"include-group": "cycle"}]

        self.write_project()

        for (selected_group, expected_cause_type) in (("missing", LookupError), ("cycle", CyclicDependencyGroup)):
            with self.subTest(selected_group=selected_group):
                with patch.object(
                    wheelhouse.urllib.request,
                    "urlopen",
                    side_effect=AssertionError("publisher requested")
                ):
                    with self.assertRaises(ExceptionGroup) as group_failure:
                        wheelhouse.lock_project(
                            self.project,
                            self.pool,
                            self.lock,
                            offline=True,
                            groups=(selected_group,)
                        )

                self.assertIsNotNone(group_failure.exception.subgroup(expected_cause_type))
                self.assertEqual(1, len(group_failure.exception.exceptions))
                self.assertEqual(b"previous lock", self.lock.read_bytes())

    def test_cli_group_selection_is_repeatable_and_lock_only(self) -> None:
        lock_arguments = ["--pool", str(self.pool), "--lock", str(self.lock)]

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            command_status = wheelhouse.main(
                [
                    "lock",
                    *lock_arguments,
                    "--project",
                    str(self.project),
                    "--offline",
                    "--group",
                    "shared",
                    "--group",
                    "benchmark",
                ]
            )

        self.assertEqual(0, command_status)
        self.assertEqual(["shared", "benchmark"], json.loads(self.lock.read_text())["groups"])

        for consumer_action in ("acquire", "check"):
            with self.subTest(consumer_action=consumer_action), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as argument_refusal:
                    wheelhouse.main([consumer_action, *lock_arguments, "--group", "shared"])

                self.assertEqual(2, argument_refusal.exception.code)

    def test_cli_failure_preserves_original_group_reason_and_existing_output(self) -> None:
        self.lock.write_bytes(b"previous lock")
        group_diagnostics = io.StringIO()

        with redirect_stdout(io.StringIO()), redirect_stderr(group_diagnostics):
            command_status = wheelhouse.main(
                [
                    "lock",
                    "--pool",
                    str(self.pool),
                    "--lock",
                    str(self.lock),
                    "--project",
                    str(self.project),
                    "--offline",
                    "--group",
                    "missing",
                ]
            )

        self.assertEqual(1, command_status)
        self.assertIn("wheelhouse: action='lock' failed", group_diagnostics.getvalue())
        self.assertIn("LookupError: Dependency group 'missing' not found", group_diagnostics.getvalue())
        self.assertEqual(b"previous lock", self.lock.read_bytes())

    def test_group_only_project_keeps_group_requirement_and_source_admission(self) -> None:
        del self.declaration["project"]["dependencies"]
        self.write_project()
        (requirement_lines, _sources, _markers) = wheelhouse.read_project(self.project, groups=("shared",))

        self.assertEqual(["shared-dependency==1.0"], requirement_lines)
        self.declaration["dependency-groups"]["shared"] = ["remote @ https://publisher.example/remote.whl"]

        self.write_project()

        with self.assertRaisesRegex(ValueError, "Direct URLs"):
            wheelhouse.read_project(self.project, groups=("shared",))


if __name__ == "__main__":
    unittest.main()
