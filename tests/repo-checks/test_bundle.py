"""Qualify bundle bytes independently of application dependencies on sys.path."""

import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from tools.build_bundle import build


class BundleTests(unittest.TestCase):
    def test_reproducible_bundle_runs_without_site_packages(self):
        source_directory = Path(__file__).resolve().parents[2]
        first_bundle = io.BytesIO()
        second_bundle = io.BytesIO()

        build(source_directory, first_bundle)
        build(source_directory, second_bundle)
        self.assertEqual(first_bundle.getvalue(), second_bundle.getvalue())

        with zipfile.ZipFile(first_bundle) as bundle_archive:
            self.assertEqual(
                (source_directory / 'wheelhouse.py').read_bytes(),
                bundle_archive.read('wheelhouse.py'),
            )

            self.assertIn('packaging/__init__.py', bundle_archive.namelist())
            self.assertIn('tomli_w/__init__.py', bundle_archive.namelist())

        with tempfile.TemporaryDirectory() as temporary_directory:
            bundle_path = Path(temporary_directory) / 'wheelhouse.pyz'

            bundle_path.write_bytes(first_bundle.getvalue())

            execution = subprocess.run(
                [sys.executable, '-I', '-S', str(bundle_path), '--help'],
                capture_output=True,
                text=True,
                check=True,
            )

            self.assertIn('acquire', execution.stdout)
