"""A small, inspectable stand-in for the Binary Ninja Python API.

Only what Work List (and its tests) use is modelled, with the signatures of the
real API: ``get_text_line_input`` returns ``bytes``, choice inputs encode their
choices with the ``charmap`` codec, form fields take ``default=``, metadata
values are copied on store/query, ``add_tag`` silently ignores unknown tag types,
and so on.  Enum values are the real ones.  Everything records what happened so
tests can assert on it, and :func:`reset` forgets it all.
"""

from __future__ import annotations

import contextlib
import copy
import enum
import itertools
import json
import sys
from typing import Any, Callable, Iterator

from . import log
from .log import log_alert, log_debug, log_error, log_info, log_warn

FAKE = True

__all__ = [
    "BackgroundTask",
    "BackgroundTaskThread",
    "BinaryView",
    "ChoiceField",
    "FakeBinaryView",
    "FakeFileMetadata",
    "FakeFunction",
    "FakeSection",
    "FakeSegment",
    "FakeTag",
    "FakeTagType",
    "FakeViewHandle",
    "FileMetadata",
    "Function",
    "HighlightStandardColor",
    "LabelField",
    "LogLevel",
    "MessageBoxButtonResult",
    "MessageBoxButtonSet",
    "MessageBoxIcon",
    "MetadataStoreFlag",
    "MultilineTextField",
    "PluginCommand",
    "Section",
    "Segment",
    "SeparatorField",
    "Settings",
    "SettingsScope",
    "Symbol",
    "SymbolType",
    "Tag",
    "TagType",
    "TagTypeType",
    "TextLineField",
    "core_ui_enabled",
    "execute_on_main_thread",
    "execute_on_main_thread_and_wait",
    "get_choice_input",
    "get_form_input",
    "get_large_choice_input",
    "get_open_filename_input",
    "get_save_filename_input",
    "get_text_line_input",
    "is_main_thread",
    "log",
    "log_alert",
    "log_debug",
    "log_error",
    "log_info",
    "log_warn",
    "queue_answers",
    "reset",
    "set_ui_enabled",
    "set_ui_module_loadable",
    "show_markdown_report",
    "show_message_box",
    "show_plain_text_report",
]


# --------------------------------------------------------------------- enums
# Only the members Work List uses.  Their names and numbers are the interface
# constants of the public Binary Ninja Python API (``binaryninja.enums``, MIT
# License, Copyright (c) Vector 35 Inc.), so that the plugin sees the same values;
# tests/test_api_conformance.py compares them with a local installation.  No other
# part of that API is reproduced here.


class SymbolType(enum.IntEnum):
    FunctionSymbol = 0
    ImportAddressSymbol = 1
    ImportedFunctionSymbol = 2
    DataSymbol = 3
    ImportedDataSymbol = 4
    ExternalSymbol = 5
    LibraryFunctionSymbol = 6
    SymbolicFunctionSymbol = 7
    LocalLabelSymbol = 8


class HighlightStandardColor(enum.IntEnum):
    NoHighlightColor = 0
    BlueHighlightColor = 1
    GreenHighlightColor = 2
    CyanHighlightColor = 3
    RedHighlightColor = 4
    MagentaHighlightColor = 5
    YellowHighlightColor = 6
    OrangeHighlightColor = 7
    WhiteHighlightColor = 8
    BlackHighlightColor = 9


class LogLevel(enum.IntEnum):
    DebugLog = 0
    InfoLog = 1
    WarningLog = 2
    ErrorLog = 3
    AlertLog = 4


class MessageBoxButtonSet(enum.IntEnum):
    OKButtonSet = 0
    YesNoButtonSet = 1
    YesNoCancelButtonSet = 2


class MessageBoxIcon(enum.IntEnum):
    InformationIcon = 0
    QuestionIcon = 1
    WarningIcon = 2
    ErrorIcon = 3


class MessageBoxButtonResult(enum.IntEnum):
    NoButton = 0
    YesButton = 1
    OKButton = 2
    CancelButton = 3


class SettingsScope(enum.IntFlag):
    SettingsInvalidScope = 0
    SettingsAutoScope = 1
    SettingsDefaultScope = 2
    SettingsUserScope = 4
    SettingsProjectScope = 8
    SettingsResourceScope = 16


class TagTypeType(enum.IntEnum):
    UserTagType = 0
    NotificationTagType = 1
    BookmarksTagType = 2


class MetadataStoreFlag(enum.IntFlag):
    MetadataStoreEphemeral = 0
    MetadataStorePersistent = 1
    MetadataStoreMarksAnalysisChanged = 2


# ------------------------------------------------------------------ UI state

_ui_enabled = True
main_thread_calls: list[Callable[[], Any]] = []


def core_ui_enabled() -> bool:
    return _ui_enabled


