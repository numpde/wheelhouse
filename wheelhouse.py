"""Strict metadata-only locking and verified consumption of a shared wheel pool."""

import argparse
import fcntl
import hashlib
import html
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import token
import tokenize
import tomllib
import traceback
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from html.parser import HTMLParser
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import tomli_w
from packaging.dependency_groups import resolve_dependency_groups
from packaging.markers import default_environment
from packaging.metadata import Metadata, parse_email
from packaging.pylock import PackageWheel, Pylock, is_valid_pylock_path
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename


def validate_url(url):
    parts = urlsplit(url)

    if (parts.scheme != "https") or (not parts.hostname) or (parts.username is not None):
        raise ValueError(f"Expected an HTTPS URL without credentials: {url=!s}")

    return parts


def transient_tunnel_failure(transport_reason: object) -> bool:
    """Recognize failed CONNECT responses before a publisher response is open."""

    return (
        (type(transport_reason) is OSError) and
        (
            re.fullmatch(r"Tunnel connection failed: (502|503|504) [^\r\n]*", str(transport_reason)) is not None
        )
    )


@contextmanager
def network_policy(metadata_only=False):
    def permitted(url):
        parts = validate_url(url)

        if metadata_only and unquote(parts.path).lower().endswith(".whl"):
            raise RuntimeError(f"Wheel-byte request forbidden during resolution: {url=!s}")

    class HTTPSRequests(urllib.request.BaseHandler):
        def http_request(self, request):
            permitted(request.full_url)

            return request

        https_request = http_request

    class HTTPSRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, stream, code, message, headers, new_url):
            permitted(new_url)

            return super().redirect_request(request, stream, code, message, headers, new_url)

    previous = urllib.request._opener

    urllib.request.install_opener(urllib.request.build_opener(HTTPSRequests(), HTTPSRedirects()))

    try:
        yield
    finally:
        urllib.request.install_opener(previous)


def atomic_write(path, content):
    with (
        tempfile.TemporaryDirectory(
            prefix=f".{path.name}.",  # machine-string: TemporaryDirectory requires a filesystem prefix without expression labels.
            dir=path.parent,
        ) as temporary
    ):
        staged = Path(temporary) / path.name

        staged.write_bytes(content)
        staged.replace(path)


def target_environment(extra=()):
    """Describe the running target, recording kernel details only if observed."""
    environment = default_environment()
    optional = {"platform_release", "platform_version"}
    result = {name: value for (name, value) in environment.items() if (name not in optional) or (name in extra)}

    return {**result, "abi": sysconfig.get_config_var("SOABI")}


def marker_variables(marker) -> set[str]:
    """Inspect public marker syntax without mistaking quoted literals for variables."""

    if marker is None:
        return set()

    names = set(default_environment()) | {"extra", "extras", "dependency_groups"}

    return {
        item.string
        for item in tokenize.generate_tokens(io.StringIO(str(marker)).readline)
        if (item.type == token.NAME) and (item.string in names)
    }


def marker_fields(marker):
    """Record only environment fields whose values contribute to target identity."""

    return marker_variables(marker).intersection(default_environment())


def validate_wheel_filename(filename):
    if (
        ("/" in filename) or
        ("\\" in filename) or
        any(
            ((ord(character) < 32) or (ord(character) == 127))
            for character in filename
        )
    ):
        raise ValueError(f"Unsafe wheel filename: {filename=!r}")


def validate_metadata(content, filename):
    """Validate exact wheel metadata and report the target fields it consults."""

    # Resolution uses these fields. Older wheels can contain unrelated legacy
    # headers (for example License-File) that are not valid under newer schemas.
    # The evidence still hashes every byte, including those unrelated headers.
    fields = {"metadata_version", "name", "version", "requires_dist", "requires_python", "provides_extra"}

    (raw, unparsed) = parse_email(content)
    invalid = set(unparsed).intersection(field.replace("_", "-") for field in fields)

    if invalid:
        invalid_fields = sorted(invalid)

        raise ValueError(f"{filename=!s}: invalid dependency METADATA fields: {invalid_fields=!s}")

    try:
        metadata = Metadata.from_raw({key: value for (key, value) in raw.items() if key in fields}, validate=True)
    except ExceptionGroup as error:
        raise ValueError(f"{filename=!s}: invalid METADATA: {error.exceptions=!r}") from error

    (name, version, _build, _tags) = parse_wheel_filename(filename)

    if (canonicalize_name(metadata.name) != name) or (metadata.version != version):
        raise ValueError(f"{filename=!s}: METADATA name/version does not match the wheel")

    fields = set()

    for requirement in metadata.requires_dist or ():
        if requirement.url is not None:
            raise ValueError(f"{filename=!s}: direct dependency URLs are unsupported: {requirement=!s}")

        fields.update(marker_fields(requirement.marker))

    return fields


