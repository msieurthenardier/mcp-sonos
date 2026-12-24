"""The lock files must cover what pyproject.toml asks for.

The image installs only from requirements.lock, so a dependency changed in
pyproject.toml without regenerating the lock has to fail here.
"""

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

tomllib = pytest.importorskip("tomllib")  # Python 3.11+

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def locked(filename):
    """``{name: {versions}}``; a universal lock can list a package twice."""
    pins = {}
    text = (ROOT / filename).read_text(encoding="utf-8")
    for name, version in re.findall(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", text, re.M):
        pins.setdefault(canonicalize_name(name), set()).add(version)
    return pins


def assert_covered(requirements, filename):
    pins = locked(filename)
    for text in requirements:
        requirement = Requirement(text)
        versions = pins.get(canonicalize_name(requirement.name))
        assert versions, f"{requirement.name} is not in {filename}; regenerate it"
        for version in versions:
            assert requirement.specifier.contains(version, prereleases=True), (
                f"{filename} has {requirement.name} {version}, outside "
                f"'{text}'; regenerate it"
            )


def test_runtime_dependencies_and_build_backend_are_locked():
    assert_covered(
        PYPROJECT["project"]["dependencies"] + PYPROJECT["build-system"]["requires"],
        "requirements.lock",
    )


def test_dev_lock_covers_dev_dependencies():
    project = PYPROJECT["project"]
    assert_covered(
        project["dependencies"] + project["optional-dependencies"]["dev"],
        "requirements-dev.lock",
    )


def test_dev_lock_agrees_with_runtime_lock():
    dev = locked("requirements-dev.lock")
    for name, versions in locked("requirements.lock").items():
        assert dev.get(name) == versions, f"{name} differs between the lock files"