def set_ui_enabled(value: bool) -> None:
    global _ui_enabled
    _ui_enabled = bool(value)


_ui_module_loadable = False


def set_ui_module_loadable(value: bool) -> None:
    """Test hook: let the fake ``binaryninjaui`` be imported (off by default and after :func:`reset`).

    The real module loads only inside the Binary Ninja UI; by default the fake refuses
    to load as well, so tests see the plugin as it runs headless.
    """
    global _ui_module_loadable
    _ui_module_loadable = bool(value)


def ui_module_loadable() -> bool:
    return _ui_module_loadable and _ui_enabled


def execute_on_main_thread(func: Callable[[], Any]) -> None:
    main_thread_calls.append(func)
    func()


def execute_on_main_thread_and_wait(func: Callable[[], Any]) -> None:
    main_thread_calls.append(func)
    func()


def is_main_thread() -> bool:
    return True


# ------------------------------------------------------------- PluginCommand


class PluginCommand:
    """Records registrations in ``PluginCommand.registered``."""

    registered: list[dict[str, Any]] = []

    @classmethod
    def _record(cls, kind: str, name: str, description: str, action: Any, is_valid: Any) -> None:
        if not isinstance(name, str) or not name:
            raise TypeError("name must be a non-empty str")
        if not isinstance(description, str):
            raise TypeError("description must be a str")
        if not callable(action):
            raise TypeError("action must be callable")
        if is_valid is not None and not callable(is_valid):
            raise TypeError("is_valid must be callable or None")
        cls.registered.append(
            {"kind": kind, "name": name, "description": description, "action": action, "is_valid": is_valid}
        )

    @classmethod
    def register(cls, name: str, description: str, action: Any, is_valid: Any = None) -> None:
        cls._record("global", name, description, action, is_valid)

    @classmethod
    def register_for_address(cls, name: str, description: str, action: Any, is_valid: Any = None) -> None:
        cls._record("address", name, description, action, is_valid)

    @classmethod
    def register_for_range(cls, name: str, description: str, action: Any, is_valid: Any = None) -> None:
        cls._record("range", name, description, action, is_valid)

    @classmethod
    def register_for_function(cls, name: str, description: str, action: Any, is_valid: Any = None) -> None:
        cls._record("function", name, description, action, is_valid)

    # How the real API calls ``is_valid`` (binaryninja/plugin.py): a missing predicate is
    # True, a raising one is logged and False, and each kind passes its own context.

    @staticmethod
    def _default_is_valid(view: Any, is_valid: Any) -> bool:
        try:
            if is_valid is None:
                return True
            return is_valid(view)
        except Exception as exc:
            log_error(f"Unhandled Python exception in PluginCommand._default_is_valid: {exc!r}")
            return False

    @staticmethod
    def _address_is_valid(view: Any, addr: Any, is_valid: Any) -> bool:
        try:
            if is_valid is None:
                return True
            return is_valid(view, addr)
        except Exception as exc:
            log_error(f"Unhandled Python exception in PluginCommand._address_is_valid: {exc!r}")
            return False

    @staticmethod
    def _range_is_valid(view: Any, addr: Any, length: Any, is_valid: Any) -> bool:
        try:
            if is_valid is None:
                return True
            return is_valid(view, addr, length)
        except Exception as exc:
            log_error(f"Unhandled Python exception in PluginCommand._range_is_valid: {exc!r}")
            return False

    @staticmethod
    def _function_is_valid(view: Any, func: Any, is_valid: Any) -> bool:
        try:
            if is_valid is None:
                return True
            return is_valid(view, func)
        except Exception as exc:
            log_error(f"Unhandled Python exception in PluginCommand._function_is_valid: {exc!r}")
            return False

    _IS_VALID = {
        "global": "_default_is_valid",
        "address": "_address_is_valid",
        "range": "_range_is_valid",
        "function": "_function_is_valid",
    }

    @classmethod
    def is_valid_for(cls, name: str, view: Any, *context: Any) -> bool:
        """Test hook: evaluate a registered command's ``is_valid`` as Binary Ninja does.

        ``context`` is what the kind adds after the view: nothing for a global command,
        ``addr`` for an address command, ``addr, length`` for a range and ``func`` for a
        function command.
        """
        entry = cls.find(name)
        return getattr(cls, cls._IS_VALID[entry["kind"]])(view, *context, entry["is_valid"])

    @classmethod
    def names(cls) -> list[str]:
        return [entry["name"] for entry in cls.registered]

    @classmethod
    def find(cls, name: str) -> dict[str, Any]:
        for entry in cls.registered:
            if entry["name"] == name:
                return entry
        raise KeyError(name)

    @classmethod
    def reset(cls) -> None:
        cls.registered.clear()


# ------------------------------------------------------------------ Settings


