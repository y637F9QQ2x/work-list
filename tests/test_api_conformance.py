"""Compare the fake Binary Ninja API, and what the plugin uses of it, with the real API.

The real ``binaryninja`` package is never imported (it needs the licensed native core):
its Python sources are parsed with :mod:`ast`.  ``binaryninjaui`` is a native module, so
the names the sidebar uses are looked up in its binary.  The module is skipped when no
installation is found (always on CI); set ``BN_PYTHON_DIR`` to an installation's
``python`` folder to check a specific one.
"""

from __future__ import annotations

import ast
import inspect
import os
from typing import Any

import pytest

import binaryninja as fake
from binaryninja import log as fake_log
from binaryninja import metadata as fake_metadata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _candidates():
    explicit = os.environ.get("BN_PYTHON_DIR")
    if explicit:
        yield explicit
    home = os.path.expanduser("~")
    for user_dir in (
        os.path.join(os.environ.get("APPDATA", ""), "Binary Ninja"),
        os.path.join(home, "Library", "Application Support", "Binary Ninja"),
        os.path.join(home, ".binaryninja"),
    ):
        try:
            with open(os.path.join(user_dir, "lastrun"), encoding="utf-8") as handle:
                install = handle.read().strip()
        except OSError:
            continue
        yield os.path.join(install, "python")
        yield os.path.join(install, "Resources", "python")
    yield os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Vector35", "BinaryNinja", "python")
    yield os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "Vector35", "BinaryNinja", "python")
    yield "/Applications/Binary Ninja.app/Contents/Resources/python"
    yield os.path.join(home, "binaryninja", "python")
    yield "/opt/binaryninja/python"


def _find_api() -> str | None:
    for directory in _candidates():
        package = os.path.join(directory, "binaryninja")
        if os.path.isfile(os.path.join(package, "binaryview.py")) and os.path.isfile(os.path.join(package, "enums.py")):
            return package
    return None


API = _find_api()
pytestmark = pytest.mark.skipif(API is None, reason="no Binary Ninja installation found (set BN_PYTHON_DIR)")

_TREES: dict[str, ast.Module] = {}


def _module(name: str) -> ast.Module:
    if name not in _TREES:
        assert API is not None
        with open(os.path.join(API, name + ".py"), encoding="utf-8") as handle:
            _TREES[name] = ast.parse(handle.read())
    return _TREES[name]


def _definition(module: str, qualname: str) -> ast.AST:
    scope: list[ast.stmt] = _module(module).body
    node: ast.AST | None = None
    for part in qualname.split("."):
        matches = [n for n in scope if isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name == part]
        assert matches, f"{module}.{qualname} does not exist in the real API"
        node = matches[0]
        scope = node.body  # type: ignore[attr-defined]
    assert node is not None
    return node


def _real_parameters(module: str, qualname: str) -> list[str]:
    func = _definition(module, qualname)
    assert isinstance(func, ast.FunctionDef)
    args = func.args
    names = [arg.arg for arg in args.posonlyargs + args.args]
    if names and names[0] in ("self", "cls"):
        names = names[1:]
    return [name for name in names + [arg.arg for arg in args.kwonlyargs] if name != "handle"]


def _is_property(node: ast.AST) -> bool:
    return isinstance(node, ast.FunctionDef) and any(
        isinstance(decorator, ast.Name) and decorator.id == "property" for decorator in node.decorator_list
    )


