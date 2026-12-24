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
    assert types == ["helper", "ui"]  # commands and API (helper) plus the Work List sidebar (ui)


def test_version(manifest):
    version = manifest["version"]
    assert VERSION_RE.fullmatch(version) and not version.startswith("v")
    assert version == "1.0.5" == __version__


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


def test_long_description(manifest):
    # 100+ characters: the Extension Manager shows this instead of README.md (whose
    # relative LICENSE link would not resolve there).
    long = manifest["longdescription"]
    assert 100 <= len(long) < 4000 and long == long.strip() and "\r" not in long
    assert "## Features" in long and "## Usage" in long
    assert "Plugins > Work List" in long and "Settings > Work List" in long
    assert not re.findall(r"\]\((?!https://)", long), "links in the long description must be absolute"
    assert "binaryninja-api/issues/2373" in long and "not affiliated with or endorsed by Vector 35" in long
    lowered = long.lower()
    for word in ("first", "only", "best", "better", "faster", "fastest"):
        assert not re.search(rf"\b{word}\b", lowered), word


def test_long_description_names_every_command(manifest):
    from work_list import plugin

    long = manifest["longdescription"]
    for _, name, _, _, _ in plugin.command_table():
        label = " > ".join(name.split("\\")[1:])  # "Export > CSV..." for the submenu
        assert label in long, f"the long description does not mention the command {label!r}"


def test_platforms_and_install_instructions(manifest):
    assert manifest["platforms"] == PLATFORMS
    instructions = manifest["installinstructions"]
    assert sorted(instructions) == PLATFORMS
    assert all(isinstance(text, str) and text.strip() for text in instructions.values())
    assert set(instructions.values()) == {"Install via the Extension Manager (Plugins > Manage Extensions)."}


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
    assert not raw.startswith("\ufeff") and raw.endswith("\n") and "\r" not in raw
    json.loads(raw)


def test_repository_layout():
    for name in (
        "plugin.json", "LICENSE", "README.md", "__init__.py", ".gitignore", ".gitattributes", "pyproject.toml",
        ".github/workflows/ci.yml", ".github/workflows/release.yml",
    ):
        assert os.path.isfile(os.path.join(ROOT, name)), name
    for name in ("__init__.py", "plugin.py", "bn_adapter.py", "core/__init__.py", "core/models.py", "core/store.py", "core/merge.py", "core/exporters.py"):
        assert os.path.isfile(os.path.join(ROOT, "work_list", name)), name
    for name in ("conftest.py", "fake_binaryninja/binaryninja/__init__.py", "test_adapter.py", "test_manifest.py", "test_registration.py"):
        assert os.path.isfile(os.path.join(ROOT, "tests", name)), name


def test_gitignore_entries():
    entries = set(_read(".gitignore").split())
    assert {"__pycache__/", "*.pyc", ".pytest_cache/", "*.bndb", "dist/", "*.egg-info/", ".coverage", "htmlcov/"} <= entries


def test_line_endings_are_normalized_by_git():
    # Without it, Windows checkouts get CRLF copies and the LICENSE test fails there.
    assert _read(".gitattributes") == "* text=auto eol=lf\n"


def test_pytest_configuration():
    text = _read("pyproject.toml")
    assert text.startswith("# Work List is a Binary Ninja plugin, not an installable Python distribution.\n")
    assert "[tool.pytest.ini_options]" in text
    assert 'testpaths = ["tests"]' in text
    assert 'addopts = "--import-mode=importlib -q"' in text


def test_coverage_configuration():
    text = _read("pyproject.toml")
    assert 'source = ["work_list"]' in text and "branch = true" in text
    assert 'include = ["work_list/core/*"]' in text and "fail_under = 90" in text and "show_missing = true" in text


def test_workflows():
    ci = _read(".github/workflows/ci.yml")
    assert "fail-fast: false" in ci
    assert "os: [ubuntu-latest, windows-latest]" in ci
    assert "macos" not in ci
    assert 'python-version: ["3.10", "3.11", "3.12", "3.13"]' in ci
    assert "python -m coverage run -m pytest tests/" in ci and "python -m coverage report" in ci
    release = _read(".github/workflows/release.yml")
    assert "uses: Vector35/plugin_actions@v1" in release and "workflow_dispatch:" in release