class Settings:
    """Dict-backed settings shared by every instance (like the default schema)."""

    groups: dict[str, str] = {}
    schema: dict[str, dict[str, Any]] = {}
    values: dict[str, Any] = {}
    _types = {"array": list, "boolean": bool, "number": (int, float), "string": str, "object": dict}

    def __init__(self, instance_id: str = "default") -> None:
        self.instance_id = instance_id

    def register_group(self, group: str, title: str) -> bool:
        if not isinstance(group, str) or not group or not isinstance(title, str):
            return False
        Settings.groups[group] = title
        return True

    def register_setting(self, key: str, properties: str) -> bool:
        if not isinstance(key, str) or "." not in key or key in Settings.schema:
            return False
        if key.split(".", 1)[0] not in Settings.groups:
            return False
        try:
            parsed = json.loads(properties)
        except (TypeError, ValueError):
            return False
        if not isinstance(parsed, dict):
            return False
        if not all(isinstance(parsed.get(name), str) for name in ("title", "type", "description")):
            return False
        expected = self._types.get(parsed["type"])
        if expected is None:
            return False
        if "default" in parsed:
            default = parsed["default"]
            if not isinstance(default, expected) or (parsed["type"] != "boolean" and isinstance(default, bool)):
                return False
            if "enum" in parsed and default not in parsed["enum"]:
                return False
        Settings.schema[key] = parsed
        return True

    def contains(self, key: str) -> bool:
        return key in Settings.schema

    def _get(self, key: str, fallback: Any) -> Any:
        if key in Settings.values:
            return Settings.values[key]
        if key in Settings.schema:
            return Settings.schema[key].get("default", fallback)
        return fallback

    def get_bool(self, key: str, resource: Any = None) -> bool:
        return bool(self._get(key, False))

    def get_string(self, key: str, resource: Any = None) -> str:
        return str(self._get(key, ""))

    def get_integer(self, key: str, resource: Any = None) -> int:
        return int(self._get(key, 0))

    def _set(self, key: str, value: Any) -> bool:
        if key not in Settings.schema:
            return False
        Settings.values[key] = value
        return True

    def set_bool(self, key: str, value: bool, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, bool(value))

    def set_string(self, key: str, value: str, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, str(value))

    def set_integer(self, key: str, value: int, resource: Any = None, scope: Any = SettingsScope.SettingsAutoScope) -> bool:
        return self._set(key, int(value))

    @classmethod
    def reset(cls) -> None:
        cls.groups.clear()
        cls.schema.clear()
        cls.values.clear()


# ----------------------------------------------------------- background tasks


class BackgroundTask:
    def __init__(self, initial_progress_text: str = "", can_cancel: bool = False) -> None:
        self._progress_text = initial_progress_text
        self.progress_history = [initial_progress_text]
        self.can_cancel = can_cancel
        self._cancelled = False
        self.finished = False

    @property
    def progress(self) -> str:
        return self._progress_text

    @progress.setter
    def progress(self, value: str) -> None:
        self._progress_text = str(value)
        self.progress_history.append(self._progress_text)
        limit = BackgroundTaskThread.cancel_after_updates
        if limit is not None and len(self.progress_history) - 1 >= limit:
            self._cancelled = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @cancelled.setter
    def cancelled(self, value: bool) -> None:
        if value:
            self._cancelled = True

    def cancel(self) -> None:
        self._cancelled = True

    def finish(self) -> None:
        self.finished = True


class BackgroundTaskThread(BackgroundTask):
    """``start()`` runs ``run()`` synchronously so tests stay deterministic."""

    started: list[BackgroundTaskThread] = []
    cancel_after_updates: int | None = None
    """Test hook: mark tasks cancelled after this many progress updates."""

    def __init__(self, initial_progress_text: str = "", can_cancel: bool = False) -> None:
        BackgroundTask.__init__(self, initial_progress_text, can_cancel)

    def run(self) -> None:
        pass

    def start(self) -> None:
        BackgroundTaskThread.started.append(self)
        try:
            self.run()
        finally:
            self.finish()

    def join(self, timeout: float | None = None) -> None:
        pass


# --------------------------------------------------------------- interaction

_answers: dict[str, list[Any]] = {}
interaction_calls: list[tuple[str, tuple[Any, ...]]] = []
reports: list[dict[str, Any]] = []
message_boxes: list[dict[str, Any]] = []


def queue_answers(function_name: str, *values: Any) -> None:
    """Script the next return values of an interaction function."""
    _answers.setdefault(function_name, []).extend(values)


def pending_answers() -> dict[str, list[Any]]:
    return {name: list(values) for name, values in _answers.items() if values}


def _answer(function_name: str, default: Any = None) -> Any:
    queue = _answers.get(function_name)
    if queue:
        return queue.pop(0)
    return default