# (real module, qualified name, fake object) for every API function the plugin calls.
FUNCTIONS: list[tuple[str, str, Any]] = [
    ("plugin", "PluginCommand.register", fake.PluginCommand.register),
    ("plugin", "PluginCommand.register_for_address", fake.PluginCommand.register_for_address),
    ("plugin", "PluginCommand.register_for_function", fake.PluginCommand.register_for_function),
    ("plugin", "PluginCommand.register_for_range", fake.PluginCommand.register_for_range),
    ("plugin", "BackgroundTask.__init__", fake.BackgroundTask.__init__),
    ("plugin", "BackgroundTask.finish", fake.BackgroundTask.finish),
    ("plugin", "BackgroundTask.cancel", fake.BackgroundTask.cancel),
    ("plugin", "BackgroundTaskThread.__init__", fake.BackgroundTaskThread.__init__),
    ("plugin", "BackgroundTaskThread.run", fake.BackgroundTaskThread.run),
    ("plugin", "BackgroundTaskThread.start", fake.BackgroundTaskThread.start),
    ("plugin", "BackgroundTaskThread.join", fake.BackgroundTaskThread.join),
    ("settings", "Settings.__init__", fake.Settings.__init__),
    ("settings", "Settings.register_group", fake.Settings.register_group),
    ("settings", "Settings.register_setting", fake.Settings.register_setting),
    ("settings", "Settings.contains", fake.Settings.contains),
    ("settings", "Settings.get_bool", fake.Settings.get_bool),
    ("settings", "Settings.get_string", fake.Settings.get_string),
    ("interaction", "get_text_line_input", fake.get_text_line_input),
    ("interaction", "get_choice_input", fake.get_choice_input),
    ("interaction", "get_large_choice_input", fake.get_large_choice_input),
    ("interaction", "get_open_filename_input", fake.get_open_filename_input),
    ("interaction", "get_save_filename_input", fake.get_save_filename_input),
    ("interaction", "get_form_input", fake.get_form_input),
    ("interaction", "show_message_box", fake.show_message_box),
    ("interaction", "show_markdown_report", fake.show_markdown_report),
    ("interaction", "LabelField.__init__", fake.LabelField.__init__),
    ("interaction", "TextLineField.__init__", fake.TextLineField.__init__),
    ("interaction", "MultilineTextField.__init__", fake.MultilineTextField.__init__),
    ("interaction", "ChoiceField.__init__", fake.ChoiceField.__init__),
    ("mainthread", "execute_on_main_thread", fake.execute_on_main_thread),
    ("mainthread", "is_main_thread", fake.is_main_thread),
    ("log", "Logger.__init__", fake_log.Logger.__init__),
    ("log", "Logger.log_debug", fake_log.Logger.log_debug),
    ("log", "Logger.log_info", fake_log.Logger.log_info),
    ("log", "Logger.log_warn", fake_log.Logger.log_warn),
    ("log", "Logger.log_error", fake_log.Logger.log_error),
    ("log", "log_debug", fake.log_debug),
    ("log", "log_info", fake.log_info),
    ("log", "log_warn", fake.log_warn),
    ("log", "log_error", fake.log_error),
    ("__init__", "core_ui_enabled", fake.core_ui_enabled),
    ("binaryview", "BinaryView.query_metadata", fake.FakeBinaryView.query_metadata),
    ("binaryview", "BinaryView.store_metadata", fake.FakeBinaryView.store_metadata),
    ("binaryview", "BinaryView.remove_metadata", fake.FakeBinaryView.remove_metadata),
    ("binaryview", "BinaryView.get_tags_at", fake.FakeBinaryView.get_tags_at),
    ("binaryview", "BinaryView.get_tags", fake.FakeBinaryView.get_tags),
    ("binaryview", "BinaryView.add_tag", fake.FakeBinaryView.add_tag),
    ("binaryview", "BinaryView.remove_user_data_tags_of_type", fake.FakeBinaryView.remove_user_data_tags_of_type),
    ("binaryview", "BinaryView.get_tag_type", fake.FakeBinaryView.get_tag_type),
    ("binaryview", "BinaryView.create_tag_type", fake.FakeBinaryView.create_tag_type),
    ("binaryview", "BinaryView.tags_by_type", fake.FakeBinaryView.tags_by_type),
    ("binaryview", "BinaryView.begin_undo_actions", fake.FakeBinaryView.begin_undo_actions),
    ("binaryview", "BinaryView.commit_undo_actions", fake.FakeBinaryView.commit_undo_actions),
    ("binaryview", "BinaryView.forget_undo_actions", fake.FakeBinaryView.forget_undo_actions),
    ("binaryview", "BinaryView.revert_undo_actions", fake.FakeBinaryView.revert_undo_actions),
    ("binaryview", "BinaryView.undoable_transaction", fake.FakeBinaryView.undoable_transaction),
    ("binaryview", "BinaryView.undo", fake.FakeBinaryView.undo),
    ("binaryview", "BinaryView.navigate", fake.FakeBinaryView.navigate),
    ("binaryview", "BinaryView.get_functions_containing", fake.FakeBinaryView.get_functions_containing),
    ("binaryview", "BinaryView.get_function_at", fake.FakeBinaryView.get_function_at),
    ("binaryview", "BinaryView.get_symbol_at", fake.FakeBinaryView.get_symbol_at),
    ("binaryview", "BinaryView.parse_expression", fake.FakeBinaryView.parse_expression),
    ("binaryview", "BinaryView.is_valid_offset", fake.FakeBinaryView.is_valid_offset),
    ("binaryview", "BinaryView.show_markdown_report", fake.FakeBinaryView.show_markdown_report),
    ("function", "Function.get_tags_at", fake.FakeFunction.get_tags_at),
    ("function", "Function.add_tag", fake.FakeFunction.add_tag),
    ("function", "Function.remove_user_address_tags_of_type", fake.FakeFunction.remove_user_address_tags_of_type),
]