@contextmanager
def regular_file(path: Path | str, directory_fd: int | None = None) -> Iterator[BinaryIO]:
    """Refuse links and special files before reading operator-supplied bytes."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)

    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{path=!s}: expected a regular file")

        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(descriptor)


def lock_input(path: Path) -> bytes:
    """Capture a declaration once; 8 MiB bounds issued locks without reading devices."""

    with regular_file(path) as stream:
        content = stream.read(8 * 1024 * 1024 + 1)

    if len(content) > (8 * 1024 * 1024):
        raise ValueError(f"Cannot read lock input {path=!s}: exceeds the 8 MiB limit")

    return content


@contextmanager
def wheel_file(path, digest=None, directory_fd=None):
    """Open a regular wheel and, when requested, verify its bytes before reading it."""

    with regular_file(path, directory_fd) as stream:
        if digest is not None:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()

            if actual != digest:
                raise ValueError(f"{path=!s}: SHA-256 {actual=!s} differs from locked {digest=!s}")

            stream.seek(0)

        yield stream


def wheel_metadata(stream):
    with zipfile.ZipFile(stream) as archive:
        entries = [
            name
            for name in archive.namelist()
            if name.endswith(".dist-info/METADATA") and (name.count("/") == 1)
        ]

        if len(entries) != 1:
            raise ValueError("Expected exactly one root .dist-info/METADATA")

        return archive.read(entries[0])


def _sha256_text(value):
    return isinstance(value, str) and (re.fullmatch(r"[0-9a-f]{64}", value) is not None)


@contextmanager
def pool_lock(pool):
    descriptor = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)

    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def acquisition_lock(pool):
    # Keep this lock file in place so concurrent writers share one lock inode.
    with pool_lock(pool) as directory_fd:
        descriptor = os.open(
            ".wheelhouse-acquire.lock",
            os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o644,
            dir_fd=directory_fd,
        )

        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(".wheelhouse-acquire.lock must be a regular file")

            fcntl.flock(stream, fcntl.LOCK_EX)
            yield directory_fd


def supports_python(python_requirement: str | None) -> bool:
    """Apply all declared Python bounds to this running interpreter."""

    return (
        (not python_requirement) or
        SpecifierSet(python_requirement).contains(
            platform.python_version(),
            prereleases=True
        )
    )


def require_python(metadata_bytes: bytes) -> None:
    """Refuse incompatible Core Metadata before issuing or consuming a lock."""

    (metadata_fields, _) = parse_email(metadata_bytes)
    requires_python = metadata_fields.get("requires_python")

    if not supports_python(requires_python):
        raise ValueError(f"Wheel requires Python {requires_python=!s}; running {platform.python_version()=!s}")


def verified_metadata(path, wheel, metadata_digest=None, directory_fd=None):
    """Read metadata only after verifying the exact wheel bytes and identity."""

    try:
        with wheel_file(path, wheel.hashes["sha256"], directory_fd) as stream:
            data = wheel_metadata(stream)

        validate_metadata(data, wheel.filename)
        require_python(data)

        if (metadata_digest is not None) and (hashlib.sha256(data).hexdigest() != metadata_digest):
            raise ValueError("Embedded METADATA differs from resolution metadata")

        return data
    except FileNotFoundError:
        raise
    except Exception as error:
        raise ValueError(f"{wheel.filename=!s} from {wheel.url or wheel.path=!s}: {error=!s}") from error


def verify_wheel(path, wheel, evidence, directory_fd=None):
    """Use the same artifact and metadata checks for cached and downloaded wheels."""

    return verified_metadata(path, wheel, evidence[wheel.hashes["sha256"]], directory_fd)


def acquire_wheel(wheel, pool, directory_fd, metadata_digest=None):
    """Verify an existing wheel, or stage, verify and publish one missing wheel.

    The caller holds the acquisition lock while admitting a remote artifact.
    Existing conflicting bytes remain untouched.
    """

    try:
        verified_metadata(wheel.filename, wheel, metadata_digest, directory_fd)

        return False
    except FileNotFoundError:
        pass

    with tempfile.TemporaryDirectory(prefix=".wheelhouse-", dir=pool) as temporary, network_policy():
        staged = Path(temporary) / wheel.filename

        try:
            open_attempt_limit = 3

            for open_attempt in range(open_attempt_limit):
                try:
                    wheel_response = urllib.request.urlopen(wheel.url, timeout=60)

                    break
                except urllib.error.URLError as open_error:
                    if not (
                        ((open_attempt + 1) < open_attempt_limit) and
                        (not isinstance(open_error, urllib.error.HTTPError)) and
                        transient_tunnel_failure(open_error.reason)
                    ):
                        raise

                    time.sleep(open_attempt + 1)

            with wheel_response as source, staged.open("xb") as target:
                shutil.copyfileobj(source, target)
        except Exception as error:
            raise RuntimeError(f"{wheel.filename=!s} from {wheel.url=!s}: {error=!s}") from error

        verified_metadata(staged, wheel, metadata_digest)
        os.link(staged, wheel.filename, dst_dir_fd=directory_fd, follow_symlinks=False)

    return True


def wheel_source(wheel, pool):
    return Path(wheel.path) if wheel.path is not None else pool / wheel.filename


def local_lock(document, pool, artifacts):
    packages = [
        replace(package, wheels=[replace(wheel, url=None, path=str(wheel_source(wheel, pool)))])
        for (package, wheel) in artifacts
    ]

    return tomli_w.dumps(replace(document, packages=packages).to_dict())


def artifact_entries(artifacts, pool):
    return [
        {
            "package": package.name,
            "version": str(package.version),
            "filename": wheel.filename,
            "sha256": wheel.hashes["sha256"],
            "source_path": str(wheel_source(wheel, pool)),
        }
        for (package, wheel) in artifacts
    ]


def installation_paths(entries, destination_map):
    if destination_map is None:
        return [Path(entry["source_path"]) for entry in entries]

    if (not isinstance(destination_map, dict)) or (set(destination_map) != {"artifacts"}):
        raise ValueError("The destination map must contain only an artifacts array")

    mappings = destination_map["artifacts"]

    if not isinstance(mappings, list):
        raise ValueError("The destination map artifacts value must be an array")

    expected = {(entry["source_path"], entry["sha256"]): entry for entry in entries}
    paths = {}

    for mapping in mappings:
        if (not isinstance(mapping, dict)) or (set(mapping) != {"source_path", "sha256", "destination"}):
            raise ValueError("Each destination mapping must contain source_path, sha256 and destination")

        if not all(isinstance(value, str) for value in mapping.values()):
            raise ValueError("Destination mapping values must be strings")

        identity = (mapping["source_path"], mapping["sha256"])

        if identity not in expected:
            raise ValueError(f"The destination map contains an unselected wheel: {identity=!r}")

        if identity in paths:
            raise ValueError(f"The destination map repeats a wheel: {identity=!r}")

        destination = Path(mapping["destination"])

        if (
            (not destination.is_absolute()) or
            (str(destination) != mapping["destination"]) or
            (".." in destination.parts)
        ):
            raise ValueError(f"A destination must be a canonical absolute path: {destination=!s}")

        if destination.name != expected[identity]["filename"]:
            raise ValueError(f"A destination must retain the selected wheel filename: {destination=!s}")

        if any(
            (
                ((destination == other) or (destination in other.parents) or (other in destination.parents))
                for other in paths.values()
            )
        ):
            raise ValueError(f"Wheel destinations collide: {destination=!s}")

        paths[identity] = destination

    missing = expected.keys() - paths.keys()

    if missing:
        raise ValueError(f"The destination map is missing selected wheels: {sorted(missing)=!r}")

    return [paths[(entry["source_path"], entry["sha256"])] for entry in entries]


def pip_requirements(entries, paths):
    return "".join(
        f"{path.as_uri()} --hash=sha256:{entry['sha256']}\n"  # machine-string: pip requires a file URI followed by its exact hash option.
        for (entry, path) in zip(entries, paths, strict=True)
    )


def registry_wheels(package):
    if (package.version is None) or (not package.wheels) or (package.sdist is not None):
        raise ValueError(f"{package.name=!s}: expected versioned registry wheels only")

    return package.wheels


def read_locked(lock, *, require_target=True):
    """Validate a lock's artifact declarations; seed versions need no installation selection."""
    envelope = json.loads(lock_input(lock))

    if envelope["wheelhouse-lock"] != 1:
        raise ValueError("Unsupported wheelhouse lock version")

    target = envelope["target"]
    expected_target = target_environment(target)

    if require_target and (target != expected_target):
        differing = sorted(
            key
            for key in target.keys() | expected_target.keys()
            if target.get(key) != expected_target.get(key)
        )

        raise ValueError(f"The lock was created for a different target; differing fields: {differing=!s}")

    evidence = envelope["metadata"]
    document = Pylock.from_dict(envelope["resolution"])

    for package in document.packages:
        wheels = registry_wheels(package)
        local = [(wheel.path is not None) for wheel in wheels]

        if any(local):
            if not all(local) or (package.index is not None):
                raise ValueError(f"{package.name=!s}: local wheels must have local provenance exclusively")
        else:
            validate_url(package.index)

        for wheel in wheels:
            if wheel.path is not None:
                if (wheel.url is not None) or not Path(wheel.path).is_absolute():
                    raise ValueError(f"{package.name=!s}: local wheel requires an absolute path without a URL")
            else:
                validate_url(wheel.url)

            name = wheel.filename

            validate_wheel_filename(name)

            digest = wheel.hashes.get("sha256")

            if not _sha256_text(digest) or not _sha256_text(evidence.get(digest)):
                raise ValueError(f"{name=!s} from {wheel.url or wheel.path=!s}: required artifact hash or metadata evidence is absent")

    return (envelope, document)