def get_text_line_input(prompt: str, title: str) -> bytes | None:
    interaction_calls.append(("get_text_line_input", (prompt, title)))
    value = _answer("get_text_line_input")
    if isinstance(value, str):
        return value.encode("utf-8")  # the real API returns bytes
    return value


def _encode_choices(choices: Any) -> list[str]:
    result = []
    for choice in choices:
        str(choice).encode("charmap")  # the real API does this and raises the same way
        result.append(str(choice))
    return result


def get_choice_input(prompt: str, title: str, choices: list[str]) -> int | None:
    interaction_calls.append(("get_choice_input", (prompt, title, _encode_choices(choices))))
    return _answer("get_choice_input")


def get_large_choice_input(prompt: str, title: str, choices: list[str]) -> int | None:
    interaction_calls.append(("get_large_choice_input", (prompt, title, _encode_choices(choices))))
    return _answer("get_large_choice_input")


def get_open_filename_input(prompt: str, ext: str = "") -> str | None:
    interaction_calls.append(("get_open_filename_input", (prompt, ext)))
    return _answer("get_open_filename_input")


def get_save_filename_input(prompt: str, ext: str = "", default_name: str = "") -> str | None:
    interaction_calls.append(("get_save_filename_input", (prompt, ext, default_name)))
    return _answer("get_save_filename_input")


def show_message_box(
    title: str,
    text: str,
    buttons: MessageBoxButtonSet = MessageBoxButtonSet.OKButtonSet,
    icon: MessageBoxIcon = MessageBoxIcon.InformationIcon,
) -> MessageBoxButtonResult:
    message_boxes.append({"title": title, "text": text, "buttons": buttons, "icon": icon})
    if buttons == MessageBoxButtonSet.OKButtonSet:
        default = MessageBoxButtonResult.OKButton
    else:
        default = MessageBoxButtonResult.NoButton
    return _answer("show_message_box", default)


def show_markdown_report(title: str, contents: str, plaintext: str = "") -> None:
    reports.append({"kind": "markdown", "view": None, "title": title, "contents": contents, "plaintext": plaintext})


def show_plain_text_report(title: str, contents: str) -> None:
    reports.append({"kind": "text", "view": None, "title": title, "contents": contents, "plaintext": contents})


class LabelField:
    def __init__(self, text: str) -> None:
        self.text = text


class SeparatorField:
    pass


class TextLineField:
    def __init__(self, prompt: str, default: str | None = None) -> None:
        self.prompt = prompt
        self.default = default
        self.result: str | None = None


class MultilineTextField:
    def __init__(self, prompt: str, default: str | None = None) -> None:
        self.prompt = prompt
        self.default = default
        self.result: str | None = None


class ChoiceField:
    def __init__(self, prompt: str, choices: list[str], default: int | None = None) -> None:
        self.prompt = prompt
        self.choices = choices
        self.default = default
        self.result: int | None = None


def get_form_input(fields: list[Any], title: str) -> bool:
    """Answer with a dict ``{prompt: value}`` (other fields keep their default) or a falsy value to cancel."""
    for entry in fields:
        if isinstance(entry, ChoiceField):
            _encode_choices(entry.choices)
    shown = [getattr(entry, "prompt", None) or getattr(entry, "text", entry) for entry in fields]
    interaction_calls.append(("get_form_input", (title, shown)))
    answer = _answer("get_form_input")
    if not answer:
        return False
    for entry in fields:
        if isinstance(entry, (TextLineField, MultilineTextField)):
            entry.result = answer.get(entry.prompt, entry.default if entry.default is not None else "")
        elif isinstance(entry, ChoiceField):
            entry.result = answer.get(entry.prompt, entry.default if entry.default is not None else 0)
    return True


# ------------------------------------------------------------- binary views


class FakeSegment:
    def __init__(self, start: int, length: int, *, readable: bool = True, writable: bool = False, executable: bool = False) -> None:
        self.start = start
        self.length = length
        self.end = start + length
        self.readable = readable
        self.writable = writable
        self.executable = executable

    def __contains__(self, addr: int) -> bool:
        return self.start <= addr < self.end


class FakeSection:
    def __init__(self, name: str, start: int, length: int) -> None:
        self.name = name
        self.start = start
        self.length = length
        self.end = start + length


class FakeSymbol:
    def __init__(self, sym_type: SymbolType, addr: int, name: str) -> None:
        self.type = SymbolType(sym_type)
        self.address = addr
        self.name = name
        self.short_name = name
        self.full_name = name

    def __repr__(self) -> str:
        return f"<{self.type.name}: \"{self.name}\" @ {self.address:#x}>"


class FakeAddressRange:
    def __init__(self, start: int, end: int) -> None:
        self.start = start
        self.end = end