@pytest.mark.parametrize("module, qualname, fake_object", FUNCTIONS, ids=[f"{m}.{q}" for m, q, _ in FUNCTIONS])
def test_fake_signatures_match_the_real_api(module, qualname, fake_object):
    real = _real_parameters(module, qualname)
    parameters = list(inspect.signature(fake_object).parameters.values())
    if parameters and parameters[0].name in ("self", "cls"):
        parameters = parameters[1:]
    parameters = [p for p in parameters if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD) and p.name != "handle"]
    names = [p.name for p in parameters]
    assert names[: len(real)] == real, f"fake {qualname}{names} differs from the real {real}"
    extra = parameters[len(real) :]
    assert all(p.default is not p.empty for p in extra), f"fake-only parameters of {qualname} need defaults"


PROPERTIES = [
    ("binaryview", "BinaryView", ["file", "image_base", "start", "handle", "metadata", "view"]),
    ("binaryview", "Tag", ["type", "data"]),
    ("binaryview", "TagType", ["name"]),
    ("function", "Function", ["name", "start", "address_ranges"]),
    ("filemetadata", "FileMetadata", ["session_id", "filename", "original_filename"]),
    ("metadata", "Metadata", ["is_dict", "value"]),
    ("plugin", "BackgroundTask", ["progress", "cancelled", "can_cancel"]),
    ("interaction", "TextLineField", ["result"]),
    ("interaction", "MultilineTextField", ["result"]),
    ("interaction", "ChoiceField", ["result"]),
]


@pytest.mark.parametrize("module, cls, names", PROPERTIES, ids=[f"{m}.{c}" for m, c, _ in PROPERTIES])
def test_used_properties_exist_in_the_real_api(module, cls, names):
    body = _definition(module, cls).body  # type: ignore[attr-defined]
    properties = {node.name for node in body if _is_property(node)}
    assert not sorted(set(names) - properties), f"{cls} lacks properties {sorted(set(names) - properties)}"


