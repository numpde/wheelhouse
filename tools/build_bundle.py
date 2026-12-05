"""Construct the standalone Tool from its checked, installed environment."""

import hashlib
import importlib.metadata
from pathlib import Path
import sys
from typing import BinaryIO
import zipfile

import wheelhouse


def build(source_directory: Path, bundle_stream: BinaryIO) -> None:
    """Include the complete selection, verifying installed versions and metadata."""
    (declared_requirements, _, _) = wheelhouse.read_project(source_directory / 'pyproject.toml')
    (locked_environment, locked_selection) = wheelhouse.read_locked(source_directory / 'wheelhouse.lock')
    selected_packages = {locked_package.name: locked_package for locked_package in locked_selection.packages}

    for requirement_text in declared_requirements:
        declared_requirement = wheelhouse.Requirement(requirement_text)

        if declared_requirement.marker and not declared_requirement.marker.evaluate():
            continue

        selected_package = selected_packages.get(wheelhouse.canonicalize_name(declared_requirement.name))

        if not (
            selected_package and declared_requirement.specifier.contains(selected_package.version, prereleases=True)
        ):
            raise ValueError(f'Cannot bundle Tool: complete lock does not satisfy {requirement_text!r}')

    bundle_members = {
        'wheelhouse.py': (source_directory / 'wheelhouse.py').read_bytes(),
        '__main__.py': b'from wheelhouse import main\n'
            b'raise SystemExit(main())\n',
    }

    for selected_package in locked_selection.packages:
        installed_distribution = importlib.metadata.distribution(selected_package.name)

        if not (installed_distribution.version == str(selected_package.version)):
            raise ValueError(f'Cannot bundle {selected_package.name}: installed version differs from the complete lock')

        if not installed_distribution.files:
            raise ValueError(f'Cannot bundle {selected_package.name}: installed file inventory is missing')

        metadata_members = [
            installed_member
            for installed_member in installed_distribution.files
            if (installed_member.name == 'METADATA') and installed_member.parent.name.endswith('.dist-info')
        ]

        if not (len(metadata_members) == 1):
            raise ValueError(f'Cannot bundle {selected_package.name}: expected exactly one installed METADATA file')

        metadata_digest = (
            hashlib
            .sha256(
                installed_distribution.locate_file(metadata_members[0]).read_bytes()
            )
            .hexdigest()
        )

        if not all(
            (locked_environment['metadata'][wheel.hashes['sha256']] == metadata_digest)
            for wheel in selected_package.wheels
        ):
            raise ValueError(f'Cannot bundle {selected_package.name}: installed metadata differs from verified wheel metadata')

        for distribution_member in installed_distribution.files:
            member_name = distribution_member.as_posix()

            if (distribution_member.suffix == '.pyc') or ('__pycache__' in distribution_member.parts):
                continue

            if not (not distribution_member.is_absolute() and ('..' not in distribution_member.parts)):
                raise ValueError(f'Cannot bundle {selected_package.name}: installed file escapes its package: {distribution_member}')

            if not (member_name not in bundle_members):
                raise ValueError(f'Cannot bundle {selected_package.name}: duplicate member {member_name}')

            bundle_members[member_name] = installed_distribution.locate_file(distribution_member).read_bytes()

    with zipfile.ZipFile(bundle_stream, 'w', compression=zipfile.ZIP_STORED) as bundle_archive:
        for (member_name, member_bytes) in sorted(bundle_members.items()):
            archive_member = zipfile.ZipInfo(member_name, (1980, 1, 1, 0, 0, 0))
            archive_member.external_attr = 0o644 << 16

            bundle_archive.writestr(archive_member, member_bytes)


if __name__ == '__main__':
    with Path(sys.argv[1]).open('xb') as bundle_stream:
        build(Path(sys.argv[2]), bundle_stream)