class FakeFunction:
    """Address tags live in the view (keyed by function start and address), as in the core."""

    def __init__(self, view: FakeBinaryView, start: int, length: int = 0x20, name: str | None = None) -> None:
        self.view = view
        self.start = start
        self.name = name or f"sub_{start:x}"
        self.symbol = FakeSymbol(SymbolType.FunctionSymbol, start, self.name)
        self.address_ranges = [(start, start + length)]
        self.arch = "x86_64"

    # -- tags (signatures of binaryninja.function.Function) ---------------------------

    def add_tag(self, tag_type: str, data: str, addr: int | None = None, auto: bool = False, arch: Any = None) -> None:
        resolved = self.view.get_tag_type(tag_type)
        if resolved is None:
            return  # like the real API
        if addr is None:
            self.view._function_tags.setdefault(self.start, []).append(FakeTag(resolved, data))
            return
        target = self.view._auto_address_tags if auto else self.view._address_tags
        target.setdefault((self.start, addr), []).append(FakeTag(resolved, data))

    def get_tags_at(self, addr: int, arch: Any = None, auto: bool | None = None) -> list[FakeTag]:
        maps = [self.view._address_tags, self.view._auto_address_tags]
        if auto is not None:
            maps = [self.view._auto_address_tags] if auto else [self.view._address_tags]
        found: list[FakeTag] = []
        for tags in maps:
            found.extend(tags.get((self.start, addr), []))
        return found

    def get_function_tags(self, auto: bool | None = None, tag_type: str | None = None) -> list[FakeTag]:
        return [tag for tag in self.view._function_tags.get(self.start, []) if tag_type is None or tag.type.name == tag_type]

    def remove_user_address_tags_of_type(self, addr: int, tag_type: str, arch: Any = None) -> None:
        resolved = self.view.get_tag_type(tag_type)
        if resolved is None:
            return
        key = (self.start, addr)
        remaining = [tag for tag in self.view._address_tags.get(key, []) if tag.type is not resolved]
        if remaining:
            self.view._address_tags[key] = remaining
        else:
            self.view._address_tags.pop(key, None)

    @property
    def lowest_address(self) -> int:
        return min(start for start, _ in self.address_ranges)

    @property
    def highest_address(self) -> int:
        return max(end for _, end in self.address_ranges) - 1

    def contains(self, addr: int) -> bool:
        return any(start <= addr < end for start, end in self.address_ranges)

    def __repr__(self) -> str:
        return f"<func: {self.start:#x}>"


class FakeTagType:
    _ids = itertools.count(1)

    def __init__(self, name: str, icon: str) -> None:
        self.id = f"tagtype-{next(FakeTagType._ids)}"
        self.name = name
        self.icon = icon
        self.visible = True
        self.type = TagTypeType.UserTagType


class FakeTag:
    _ids = itertools.count(1)

    def __init__(self, tag_type: FakeTagType, data: str) -> None:
        self.id = f"tag-{next(FakeTag._ids)}"
        self.type = tag_type
        self.data = data

    def __repr__(self) -> str:
        return f"<tag {self.type.icon} {self.type.name}: {self.data}>"


class FakeFileMetadata:
    _sessions = itertools.count(1)

    def __init__(self, filename: str = "", original_filename: str | None = None) -> None:
        self.filename = filename
        self.original_filename = filename if original_filename is None else original_filename
        self.session_id = next(FakeFileMetadata._sessions)
        self.project_file: Any = None


_METADATA_TYPES = (str, bytes, int, float, bool, list, dict)


def _check_metadata(value: Any) -> None:
    if isinstance(value, str) and "\x00" in value:
        raise ValueError("metadata strings are C strings and cannot contain NUL")
    if isinstance(value, list):
        for entry in value:
            _check_metadata(entry)
    elif isinstance(value, dict):
        for key, entry in value.items():
            if not isinstance(key, str):
                raise TypeError("metadata dictionary keys must be str")
            _check_metadata(entry)
    elif not isinstance(value, _METADATA_TYPES):
        raise TypeError(f"cannot store {type(value).__name__} as metadata")


class FakeViewHandle:
    """Stand-in for the ctypes pointer ``BinaryView.handle`` (see :mod:`._binaryninjacore`)."""

    def __init__(self, view: "FakeBinaryView") -> None:
        self.view = view