def test_metadata_keys_are_listed_like_the_fake_lists_them():
    """The adapter lists metadata keys through the native store without converting values."""
    assert API is not None
    with open(os.path.join(API, "_binaryninjacore.py"), encoding="utf-8") as handle:
        assert "def BNBinaryViewGetMetadata(" in handle.read()
    assert hasattr(fake.FakeBinaryView, "handle") or "handle" in vars(fake.FakeBinaryView(b""))
    assert isinstance(_definition("metadata", "Metadata.__iter__"), ast.FunctionDef)
    assert hasattr(fake_metadata.Metadata, "__iter__")
    real_init = _definition("metadata", "Metadata.__init__")
    assert isinstance(real_init, ast.FunctionDef)
    assert "handle" in [arg.arg for arg in real_init.args.args + real_init.args.kwonlyargs]
    assert "handle" in inspect.signature(fake_metadata.Metadata.__init__).parameters


ENUMS = [
    "MessageBoxButtonSet",
    "MessageBoxIcon",
    "MessageBoxButtonResult",
    "SettingsScope",
    "TagTypeType",
    "MetadataStoreFlag",
    "LogLevel",
    "SymbolType",
    "HighlightStandardColor",
]


@pytest.mark.parametrize("name", ENUMS)
def test_enum_values_match_the_real_api(name):
    node = _definition("enums", name)
    real = {
        target.id: ast.literal_eval(statement.value)
        for statement in node.body  # type: ignore[attr-defined]
        if isinstance(statement, ast.Assign)
        for target in statement.targets
        if isinstance(target, ast.Name)
    }
    enum_class = getattr(fake, name)
    assert {key: member.value for key, member in enum_class.__members__.items()} == real


# ------------------------------------------------------------ plugin usage


def _top_level_names() -> set[str]:
    """Names reachable as ``binaryninja.<name>`` in the real package."""
    names: set[str] = set()
    star_modules = []
    for node in _module("__init__").body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
            if node.names[0].name == "*":
                star_modules.append(node.module)
            else:
                names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
    for module in star_modules:
        if not os.path.isfile(os.path.join(API, module + ".py")):  # type: ignore[arg-type]
            continue
        for node in _module(module).body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    return {name for name in names if not name.startswith("_")}


def _plugin_tree() -> ast.Module:
    with open(os.path.join(ROOT, "work_list", "plugin.py"), encoding="utf-8") as handle:
        return ast.parse(handle.read())


def test_every_bn_name_used_by_the_plugin_exists():
    available = _top_level_names()
    used = {
        node.attr
        for node in ast.walk(_plugin_tree())
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "bn"
    }
    used |= {"execute_on_main_thread", "is_main_thread"}  # looked up with getattr
    used |= {"log_debug", "log_info", "log_warn", "log_error"}  # the adapter's fallback logger
    assert {"PluginCommand", "BackgroundTaskThread", "Settings", "get_form_input"} <= used
    assert not sorted(used - available), f"missing in the real API: {sorted(used - available)}"
    for name in used:
        assert hasattr(fake, name), f"the fake lacks {name}"


# bn.<callable> -> (real module, qualified name) for every bn.<name>(...) call in plugin.py.
_CALLS: dict[str, tuple[str, str]] = {
    "core_ui_enabled": ("__init__", "core_ui_enabled"),
    "show_message_box": ("interaction", "show_message_box"),
    "show_markdown_report": ("interaction", "show_markdown_report"),
    "get_text_line_input": ("interaction", "get_text_line_input"),
    "get_choice_input": ("interaction", "get_choice_input"),
    "get_large_choice_input": ("interaction", "get_large_choice_input"),
    "get_open_filename_input": ("interaction", "get_open_filename_input"),
    "get_save_filename_input": ("interaction", "get_save_filename_input"),
    "get_form_input": ("interaction", "get_form_input"),
    "LabelField": ("interaction", "LabelField.__init__"),
    "TextLineField": ("interaction", "TextLineField.__init__"),
    "MultilineTextField": ("interaction", "MultilineTextField.__init__"),
    "ChoiceField": ("interaction", "ChoiceField.__init__"),
    "Settings": ("settings", "Settings.__init__"),
}


