"""Static checks of the repository's engineering rules (no plugin code is executed)."""

from __future__ import annotations

import ast
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "work_list")


def _python_files(base: str) -> list[str]:
    found = []
    for directory, subdirectories, files in os.walk(base):
        subdirectories[:] = sorted(name for name in subdirectories if name != "__pycache__")
        found.extend(os.path.join(directory, name) for name in files if name.endswith(".py"))
    return sorted(found)


PACKAGE_FILES = [os.path.join(ROOT, "__init__.py")] + _python_files(PACKAGE)
CORE_FILES = _python_files(os.path.join(PACKAGE, "core"))
TEST_FILES = _python_files(os.path.join(ROOT, "tests"))
ADAPTER_FILES = {os.path.join(PACKAGE, "bn_adapter.py"), os.path.join(PACKAGE, "plugin.py")}
UI_FILE = os.path.join(PACKAGE, "plugin.py")
UI_MODULES = {"binaryninjaui", "PySide6"}
"""The Binary Ninja UI modules; only the sidebar and choice dialog in plugin.py use them, lazily."""


def _rel(path: str) -> str:
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def _tree(path: str) -> ast.Module:
    with open(path, encoding="utf-8") as handle:
        return ast.parse(handle.read(), filename=path)


def _imports(tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    """``(level, module, imported names)`` for every import statement."""
    result = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.extend((0, alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            result.append((node.level, node.module or "", [alias.name for alias in node.names]))
    return result


def test_file_lists_are_complete():
    names = {_rel(path) for path in PACKAGE_FILES}
    assert {
        "__init__.py",
        "work_list/__init__.py",
        "work_list/bn_adapter.py",
        "work_list/plugin.py",
        "work_list/core/__init__.py",
        "work_list/core/errors.py",
        "work_list/core/reader.py",
        "work_list/core/models.py",
        "work_list/core/store.py",
        "work_list/core/merge.py",
        "work_list/core/exporters.py",
        "work_list/core/tags.py",
        "work_list/core/lineage.py",
        "work_list/core/query.py",
        "work_list/api.py",
    } <= names
    assert CORE_FILES and TEST_FILES


@pytest.mark.parametrize("path", CORE_FILES, ids=_rel)
def test_core_imports_only_the_standard_library(path):
    for level, module, _ in _imports(_tree(path)):
        if level:
            continue
        top = module.split(".")[0]
        assert top != "binaryninja", f"{_rel(path)} imports binaryninja"
        assert top in sys.stdlib_module_names, f"{_rel(path)} imports the non-stdlib module {module}"


@pytest.mark.parametrize("path", CORE_FILES, ids=_rel)
def test_core_has_no_mutable_module_state(path):
    """Module-level names in the core are constants: no bare dict/list/set literals or global statements."""
    tree = _tree(path)
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if [getattr(target, "id", None) for target in targets] == ["__all__"]:
                continue
            value = node.value
            assert not isinstance(value, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)), (
                f"{_rel(path)}:{node.lineno} defines mutable module state"
            )
    for node in ast.walk(tree):
        assert not isinstance(node, ast.Global), f"{_rel(path)}:{node.lineno} uses 'global'"


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_package_imports_are_relative(path):
    for level, module, _ in _imports(_tree(path)):
        if level:
            continue
        top = module.split(".")[0]
        assert top != "work_list", f"{_rel(path)} uses an absolute import of the package"
        if top == "binaryninja":
            assert path in ADAPTER_FILES, f"{_rel(path)} must not import binaryninja"
        elif top in UI_MODULES:
            assert path == UI_FILE, f"{_rel(path)} must not import {module}"
        else:
            assert top in sys.stdlib_module_names, f"{_rel(path)} imports {module}"


def test_ui_modules_are_imported_lazily():
    """Headless Binary Ninja has no binaryninjaui: UI imports must sit inside functions."""
    tree = _tree(UI_FILE)
    for node in tree.body:
        for _, module, _ in _imports(node) if isinstance(node, (ast.Import, ast.ImportFrom)) else []:
            assert module.split(".")[0] not in UI_MODULES, f"plugin.py imports {module} at module level"


def test_entry_point_matches_the_required_shape():
    tree = _tree(os.path.join(ROOT, "__init__.py"))
    (handler,) = [node for node in tree.body if isinstance(node, ast.Try)]
    first, second = handler.body
    assert isinstance(first, ast.ImportFrom) and first.level == 1
    assert first.module == "work_list.plugin" and [(a.name, a.asname) for a in first.names] == [("register", "_r")]
    assert isinstance(second, ast.Expr) and isinstance(second.value, ast.Call) and second.value.func.id == "_r"
    (except_handler,) = handler.handlers
    assert isinstance(except_handler.type, ast.Name) and except_handler.type.id == "ImportError"
    assert except_handler.name == "_exc"
    # Only the ImportError of binaryninja itself is ignored; every other one is raised.
    (check,) = except_handler.body
    assert isinstance(check, ast.If) and not check.orelse
    assert [type(node).__name__ for node in check.body] == ["Raise"] and check.body[0].exc is None
    condition = ast.unparse(check.test)
    assert "__package__" in condition and "binaryninja" in condition and "_exc.name" in condition


def test_register_is_idempotent_by_flag():
    tree = _tree(os.path.join(PACKAGE, "plugin.py"))
    assigned = [node for node in tree.body if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_REGISTERED" for t in node.targets)]
    assert assigned and isinstance(assigned[0].value, ast.Constant) and assigned[0].value.value is False
    (register,) = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "register"]
    assert any(isinstance(node, ast.Global) and "_REGISTERED" in node.names for node in ast.walk(register))


DANGEROUS_CALLS = {"eval", "exec", "compile", "__import__", "breakpoint", "input"}
DANGEROUS_MODULES = {
    "subprocess",
    "socket",
    "ssl",
    "urllib",
    "http",
    "ftplib",
    "smtplib",
    "telnetlib",
    "requests",
    "pickle",
    "marshal",
    "shelve",
    "ctypes",
    "multiprocessing",
    "webbrowser",
    "asyncio",
}
DANGEROUS_OS = {"system", "popen", "startfile", "fork", "remove", "unlink", "rmdir", "removedirs"}
DANGEROUS_OS_PREFIXES = ("spawn", "exec")
"""os.spawn* and os.exec* in all their variants."""
DELETE_ALLOWED = {(os.path.join(PACKAGE, "bn_adapter.py"), "_discard_temporary")}
"""The one function that may delete a file: the temporary file write_text_file itself created."""


def _calls_by_function(tree: ast.AST):
    """``(name of the innermost enclosing function or None, call)`` for every call."""
    found = []

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call):
                found.append((function, child))
            visit(child, function)

    visit(tree, None)
    return found


def _os_problems(tree: ast.AST) -> list[str]:
    """Ways around the ``os.<name>(...)`` check: ``from os import <dangerous>`` and ``import os as <alias>``."""
    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and not node.level and node.module == "os":
            for alias in node.names:
                if alias.name == "*" or alias.name in DANGEROUS_OS or alias.name.startswith(DANGEROUS_OS_PREFIXES):
                    problems.append(f"{node.lineno}: from os import {alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os" and alias.asname not in (None, "os"):
                    problems.append(f"{node.lineno}: import os as {alias.asname}")
    return problems


def test_the_os_alias_check_finds_the_ways_around_it():
    found = _os_problems(
        ast.parse(
            "from os import system\nfrom os import spawnv as s\nfrom os import *\nimport os as o\n"
            "from os import path, getcwd\nimport os\nimport os.path\nfrom os.path import join\n"
        )
    )
    assert found == ["1: from os import system", "2: from os import spawnv", "3: from os import *", "4: import os as o"]


@pytest.mark.parametrize("path", PACKAGE_FILES, ids=_rel)
def test_no_dynamic_code_processes_or_network(path):
    tree = _tree(path)
    for level, module, _ in _imports(tree):
        assert level or module.split(".")[0] not in DANGEROUS_MODULES, f"{_rel(path)} imports {module}"
    assert not _os_problems(tree), f"{_rel(path)}: {_os_problems(tree)}"
    for function, node in _calls_by_function(tree):
        func = node.func
        if isinstance(func, ast.Name):
            assert func.id not in DANGEROUS_CALLS, f"{_rel(path)}:{node.lineno} calls {func.id}"
        if not isinstance(func, ast.Attribute):
            continue
        is_os = isinstance(func.value, ast.Name) and func.value.id == "os"
        if is_os and (func.attr in DANGEROUS_OS or func.attr.startswith(DANGEROUS_OS_PREFIXES)):
            assert (path, function) in DELETE_ALLOWED and func.attr == "unlink", (
                f"{_rel(path)}:{node.lineno} calls os.{func.attr} in {function}"
            )
        if not is_os:  # pathlib.Path.unlink, shutil.rmtree and the like
            assert func.attr not in ("unlink", "rmtree", "rmdir"), f"{_rel(path)}:{node.lineno} deletes files"


def test_the_delete_allowlist_is_used():
    """The allowed deletion exists, is os.unlink, and sits in the allowlisted function only."""
    ((path, name),) = DELETE_ALLOWED
    calls = [
        (function, node.func.attr)
        for function, node in _calls_by_function(_tree(path))
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"
    ]
    assert (name, "unlink") in calls
    assert [entry for entry in calls if entry[1] in DANGEROUS_OS] == [(name, "unlink")]


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_sources_are_ascii(path):
    """Non-ASCII text (including invisible bidi controls) must be written as escapes."""
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    assert text.isascii(), f"{_rel(path)} contains non-ASCII characters"


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_sources_parse_with_python_310_grammar(path):
    with open(path, encoding="utf-8") as handle:
        ast.parse(handle.read(), filename=path, feature_version=(3, 10))


NEWER_NAMES = {
    ("typing", "Self"),
    ("typing", "override"),
    ("typing", "Never"),
    ("typing", "LiteralString"),
    ("typing", "assert_never"),
    ("typing", "reveal_type"),
    ("typing", "TypeVarTuple"),
    ("typing", "Unpack"),
    ("datetime", "UTC"),
    ("itertools", "batched"),
    ("enum", "StrEnum"),
    ("contextlib", "chdir"),
    ("hashlib", "file_digest"),
}


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_no_apis_newer_than_python_310(path):
    tree = _tree(path)
    for _, module, names in _imports(tree):
        assert module.split(".")[0] != "tomllib", f"{_rel(path)} imports tomllib"
        for name in names:
            assert (module, name) not in NEWER_NAMES, f"{_rel(path)} imports {module}.{name}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            assert (node.value.id, node.attr) not in NEWER_NAMES, f"{_rel(path)}:{node.lineno} uses {node.value.id}.{node.attr}"
        if isinstance(node, ast.Name):
            assert node.id not in {"ExceptionGroup", "BaseExceptionGroup"}, f"{_rel(path)}:{node.lineno}"
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assert not getattr(node, "type_params", None), f"{_rel(path)}:{node.lineno} uses PEP 695 generics"
        assert type(node).__name__ not in {"TypeAlias", "TryStar"}, f"{_rel(path)}:{node.lineno}"


@pytest.mark.parametrize("path", PACKAGE_FILES + TEST_FILES, ids=_rel)
def test_modules_with_code_use_postponed_annotations(path):
    tree = _tree(path)
    if not any(isinstance(node, (ast.FunctionDef, ast.ClassDef)) for node in tree.body):
        return
    future = [
        node
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
    ]
    assert future, f"{_rel(path)} lacks 'from __future__ import annotations'"


def test_the_fake_api_is_the_one_under_test():
    import binaryninja

    assert getattr(binaryninja, "FAKE", False)
    assert os.path.abspath(binaryninja.__file__).startswith(os.path.join(ROOT, "tests", "fake_binaryninja"))


def test_fake_enums_match_the_real_values():
    import binaryninja

    assert binaryninja.SymbolType.FunctionSymbol == 0 and binaryninja.SymbolType.LocalLabelSymbol == 8
    assert binaryninja.HighlightStandardColor.OrangeHighlightColor == 7
    assert binaryninja.MessageBoxButtonResult.YesButton == 1
    assert binaryninja.SettingsScope.SettingsResourceScope == 16
    assert binaryninja.TagTypeType.BookmarksTagType == 2
