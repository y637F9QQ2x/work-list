"""The entry point must work under whatever folder name Binary Ninja installs it as."""

from __future__ import annotations

import importlib.util
import inspect
import os
import sys
import uuid

import pytest

import binaryninja as bn

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

EXPECTED_COMMANDS = {
    "Work List\\Add Item Here...": "address",
    "Work List\\Add Item for Function...": "function",
    "Work List\\Add General Item...": "global",
    "Work List\\Edit Item Here...": "address",
    "Work List\\Set Status Here...": "address",
    "Work List\\Move Item Here...": "address",
    "Work List\\Delete Item Here...": "address",
    "Work List\\Edit Item...": "global",
    "Work List\\Set Status...": "global",
    "Work List\\Delete Item...": "global",
    "Work List\\Set Status of Items in Function...": "function",
    "Work List\\Go to Item...": "global",
    "Work List\\Next Open Item": "address",
    "Work List\\Previous Open Item": "address",
    "Work List\\Show Work List": "global",
    "Work List\\Show Open Items": "global",
    "Work List\\Show My Items": "global",
    "Work List\\Show Items with Label...": "global",
    "Work List\\Show Items in Function": "function",
    "Work List\\Show Items in Selection": "range",
    "Work List\\Search...": "global",
    "Work List\\Filter...": "global",
    "Work List\\Sync Tags": "global",
    "Work List\\Refresh Function Links": "global",
    "Work List\\Remove Done Items...": "global",
    "Work List\\Export\\CSV...": "global",
    "Work List\\Export\\JSON...": "global",
    "Work List\\Export\\Markdown...": "global",
    "Work List\\Import Items...": "global",
    "Work List\\Merge Changes...": "global",
    "Work List\\Restore Backup...": "global",
}
ARGS = {
    "global": (object(),),
    "address": (object(), 0),
    "function": (object(), object()),
    "range": (object(), 0, 1),
}


def _load_root(name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "__init__.py"), submodule_search_locations=[ROOT])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def package_name():
    name = "installed_" + uuid.uuid4().hex[:12]
    sys.modules.pop("work_list_api", None)
    yield name
    for key in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
        del sys.modules[key]
    sys.modules.pop("work_list_api", None)


def _plugin(package_name: str):
    return sys.modules[f"{package_name}.work_list.plugin"]


def test_registers_under_a_random_package_name(package_name):
    _load_root(package_name)
    registered = {entry["name"]: entry["kind"] for entry in bn.PluginCommand.registered}
    assert registered == EXPECTED_COMMANDS
    assert len(bn.PluginCommand.names()) == len(EXPECTED_COMMANDS)  # no duplicates
    plugin = _plugin(package_name)
    assert plugin._REGISTERED is True
    assert bn.Settings.groups == {"work_list": "Work List"}
    assert set(bn.Settings.schema) == {key for key, _ in plugin.SETTINGS}
    assert bn.Settings.schema["work_list.defaultPriority"]["enum"] == ["low", "medium", "high", "critical"]
    assert not bn.log.find("warn")
    # Everything really lives under the random name: nothing is hardcoded.
    for module in ("work_list", "work_list.plugin", "work_list.bn_adapter", "work_list.core.store", "work_list.core.merge"):
        assert f"{package_name}.{module}" in sys.modules
    # Scripts reach the API under a fixed name.
    assert sys.modules["work_list_api"] is sys.modules[f"{package_name}.work_list.api"]


def test_second_register_call_is_a_no_op(package_name):
    _load_root(package_name)
    plugin = _plugin(package_name)
    registered = list(bn.PluginCommand.registered)
    schema = dict(bn.Settings.schema)
    assert plugin.register() is False
    assert plugin.register() is False
    assert bn.PluginCommand.registered == registered
    assert bn.Settings.schema == schema


def test_two_installs_register_independently(package_name):
    _load_root(package_name)
    other = "installed_" + uuid.uuid4().hex[:12]
    try:
        bn.PluginCommand.reset()
        bn.Settings.reset()
        _load_root(other)
        assert len(bn.PluginCommand.registered) == len(EXPECTED_COMMANDS)
    finally:
        for key in [key for key in sys.modules if key == other or key.startswith(other + ".")]:
            del sys.modules[key]