def test_plugin_call_sites_fit_the_real_signatures():
    seen = set()
    for node in ast.walk(_plugin_tree()):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "bn"):
            continue
        called = func.attr
        assert called in _CALLS, f"bn.{called} is called but not checked against the real API"
        seen.add(called)
        real = _real_parameters(*_CALLS[called])
        assert len(node.args) <= len(real), f"bn.{called} gets {len(node.args)} positional arguments, the API takes {real}"
        for keyword in node.keywords:
            assert keyword.arg in real, f"bn.{called} has no parameter {keyword.arg!r}"
    assert {"get_form_input", "MultilineTextField", "show_message_box", "get_save_filename_input"} <= seen


def test_registration_uses_real_plugin_command_methods():
    from work_list import plugin

    for method in plugin._REGISTER.values():
        assert _real_parameters("plugin", f"PluginCommand.{method}") == ["name", "description", "action", "is_valid"]


@pytest.mark.parametrize("kind", sorted(fake.PluginCommand._IS_VALID))
def test_fake_calls_is_valid_like_the_real_api(kind):
    """Each kind of command calls is_valid with the context the real API passes."""
    from work_list import plugin

    dispatcher = fake.PluginCommand._IS_VALID[kind]
    register = _definition("plugin", f"PluginCommand.{plugin._REGISTER[kind]}")
    used = {node.attr for node in ast.walk(register) if isinstance(node, ast.Attribute)}
    assert dispatcher in used, f"the real {plugin._REGISTER[kind]} does not use {dispatcher}"
    real = _definition("plugin", f"PluginCommand.{dispatcher}")
    assert isinstance(real, ast.FunctionDef)
    fake_dispatch = getattr(fake.PluginCommand, dispatcher)
    assert [arg.arg for arg in real.args.args] == list(inspect.signature(fake_dispatch).parameters)
    (call,) = [
        node
        for node in ast.walk(real)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "is_valid"
    ]
    seen: list[int] = []
    context = [object()] * (len(real.args.args) - 1)
    assert fake_dispatch(*context, lambda *args: seen.append(len(args)) or True) is True
    assert seen == [len(call.args)]


def test_choice_labels_are_encoded_with_charmap():
    """Why the plugin makes choice labels Latin-1 safe (or shows its own Unicode dialog)."""
    node = _definition("interaction", "get_choice_input")
    constants = {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert "charmap" in constants


# ----------------------------------------------------------------- binaryninjaui

UI_NAMES = [
    "SidebarWidget",
    "SidebarWidgetType",
    "addSidebarWidgetType",
    "SidebarWidgetLocation",
    "RightContent",
    "SidebarContextSensitivity",
    "SelfManagedSidebarContext",
    "notifyViewChanged",
    "createWidget",
    "defaultLocation",
    "contextSensitivity",
    "getCurrentViewInterface",
    "getData",
]
"""Names the sidebar uses from binaryninjaui (the Qt classes come from PySide6)."""


def _ui_binary() -> str | None:
    assert API is not None
    folder = os.path.join(os.path.dirname(API), "binaryninjaui")
    if not os.path.isdir(folder):
        return None
    for name in sorted(os.listdir(folder)):
        if name.startswith("binaryninjaui") and name.endswith((".pyd", ".so")):
            return os.path.join(folder, name)
    return None


def test_ui_names_used_by_the_sidebar_exist_in_binaryninjaui():
    path = _ui_binary()
    if path is None:
        pytest.skip("binaryninjaui is not installed next to the API sources")
    with open(path, "rb") as handle:
        data = handle.read()
    missing = [name for name in UI_NAMES if name.encode() not in data]
    assert not missing, f"binaryninjaui lacks {missing}"


def test_ui_names_are_the_ones_the_sidebar_uses():
    with open(os.path.join(ROOT, "work_list", "plugin.py"), encoding="utf-8") as handle:
        source = handle.read()
    for name in UI_NAMES:
        assert name in source, name