def load_locked(lock):
    """Select installation artifacts only after admitting the current target."""
    (envelope, document) = read_locked(lock)

    return (envelope, document, list(document.select()))


def missing_wheels(artifacts, evidence, directory_fd):
    missing = []

    for (package, wheel) in artifacts:
        try:
            if wheel.path is not None:
                verify_wheel(wheel.path, wheel, evidence)
            else:
                verify_wheel(wheel.filename, wheel, evidence, directory_fd)
        except FileNotFoundError:
            if wheel.path is not None:
                raise FileNotFoundError(f"Missing locked local wheel: {wheel.path=!s}") from None

            missing.append((package, wheel))

    return missing


def consume(action, lock, pool, local_output=None, requirements_output=None, destination_map=None):
    """Consume the existing selection, publishing only completely verified wheels."""
    (lock, pool) = (Path(lock).resolve(), Path(pool).resolve())
    requirements_output = Path(requirements_output) if requirements_output is not None else None
    map_path = Path(destination_map) if destination_map is not None else None
    captured_map = json.loads(map_path.read_text(encoding="utf-8")) if map_path is not None else None

    if (map_path is not None) and (requirements_output is None):
        raise ValueError("A destination map requires a requirements output path")

    outputs = [Path(path).resolve() for path in (local_output, requirements_output) if path is not None]

    if len(outputs) > 1:
        raise ValueError("Choose one installation projection: local lock or requirements")

    for output in outputs:
        if output == lock:
            raise ValueError("A disposable installation projection must not replace the authoritative lock")

        if (output == pool) or (pool in output.parents):
            raise ValueError("Write disposable installation projections outside the shared wheel pool")

        if (map_path is not None) and (output == map_path.resolve()):
            raise ValueError("An installation projection must not replace its destination map")

    if local_output is not None:
        local_output = Path(local_output)

        if not is_valid_pylock_path(local_output):
            raise ValueError("The local projection must be named pylock.toml or pylock.<name>.toml")

    (envelope, document, artifacts) = load_locked(lock)
    evidence = envelope["metadata"]
    downloaded = []
    entries = artifact_entries(artifacts, pool)
    paths = installation_paths(entries, captured_map)

    for entry in entries:
        if Path(entry["source_path"]).resolve() in outputs:
            raise ValueError(f"An installation projection must not replace a selected wheel: {entry['source_path']=!s}")

    with pool_lock(pool) as directory_fd:
        missing = missing_wheels(artifacts, evidence, directory_fd)

    if missing and (action == "check"):
        missing_filenames = [wheel.filename for (_, wheel) in missing]

        raise FileNotFoundError(f"Missing locked wheels: {missing_filenames=!s}")

    if missing:
        with acquisition_lock(pool) as directory_fd:
            # Another cooperating writer may have completed while we waited.
            missing = missing_wheels(missing, evidence, directory_fd)

            for (_, wheel) in missing:
                if acquire_wheel(wheel, pool, directory_fd, evidence[wheel.hashes["sha256"]]):
                    downloaded.append(wheel.filename)

    if local_output is not None:
        projection = local_lock(document, pool.resolve(), artifacts)

        atomic_write(local_output, projection.encode("utf-8"))

    if requirements_output is not None:
        atomic_write(requirements_output, pip_requirements(entries, paths).encode("utf-8"))

    return {
        "artifacts": [
            wheel.filename
            for (_, wheel) in artifacts
        ],
        "downloaded": downloaded,
        "artifact_entries": entries,
    }


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs))