def test_missing_binaryninja_is_tolerated(package_name, monkeypatch):
    monkeypatch.setitem(sys.modules, "binaryninja", None)
    _load_root(package_name)  # the ImportError of binaryninja is ignored by the entry point
    assert bn.PluginCommand.registered == []


def test_other_import_errors_are_raised(package_name, monkeypatch):
    # A broken module of the plugin itself must not make it disappear silently.
    monkeypatch.setitem(sys.modules, f"{package_name}.work_list.plugin", None)
    with pytest.raises(ImportError) as raised:
        _load_root(package_name)
    assert raised.value.name == f"{package_name}.work_list.plugin"
    assert bn.PluginCommand.registered == []


def test_failed_setting_registration_is_logged(package_name, monkeypatch):
    monkeypatch.setattr(bn.Settings, "register_setting", lambda self, key, properties: False)
    _load_root(package_name)
    assert len(bn.log.find("warn", "could not register the setting")) == len(_plugin(package_name).SETTINGS) == 4
    assert bn.log.find("warn", "could not register the setting work_list.defaultOwner")
    assert len(bn.PluginCommand.registered) == len(EXPECTED_COMMANDS)  # commands are still registered


def test_a_second_installed_copy_logs_no_setting_warnings(package_name):
    # Binary Ninja returns False for a setting that is already registered (by the first copy).
    _load_root(package_name)
    other = "installed_" + uuid.uuid4().hex[:12]
    try:
        _load_root(other)  # Settings keep the first copy's schema
        assert not bn.log.find("warn", "could not register the setting")
        assert set(bn.Settings.schema) == {key for key, _ in _plugin(package_name).SETTINGS}
        assert _plugin(other)._REGISTERED is True
    finally:
        for key in [key for key in sys.modules if key == other or key.startswith(other + ".")]:
            del sys.modules[key]


def test_registered_callbacks_are_guarded(package_name, tmp_path):
    _load_root(package_name)
    for entry in bn.PluginCommand.registered:
        assert hasattr(entry["action"], "__wrapped__"), entry["name"]
        args = ARGS[entry["kind"]]
        if entry["is_valid"] is not None:
            assert entry["is_valid"](*args) is False
    # A broken view is reported, never raised: run every command against one.
    for entry in bn.PluginCommand.registered:
        args = ARGS[entry["kind"]]
        bn.queue_answers("get_form_input", {"Title (required)": "x"})
        bn.queue_answers("get_save_filename_input", str(tmp_path / "unused.out"))
        bn.queue_answers("get_open_filename_input", str(tmp_path / "missing.json"))
        bn.queue_answers("get_text_line_input", "word")
        entry["action"](*args)
    assert bn.log.find("error") and list(tmp_path.iterdir()) == []


def test_registered_commands_work_end_to_end(package_name, view):
    _load_root(package_name)
    add = bn.PluginCommand.find("Work List\\Add Item Here...")
    bn.queue_answers("get_form_input", {"Title (required)": "Investigate", "Priority": 3})
    add["action"](view, 0x400110)
    edit = bn.PluginCommand.find("Work List\\Edit Item Here...")
    assert edit["is_valid"](view, 0x400110) is True and edit["is_valid"](view, 0x400900) is False
    bn.PluginCommand.find("Work List\\Show Open Items")["action"](view)
    report = bn.reports[-1]["contents"]
    assert "Investigate" in report and "| Critical |" in report
    show = bn.PluginCommand.find("Work List\\Show Items in Function")
    show["action"](view, view.get_function_at(0x400100))
    assert "Investigate" in bn.reports[-1]["contents"]
    near = bn.PluginCommand.find("Work List\\Set Status Here...")
    assert near["is_valid"](view, 0x400150) is True  # elsewhere in the same function
    step = bn.PluginCommand.find("Work List\\Next Open Item")
    assert step["is_valid"](view, 0) is True
    step["action"](view, 0)
    assert view.navigations[-1][1] == 0x400110
    selection = bn.PluginCommand.find("Work List\\Show Items in Selection")
    selection["action"](view, 0x400100, 0x20)
    assert "Investigate" in bn.reports[-1]["contents"]
    import work_list_api

    assert [item.title for item in work_list_api.query(view, "priority:critical")] == ["Investigate"]


