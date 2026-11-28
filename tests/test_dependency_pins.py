"""Guards that keep release builds reproducible.

Every dependency must be pinned to an exact version, and CI and the release
workflow must both take their Python version from .python-version.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[0-9][A-Za-z0-9.+!-]*$")


def _requirement_lines(name):
    for raw in (ROOT / name).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            yield line


def test_runtime_requirements_are_exact_pins():
    lines = list(_requirement_lines("requirements.txt"))
    assert lines
    unpinned = [line for line in lines if not PIN.match(line)]
    assert not unpinned, f"Pin these with ==: {unpinned}"


def test_dev_requirements_include_runtime_and_are_exact_pins():
    lines = list(_requirement_lines("requirements-dev.txt"))
    assert "-r requirements.txt" in lines
    unpinned = [line for line in lines if line != "-r requirements.txt" and not PIN.match(line)]
    assert not unpinned, f"Pin these with ==: {unpinned}"


def test_no_package_is_pinned_twice():
    names = []
    for file in ("requirements.txt", "requirements-dev.txt"):
        names += [line.split("==")[0].lower().replace("_", "-")
                  for line in _requirement_lines(file) if "==" in line]
    duplicates = {name for name in names if names.count(name) > 1}
    assert not duplicates


def test_workflows_use_the_shared_python_version():
    assert re.fullmatch(r"3\.\d+", (ROOT / ".python-version").read_text(encoding="utf-8").strip())
    for workflow in ("ci.yml", "release-on-tag.yml"):
        text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
        assert "python-version-file: .python-version" in text, workflow
        assert not re.search(r"^\s*python-version:", text, re.M), f"{workflow} hardcodes a Python version"
        assert "requirements-dev.txt" in text, workflow