@dataclass(frozen=True)
class PackageSource:
    """Bind a package to one publisher listing or one immutable wheel."""

    url: str | None = None
    is_page: bool = False
    path: Path | None = None
    sha256: str | None = None

    @property
    def exact(self):
        return (self.sha256 is not None)

    def listing_url(self, package):
        return self.url if self.is_page else self.url.rstrip("/") + "/" + package + "/"


def source_artifact(package, source):
    """Describe and validate an exact binding without opening wheel bytes."""
    filename = source.path.name if source.path is not None else unquote(urlsplit(source.url).path.rsplit("/", 1)[-1])

    validate_wheel_filename(filename)

    (name, version, _, tags) = parse_wheel_filename(filename)

    if name != package:
        raise ValueError(f"Exact wheel {filename=!s} does not match package {package=!s}")

    if not tags.intersection(sys_tags()):
        raise ValueError(f"Exact wheel {filename=!s} is incompatible with the running target")

    return {
        "name": filename,
        "sha256": source.sha256,
        "url": source.url,
        "index": source.url,
        "package": name,
        "version": version,
        "tags": tags,
        "metadata": None,
        "path": source.path,
    }


def prepare_package(project, package, pool):
    """Prepare one exact declaration without solving its dependencies."""
    (_, sources, _) = read_project(Path(project))
    package = canonicalize_name(package, validate=True)
    source = sources.get(package)

    if (source is None) or (not source.exact):
        raise ValueError(f"Preparation requires an exact wheel and SHA-256 declaration for {package=!s}")

    item = source_artifact(package, source)

    wheel = PackageWheel(
        name=item["name"],
        url=source.url,
        path=str(source.path) if source.path is not None else None,
        hashes={"sha256": source.sha256},
    )

    downloaded = False

    if source.path is not None:
        verified_metadata(source.path, wheel)
        path = source.path
    else:
        pool = Path(pool)

        try:
            with pool_lock(pool) as directory_fd:
                verified_metadata(wheel.filename, wheel, directory_fd=directory_fd)
        except FileNotFoundError:
            with acquisition_lock(pool) as directory_fd:
                downloaded = acquire_wheel(wheel, pool, directory_fd)

        path = pool.resolve() / item["name"]

    return {"artifacts": [item["name"]], "downloaded": [item["name"]] if downloaded else [], "path": str(path)}


def read_project(
    project_file: Path,
    *,
    groups: tuple[str, ...] = ()
) -> tuple[list[str], dict[str, PackageSource], set[str]]:
    """Read static intent; packaging owns selected dependency-group expansion."""

    with project_file.open("rb") as stream:
        project_document = tomllib.load(stream)

    project_settings = project_document.get("project", {})

    if "dependencies" in project_settings.get("dynamic", []):
        raise ValueError("Dynamic dependencies require a build; supply static project.dependencies")

    dependencies = project_settings.get("dependencies")

    if (dependencies is None) and groups:
        dependencies = []

    if not isinstance(dependencies, list) or not all(isinstance(x, str) for x in dependencies):
        raise ValueError("Expected a project.dependencies list of named PEP 508 requirements")

    if groups:
        dependencies = [
            *dependencies,
            *resolve_dependency_groups(project_document.get("dependency-groups", {}), *groups),
        ]

    marker_names = set()
    requirement_lines = []

    for requirement_text in dependencies:
        requirement = Requirement(requirement_text)

        if (requirement.url is not None) or ("\n" in requirement_text) or ("\r" in requirement_text):
            raise ValueError(f"Direct URLs and requirements-file directives are unsupported: {requirement_text=!s}")

        marker_names.update(marker_fields(requirement.marker))
        requirement_lines.append(str(requirement))

    if (
        project_settings.get("requires-python") and
        not SpecifierSet(project_settings["requires-python"]).contains(
            platform.python_version(),
            prereleases=True
        )
    ):
        raise ValueError(f"This interpreter does not satisfy project.requires-python: {project_settings['requires-python']=!s}")

    source_settings = project_document.get("tool", {}).get("wheelhouse", {})

    if "index" not in source_settings:
        raise ValueError("Declare tool.wheelhouse.index in the project file")

    package_sources = {"default": PackageSource(source_settings["index"])}

    for (package_name, source_binding) in source_settings.get("sources", {}).items():
        normalized_name = canonicalize_name(package_name, validate=True)

        if normalized_name in package_sources:
            raise ValueError(f"Duplicate or reserved package source: {package_name=!s}")

        if isinstance(source_binding, str):
            package_sources[normalized_name] = PackageSource(source_binding)
        elif (
            isinstance(source_binding, dict) and
            (set(source_binding) == {"page"}) and
            isinstance(source_binding["page"], str)
        ):
            package_sources[normalized_name] = PackageSource(source_binding["page"], is_page=True)
        elif isinstance(source_binding, dict) and (set(source_binding) in ({"wheel", "sha256"}, {"path", "sha256"})):
            if not _sha256_text(source_binding["sha256"]):
                raise ValueError(f"Declare a lowercase 64-character SHA-256 for package source {package_name=!s}")

            if "path" in source_binding:
                if not isinstance(source_binding["path"], str) or (not source_binding["path"]):
                    raise ValueError(f"Declare a local wheel path for package source {package_name=!s}")

                local = Path(os.path.abspath(project_file.parent / source_binding["path"]))
                package_sources[normalized_name] = PackageSource(path=local, sha256=source_binding["sha256"])
            else:
                if not isinstance(source_binding["wheel"], str):
                    raise ValueError(f"Declare an HTTPS wheel URL for package source {package_name=!s}")

                package_sources[normalized_name] = PackageSource(
                    url=source_binding["wheel"],
                    sha256=source_binding["sha256"]
                )
        else:
            raise ValueError(f"Declare an index URL or a table containing only page, wheel/sha256, or path/sha256 for package source {package_name=!s}")

    for (package_name, source_binding) in package_sources.items():
        if source_binding.url is not None:
            source_url = validate_url(source_binding.url)

            if source_url.fragment or (source_url.query and (not source_binding.exact)):
                raise ValueError(f"Package source URLs must not contain a query or fragment: {source_binding.url=!s}")

        if source_binding.exact:
            source_artifact(package_name, source_binding)

    return (requirement_lines, package_sources, marker_names)