def test_readme_mentions_every_command_and_setting():
    from work_list import plugin

    readme = _read("README.md")
    for _, name, _, _, _ in plugin.command_table():
        label = name.split("\\")[-1]
        assert label in readme, f"README does not mention the command {label!r}"
        if name.count("\\") > 1:  # a submenu: the README gives the whole menu path
            path = "Plugins > " + name.replace("\\", " > ")
            assert path in readme, f"README does not give the menu path {path!r}"
    assert "Export\\" not in readme  # the internal separator is not a menu path
    for key, properties in plugin.SETTINGS:
        assert f"`{key}`" in readme, f"README does not mention the setting {key!r}"
        assert properties["title"] in readme, f"README does not mention the setting title {properties['title']!r}"
    assert not re.findall(r"!\[[^\]]*\]\((?!https://)", readme), "README images must use absolute URLs"


def test_readme_describes_only_released_layouts():
    readme = _read("README.md")
    assert "Work List 1.0" not in readme and "Earlier versions of Work List" not in readme


def test_no_byline_or_ai_wording_in_the_readme():
    readme = _read("README.md")
    name = "Kazuma " + "Matsumoto"
    # The copyright holder is named in LICENSE and plugin.json only; the README ends with
    # the plain license line.
    assert name not in readme
    assert readme.endswith("\n\nMIT, see [LICENSE](LICENSE).\n")
    lowered = readme.lower()
    for phrase in ("by " + name.lower(), "author:", "credits:"):
        assert phrase not in lowered, phrase
    for phrase in ("co-authored" + "-by", "generated " + "with", "anthro" + "pic", "clau" + "de", "chat" + "gpt"):
        assert phrase not in lowered, phrase


def _section(text: str, heading: str) -> str:
    """The body of a ``## `` section (up to the next ``## `` heading)."""
    start = text.index(f"\n{heading}\n") + len(heading) + 2
    end = text.find("\n## ", start)
    return text[start:] if end < 0 else text[start:end]


def test_readme_sections():
    readme = _read("README.md")
    headings = re.findall(r"^## (.+)$", readme, flags=re.MULTILINE)
    for heading in ("Installation", "Commands", "Settings", "Limitations", "Prior art", "Development", "License"):
        assert heading in headings, heading
    assert headings.index("Limitations") < headings.index("Prior art") < headings.index("Development")
    assert headings[-1] == "License"


def test_readme_credits_prior_art():
    prior_art = _section(_read("README.md"), "## Prior art")
    for name in (
        "binaryninja-api/issues/2373",
        "Jordan Wiens",
        "Vector 35",
        "binaryninja-bookmarks",
        "Josh Watson",
        "Notepad",
        "Jon Palmisciano",
        "Ghidra",
        "National Security Agency",
        "Apache-2.0",
        "IDA Pro",
        "Hex-Rays",
        "OWASP",
    ):
        assert name in prior_art, name
    assert "No code from these projects is used; this implementation follows the public" in prior_art
    assert "not affiliated with or endorsed by" in prior_art
    lowered = prior_art.lower()
    for word in ("first", "only", "best", "better", "faster", "fastest", "superior"):
        assert not re.search(rf"\b{word}\b", lowered), word


def test_readme_license_section_states_the_third_party_position():
    license_section = _section(_read("README.md"), "## License")
    assert "bundles no third-party code or data" in license_section
    assert "Vector 35" in license_section and "MIT" in license_section


_PERSONAL_PATH = re.compile(
    "|".join(
        (
            r"[A-Za-z]:[\\/]+" + "Users" + r"[\\/]",
            r"[A-Za-z]:[\\/]+" + "Tools" + r"[\\/]",
            "/" + "home" + r"/[^/\s]",
            "/" + "Users" + r"/[^/\s]",
            "App" + "Data",
        )
    )
)
_NOT_SHIPPED = {".git", "__pycache__", ".pytest_cache", "htmlcov", ".coverage"}


def test_no_personal_or_machine_paths_in_shipped_files():
    found = []
    for directory, subdirectories, files in os.walk(ROOT):
        subdirectories[:] = sorted(name for name in subdirectories if name not in _NOT_SHIPPED)
        for name in sorted(files):
            if name in _NOT_SHIPPED or name.endswith(".pyc"):
                continue
            path = os.path.join(directory, name)
            with open(path, encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle, 1):
                    if _PERSONAL_PATH.search(line):
                        found.append(f"{os.path.relpath(path, ROOT)}:{number}")
    assert not found, found