class FakeBinaryView:
    """Bytearray-backed view with segments, sections, functions, symbols, metadata,
    comments, data tags and an undo journal (``undoable_transaction``/``undo``)."""

    def __init__(
        self,
        data: bytes = b"",
        *,
        file: FakeFileMetadata | None = None,
        start: int = 0,
        segments: Any = None,
        view_type: str = "Raw",
    ) -> None:
        self.file = file if file is not None else FakeFileMetadata()
        self.view_type = view_type
        self._data = bytearray(data)
        self._start = start
        self._segments = list(segments) if segments is not None else [FakeSegment(start, len(data))]
        self._sections: dict[str, FakeSection] = {}
        self._functions: list[FakeFunction] = []
        self._symbols: dict[int, FakeSymbol] = {}
        self._comments: dict[int, str] = {}
        self.metadata_store: dict[str, Any] = {}
        self.metadata_writes: list[str] = []
        self.metadata_queries: list[str] = []
        """Every key read with ``query_metadata``."""
        self.full_metadata_reads = 0
        """How often ``metadata`` (every value converted) was read."""
        self.handle = FakeViewHandle(self)
        """Like ``BinaryView.handle``: what ``_binaryninjacore`` functions take."""
        self._tag_types: list[FakeTagType] = []
        self._user_tags: dict[int, list[FakeTag]] = {}
        self._auto_tags: dict[int, list[FakeTag]] = {}
        self._address_tags: dict[tuple[int, int], list[FakeTag]] = {}
        self._auto_address_tags: dict[tuple[int, int], list[FakeTag]] = {}
        self._function_tags: dict[int, list[FakeTag]] = {}
        self.view = f"Linear:{view_type}"
        self.navigations: list[tuple[str, int]] = []
        self.undo_stack: list[dict[str, Any]] = []
        self.transactions = 0
        self._in_transaction = False
        self._undo_states: dict[str, dict[str, Any]] = {}
        self._undo_ids = itertools.count(1)
        self.forgotten_undo_states = 0

    def __repr__(self) -> str:
        return f"<FakeBinaryView {self.view_type} {self.start:#x}-{self.end:#x}>"

    # -- geometry ------------------------------------------------------------------

    @property
    def start(self) -> int:
        return min((segment.start for segment in self._segments), default=self._start)

    @property
    def image_base(self) -> int:
        return self._start

    def rebase_in_place(self, new_base: int) -> None:
        """Test hook: move everything (segments, sections, functions, symbols, tags) to ``new_base``."""
        delta = new_base - self._start
        self._start = new_base
        for segment in self._segments:
            segment.start += delta
            segment.end += delta
        for section in self._sections.values():
            section.start += delta
            section.end += delta
        for func in self._functions:
            func.start += delta
            func.address_ranges = [(start + delta, end + delta) for start, end in func.address_ranges]
            func.symbol.address += delta
        self._symbols = {addr + delta: symbol for addr, symbol in self._symbols.items()}
        self._user_tags = {addr + delta: tags for addr, tags in self._user_tags.items()}
        self._address_tags = {(f + delta, a + delta): tags for (f, a), tags in self._address_tags.items()}

    def navigate(self, view_name: str, offset: int) -> bool:
        self.navigations.append((view_name, offset))
        return True

    @property
    def end(self) -> int:
        return max((segment.end for segment in self._segments), default=self._start)

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def segments(self) -> list[FakeSegment]:
        return list(self._segments)

    @property
    def sections(self) -> dict[str, FakeSection]:
        return dict(self._sections)

    def add_section(self, name: str, start: int, length: int) -> FakeSection:
        section = FakeSection(name, start, length)
        self._sections[name] = section
        return section

    def get_sections_at(self, addr: int) -> list[FakeSection]:
        return [section for section in self._sections.values() if section.start <= addr < section.end]

    def is_valid_offset(self, addr: int) -> bool:
        return any(addr in segment for segment in self._segments)

    # -- bytes ---------------------------------------------------------------------

    def read(self, addr: int, length: int) -> bytes:
        if addr < 0 or length < 0:
            raise ValueError(f"cannot read {length} bytes at {addr}: negative address or length")
        offset = addr - self._start
        if offset < 0:
            return b""
        return bytes(self._data[offset : offset + length])

    def write(self, addr: int, data: bytes) -> int:
        offset = addr - self._start
        if offset < 0 or offset >= len(self._data):
            return 0
        count = min(len(data), len(self._data) - offset)
        self._data[offset : offset + count] = data[:count]
        return count

    # -- functions and symbols -------------------------------------------------------

    def add_function(self, start: int, length: int = 0x20, name: str | None = None) -> FakeFunction:
        func = FakeFunction(self, start, length, name)
        self._functions.append(func)
        self._symbols[start] = func.symbol
        return func

    @property
    def functions(self) -> list[FakeFunction]:
        return sorted(self._functions, key=lambda func: func.start)

    def get_functions_containing(self, addr: int, plat: Any = None) -> list[FakeFunction]:
        return [func for func in self._functions if func.contains(addr)]

    def get_function_at(self, addr: int, plat: Any = None) -> FakeFunction | None:
        return next((func for func in self._functions if func.start == addr), None)

    def get_functions_at(self, addr: int) -> list[FakeFunction]:
        return [func for func in self._functions if func.start == addr]

    def define_user_symbol(self, symbol: FakeSymbol) -> None:
        self._symbols[symbol.address] = symbol

    def get_symbol_at(self, addr: int, namespace: Any = None) -> FakeSymbol | None:
        return self._symbols.get(addr)

    def parse_expression(self, expression: str, here: int = 0) -> int:
        """A small subset of the real parser: symbol, symbol+hex, $ (here) or a hex number."""
        text = expression.strip()
        base, plus, offset = text.partition("+")
        names = {symbol.name: addr for addr, symbol in self._symbols.items()}
        names.update({name: section.start for name, section in self._sections.items()})
        names["$"] = here
        try:
            start = names[base.strip()] if base.strip() in names else int(base.strip(), 16)
            return start + (int(offset.strip(), 16) if plus else 0)
        except ValueError:
            raise ValueError(f"failed to parse expression: {expression}") from None

    @property
    def symbols(self) -> dict[str, list[FakeSymbol]]:
        result: dict[str, list[FakeSymbol]] = {}
        for symbol in self._symbols.values():
            result.setdefault(symbol.name, []).append(symbol)
        return result

    # -- comments ----------------------------------------------------------------------

    def set_comment_at(self, addr: int, comment: str) -> None:
        if comment:
            self._comments[addr] = comment
        else:
            self._comments.pop(addr, None)

    def get_comment_at(self, addr: int) -> str:
        return self._comments.get(addr, "")

    # -- metadata ------------------------------------------------------------------------

    def store_metadata(self, key: str, md: Any, flags: Any = None, isAuto: Any = None) -> None:
        if not isinstance(key, str):
            raise TypeError("key must be a str")
        _check_metadata(md)
        self.metadata_store[key] = copy.deepcopy(md)
        self.metadata_writes.append(key)

    def query_metadata(self, key: str) -> Any:
        self.metadata_queries.append(key)
        if key not in self.metadata_store:
            raise KeyError(key)
        return copy.deepcopy(self.metadata_store[key])

    def get_metadata(self, key: str, default: Any = None) -> Any:
        try:
            return self.query_metadata(key)
        except KeyError:
            return default

    def remove_metadata(self, key: str) -> None:
        self.metadata_store.pop(key, None)

    @property
    def metadata(self) -> dict[str, Any]:
        """Every stored metadata value by key (copies), like ``BinaryView.metadata``."""
        self.full_metadata_reads += 1
        return copy.deepcopy(self.metadata_store)

    # -- tags --------------------------------------------------------------------------

    def create_tag_type(self, name: str, icon: str) -> FakeTagType:
        tag_type = FakeTagType(name, icon)
        self._tag_types.append(tag_type)
        return tag_type

    def get_tag_type(self, name: str) -> FakeTagType | None:
        return next((tag_type for tag_type in self._tag_types if tag_type.name == name), None)

    @property
    def tag_types(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for tag_type in self._tag_types:
            current = result.get(tag_type.name)
            if current is None:
                result[tag_type.name] = tag_type
            elif isinstance(current, list):
                current.append(tag_type)
            else:
                result[tag_type.name] = [current, tag_type]
        return result

    def add_tag(self, addr: int, tag_type_name: str, data: str, user: bool = True) -> None:
        tag_type = self.get_tag_type(tag_type_name)
        if tag_type is None:
            return  # like the real API
        target = self._user_tags if user else self._auto_tags
        target.setdefault(addr, []).append(FakeTag(tag_type, data))

    def _tag_maps(self, auto: bool | None) -> list[dict[int, list[FakeTag]]]:
        if auto is None:
            return [self._user_tags, self._auto_tags]
        return [self._auto_tags] if auto else [self._user_tags]

    def get_tags(self, auto: bool | None = None) -> list[tuple[int, FakeTag]]:
        found = []
        for tags in self._tag_maps(auto):
            for addr, entries in tags.items():
                found.extend((addr, tag) for tag in entries)
        return sorted(found, key=lambda pair: pair[0])

    @property
    def tags(self) -> list[tuple[int, FakeTag]]:
        return self.get_tags()

    def get_tags_at(self, addr: int, auto: bool | None = None) -> list[FakeTag]:
        found: list[FakeTag] = []
        for tags in self._tag_maps(auto):
            found.extend(tags.get(addr, []))
        return found

    def tags_by_type(self, tag_type: FakeTagType) -> list[tuple[int, FakeTag]]:
        """All tags of a type in every scope (data, address and function tags)."""
        found = [(addr, tag) for addr, tag in self.get_tags() if tag.type is tag_type]
        for tags in (self._address_tags, self._auto_address_tags):
            found.extend((addr, tag) for (_, addr), entries in tags.items() for tag in entries if tag.type is tag_type)
        found.extend((start, tag) for start, entries in self._function_tags.items() for tag in entries if tag.type is tag_type)
        return sorted(found, key=lambda pair: pair[0])

    @property
    def tags_for_address(self) -> list[tuple[int, FakeTag]]:
        found = [(addr, tag) for (_, addr), entries in self._address_tags.items() for tag in entries]
        found += [(addr, tag) for (_, addr), entries in self._auto_address_tags.items() for tag in entries]
        return sorted(found, key=lambda pair: pair[0])

    def remove_user_data_tag(self, addr: int, tag: FakeTag) -> None:
        entries = self._user_tags.get(addr, [])
        if tag in entries:
            entries.remove(tag)
        if not entries:
            self._user_tags.pop(addr, None)

    def remove_user_data_tags_of_type(self, addr: int, tag_type: str) -> None:
        resolved = self.get_tag_type(tag_type)
        if resolved is None:
            return
        remaining = [tag for tag in self._user_tags.get(addr, []) if tag.type is not resolved]
        if remaining:
            self._user_tags[addr] = remaining
        else:
            self._user_tags.pop(addr, None)

    # -- undo ----------------------------------------------------------------------------

    def _snapshot(self) -> dict[str, Any]:
        return {
            "data": bytes(self._data),
            "comments": dict(self._comments),
            "user_tags": {addr: list(tags) for addr, tags in self._user_tags.items()},
            "auto_tags": {addr: list(tags) for addr, tags in self._auto_tags.items()},
            "address_tags": {key: list(tags) for key, tags in self._address_tags.items()},
        }

    def _restore(self, state: dict[str, Any]) -> None:
        self._data = bytearray(state["data"])
        self._comments = dict(state["comments"])
        self._user_tags = {addr: list(tags) for addr, tags in state["user_tags"].items()}
        self._auto_tags = {addr: list(tags) for addr, tags in state["auto_tags"].items()}
        self._address_tags = {key: list(tags) for key, tags in state["address_tags"].items()}

    @contextlib.contextmanager
    def undoable_transaction(self) -> Iterator[None]:
        if self._in_transaction:
            raise RuntimeError("the fake does not support nested undo transactions")
        before = self._snapshot()
        self._in_transaction = True
        try:
            yield
        except BaseException:
            self._restore(before)
            raise
        finally:
            self._in_transaction = False
        self.transactions += 1
        self.undo_stack.append(before)

    # Undo actions (signatures of BinaryView.begin_undo_actions and friends): changes made
    # after begin are committed as one undo step, forgotten (kept, not undoable) or reverted.

    def begin_undo_actions(self, anonymous_allowed: bool = True) -> str:
        state_id = f"undo-{next(self._undo_ids)}"
        self._undo_states[state_id] = self._snapshot()
        return state_id

    def _take_undo_state(self, state_id: str | None) -> dict[str, Any] | None:
        if not state_id:
            if not self._undo_states:
                return None
            state_id = list(self._undo_states)[-1]
        return self._undo_states.pop(state_id, None)

    def commit_undo_actions(self, id: str | None = None) -> None:  # noqa: A002 (real parameter name)
        state = self._take_undo_state(id)
        if state is not None:
            self.transactions += 1
            self.undo_stack.append(state)

    def forget_undo_actions(self, id: str | None = None) -> None:  # noqa: A002
        if self._take_undo_state(id) is not None:
            self.forgotten_undo_states += 1

    def revert_undo_actions(self, id: str | None = None) -> None:  # noqa: A002
        state = self._take_undo_state(id)
        if state is not None:
            self._restore(state)

    def undo(self) -> bool:
        if not self.undo_stack:
            return False
        self._restore(self.undo_stack.pop())
        return True

    # -- reports -------------------------------------------------------------------------

    def show_markdown_report(self, title: str, contents: str, plaintext: str = "") -> None:
        reports.append({"kind": "markdown", "view": self, "title": title, "contents": contents, "plaintext": plaintext})


BinaryView = FakeBinaryView
FileMetadata = FakeFileMetadata
Function = FakeFunction
Segment = FakeSegment
Section = FakeSection
Symbol = FakeSymbol
Tag = FakeTag
TagType = FakeTagType


def reset() -> None:
    """Forget every registration, answer, report and log message."""
    PluginCommand.reset()
    Settings.reset()
    BackgroundTaskThread.started.clear()
    BackgroundTaskThread.cancel_after_updates = None
    _answers.clear()
    interaction_calls.clear()
    reports.clear()
    message_boxes.clear()
    main_thread_calls.clear()
    log.reset()
    set_ui_enabled(True)
    set_ui_module_loadable(False)
    if getattr(sys.modules.get("binaryninjaui"), "FAKE", False):
        del sys.modules["binaryninjaui"]  # loaded by a test: the next import decides again
