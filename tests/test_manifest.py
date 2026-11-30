"""plugin.json and the repository files must satisfy the Binary Ninja extension rules."""

from __future__ import annotations

import json
import os
import re

import pytest

from work_list import __version__

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REQUIRED = {
    "pluginmetadataversion": int,
    "name": str,
    "type": list,
    "api": list,
    "description": str,
    "longdescription": str,
    "license": dict,
    "platforms": list,
    "installinstructions": dict,
    "dependencies": dict,
    "version": str,
    "author": str,
    "minimumbinaryninjaversion": int,
}
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)(\.(0|[1-9]\d*))?$")
ALLOWED_TYPES = {"core", "ui", "architecture", "binaryview", "helper", "sync"}
FORBIDDEN_NAME_WORDS = ("binary ninja", "binja", "plugin", "extension")
PLATFORMS = ["Darwin", "Linux", "Windows"]
MIT_HEADER = "MIT License\n\nCopyright (c) 2026 Kazuma Matsumoto\n\nPermission is hereby granted, free of charge,"


@pytest.fixture(scope="module")
def manifest() -> dict:
    with open(os.path.join(ROOT, "plugin.json"), encoding="utf-8") as handle:
        return json.load(handle)


def _read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8", newline="") as handle:
        return handle.read()


def test_required_keys_and_types(manifest):
    for key, kind in REQUIRED.items():
        assert key in manifest, f"missing key {key}"
        value = manifest[key]
        assert isinstance(value, kind) and not isinstance(value, bool), f"{key} has type {type(value).__name__}"
    assert set(manifest) == set(REQUIRED), "unexpected keys in plugin.json"


def test_metadata_version(manifest):
    assert manifest["pluginmetadataversion"] == 2


def test_api(manifest):
    assert manifest["api"] == ["python3"]


def test_types(manifest):
    types = manifest["type"]
    assert types and set(types) <= ALLOWED_TYPES and len(types) == len(set(types))
    assert types == ["helper"]


def test_version(manifest):
    version = manifest["version"]
    assert VERSION_RE.fullmatch(version) and not version.startswith("v")
    assert version == "1.0.0" == __version__


def test_name(manifest):
    name = manifest["name"]
    assert name == "Work List" and name.strip() == name and 1 <= len(name) <= 64
    lowered = name.lower()
    for word in FORBIDDEN_NAME_WORDS:
        assert word not in lowered, f"name must not contain {word!r}"


def test_descriptions(manifest):
    description = manifest["description"]
    assert description == "Structured analysis TODO tracker in BNDB"
    assert 0 < len(description) <= 50 and "\n" not in description
    assert manifest["longdescription"] == ""  # the Extension Manager shows README.md instead


def test_platforms_and_install_instructions(manifest):
    assert manifest["platforms"] == PLATFORMS
    instructions = manifest["installinstructions"]
    assert sorted(instructions) == PLATFORMS
    assert all(isinstance(text, str) and text.strip() for text in instructions.values())


def test_author_dependencies_and_minimum_version(manifest):
    assert manifest["author"] == "Kazuma Matsumoto"
    assert manifest["dependencies"] == {}
    minimum = manifest["minimumbinaryninjaversion"]
    assert minimum == 10601 and not isinstance(minimum, bool)
    assert not os.path.exists(os.path.join(ROOT, "requirements.txt"))


def test_license_matches_the_license_file(manifest):
    license_info = manifest["license"]
    assert set(license_info) == {"name", "text"} and license_info["name"] == "MIT"
    on_disk = _read("LICENSE")
    assert "\r" not in on_disk and on_disk.startswith(MIT_HEADER)
    assert on_disk.endswith("OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\nSOFTWARE.\n")
    assert license_info["text"] == on_disk


def test_manifest_file_encoding():
    raw = _read("plugin.json")
    assert not raw.startswith("\ufeff") and raw.endswith("\n")
    json.loads(raw)


def test_repository_layout():
    for name in ("plugin.json", "LICENSE", "README.md", "__init__.py", ".gitignore", "pyproject.toml"):
        assert os.path.isfile(os.path.join(ROOT, name)), name
    for name in ("__init__.py", "plugin.py", "bn_adapter.py", "core/__init__.py", "core/models.py", "core/store.py", "core/merge.py", "core/exporters.py"):
        assert os.path.isfile(os.path.join(ROOT, "work_list", name)), name
    for name in ("conftest.py", "fake_binaryninja/binaryninja/__init__.py", "test_adapter.py", "test_manifest.py", "test_registration.py"):
        assert os.path.isfile(os.path.join(ROOT, "tests", name)), name


def test_gitignore_entries():
    entries = set(_read(".gitignore").split())
    assert {"__pycache__/", "*.pyc", ".pytest_cache/", "*.bndb", "dist/", "*.egg-info/", ".coverage"} <= entries


def test_pytest_configuration():
    text = _read("pyproject.toml")
    assert "[tool.pytest.ini_options]" in text
    assert 'testpaths = ["tests"]' in text
    assert 'addopts = "--import-mode=importlib -q"' in text


def test_readme_mentions_every_command_and_setting():
    from work_list import plugin

    readme = _read("README.md")
    for _, name, _, _, _ in plugin.command_table():
        label = name.split("\\")[-1]
        assert label in readme, f"README does not mention the command {label!r}"
    for key, _ in plugin.SETTINGS:
        assert f"`{key}`" in readme, f"README does not mention the setting {key!r}"
    assert not re.findall(r"!\[[^\]]*\]\((?!https://)", readme), "README images must use absolute URLs"