@dataclass(frozen=True)
class PackageConstraint:
    """Keep an issued requirement and its permitted artifact hashes together."""

    requirement: Requirement
    hashes: frozenset[str]


def read_constraints(constraints_file: Path) -> dict[str, PackageConstraint]:
    """Read hashed requirement stanzas, never resolver options or source directives."""
    issued_constraints: dict[str, PackageConstraint] = {}
    continuation: list[str] = []

    for (line_number, physical_line) in enumerate(lock_input(constraints_file).decode("utf-8").splitlines(), 1):
        constraint_line = physical_line.strip()

        if (not constraint_line) or constraint_line.startswith("#"):
            continue

        continuation.append(constraint_line.removesuffix("\\").rstrip())

        if constraint_line.endswith("\\"):
            continue

        requirement_stanza = " ".join(continuation)

        continuation.clear()
        matched_stanza = re.fullmatch(r"(.+?)((?:\s+--hash=sha256:[0-9a-f]{64})+)", requirement_stanza)

        if matched_stanza is None:
            raise ValueError(f"Cannot read constraints {constraints_file=!s} at {line_number=}: expected a requirement followed by SHA-256 hashes")

        try:
            issued_requirement = Requirement(matched_stanza[1])
        except InvalidRequirement as error:
            raise ValueError(
                f"Cannot read constraints {constraints_file=!s} at {line_number=}: invalid named requirement"
            ) from error

        package_name = canonicalize_name(issued_requirement.name)

        if issued_requirement.url or issued_requirement.extras or (not issued_requirement.specifier):
            raise ValueError(f"Cannot constrain {package_name=!s}: require a named version constraint without extras or a direct URL")

        if package_name in issued_constraints:
            raise ValueError(f"Cannot read constraints {constraints_file=!s}: repeated package {package_name=!s}")

        if marker_variables(issued_requirement.marker) - set(default_environment()):
            raise ValueError(f"Cannot constrain {package_name=!s}: use environment markers, not extra or dependency-group markers")

        issued_constraints[package_name] = PackageConstraint(
            issued_requirement,
            frozenset(re.findall(r"--hash=sha256:([0-9a-f]{64})", matched_stanza[2])),
        )

    if continuation:
        raise ValueError(f"Cannot read constraints {constraints_file=!s}: unfinished continuation")

    return issued_constraints