def _add_items(view, *addresses):
    add = bn.PluginCommand.find("Work List\\Add Item Here...")
    for number, addr in enumerate(addresses):
        bn.queue_answers("get_form_input", {"Title (required)": f"Item {number}"})
        add["action"](view, addr)


def test_every_predicate_takes_the_arguments_binary_ninja_passes(package_name):
    # _guard turns a TypeError into False, so a predicate with the wrong arity would
    # silently disable its command: check the signatures behind the guard.
    _load_root(package_name)
    checked = []
    for entry in bn.PluginCommand.registered:
        if entry["is_valid"] is None:
            continue
        predicate = entry["is_valid"].__wrapped__
        try:
            inspect.signature(predicate).bind(*ARGS[entry["kind"]])
        except TypeError as exc:
            pytest.fail(f"{entry['name']}: {predicate.__name__} cannot take the {entry['kind']} arguments ({exc})")
        checked.append(entry["name"])
    assert len(checked) == 19 and "Work List\\Move Item Here..." in checked


def test_every_predicate_is_true_on_a_populated_view(package_name, view):
    _load_root(package_name)
    _add_items(view, 0x400110, 0x400120)
    context = {
        "global": (),
        "address": (0x400110,),
        "function": (view.get_function_at(0x400100),),
        "range": (0x400100, 0x20),
    }
    for entry in bn.PluginCommand.registered:
        if entry["is_valid"] is not None:
            # Called the way Binary Ninja calls it for the command's kind.
            assert bn.PluginCommand.is_valid_for(entry["name"], view, *context[entry["kind"]]) is True, entry["name"]
    assert not bn.log.find("error")


def test_move_item_here_is_offered_once_there_are_items(package_name, view):
    _load_root(package_name)
    name = "Work List\\Move Item Here..."
    assert bn.PluginCommand.is_valid_for(name, view, 0x400150) is False  # nothing to move yet
    _add_items(view, 0x400110, 0x400210)
    assert bn.PluginCommand.is_valid_for(name, view, 0x400150) is True
    assert bn.PluginCommand.find(name)["is_valid"](view, 0x400150) is True
    assert bn.PluginCommand.is_valid_for(name, bn.FakeBinaryView(b""), 0x400150) is False  # an empty view


def test_the_fake_calls_predicates_like_binary_ninja():
    def record(*args):
        calls.append(args)
        return True

    bn.PluginCommand.register("g", "d", lambda bv: None, record)
    bn.PluginCommand.register_for_address("a", "d", lambda bv, addr: None, record)
    bn.PluginCommand.register_for_range("r", "d", lambda bv, addr, length: None, record)
    bn.PluginCommand.register_for_function("f", "d", lambda bv, func: None, record)
    bn.PluginCommand.register_for_address("none", "d", lambda bv, addr: None)
    bn.PluginCommand.register_for_address("one argument", "d", lambda bv, addr: None, lambda bv: True)
    calls: list = []
    assert bn.PluginCommand.is_valid_for("g", "view") is True
    assert bn.PluginCommand.is_valid_for("a", "view", 1) is True
    assert bn.PluginCommand.is_valid_for("r", "view", 1, 2) is True
    assert bn.PluginCommand.is_valid_for("f", "view", "func") is True
    assert calls == [("view",), ("view", 1), ("view", 1, 2), ("view", "func")]
    assert bn.PluginCommand.is_valid_for("none", "view", 1) is True
    assert bn.PluginCommand.is_valid_for("one argument", "view", 1) is False
    assert bn.log.find("error", "PluginCommand._address_is_valid: TypeError")


def test_first_installed_copy_keeps_the_api_name(package_name):
    sentinel = object()
    sys.modules["work_list_api"] = sentinel  # type: ignore[assignment]
    _load_root(package_name)
    assert sys.modules["work_list_api"] is sentinel