def lock_project(
    project: Path | str,
    pool: Path | str,
    output: Path | str,
    offline: bool = False,
    *,
    groups: tuple[str, ...] = (),
    constraints: Path | None = None,
    seed_lock: Path | None = None,
    upgrade_packages: tuple[str, ...] = (),
) -> dict[str, str | int]:
    """Give uv metadata and two views of each declared publisher; never wheel bytes."""
    (project, pool, output) = map(Path, (project, pool, output))
    groups = tuple(dict.fromkeys(canonicalize_name(group, validate=True) for group in groups))
    (requirements, sources, marker_names) = read_project(project, groups=groups)
    declared_constraints = read_constraints(Path(constraints)) if constraints is not None else {}

    active_constraints = {
        name: constraint
        for (name, constraint) in declared_constraints.items()
        if (constraint.requirement.marker is None) or constraint.requirement.marker.evaluate()
    }

    upgrades = [canonicalize_name(name, validate=True) for name in upgrade_packages]

    if len(upgrades) != len(set(upgrades)):
        raise ValueError("Choose each package to upgrade only once")

    if upgrades and (seed_lock is None):
        raise ValueError("Selected upgrades require --seed-lock to preserve other prior preferences")

    seed_document = None

    if seed_lock is not None:
        # Current roots own the selection; a prior graph supplies only preferences.
        (_prior_envelope, seed_document) = read_locked(Path(seed_lock), require_target=False)

        unknown_upgrades = set(upgrades) - {package.name for package in seed_document.packages}

        if unknown_upgrades:
            raise ValueError(f"Cannot upgrade packages absent from the seed lock: {sorted(unknown_upgrades)=!r}")

    if output.resolve().is_relative_to(pool.resolve()):
        raise ValueError("Write the project lock outside the shared wheelhouse")

    inputs = {project.resolve()} | {source.path.resolve() for source in sources.values() if source.path is not None}

    if constraints is not None:
        inputs.add(Path(constraints).resolve())

    if output.resolve() in inputs:
        raise ValueError("Write the project lock separately from its project, constraints and local wheel inputs")

    if output.exists() or output.is_symlink():
        if not stat.S_ISREG(output.lstat().st_mode):
            raise ValueError(f"Cannot replace lock output {output=!s}: expected a regular file")

        if any((path.exists() and output.samefile(path)) for path in inputs):
            raise ValueError("The lock output must not alias an input through a hard link")

    initial = {path.name for path in pool.iterdir()}
    tags = set(sys_tags())
    (artifacts, observed, failures) = ({}, {}, [])
    transport_failures = {}

    def publisher_get(request):
        address = request.full_url if isinstance(request, urllib.request.Request) else request

        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = (response.read(), response.geturl())
        except (urllib.error.URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
            if isinstance(error, urllib.error.HTTPError):
                retryable = (error.code in (408, 429, 500, 502, 503, 504))

                error.close()
            else:
                reason = error.reason if isinstance(error, urllib.error.URLError) else error

                retryable = (
                    transient_tunnel_failure(reason) or
                    isinstance(
                        reason,
                        (TimeoutError, ConnectionError, IncompleteRead)
                    )
                )

            if retryable:
                transport_failures[address] = error

            raise

        # Both catalog views share this upstream identity; another resource cannot recover it.
        transport_failures.pop(address, None)

        return result

    @lru_cache(maxsize=None)
    def cached(name, checksum):
        if (name not in initial) or (checksum is None):
            return False

        try:
            with wheel_file(pool / name, checksum):
                return True
        except FileNotFoundError:
            return False

    @lru_cache(maxsize=None)
    def page(package):
        source = sources.get(package, sources["default"])

        if offline and (source.path is None):
            if package in sources:
                raise ValueError(f"Offline resolution requires a local wheel binding for explicitly sourced {package=!s}")

            entries = []

            for filename in sorted(initial):
                if not filename.endswith(".whl"):
                    continue

                try:
                    (name, _version, _build, wheel_tags) = parse_wheel_filename(filename)
                except InvalidWheelFilename:
                    continue

                if (name != package) or not wheel_tags.intersection(tags):
                    continue

                path = pool.resolve() / filename

                with wheel_file(path) as stream:
                    checksum = hashlib.file_digest(stream, "sha256").hexdigest()

                candidate = PackageSource(url=None, path=path, sha256=checksum)
                item = source_artifact(package, candidate)
                identity = str(path) + "\n" + checksum
                token = hashlib.sha256(identity.encode()).hexdigest()
                artifacts[token] = item

                entries.append((token, {}))

            return entries

        if source.exact:
            artifact = source_artifact(package, source)
            identity = str(source.path or source.url) + "\n" + source.sha256
            token = hashlib.sha256(identity.encode()).hexdigest()

            artifacts[token] = artifact

            return [(token, {})]

        index = source.url
        address = source.listing_url(package)

        try:
            (data, base) = publisher_get(urllib.request.Request(address, headers={"Accept": "text/html"}))
            parser = Links()

            parser.feed(data.decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 404:
                error.close()

                return []

            raise RuntimeError(f"Publisher index {address=!s}: {error=!s}") from error
        except Exception as error:
            raise RuntimeError(f"Publisher index {address=!s}: {error=!s}") from error

        entries = []

        for attrs in parser.links:
            source = urljoin(base, attrs.get("href") or "")
            parts = urlsplit(source)
            filename = unquote(parts.path.rsplit("/", 1)[-1])

            if not filename.endswith(".whl"):
                continue

            try:
                (name, version, _, wheel_tags) = parse_wheel_filename(filename)
            except InvalidWheelFilename:
                continue

            validate_wheel_filename(filename)

            if name != package:
                raise ValueError(f"Wrong artifact identity from {address=!s}: {filename=!s}")

            validate_url(source)
            values = parse_qs(parts.fragment).get("sha256", [])
            checksum = values[0] if (len(values) == 1) and _sha256_text(values[0]) else None
            url = parts._replace(fragment="").geturl()

            artifact_identity = (
                f"{url}\n"
                f"{checksum}"  # machine-string: SHA-256 hashes this URL/checksum serialization; expression labels would change artifact tokens.
            )

            token = hashlib.sha256(artifact_identity.encode()).hexdigest()

            artifact = {
                "name": filename,
                "sha256": checksum,
                "url": url,
                "index": index,
                "package": name,
                "version": version,
                "tags": wheel_tags,
                "metadata": attrs.get("data-core-metadata", attrs.get("data-dist-info-metadata")),
            }

            if (token in artifacts) and (artifacts[token] != artifact):
                raise ValueError(f"Conflicting index entries for {filename=!s} at {index=!s}")

            artifacts[token] = artifact

            entries.append((token, attrs))

        return entries

    def permitted_candidates(package: str) -> list[tuple[str, dict]]:
        """Apply issued artifact constraints before uv can choose a candidate."""
        constraint = active_constraints.get(package)

        return [
            (token, attributes)
            for (token, attributes) in page(package)
            if
            (
                (constraint is None) or
                (
                    (artifacts[token]["sha256"] in constraint.hashes) and
                    constraint.requirement.specifier.contains(artifacts[token]["version"], prereleases=True)
                )
            )
        ]

    @lru_cache(maxsize=None)
    def metadata(token):
        item = artifacts[token]
        (filename, checksum) = (item["name"], item["sha256"])

        try:
            if checksum is None:
                raise ValueError("Publisher did not supply one valid artifact SHA-256")

            if item.get("path") is not None:
                with wheel_file(item["path"], checksum) as stream:
                    data = wheel_metadata(stream)
            elif cached(filename, checksum):
                with wheel_file(pool / filename, checksum) as stream:
                    data = wheel_metadata(stream)
            else:
                hint = item["metadata"]

                if not hint:
                    raise ValueError("Required separate metadata is unavailable; wheel downloads are forbidden during resolution")

                parts = urlsplit(item["url"])
                address = parts._replace(path=parts.path + ".metadata").geturl()

                (data, _) = publisher_get(address)

                if hint != "true":
                    (algorithm, expected) = hint.split("=", 1)

                    if hashlib.new(algorithm, data).hexdigest() != expected:
                        raise ValueError(f"Publisher metadata hash mismatch: {address=!s}")

            marker_names.update(validate_metadata(data, filename))

            return data
        except Exception as error:
            raise RuntimeError(f"Metadata for {filename=!s} from {item['index']=!s}: {error=!s}") from error

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.serve(True)

        def do_HEAD(self):
            self.serve(False)

        def serve(self, body):
            try:
                (data, content_type) = self.route(body)

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()

                if body:
                    self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # uv can abandon an in-flight prefetch.
            except Exception as error:
                for (address, failure) in transport_failures.items():
                    if error.__cause__ is failure:
                        transport_failures[address] = error

                        break
                else:
                    failures.append(error)

                try:
                    self.send_error(502, "Wheelhouse metadata request failed")
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def route(self, body):
            route = urlsplit(self.path).path.strip("/").split("/")

            if (len(route) == 2) and (route[0] in ("cached", "all")):
                (kind, package) = route
                package = canonicalize_name(package, validate=True)
                links = []

                for (token, attrs) in permitted_candidates(package):
                    item = artifacts[token]
                    (filename, checksum) = (item["name"], item["sha256"])

                    if kind == "cached":
                        if not item["tags"].intersection(tags):
                            continue

                        try:
                            if (item.get("path") is None) and not cached(filename, checksum):
                                continue
                        except Exception as error:
                            raise RuntimeError(
                                f"Local wheel {filename=!s} from {item['index']=!s}: {error=!s}"
                            ) from error

                    try:
                        if not supports_python(attrs.get("data-requires-python")):
                            continue
                    except InvalidSpecifier:
                        # An optional index hint cannot replace the selected Core Metadata.
                        attrs = attrs.copy()

                        del attrs["data-requires-python"]

                    flags = ''.join(
                        f' {name}="{html.escape(attrs[name] or "", quote=True)}"'  # machine-string: uv parses these HTML attributes; expression labels would change their names and values.
                        for name in ("data-requires-python", "data-yanked")
                        if name in attrs
                    )

                    # Always force metadata requests, including explicit errors for missing sidecars.
                    flags += ' data-core-metadata="true" data-dist-info-metadata="true"'

                    fragment = (
                        (
                            f"#sha256={checksum}"  # machine-string: uv parses this URL fragment as a SHA-256 parameter; expression labels would change the hash.
                        )
                        if checksum
                        else ""
                    )

                    links.append(
                        f'<a href="/wheel/{token}/{quote(filename)}{fragment}"{flags}>{html.escape(filename)}</a>'  # machine-string: uv parses these HTML wheel links; expression labels would change the artifact URLs and markup.
                    )

                return (("<!doctype html><html><body>" + "\n".join(links) + "</body></html>").encode(), "text/html")

            if (len(route) != 3) or (route[0] != "wheel") or (route[1] not in artifacts):
                raise ValueError(f"Unexpected resolver request: {self.path=!s}")

            (_, token, filename) = route
            item = artifacts[token]

            if unquote(filename) != (item["name"] + ".metadata"):
                raise RuntimeError(f"Wheel-byte request forbidden during resolution: {item['name']=!s} from {item['index']=!s}")

            data = metadata(token)

            if body:
                identity = (item["index"], item["package"], item["version"])

                observed.setdefault(identity, set()).add(hashlib.sha256(data).hexdigest())

            return (data, "application/octet-stream")

    with tempfile.TemporaryDirectory(prefix="wheelhouse-resolve-") as temporary, network_policy(metadata_only=True):
        work = Path(temporary)
        sanitized = work / "requirements.in"

        sanitized.write_text("\n".join(requirements) + "\n")
        raw = work / "pylock.toml"
        selection_arguments: list[str] = []

        if declared_constraints:
            sanitized_constraints = work / "constraints.txt"

            sanitized_constraints.write_text(
                "\n".join((
                    str(item.requirement)
                    for item in declared_constraints.values()
                )) + "\n"
            )

            selection_arguments.extend(("--constraint", str(sanitized_constraints)))

        if seed_document is not None:
            # uv reads its existing output as soft version preferences, not pins.
            # The final admission below still requires newly observed metadata
            # and this invocation's loopback artifacts for every selected wheel.
            raw.write_text(tomli_w.dumps(seed_document.to_dict()))

        for name in upgrades:
            selection_arguments.extend(("--upgrade-package", name))

        # Metadata was already serialized; serve it without one waiting thread per request.
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)

            thread.start()

            root = f"http://127.0.0.1:{server.server_port}"  # machine-string: uv connects to this loopback URL; expression labels would change its authority.

            environment = {
                key: value
                for (key, value) in os.environ.items()
                if not key.startswith(("UV_", "PIP_")) and (key != "VIRTUAL_ENV")
            }

            environment["NO_PROXY"] = environment["no_proxy"] = "127.0.0.1,::1"

            # Bound request fan-out and uv's native worker pool inside consumer PID caps.
            environment["UV_CONCURRENT_DOWNLOADS"] = "4"

            environment["UV_CONCURRENT_INSTALLS"] = "2"

            try:
                process = subprocess.run(
                    [
                        "uv",  # Delegate dependency solving to the installed resolver.
                        "--no-config",  # Ignore uv configuration outside this invocation.
                        "--no-cache",  # Prevent uv's cache from influencing pool preference.
                        "pip",  # Select uv's requirements-oriented interface.
                        "compile",  # Resolve dependencies without installing them.
                        str(sanitized),  # Use the validated requirements extracted from the project.
                        "--python",  # Resolve for the interpreter running this tool.
                        sys.executable,  # Keep interpreter selection consistent with recorded target tags.
                        "--no-python-downloads",  # Fail rather than acquire a different interpreter.
                        "--only-binary=:all:",  # Exclude source distributions and build steps.
                        "--index",  # Give the cached view precedence over the complete view.
                        root + "/cached/",  # Expose eligible wheels already present in the shared pool.
                        "--default-index",  # Use the complete view when cached candidates cannot solve.
                        root + "/all/",  # Expose the same declared publishers through the adapter.
                        "--index-strategy",  # Permit backtracking beyond the preferred cached view.
                        "unsafe-first-match",  # Prefer cached versions across two views of the same publisher.
                        "--allow-insecure-host",  # Allow HTTP only for the in-process adapter.
                        "127.0.0.1",  # Publisher requests still pass through the HTTPS policy.
                        "--no-header",  # Omit the generated command header from the lock.
                        "--quiet",  # Keep resolver progress out of the tool's JSON output.
                        "--output-file",  # Select uv's native lock output by its pylock.toml filename.
                        str(raw),  # Stage the result before validating and restoring publisher URLs.
                        *selection_arguments,
                    ],
                    cwd=work,
                    env=environment,
                    capture_output=True,
                    text=True,
                )
            finally:
                server.shutdown()
                thread.join()

        failures.extend(transport_failures.values())

        if failures:
            raise RuntimeError(str(failures[0])) from failures[0]

        if process.returncode:
            resolver_error = process.stderr.strip()

            if offline:
                local_wheels = [str(source.path) for source in sources.values() if source.path is not None]

                raise RuntimeError(
                    f"uv could not resolve dependencies using {local_wheels=!s} and {pool=!s}:\n"
                    f"{resolver_error=!s}"
                )

            raise RuntimeError(f"uv could not resolve dependencies:\n"
                f"{resolver_error=!s}")

        document = Pylock.from_dict(tomllib.loads(raw.read_text()))
        (evidence, packages) = ({}, [])

        for package in document.packages:
            name = package.name
            source = sources.get(name, sources["default"])
            index = None if offline or (source.path is not None) else source.url
            identity = (index, name, package.version)
            digests = observed.get(identity, set())

            if len(digests) != 1:
                raise ValueError(f"Expected one consistent metadata digest for {name=!s} {package.version=!s} from {index=!s}")

            expected = next(iter(digests))
            wheels = []

            for wheel in registry_wheels(package):
                alias = urlsplit(wheel.url)
                parts = alias.path.strip("/").split("/")

                alias_origin = f"{alias.scheme}://{alias.netloc}"  # machine-string: The URL origin comparison requires scheme://authority syntax without expression labels.

                if (alias_origin != root) or (len(parts) != 3) or (parts[0] != "wheel"):
                    raise ValueError(f"Unexpected artifact URL from uv for {name=!s}")

                item = artifacts[parts[1]]

                if (
                    (unquote(parts[2]) != item["name"]) or
                    (
                        (item["index"], item["package"], item["version"]) != identity
                    )
                ):
                    raise ValueError(f"Artifact identity changed during resolution for {name=!s}")

                checksum = item["sha256"]

                if (wheel.hashes.get("sha256") != checksum) or (checksum is None):
                    raise ValueError(f"uv artifact hash disagrees with publisher for {item['name']=!s}")

                constraint = active_constraints.get(name)

                if (
                    (constraint is not None) and
                    (
                        (checksum not in constraint.hashes) or
                        (not constraint.requirement.specifier.contains(package.version, prereleases=True))
                    )
                ):
                    raise ValueError(f"Resolved wheel violates issued constraints for {name=!s} {package.version=!s}")

                require_python(metadata(parts[1]))

                wheels.append(
                    replace(
                        wheel,
                        url=item["url"],
                        path=str(item["path"]) if item.get("path") is not None else None,
                        name=item["name"],
                        upload_time=None,
                    )
                )

                # uv may use one wheel's metadata for a version. Every retained wheel
                # must match those exact bytes before acquisition or offline use.
                evidence[checksum] = expected

            packages.append(replace(package, index=index, wheels=wheels))

        for package in packages:
            if package.name in declared_constraints:
                marker_names.update(marker_fields(declared_constraints[package.name].requirement.marker))

        envelope = {
            "wheelhouse-lock": 1,
            "target": target_environment(marker_names),
            "resolution": replace(document, packages=packages).to_dict(),
            "metadata": evidence,
        }

        if groups:
            envelope["groups"] = list(groups)

        encoded = (json.dumps(envelope, indent=2, sort_keys=True) + "\n").encode()

        atomic_write(output, encoded)

    return {"lock": str(output), "packages": len(packages), "wheel-downloads": 0}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)

    for action in ("lock", "acquire", "check"):
        command = subcommands.add_parser(action)

        command.add_argument(
            "--lock",
            type=Path,
            required=(action != "acquire")
        )  # Write the authoritative lock for lock; read it for acquire/check.

        command.add_argument(
            "--pool",
            type=Path,
            required=True
        )  # Use this shared wheel directory for preference, acquisition and verification.

        if action == "lock":
            command.add_argument("--offline", action="store_true")

            command.add_argument(
                "--group",
                action="append",
                default=[],
                help="Include a PEP 735 group alongside project.dependencies; repeat to select multiple groups",
            )

            command.add_argument(
                "--constraints",
                type=Path,
                help="Constrain versions and wheel hashes using an issued hashed requirements file",
            )

            command.add_argument(
                "--seed-lock",
                type=Path,
                help="Prefer compatible versions from this previous Wheelhouse lock"
            )

            command.add_argument(
                "--upgrade-package",
                action="append",
                default=[],
                help="Upgrade this seeded package while retaining other compatible preferences; repeat as needed",
            )

            command.add_argument(
                "--project",
                type=Path,
                required=True
            )  # Resolve the dependencies and sources declared by this pyproject.toml.
        else:
            if action == "acquire":
                command.add_argument("--project", type=Path)
                command.add_argument("--package")

            projections = command.add_mutually_exclusive_group()

            projections.add_argument(
                "--local-lock",
                type=Path
            )  # Optionally write a disposable pylock projection with verified local wheel paths.

            if action == "check":
                projections.add_argument(
                    "--requirements",
                    type=Path
                )  # Write hashed local wheel references for offline pip/uv installation.

                command.add_argument(
                    "--destination-map",
                    type=Path
                )  # Map the complete selection to absolute installation paths.

    arguments = parser.parse_args(argv)
    action = arguments.action

    if action == "acquire":
        prepare = (arguments.project is not None) or (arguments.package is not None)

        if prepare:
            if (arguments.project is None) or (arguments.package is None):
                parser.error("Source preparation requires --project and --package together")

            if (arguments.lock is not None) or (arguments.local_lock is not None):
                parser.error(
                    "Source preparation does not accept --lock or --local-lock; acquire that environment through its lock separately"
                )
        elif arguments.lock is None:
            parser.error("acquire requires --lock or --project and --package")

    try:
        if (action == "acquire") and (arguments.project is not None):
            result = prepare_package(arguments.project, arguments.package, arguments.pool)
        elif action == "lock":
            result = lock_project(
                arguments.project,
                arguments.pool,
                arguments.lock,
                arguments.offline,
                groups=tuple(arguments.group),
                constraints=arguments.constraints,
                seed_lock=arguments.seed_lock,
                upgrade_packages=tuple(arguments.upgrade_package),
            )
        else:
            result = consume(
                action,
                arguments.lock,
                arguments.pool,
                arguments.local_lock,
                getattr(arguments, "requirements", None),
                getattr(arguments, "destination_map", None),
            )
    except Exception as error:
        print(f"wheelhouse: {action=} failed", file=sys.stderr)
        traceback.print_exception(error, file=sys.stderr)

        return 1

    print(json.dumps(result, sort_keys=True))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
