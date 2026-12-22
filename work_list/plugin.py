"""Binary Ninja registration for Work List: settings, plugin commands and the sidebar."""

from __future__ import annotations

import contextlib
import copy
import functools
import html
import json
import os
import sys
import threading
import traceback
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Sequence

import binaryninja as bn

from . import bn_adapter as adapter
from .core.errors import CapacityError, ParseError, ValidationError, WorkListError
from .core.exporters import (
    conflicts_to_markdown,
    describe_conflict,
    field_text,
    merge_preview_markdown,
    to_csv,
    to_json,
    to_markdown,
    to_text,
)
from .core.lineage import (
    BaseChoice,
    MatchReason,
    choose_base,
    common_shift,
    complete_partial,
    follow_functions,
    relocate,
)
from .core.merge import MergeResult, Side, three_way_merge
from .core.models import FIELD_NAMES, Priority, Status, WorkItem, format_address, parse_labels
from .core.query import build_query, parse_query
from .core.store import Filter, LoadResult, Sort, WorkListStore

__all__ = ["register"]

TITLE = "Work List"
MENU = "Work List\\"
SETTINGS_GROUP = "work_list"
SETTING_DEFAULT_OWNER = "work_list.defaultOwner"
SETTING_DEFAULT_PRIORITY = "work_list.defaultPriority"
SETTING_TAG_OPEN_ITEMS = "work_list.tagOpenItems"
SETTING_CSV_FORMULA_GUARD = "work_list.csvFormulaGuard"

_UI_ONLY_SCOPES = ["SettingsProjectScope", "SettingsResourceScope"]

SETTINGS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        SETTING_DEFAULT_OWNER,
        {
            "title": "Default Owner",
            "type": "string",
            "default": "",
            "description": "Owner filled in for new work items, and whose items Show My Items lists. "
            "Leave empty for unassigned items.",
            "ignore": _UI_ONLY_SCOPES,
        },
    ),
    (
        SETTING_DEFAULT_PRIORITY,
        {
            "title": "Default Priority",
            "type": "string",
            "default": Priority.MEDIUM.value,
            "enum": [priority.value for priority in Priority],
            "enumDescriptions": [priority.label for priority in Priority],
            "description": "Priority preselected for new work items.",
            "ignore": _UI_ONLY_SCOPES,
        },
    ),
    (
        SETTING_TAG_OPEN_ITEMS,
        {
            "title": "Update Tags Automatically",
            "type": "boolean",
            "default": True,
            "description": "Mark every open work item with a 'Work List' tag at its address, updated after "
            "every Work List change (the first change in a session, and the first after this setting was off, "
            "checks every tag). These tag changes are not part of the undo history. 'Sync Tags' updates them "
            "all on demand.",
            "ignore": _UI_ONLY_SCOPES,
        },
    ),
    (
        SETTING_CSV_FORMULA_GUARD,
        {
            "title": "Protect CSV Cells From Formula Evaluation",
            "type": "boolean",
            "default": True,
            "description": "On CSV export, prefix cells that start with =, +, -, @, |, their full-width "
            "forms, tab, carriage return or an apostrophe with an apostrophe; on CSV import, remove that "
            "prefix again.",
            "ignore": _UI_ONLY_SCOPES,
        },
    ),
)

REPORT_ORDER = Sort(("status", "-priority", "addr"))
"""Open items first (to do, then in progress), most important first, then by address."""

REPORT_ROW_LIMIT = 2000
"""Rows shown in a report table; the summary still counts every item."""

REPORT_NOTE_LIMIT = 2000
"""Characters of an item's notes shown in a report (exports keep the whole notes)."""

REPORT_DETAIL_BUDGET = 2 << 20
"""Characters of notes and conflict details a report shows before it stops adding them."""

_OPEN = Filter(status=[Status.TODO, Status.IN_PROGRESS])
_LARGE_CHOICE_THRESHOLD = 20
_CACHE_LIMIT = 64

_REGISTERED = False
_TAGS_CHECKED: set[int] = set()
_TAGS_PENDING: set[int] = set()
"""Sessions whose full tag check a save asked for; it starts once the session lock is free."""
_TAGS_CHECKED_GUARD = threading.Lock()
_HINTED: set[int] = set()


class _Cancelled(Exception):
    """The user dismissed a prompt."""


class _Busy(Exception):
    """Another Work List operation holds the session lock."""


# -------------------------------------------------------------------- helpers


def _ui_enabled() -> bool:
    try:
        return bool(bn.core_ui_enabled())
    except Exception:
        return False


def _html(text: str) -> str:
    """Message boxes render simple HTML: escape the text and keep its line breaks."""
    return "<p>" + "<br>".join(html.escape(line) for line in text.split("\n")) + "</p>"


def _message(bv: Any, title: str, text: str, *, error: bool = False, warning: bool = False) -> None:
    """Log ``text`` and, in the UI, also show it in a message box."""
    logger = adapter.get_logger(bv)
    if error:
        logger.log_error(text)
    elif warning:
        logger.log_warn(text)
    else:
        logger.log_info(text)
    if _ui_enabled():
        if error:
            icon = bn.MessageBoxIcon.ErrorIcon
        elif warning:
            icon = bn.MessageBoxIcon.WarningIcon
        else:
            icon = bn.MessageBoxIcon.InformationIcon
        bn.show_message_box(f"{TITLE}: {title}", _html(text), bn.MessageBoxButtonSet.OKButtonSet, icon)


def _on_main_thread(func: Callable[[], None]) -> None:
    runner = getattr(bn, "execute_on_main_thread", None)
    if _ui_enabled() and callable(runner):
        runner(func)
    else:
        func()


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else plural or singular + 's'}"


def _setting_bool(key: str, default: bool) -> bool:
    try:
        return bool(bn.Settings().get_bool(key))
    except Exception:
        return default


def _setting_str(key: str, default: str) -> str:
    try:
        value = bn.Settings().get_string(key)
    except Exception:
        return default
    return value if isinstance(value, str) else default


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _latin1(text: str) -> str:
    """Binary Ninja's choice inputs encode with 'charmap': other characters become \\u escapes."""
    return text.encode("latin-1", errors="backslashreplace").decode("latin-1")


def _is_latin1(text: str) -> bool:
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _on_ui_thread() -> bool:
    check = getattr(bn, "is_main_thread", None)
    try:
        return bool(check()) if callable(check) else False
    except Exception:
        return False


_NOT_SHOWN = object()


def _qt_choice(prompt: str, title: str, labels: list[str]) -> Any:
    """Pick one of ``labels`` with a Qt dialog (full Unicode); _NOT_SHOWN if Qt is unavailable."""
    if not _ui_enabled() or not _on_ui_thread():
        return _NOT_SHOWN
    try:
        import binaryninjaui  # noqa: F401  (first, so that PySide6 is Binary Ninja's own binding)
        from PySide6.QtWidgets import QInputDialog
    except Exception:
        return _NOT_SHOWN
    shown = []
    for index, label in enumerate(labels):
        shown.append(label if label not in shown else f"{label} ({index + 1})")
    try:
        text, accepted = QInputDialog.getItem(None, title, prompt, shown, 0, False)
    except Exception:
        return _NOT_SHOWN
    if not accepted or text not in shown:
        raise _Cancelled()
    return shown.index(text)


def _ask_text(prompt: str, title: str) -> str:
    value = _as_text(bn.get_text_line_input(prompt, title))
    if value is None:
        raise _Cancelled()
    return value


def _ask_choice(prompt: str, title: str, labels: list[str]) -> int:
    if not all(_is_latin1(label) for label in labels):
        index = _qt_choice(prompt, title, labels)
        if index is not _NOT_SHOWN:
            return int(index)
    choices = [_latin1(label) for label in labels]
    if len(choices) > _LARGE_CHOICE_THRESHOLD and callable(getattr(bn, "get_large_choice_input", None)):
        index = bn.get_large_choice_input(prompt, title, choices)
    else:
        index = bn.get_choice_input(prompt, title, choices)
    if index is None:
        raise _Cancelled()
    index = int(index)
    if not 0 <= index < len(labels):
        raise _Cancelled()
    return index


def _ask_open(prompt: str, extension: str) -> str:
    path = _as_text(bn.get_open_filename_input(prompt, extension))
    if not path:
        raise _Cancelled()
    return path


def _ask_save(prompt: str, extension: str, default_name: str) -> str:
    path = _as_text(bn.get_save_filename_input(prompt, extension, default_name))
    if not path:
        raise _Cancelled()
    return path


def _confirm(title: str, text: str) -> bool:
    result = bn.show_message_box(
        f"{TITLE}: {title}", _html(text), bn.MessageBoxButtonSet.YesNoButtonSet, bn.MessageBoxIcon.QuestionIcon
    )
    return result == bn.MessageBoxButtonResult.YesButton


def _acquire(bv: Any) -> threading.Lock:
    """The session lock, acquired without waiting (raises _Busy while another operation holds it)."""
    lock = adapter.session_lock(bv)
    if not lock.acquire(blocking=False):
        raise _Busy()
    return lock


@contextlib.contextmanager
def _exclusive(bv: Any) -> Iterator[None]:
    lock = _acquire(bv)
    try:
        yield
    finally:
        lock.release()


def _command(title: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Wrap a command: cancelled prompts are silent, errors are logged and shown.

    After the command (when it no longer holds the session lock), a full tag check
    one of its saves asked for is started in the background.
    """

    def decorate(func: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(func)
        def wrapper(bv: Any, *args: Any) -> None:
            try:
                func(bv, *args)
            except _Cancelled:
                return
            except _Busy:
                _message(
                    bv,
                    title,
                    "Another Work List operation is still running on this file. Try again when it has finished.",
                    error=True,
                )
            except (WorkListError, OSError) as exc:
                _message(bv, title, f"{title}: {exc}", error=True)
            except Exception as exc:
                adapter.get_logger(bv).log_error(f"{title} failed:\n{traceback.format_exc()}")
                _message(bv, title, f"{title} failed unexpectedly: {exc}", error=True)
            finally:
                _start_pending_tag_check(bv)

        return wrapper

    return decorate


def _guard(predicate: Callable[..., bool]) -> Callable[..., bool]:
    """is_valid callbacks must never raise."""

    @functools.wraps(predicate)
    def wrapper(*args: Any) -> bool:
        try:
            return bool(predicate(*args))
        except Exception:
            return False

    return wrapper


def _load_reported(bv: Any) -> tuple[WorkListStore, adapter.LoadReport]:
    """The stored list and the load report; a list written by a newer Work List is refused.

    The first time in a session that stored items cannot be read, a message box
    says so (the log has the details).
    """
    store, report = adapter.load_store(bv)
    if report.read_only:
        raise adapter.AdapterError(f"the stored work list cannot be used: {report.error}")
    problem = report.problem
    if problem is not None and report.first and _ui_enabled():

        def show() -> None:
            bn.show_message_box(
                f"{TITLE}: Stored List",
                _html(problem),
                bn.MessageBoxButtonSet.OKButtonSet,
                bn.MessageBoxIcon.WarningIcon,
            )

        if _on_ui_thread():
            show()
        else:
            _on_main_thread(show)  # background tasks (Sync Tags, exports) must not open dialogs
    return store, report


def _load(bv: Any) -> WorkListStore:
    return _load_reported(bv)[0]


def _mark_tags_checked(bv: Any) -> None:
    """Every tag of the session's view matches the list (after a full synchronisation)."""
    session = adapter._session_id(bv)
    with _TAGS_CHECKED_GUARD:
        if len(_TAGS_CHECKED) >= _CACHE_LIMIT and session not in _TAGS_CHECKED:
            _TAGS_CHECKED.clear()
        _TAGS_CHECKED.add(session)
        _TAGS_PENDING.discard(session)


def _forget_tag_check(bv: Any) -> None:
    """The tags are no longer kept up to date: the next automatic update checks them all."""
    session = adapter._session_id(bv)
    with _TAGS_CHECKED_GUARD:
        _TAGS_CHECKED.discard(session)
        _TAGS_PENDING.discard(session)


def _first_tag_check(bv: Any) -> bool:
    """True when the automatic tag update must check every address.

    That is the first update in a session and the first after a change made while
    the setting was off.  Only a full synchronisation that succeeded marks it done
    (:func:`_mark_tags_checked`).
    """
    session = adapter._session_id(bv)
    with _TAGS_CHECKED_GUARD:
        return session not in _TAGS_CHECKED


def _save(bv: Any, store: WorkListStore, addresses: Iterable[int | None]) -> None:
    """Store the list and, if enabled, update the tags at the affected addresses.

    The tag changes are not part of the undo history (like the list changes), so
    Undo cannot make them disagree with the list.  When every tag still has to be
    checked (see :func:`_first_tag_check`), that full check is not run here: it is
    started as a background task once the command releases the session lock
    (:func:`_start_pending_tag_check`).
    """
    adapter.save_store(bv, store)
    if not _setting_bool(SETTING_TAG_OPEN_ITEMS, True):
        _forget_tag_check(bv)  # this change is not reflected in the tags
        return
    targets = {addr for addr in addresses if addr is not None}
    if targets:
        adapter.sync_tags(bv, store.items(), targets)
    if _first_tag_check(bv):
        # Repairs tags left over from earlier sessions or from changes made while the setting was off.
        with _TAGS_CHECKED_GUARD:
            if len(_TAGS_PENDING) >= _CACHE_LIMIT:
                _TAGS_PENDING.clear()
            _TAGS_PENDING.add(adapter._session_id(bv))


def _start_pending_tag_check(bv: Any) -> None:
    """Start the full tag check a save asked for (call after releasing the session lock).

    When another operation holds the lock, the check stays pending for the next
    save; it never blocks and never raises.
    """
    session = adapter._session_id(bv)
    with _TAGS_CHECKED_GUARD:
        if session not in _TAGS_PENDING:
            return
        _TAGS_PENDING.discard(session)
    try:
        _start(lambda lock: _SyncTagsTask(bv, lock, automatic=True), bv)
    except _Busy:
        with _TAGS_CHECKED_GUARD:
            _TAGS_PENDING.add(session)
    except Exception:
        adapter.get_logger(bv).log_error(f"could not start the tag check:\n{traceback.format_exc()}")


def _function_lookup(
    bv: Any, items: Sequence[WorkItem], poll: Callable[[], None] | None = None
) -> tuple[dict[int, str], dict[str, int]]:
    """``(function names by start, function start by item id for items without one)``.

    ``poll`` is called now and then during the lookups and may raise to stop them
    (a cancelled background task).
    """
    extra: dict[str, Any] = {} if poll is None else {"poll": poll}
    resolved = adapter.resolve_functions(bv, items, **extra)
    starts = [item.func_addr for item in items] + list(resolved.values())
    return adapter.function_names(bv, starts, **extra), resolved


def _function_namer(bv: Any, items: Sequence[WorkItem]) -> Callable[[WorkItem], str]:
    names, resolved = _function_lookup(bv, items)

    def name_of(item: WorkItem) -> str:
        start = item.func_addr if item.func_addr is not None else resolved.get(item.id)
        return names.get(start, "") if start is not None else ""

    return name_of


def _describe(item: WorkItem, name_of: Callable[[WorkItem], str] | None = None) -> str:
    where = f" @ {item.addr:#x}" if item.addr is not None else ""
    function = name_of(item) if name_of is not None else ""
    if function:
        where += f" in {function}"
    labels = f"  #{' #'.join(item.labels)}" if item.labels else ""
    return f"{item.short_id}  [{item.status.label}, {item.priority.label}] {item.title}{where}{labels}"


def _brief(item: WorkItem, name_of: Callable[[WorkItem], str] | None = None) -> str:
    """Id, title, address and function of an item, for prompts about one item."""
    where = f" at {item.addr:#x}" if item.addr is not None else " (no address)"
    function = name_of(item) if name_of is not None else ""
    if function:
        where += f" in {function}"
    return f'{item.short_id} "{item.title}"{where}'


def _pick(bv: Any, items: list[WorkItem], prompt: str, title: str, *, always_ask: bool = False) -> WorkItem:
    """The only item, or the one the user chooses (``always_ask``: even when there is one)."""
    if not items:
        raise WorkListError("there is no matching work item")
    if len(items) == 1 and not always_ask:
        return items[0]
    ordered = REPORT_ORDER.apply(items)
    name_of = _function_namer(bv, ordered)
    return ordered[_ask_choice(prompt, title, [_describe(item, name_of) for item in ordered])]


def _function_name(func: Any) -> str:
    start = int(func.start)
    return getattr(func, "name", None) or hex(start)


def _items_near(bv: Any, store: WorkListStore, addr: int) -> list[WorkItem]:
    """Items at ``addr``; if there are none, the items of the function containing it.

    IL views report the address of the statement, which can differ from the
    instruction an item was created at.
    """
    exact = store.at_address(addr)
    if exact:
        return exact
    func = adapter.containing_function(bv, addr)
    if func is None:
        return []
    return store.in_function(int(func.start), adapter.function_ranges(func))


def _elsewhere(bv: Any, item: WorkItem, near: int | None) -> str:
    """A sentence saying where ``item`` is when it is not at ``near`` (else empty)."""
    if near is None or item.addr == near:
        return ""
    return f"{_brief(item, _function_namer(bv, [item]))} is not at {near:#x}; it was found in the function containing it."


def _items_of_function(store: WorkListStore, func: Any) -> list[WorkItem]:
    return store.in_function(int(func.start), adapter.function_ranges(func))


# ----------------------------------------------------------------- item form

_TITLE_PROMPT = "Title (required)"
_ADDRESS_PROMPT = "Address (hex or symbol, empty for none)"
_LABELS_PROMPT = "Labels (comma-separated)"


@dataclass
class _Form:
    title: str = ""
    status: Status = Status.TODO
    priority: Priority = Priority.MEDIUM
    owner: str = ""
    labels: str = ""
    notes: str = ""
    address: str | None = None
    """Text of the address field; None when the form has no address field."""

    @classmethod
    def of(cls, item: WorkItem) -> _Form:
        return cls(
            item.title,
            item.status,
            item.priority,
            item.owner,
            ", ".join(item.labels),
            item.notes,
            format_address(item.addr),
        )


def _defaults() -> _Form:
    try:
        priority = Priority.parse(_setting_str(SETTING_DEFAULT_PRIORITY, Priority.MEDIUM.value))
    except WorkListError:
        priority = Priority.MEDIUM
    return _Form(priority=priority, owner=_setting_str(SETTING_DEFAULT_OWNER, "").strip())


def _chosen(options: list[Any], index: Any, default: Any) -> Any:
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(options):
        return options[index]
    return default


def _ask_item(dialog_title: str, defaults: _Form, error: str | None = None) -> _Form:
    statuses, priorities = list(Status), list(Priority)
    fields: list[Any] = []
    if error:
        fields.append(bn.LabelField(f"Please correct this: {error}"))
    title_field = bn.TextLineField(_TITLE_PROMPT, default=defaults.title)
    fields.append(title_field)
    address_field = None
    if defaults.address is not None:
        address_field = bn.TextLineField(_ADDRESS_PROMPT, default=defaults.address)
        fields.append(address_field)
    status_field = bn.ChoiceField(
        "Status", [status.label for status in statuses], default=statuses.index(defaults.status)
    )
    priority_field = bn.ChoiceField(
        "Priority", [priority.label for priority in priorities], default=priorities.index(defaults.priority)
    )
    owner_field = bn.TextLineField("Owner", default=defaults.owner)
    labels_field = bn.TextLineField(_LABELS_PROMPT, default=defaults.labels)
    notes_field = bn.MultilineTextField("Notes", default=defaults.notes)
    fields += [status_field, priority_field, owner_field, labels_field, notes_field]
    if not bn.get_form_input(fields, dialog_title):
        raise _Cancelled()
    return _Form(
        title=_as_text(title_field.result) or "",
        status=_chosen(statuses, status_field.result, defaults.status),
        priority=_chosen(priorities, priority_field.result, defaults.priority),
        owner=_as_text(owner_field.result) or "",
        labels=_as_text(labels_field.result) or "",
        notes=_as_text(notes_field.result) or "",
        address=None if address_field is None else (_as_text(address_field.result) or ""),
    )


def _ask_valid(dialog_title: str, defaults: _Form, check: Callable[[_Form], Any]) -> tuple[_Form, Any]:
    """Show the form until ``check`` accepts the input; the form keeps what was typed."""
    form, error = defaults, None
    while True:
        form = _ask_item(dialog_title, form, error)
        try:
            return form, check(form)
        except ValidationError as exc:
            error = str(exc)


def _form_values(form: _Form) -> dict[str, Any]:
    return {
        "title": form.title,
        "status": form.status,
        "priority": form.priority,
        "owner": form.owner,
        "labels": list(parse_labels(form.labels)),
        "notes": form.notes,
    }


def _check_new(addr: int | None, func_addr: int | None) -> Callable[[_Form], dict[str, Any]]:
    def check(form: _Form) -> dict[str, Any]:
        values = _form_values(form)
        WorkItem(id="check", addr=addr, func_addr=func_addr, **values)  # validates every field
        return values

    return check


# ------------------------------------------------------------------ commands


def _hint_tags(bv: Any) -> None:
    session = adapter._session_id(bv)
    if _setting_bool(SETTING_TAG_OPEN_ITEMS, True) or session in _HINTED:
        return
    if len(_HINTED) >= _CACHE_LIMIT:
        _HINTED.clear()
    _HINTED.add(session)
    adapter.get_logger(bv).log_info(
        "Tip: turn on Settings > Work List > Update Tags Automatically (work_list.tagOpenItems), or run "
        "Work List > Sync Tags, to mark the addresses of open items in the views."
    )


def _add(bv: Any, addr: int | None, func_addr: int | None, dialog_title: str) -> None:
    _load(bv)  # refuse before asking for input if the stored list cannot be changed
    _, values = _ask_valid(dialog_title, _defaults(), _check_new(addr, func_addr))
    with _exclusive(bv):
        store = _load(bv)
        item = store.create(addr=addr, func_addr=func_addr, **values)
        _save(bv, store, [addr])
    where = f" at {addr:#x}" if addr is not None else ""
    adapter.get_logger(bv).log_info(f"added work item {item.short_id}{where}: {item.title}")
    _hint_tags(bv)


@_command("Add Item")
def add_item_here(bv: Any, addr: int) -> None:
    addr, func_addr = adapter.location_of(bv, addr)
    _add(bv, addr, func_addr, f"Work List: Add Item at {addr:#x}")


@_command("Add Item")
def add_item_for_function(bv: Any, func: Any) -> None:
    start = int(func.start)
    _add(bv, start, start, f"Work List: Add Item for {_function_name(func)}")


@_command("Add Item")
def add_general_item(bv: Any) -> None:
    _add(bv, None, None, "Work List: Add General Item")


def _edit(bv: Any, store: WorkListStore, item: WorkItem, near: int | None = None) -> None:
    def check(form: _Form) -> dict[str, Any]:
        changes = _form_values(form)
        addr = adapter.parse_location(bv, form.address or "", item.addr or 0)
        if addr != item.addr:
            changes["addr"] = addr
            changes["func_addr"] = adapter.function_start(bv, addr) if addr is not None else None
        WorkItem(id=item.id, **{**{name: getattr(item, name) for name in ("addr", "func_addr")}, **changes})
        return changes

    dialog_title = f"Work List: Edit Item {item.short_id}"
    if near is not None and item.addr != near:
        dialog_title += f" (found in the function containing {near:#x})"
    _, changes = _ask_valid(dialog_title, _Form.of(item), check)
    updated = store.update(item.id, **changes)
    if updated is not item:
        _save(bv, store, [item.addr, updated.addr])
        adapter.get_logger(bv).log_info(f"updated work item {item.short_id}")


@_command("Edit Item")
def edit_item_here(bv: Any, addr: int) -> None:
    with _exclusive(bv):
        store = _load(bv)
        item = _pick(bv, _items_near(bv, store, addr), "Work item to edit:", "Work List: Edit Item")
        _edit(bv, store, item, addr)


@_command("Edit Item")
def edit_item(bv: Any) -> None:
    with _exclusive(bv):
        store = _load(bv)
        _edit(bv, store, _pick(bv, store.items(), "Work item to edit:", "Work List: Edit Item"))


def edit_item_by_id(bv: Any, item_id: str) -> None:
    """Edit one item (used by the sidebar)."""
    with _exclusive(bv):
        store = _load(bv)
        _edit(bv, store, store.get(item_id))


def _ask_status(item_text: str, current: Status | None) -> Status:
    statuses = list(Status)
    now = f" (now {current.label})" if current is not None else ""
    index = _ask_choice(f"New status for {item_text}{now}:", "Work List: Set Status", [s.label for s in statuses])
    return statuses[index]


def _set_status(
    bv: Any, store: WorkListStore, item: WorkItem, status: Status | None = None, near: int | None = None
) -> None:
    """Change the status of ``item`` (asked for when ``status`` is None).

    The question names the item's title, address and function, and says so when
    the item is not at ``near`` (the address the command was run on).
    """
    if status is None:
        text = _brief(item, _function_namer(bv, [item]))
        if near is not None and item.addr != near:
            text += f", found in the function containing {near:#x}"
        status = _ask_status(text, item.status)
    updated = store.update(item.id, status=status)
    if updated is not item:
        _save(bv, store, [item.addr])
    adapter.get_logger(bv).log_info(f"work item {item.short_id} is now {status.label.lower()}")


@_command("Set Status")
def set_status_here(bv: Any, addr: int) -> None:
    with _exclusive(bv):
        store = _load(bv)
        item = _pick(bv, _items_near(bv, store, addr), "Work item:", "Work List: Set Status")
        _set_status(bv, store, item, near=addr)


@_command("Set Status")
def set_status(bv: Any) -> None:
    with _exclusive(bv):
        store = _load(bv)
        _set_status(bv, store, _pick(bv, store.items(), "Work item:", "Work List: Set Status"))


def set_status_by_id(bv: Any, item_id: str, status: Status) -> None:
    """Change the status of one item (used by the sidebar)."""
    with _exclusive(bv):
        store = _load(bv)
        _set_status(bv, store, store.get(item_id), status)


@_command("Set Status of Items in Function")
def set_status_in_function(bv: Any, func: Any) -> None:
    name = _function_name(func)
    with _exclusive(bv):
        store = _load(bv)
        items = _items_of_function(store, func)
        if not items:
            raise WorkListError(f"there are no work items in {name}")
        status = _ask_status(f"the {_plural(len(items), 'work item')} in {name}", None)
        changing = [item for item in items if item.status is not status]
        if not changing:
            _message(bv, "Set Status", f"Every work item in {name} is already {status.label.lower()}.")
            return
        if len(changing) > 1 and not _confirm(
            "Set Status", f"Set {_plural(len(changing), 'work item')} in {name} to {status.label}?"
        ):
            raise _Cancelled()
        for item in changing:
            store.update(item.id, status=status)
        _save(bv, store, [item.addr for item in changing])
    adapter.get_logger(bv).log_info(f"set {_plural(len(changing), 'work item')} in {name} to {status.label.lower()}")


@_command("Move Item")
def move_item_here(bv: Any, addr: int) -> None:
    addr, func_addr = adapter.location_of(bv, addr)
    with _exclusive(bv):
        store = _load(bv)
        candidates = [item for item in store.items() if item.addr != addr]
        item = _pick(bv, candidates, f"Work item to move to {addr:#x}:", "Work List: Move Item", always_ask=True)
        store.update(item.id, addr=addr, func_addr=func_addr)
        _save(bv, store, [item.addr, addr])
    adapter.get_logger(bv).log_info(f"moved work item {item.short_id} to {addr:#x}")


def _delete(bv: Any, store: WorkListStore, item: WorkItem, near: int | None = None) -> None:
    text = f'Delete work item {item.short_id} "{item.title}"?\nThis cannot be undone.'
    elsewhere = _elsewhere(bv, item, near)
    if elsewhere:
        text = f"{elsewhere}\n{text}"
    if not _confirm("Delete Item", text):
        raise _Cancelled()
    store.delete(item.id)
    _save(bv, store, [item.addr])
    adapter.get_logger(bv).log_info(f"deleted work item {item.short_id}")


@_command("Delete Item")
def delete_item_here(bv: Any, addr: int) -> None:
    with _exclusive(bv):
        store = _load(bv)
        item = _pick(bv, _items_near(bv, store, addr), "Work item to delete:", "Work List: Delete Item")
        _delete(bv, store, item, addr)


@_command("Delete Item")
def delete_item(bv: Any) -> None:
    with _exclusive(bv):
        store = _load(bv)
        _delete(bv, store, _pick(bv, store.items(), "Work item to delete:", "Work List: Delete Item"))


def delete_item_by_id(bv: Any, item_id: str) -> None:
    """Delete one item after confirmation (used by the sidebar)."""
    with _exclusive(bv):
        store = _load(bv)
        _delete(bv, store, store.get(item_id))


@_command("Remove Done Items")
def remove_done_items(bv: Any) -> None:
    """Ask on the UI thread; the backup, the deletion and the save run in a background task.

    The session lock is held from the question until the task finishes, so the list
    the user confirmed is the list that is changed.
    """
    lock = _acquire(bv)
    handed_over = False
    try:
        store = _load(bv)
        closed = [item for item in store.items() if not item.is_open]
        if not closed:
            _message(bv, "Remove Done Items", "There are no done or won't-fix work items.")
            return
        noun = _plural(len(closed), "done or won't-fix work item")
        if not _confirm(
            "Remove Done Items",
            f"Remove {noun}?\nA copy of the current list is kept as a backup (Restore Backup... brings it back).",
        ):
            raise _Cancelled()
        handed_over = True
        _hand_over(lock, lambda held: _RemoveDoneTask(bv, held, store, closed))
    finally:
        if not handed_over:
            lock.release()


@_command("Refresh Function Links")
def refresh_function_links(bv: Any) -> None:
    _start(lambda lock: _RefreshLinksTask(bv, lock), bv)


# --------------------------------------------------------------- navigation


def _go(bv: Any, item: WorkItem, title: str) -> None:
    assert item.addr is not None
    if not adapter.navigate(bv, item.addr):
        _message(bv, title, f"Work item {item.short_id} is at {item.addr:#x}.")


@_command("Go to Item")
def go_to_item(bv: Any) -> None:
    located = [item for item in _load(bv).items() if item.addr is not None]
    if not located:
        raise WorkListError("no work item has an address")
    _go(bv, _pick(bv, located, "Work item to go to:", "Work List: Go to Item"), "Go to Item")


def _step(bv: Any, addr: int, forward: bool, title: str) -> None:
    located = sorted({item.addr for item in _load(bv).filter(_OPEN) if item.addr is not None})
    if not located:
        raise WorkListError("no open work item has an address")
    ahead = [value for value in located if (value > addr if forward else value < addr)]
    wrapped = not ahead
    target = (ahead[0] if forward else ahead[-1]) if ahead else (located[0] if forward else located[-1])
    if wrapped:
        adapter.get_logger(bv).log_info(f"{title}: wrapped around to {target:#x}")
    if not adapter.navigate(bv, target):
        _message(bv, title, f"The {'next' if forward else 'previous'} open work item is at {target:#x}.")


@_command("Next Open Item")
def next_open_item(bv: Any, addr: int) -> None:
    _step(bv, addr, True, "Next Open Item")


@_command("Previous Open Item")
def previous_open_item(bv: Any, addr: int) -> None:
    _step(bv, addr, False, "Previous Open Item")


# ------------------------------------------------------------------- reports


def _show_markdown(bv: Any, title: str, markdown: str, text: str) -> None:
    show = getattr(bv, "show_markdown_report", None)
    if callable(show):
        show(title, markdown, text)
    else:
        bn.show_markdown_report(title, markdown, text)


def _report(
    bv: Any,
    heading: str,
    items: list[WorkItem],
    *,
    empty: str = "No work items.",
    report: adapter.LoadReport | None = None,
) -> None:
    shown = items[:REPORT_ROW_LIMIT]
    names, resolved = _function_lookup(bv, shown)
    places = adapter.address_names(bv, shown, names, resolved)
    warnings = [report.problem] if report is not None and report.problem else []
    title = f"{heading}: {adapter.module_name(bv)}"
    markdown = to_markdown(
        items,
        title=title,
        function_names=names,
        link_addresses=True,
        empty_message=empty,
        max_rows=REPORT_ROW_LIMIT,
        address_names=places,
        resolved_functions=resolved,
        warnings=warnings,
        max_note_chars=REPORT_NOTE_LIMIT,
        max_detail_chars=REPORT_DETAIL_BUDGET,
    )
    text = to_text(
        items,
        title=title,
        function_names=names,
        empty_message=empty,
        max_rows=REPORT_ROW_LIMIT,
        resolved_functions=resolved,
        warnings=warnings,
    )
    _show_markdown(bv, title, markdown, text)


_EMPTY_LIST = "No work items yet. Right-click an address and choose Work List > Add Item Here..., or use Add General Item...."


@_command("Show Work List")
def show_work_list(bv: Any) -> None:
    store, report = _load_reported(bv)
    _report(bv, TITLE, REPORT_ORDER.apply(store.items()), empty=_EMPTY_LIST, report=report)


@_command("Show Open Items")
def show_open_items(bv: Any) -> None:
    store, report = _load_reported(bv)
    closed = len(store) - len(store.filter(_OPEN))
    empty = "No open work items." + (f" ({_plural(closed, 'item')} done or won't fix.)" if closed else "")
    _report(bv, "Open Work Items", REPORT_ORDER.apply(store.filter(_OPEN)), empty=empty, report=report)


@_command("Show My Items")
def show_my_items(bv: Any) -> None:
    owner = _setting_str(SETTING_DEFAULT_OWNER, "").strip()
    if not owner:
        _message(
            bv,
            "Show My Items",
            "Show My Items lists the items of the owner set in Settings > Work List > Default Owner "
            "(work_list.defaultOwner). Set your name there first.",
        )
        return
    store, report = _load_reported(bv)
    mine = REPORT_ORDER.apply(store.filter(owner=owner))
    _report(bv, f"Work Items of {owner}", mine, empty=f"No work items are assigned to {owner}.", report=report)


@_command("Show Items in Function")
def show_function_items(bv: Any, func: Any) -> None:
    name = _function_name(func)
    store, report = _load_reported(bv)
    items = REPORT_ORDER.apply(_items_of_function(store, func))
    _report(bv, f"Work Items in {name}", items, empty=f"No work items in {name}.", report=report)


@_command("Show Items in Selection")
def show_selection_items(bv: Any, addr: int, length: int) -> None:
    end = int(addr) + max(int(length), 1)
    store, report = _load_reported(bv)
    items = REPORT_ORDER.apply(store.in_range(int(addr), end))
    empty = f"No work items between {addr:#x} and {end:#x}."
    _report(bv, f"Work Items in {addr:#x}-{end:#x}", items, empty=empty, report=report)


def _without_names(criteria: Filter) -> Filter:
    """``criteria`` without the ones that need function names (``function``, ``search_text``).

    A copy, so the criteria already normalised are not normalised again.
    """
    cheap = copy.copy(criteria)
    object.__setattr__(cheap, "function", None)
    object.__setattr__(cheap, "search_text", None)
    return cheap


def _matching(bv: Any, store: WorkListStore, criteria: Filter) -> list[WorkItem]:
    """The items of ``store`` meeting ``criteria``, in stored order.

    Function names are looked up only when a criterion needs them (``fn:`` or words),
    and then only for the items the other criteria let through.
    """
    if criteria.function is None and criteria.search_text is None:
        return store.filter(criteria)  # no function names needed
    candidates = store.filter(_without_names(criteria))
    return criteria.apply(candidates, _function_namer(bv, candidates))


def _run_query(bv: Any, query: str) -> None:
    try:
        criteria = parse_query(query)
    except ValidationError as exc:
        raise WorkListError(f"{exc} (see README: Search syntax)") from None
    store, report = _load_reported(bv)
    found = _matching(bv, store, criteria)
    _report(
        bv,
        f"Work Items Matching '{query}'",
        REPORT_ORDER.apply(found),
        empty=f'No work items match "{query}".',
        report=report,
    )


@_command("Search")
def search_items(bv: Any) -> None:
    text = _ask_text(
        "Words to search for (all must match). Fields: status:open priority:high+ label:x owner:name fn:name",
        "Work List: Search",
    ).strip()
    if not text:
        raise _Cancelled()
    _run_query(bv, text)


_FILTER_STATUSES = (
    ("Any", ""),
    ("Open (to do or in progress)", "open"),
    ("To do", "todo"),
    ("In progress", "in_progress"),
    ("Done", "done"),
    ("Won't fix", "wontfix"),
    ("Closed (done or won't fix)", "closed"),
)
_FILTER_PRIORITIES = (
    ("Any", ""),
    ("Critical", "critical"),
    ("High or above", "high+"),
    ("High", "high"),
    ("Medium or above", "medium+"),
    ("Medium", "medium"),
    ("Low", "low"),
)


@_command("Filter")
def filter_items(bv: Any) -> None:
    status_field = bn.ChoiceField("Status", [label for label, _ in _FILTER_STATUSES], default=1)
    priority_field = bn.ChoiceField("Priority", [label for label, _ in _FILTER_PRIORITIES], default=0)
    owner_field = bn.TextLineField("Owner (empty: anyone, -: unassigned)", default="")
    labels_field = bn.TextLineField("Labels (comma-separated, all must match)", default="")
    function_field = bn.TextLineField("Function name contains", default="")
    words_field = bn.TextLineField("Words", default="")
    fields = [status_field, priority_field, owner_field, labels_field, function_field, words_field]
    if not bn.get_form_input(fields, "Work List: Filter"):
        raise _Cancelled()
    owner = (_as_text(owner_field.result) or "").strip()
    try:
        query = build_query(
            status=_chosen([value for _, value in _FILTER_STATUSES], status_field.result, ""),
            priority=_chosen([value for _, value in _FILTER_PRIORITIES], priority_field.result, ""),
            owner=None if not owner else ("" if owner == "-" else owner),
            labels=list(parse_labels(_as_text(labels_field.result) or "")),
            function=_as_text(function_field.result) or "",
            words=_as_text(words_field.result) or "",
        )
    except ValidationError as exc:
        raise WorkListError(str(exc)) from None
    if not query:
        show_work_list(bv)
        return
    _run_query(bv, query)


@_command("Show Items with Label")
def show_label_items(bv: Any) -> None:
    labels: dict[str, str] = {}
    for item in _load(bv).items():
        for label in item.labels:
            labels.setdefault(label.casefold(), label)
    if not labels:
        raise WorkListError("no work item has a label")
    ordered = sorted(labels.values(), key=lambda label: (label.casefold(), label))
    label = ordered[_ask_choice("Label:", "Work List: Show Items with Label", ordered)]
    _run_query(bv, build_query(labels=[label]))


# ---------------------------------------------------------- background tasks


class _LockedTask(bn.BackgroundTaskThread):
    """Background task that owns the session lock until it finishes."""

    TITLE = TITLE

    def __init__(self, bv: Any, lock: threading.Lock, text: str, can_cancel: bool) -> None:
        super().__init__(initial_progress_text=text, can_cancel=can_cancel)
        self.bv = bv
        self.initial_text = text
        self.error: str | None = None
        self._lock = lock
        self._released = False
        self._release_guard = threading.Lock()

    def release_lock(self) -> None:
        with self._release_guard:
            if self._released:
                return
            self._released = True
        self._lock.release()

    def run(self) -> None:
        try:
            self.work()
        except adapter.SyncCancelled:
            adapter.get_logger(self.bv).log_info(f"{self.TITLE} cancelled")
        except (WorkListError, OSError) as exc:
            self.error = str(exc)
            self.notify(f"{self.TITLE}: {exc}", error=True)
        except Exception as exc:
            self.error = str(exc)
            adapter.get_logger(self.bv).log_error(f"{self.TITLE} failed:\n{traceback.format_exc()}")
            self.notify(f"{self.TITLE} failed unexpectedly: {exc}", error=True)
        finally:
            self.release_lock()
            _start_pending_tag_check(self.bv)

    def work(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def notify(self, text: str, *, error: bool = False, warning: bool = False) -> None:
        _on_main_thread(lambda: _message(self.bv, self.TITLE, text, error=error, warning=warning))

    def show(self, text: str) -> None:
        """Show what the task is doing."""
        self.progress = f"{self.initial_text} ({text})"

    def phase(self, text: str) -> None:
        """Show what the task is doing, then stop if the user cancelled it."""
        self.show(text)
        self.check_cancelled()

    def check_cancelled(self) -> None:
        """Stop (nothing more is changed) when the user cancelled the task."""
        if self.can_cancel and self.cancelled:
            raise adapter.SyncCancelled(f"{self.TITLE} cancelled")


def _hand_over(lock: threading.Lock, task_factory: Callable[[threading.Lock], _LockedTask]) -> None:
    """Start a task that takes over the held session ``lock`` (released here if it cannot start).

    A task that was created but cannot start is also finished, so it does not stay
    in Binary Ninja's list of running tasks.
    """
    task: _LockedTask | None = None
    try:
        task = task_factory(lock)
        task.start()
    except BaseException:
        if task is None:
            lock.release()
        else:
            task.release_lock()
            with contextlib.suppress(Exception):
                task.finish()
        raise


def _start(task_factory: Callable[[threading.Lock], _LockedTask], bv: Any) -> None:
    """Start a task that owns the session lock until it finishes (raises _Busy if it is held)."""
    _hand_over(_acquire(bv), task_factory)


class _SyncTagsTask(_LockedTask):
    """Make every tag match the list: the Sync Tags command, or the automatic full check.

    The automatic check (started after the first save of a session) reports only
    errors; the command also shows what it changed.
    """

    TITLE = "Sync Tags"

    def __init__(self, bv: Any, lock: threading.Lock, automatic: bool = False) -> None:
        text = "Work List: checking every tag" if automatic else "Work List: updating tags"
        super().__init__(bv, lock, text, True)
        self.automatic = automatic

    def work(self) -> None:
        store = _load(self.bv)
        summary = adapter.sync_tags(
            self.bv,
            store.items(),
            is_cancelled=lambda: bool(self.cancelled),
            progress=self._progress,
        )
        _mark_tags_checked(self.bv)
        text = f"Added {_plural(summary.added, 'tag')} and removed {_plural(summary.removed, 'tag')}"
        text += f"; {_plural(summary.unchanged, 'address', 'addresses')} already up to date."
        if summary.skipped:
            text += (
                f" {_plural(summary.skipped, 'address', 'addresses')} skipped because "
                "they are not valid in this view."
            )
        if self.automatic:
            adapter.get_logger(self.bv).log_info(f"checked every Work List tag: {text}")
        else:
            self.notify(text)

    def _progress(self, done: int, total: int) -> None:
        self.progress = f"{self.initial_text} ({done * 100 // max(total, 1)}%)"


@_command("Sync Tags")
def sync_tags_command(bv: Any) -> None:
    _start(lambda lock: _SyncTagsTask(bv, lock), bv)


@dataclass(frozen=True)
class _ExportFormat:
    name: str
    label: str
    extension: str
    filter: str
    mergeable: bool
    """Files in this format can be merged back, so the exported list is remembered."""


_FORMATS: tuple[_ExportFormat, ...] = (
    _ExportFormat("csv", "CSV", ".csv", "CSV files (*.csv)", True),
    _ExportFormat("json", "JSON", ".json", "JSON files (*.json)", True),
    _ExportFormat("markdown", "Markdown", ".md", "Markdown files (*.md)", False),
)


class _ExportTask(_LockedTask):
    """Write the list to a file (cancellable until the file is written)."""

    def __init__(self, bv: Any, lock: threading.Lock, fmt: _ExportFormat, path: str) -> None:
        super().__init__(bv, lock, f"Work List: exporting {fmt.label}", True)
        self.TITLE = f"Export {fmt.label}"
        self.fmt = fmt
        self.path = path

    def work(self) -> None:
        self.show("loading")
        items = _load(self.bv).items()
        self.check_cancelled()
        if self.fmt.name == "csv":
            self.show("encoding")
            text = to_csv(items, formula_guard=_setting_bool(SETTING_CSV_FORMULA_GUARD, True))
        elif self.fmt.name == "json":
            self.show("encoding")
            revision, base_revision = adapter.export_revisions(self.bv, items)
            text = to_json(
                items, image_base=adapter.view_base(self.bv), revision=revision, base_revision=base_revision
            )
        else:
            ordered = REPORT_ORDER.apply(items)
            self.show("looking up functions")
            # The lookups and the encoding poll for a cancellation: up to MAX_ITEMS items.
            names, resolved = _function_lookup(self.bv, ordered, poll=self.check_cancelled)
            places = adapter.address_names(self.bv, ordered, names, resolved, poll=self.check_cancelled)
            self.check_cancelled()
            self.show("encoding")
            text = to_markdown(
                ordered,
                title=f"{TITLE}: {adapter.module_name(self.bv)}",
                function_names=names,
                resolved_functions=resolved,
                address_names=places,
                poll=self.check_cancelled,
            )
        self.phase("writing")  # the last moment to cancel: nothing is written before it
        adapter.write_text_file(self.path, text, bom=self.fmt.name == "csv")
        done = f"Exported {_plural(len(items), 'work item')} to {self.path}."
        if self.fmt.mergeable:
            try:
                adapter.record_export(self.bv, items)
            except CapacityError:
                self.notify(
                    f"{done} The list is too large to be remembered as a merge base, so merging this file "
                    "later will not treat missing items as deleted.",
                    warning=True,
                )
                return
        self.notify(done)


class _ImportTask(_LockedTask):
    """Add the items of a file that are not in the list yet."""

    TITLE = "Import Items"

    def __init__(self, bv: Any, lock: threading.Lock, path: str) -> None:
        super().__init__(bv, lock, "Work List: importing items", True)
        self.path = path

    def work(self) -> None:
        bv = self.bv
        name = os.path.basename(self.path)
        self.phase("reading the file")
        result = _read_file(self.path)
        _log_warnings(bv, name, result.warnings)
        incoming, moved_from = adapter.relocate_incoming(bv, result)
        store = _load(bv)
        incoming, shifted_from = _from_recorded_base(bv, incoming, result)
        self.phase("looking up functions")
        # A file without a func_addr column: the items get the function containing their address.
        incoming = follow_functions(incoming, result.columns, (), lambda addr: adapter.function_start(bv, addr))
        self.phase("saving")  # the last moment to cancel: nothing is changed before it
        summary = store.add_new(incoming)
        if summary.added:
            _save(bv, store, [store.get(item_id).addr for item_id in summary.added])
        lines = [f"Added {_plural(len(summary.added), 'work item')} from {name}."]
        if summary.unchanged:
            lines.append(f"{_plural(len(summary.unchanged), 'item')} already in the list.")
        if summary.conflicting:
            lines.append(
                f"{_plural(len(summary.conflicting), 'item')} skipped because the list has an item with the "
                "same id and different content (Merge Changes... combines them)."
            )
        if result.skipped:
            lines.append(f"{_plural(result.skipped, 'entry', 'entries')} could not be read (see the log).")
        lines += _file_notes(bv, result, moved_from)
        if shifted_from is not None:
            lines.append(_shift_note(shifted_from, adapter.view_base(bv)))
        self.notify("\n".join(lines))


class _RefreshLinksTask(_LockedTask):
    """Recompute the function of every item from its address."""

    TITLE = "Refresh Function Links"

    def __init__(self, bv: Any, lock: threading.Lock) -> None:
        super().__init__(bv, lock, "Work List: refreshing function links", True)

    def work(self) -> None:
        store = _load(self.bv)
        items = store.items()
        changed = []
        shown = -1
        for index, item in enumerate(items):
            percent = index * 100 // len(items)
            if percent != shown:
                shown = percent
                self.phase(f"{percent}%")
            if item.addr is None:
                continue
            start = adapter.function_start(self.bv, item.addr)
            if start != item.func_addr:
                store.update(item.id, func_addr=start)
                changed.append(item)
        self.check_cancelled()  # nothing is changed before this point
        if changed:
            _save(self.bv, store, [item.addr for item in changed])
            self.notify(f"Updated the function of {_plural(len(changed), 'work item')}.")
        else:
            self.notify("Every work item already has the right function.")


class _RemoveDoneTask(_LockedTask):
    """Back up the list, then delete its done and won't-fix items (confirmed by the user)."""

    TITLE = "Remove Done Items"

    def __init__(self, bv: Any, lock: threading.Lock, store: WorkListStore, closed: list[WorkItem]) -> None:
        super().__init__(bv, lock, "Work List: removing done items", True)
        self.store = store
        self.closed = closed

    def work(self) -> None:
        self.phase("backing up the list")  # the last moment to cancel: nothing is changed before it
        adapter.backup_current(self.bv, "before Remove Done Items")
        self.show("saving")
        for item in self.closed:
            self.store.delete(item.id)
        _save(self.bv, self.store, [item.addr for item in self.closed])
        self.notify(f"Removed {_plural(len(self.closed), 'work item')}.")


def _export_command(fmt: _ExportFormat) -> Callable[[Any], None]:
    @_command(f"Export {fmt.label}")
    def export(bv: Any) -> None:
        stem = os.path.splitext(adapter.module_name(bv))[0] or "binary"
        path = _ask_save(f"Export the work list as {fmt.label}", fmt.filter, f"{stem}-work-list{fmt.extension}")
        _start(lambda lock: _ExportTask(bv, lock, fmt, path), bv)

    export.__name__ = f"export_{fmt.name}"
    return export


EXPORT_COMMANDS = {fmt.name: _export_command(fmt) for fmt in _FORMATS}

# ------------------------------------------------------ import, merge, backup

_IMPORT_FILTER = "Work List files (*.json *.csv);;All Files (*)"


def _read_file(path: str, **kwargs: Any) -> LoadResult:
    return adapter.read_items_file(path, formula_guard=_setting_bool(SETTING_CSV_FORMULA_GUARD, True), **kwargs)


def _log_warnings(bv: Any, name: str, warnings: list[str]) -> None:
    logger = adapter.get_logger(bv)
    for warning in warnings:
        logger.log_warn(f"{name}: {warning}")


def _file_notes(bv: Any, result: LoadResult, moved_from: int | None) -> list[str]:
    notes = []
    if result.encoding is not None:
        notes.append(f"The file is not UTF-8; it was read as {result.encoding}. Check its non-ASCII text.")
    if moved_from is not None:
        base = adapter.view_base(bv)
        notes.append(f"The file's addresses were moved from image base {moved_from:#x} to {base:#x}.")
    return notes


def _shift_note(shifted_from: int, here: int | None) -> str:
    target = f"{here:#x}" if here is not None else "the current image base"
    return (
        f"The file has no image base; its addresses were moved from {shifted_from:#x} (the image base "
        f"when the list it comes from was recorded) to {target}."
    )


def _from_recorded_base(bv: Any, incoming: list[WorkItem], result: LoadResult) -> tuple[list[WorkItem], int | None]:
    """Items of a file without an image base (CSV) moved to the current base.

    When the file descends from a list this database recorded (exported or merged) at
    another image base, its addresses are those of that base.  Returns the items and
    the base they were moved from (None: not moved).
    """
    if result.image_base is not None:
        return incoming, None
    choice = choose_base(
        adapter.merge_candidates(bv),
        incoming,
        revision=result.revision,
        base_revision=result.base_revision,
        image_base=adapter.view_base(bv),
        columns=result.columns,
        file_has_base=False,
    )
    if not choice.shift or choice.snapshot is None:
        return incoming, None
    return relocate(incoming, choice.shift), choice.snapshot.image_base


@_command("Import Items")
def import_items(bv: Any) -> None:
    path = _ask_open("Import work items from a Work List JSON or CSV file", _IMPORT_FILTER)
    _start(lambda lock: _ImportTask(bv, lock, path), bv)  # reads, matches and saves in the background


def _merge_summary(merge: MergeResult, prefer: Side, resolutions: dict[str, Any]) -> str:
    text = (
        f"{_plural(len(merge.added), 'item')} added, {_plural(len(merge.changed), 'item')} changed and "
        f"{_plural(len(merge.removed), 'item')} removed."
    )
    if merge.conflicts:
        if resolutions:
            mixed = sum(1 for conflict in merge.conflicts if _is_mixed(conflict))
            mine = sum(1 for conflict in merge.conflicts if conflict.resolution is Side.LOCAL and not _is_mixed(conflict))
            theirs = len(merge.conflicts) - mine - mixed
            parts = [f"{mine} yours", f"{theirs} from the file"] + ([f"{mixed} field by field"] if mixed else [])
            text += f" {_plural(len(merge.conflicts), 'conflict')} resolved as you chose ({', '.join(parts)})."
        else:
            side = "your version" if prefer is Side.LOCAL else "the version in the file"
            text += f" {_plural(len(merge.conflicts), 'conflict')} resolved in favour of {side}."
    return text


def _saved(snapshot_saved: str) -> str:
    return snapshot_saved.replace("T", " ").replace("Z", " UTC") if snapshot_saved else "an earlier session"


def _base_note(choice: BaseChoice) -> str:
    snapshot = choice.snapshot
    if snapshot is None:
        return (
            "No earlier export or merge matches the file, so nothing is deleted: items missing from the file "
            "are kept, and items that differ on both sides are conflicts."
        )
    what = "the list exported" if snapshot.origin == "export" else "the file merged"
    when = _saved(snapshot.saved)
    if choice.reason is MatchReason.REVISION:
        return f"The file comes from {what} on {when}; changes are counted from that list."
    if choice.reason is MatchReason.BASE_REVISION:
        return (
            f"The file was exported by a copy that had merged {what} on {when}; changes are counted from that list."
        )
    return (
        f"The file does not say which list it came from; changes are counted from the closest recorded list "
        f"({what} on {when})."
    )


def _is_mixed(conflict: Any) -> bool:
    return len({side for _, side in conflict.field_resolutions}) > 1


def _field_choices(conflict: Any) -> list[tuple[str, ...]]:
    """The fields of a conflict that are chosen together (address and function are one)."""
    groups: list[tuple[str, ...]] = []
    for name in conflict.fields:
        if name in ("addr", "func_addr"):
            if ("addr", "func_addr") not in groups:
                groups.append(("addr", "func_addr"))
        else:
            groups.append((name,))
    return groups


def _resolve_fields(conflict: Any, title: str) -> dict[str, Side]:
    chosen: dict[str, Side] = {}
    for group in _field_choices(conflict):
        label = " and ".join(group)
        mine = "; ".join(field_text(conflict.local, name) for name in group)
        theirs = "; ".join(field_text(conflict.remote, name) for name in group)
        answer = _ask_choice(
            f'{conflict.item_id[:8]} "{title}": which {label}?',
            "Work List: Resolve Conflict",
            [f"Mine: {mine}", f"Theirs: {theirs}"],
        )
        for name in group:
            chosen[name] = Side.LOCAL if answer == 0 else Side.REMOTE
    return chosen


_BY_FIELD = object()


def _resolve_each(merge: MergeResult) -> dict[str, Any]:
    """Ask for every conflict which side wins (or which side per field).

    From the first conflict on, the choice can also be applied to all the
    remaining conflicts, so a long list does not need one answer per conflict.
    """
    resolutions: dict[str, Any] = {}
    conflicts = merge.conflicts
    total = len(conflicts)
    for number, conflict in enumerate(conflicts, start=1):
        shown = conflict.local or conflict.remote
        title = shown.title if shown is not None else ""
        options: list[tuple[str, Any, bool]] = [
            ("Keep my version", Side.LOCAL, False),
            ("Take the version in the file", Side.REMOTE, False),
        ]
        both = conflict.local is not None and conflict.remote is not None
        if both and len(_field_choices(conflict)) > 1:
            options.append(("Choose field by field", _BY_FIELD, False))
        remaining = total - number
        if remaining:
            rest = _plural(remaining, "remaining conflict")
            options.append((f"Keep my version for this and the {rest}", Side.LOCAL, True))
            options.append((f"Take the version in the file for this and the {rest}", Side.REMOTE, True))
        _, side, for_all = options[
            _ask_choice(
                f'Conflict {number} of {total}: {conflict.item_id[:8]} "{title}" was {describe_conflict(conflict)}.',
                "Work List: Resolve Conflict",
                [label for label, _, _ in options],
            )
        ]
        if side is _BY_FIELD:
            resolutions[conflict.item_id] = _resolve_fields(conflict, title)
        elif for_all:
            for later in conflicts[number - 1 :]:
                resolutions[later.item_id] = side
            break
        else:
            resolutions[conflict.item_id] = side
    return resolutions


_REMOVED_SHOWN = 10


def _removed_lines(merge: MergeResult, local: list[WorkItem]) -> list[str]:
    if not merge.removed:
        return []
    titles = {item.id: item.title for item in local}
    lines = ["", "Removed:"]
    lines += [f"- {item_id[:8]} {titles.get(item_id, '')}" for item_id in merge.removed[:_REMOVED_SHOWN]]
    if len(merge.removed) > _REMOVED_SHOWN:
        lines.append(f"... and {len(merge.removed) - _REMOVED_SHOWN} more (see the preview report)")
    return lines


@_command("Merge Changes")
def merge_changes(bv: Any) -> None:
    path = _ask_open("Merge changes from a Work List JSON or CSV file", _IMPORT_FILTER)
    name = os.path.basename(path)
    result = _read_file(path, id_factory=None)
    _log_warnings(bv, name, result.warnings)
    if result.skipped:
        hint = ""
        if any("the id is empty" in warning for warning in result.warnings):
            hint = " Rows without an id cannot be matched with the list."
        raise WorkListError(
            f"{name}: {_plural(result.skipped, 'entry', 'entries')} could not be read (see the log), and a merge "
            f"would treat them as deleted.{hint} Fix the file, or use Import Items... to add its readable items."
        )
    incoming, moved_from = adapter.relocate_incoming(bv, result)
    with _exclusive(bv):
        store = _load(bv)
        local = store.items()
        here = adapter.view_base(bv)
        choice = choose_base(
            adapter.merge_candidates(bv),
            incoming,
            revision=result.revision,
            base_revision=result.base_revision,
            image_base=here,
            columns=result.columns,
            file_has_base=result.image_base is not None,
        )
        shifted_from = None
        if choice.shift and choice.snapshot is not None:
            # A file without an image base (CSV) has the addresses of the base it was exported at.
            incoming = relocate(incoming, choice.shift)
            shifted_from = choice.snapshot.image_base
        base = choice.items
        remote = complete_partial(incoming, result.columns, base, local)
        references = {item.id: item for item in local}
        references.update((item.id, item) for item in base)
        remote = follow_functions(
            remote, result.columns, references.values(), lambda addr: adapter.function_start(bv, addr)
        )
        merge = three_way_merge(base, local, remote)
        prefer, resolutions = Side.LOCAL, {}
        if merge.conflicts:
            report = conflicts_to_markdown(
                merge.conflicts,
                title=f"Merge conflicts with {name}",
                max_rows=REPORT_ROW_LIMIT,
                max_note_chars=REPORT_NOTE_LIMIT,
                max_detail_chars=REPORT_DETAIL_BUDGET,
            )
            _show_markdown(bv, "Work List: Merge Conflicts", report, report)
            answer = _ask_choice(
                f"{_plural(len(merge.conflicts), 'conflict')} with {name} (listed in the Merge Conflicts report). "
                "Which version should win?",
                "Work List: Merge Changes",
                [
                    "Keep my version for every conflict",
                    "Take the version in the file for every conflict",
                    "Decide for each conflict",
                    "Cancel (to read the conflict report first)",
                ],
            )
            if answer == 3:
                raise _Cancelled()
            if answer == 1:
                prefer = Side.REMOTE
            elif answer == 2:
                resolutions = _resolve_each(merge)
            merge = three_way_merge(base, local, remote, prefer=prefer, resolutions=resolutions)
        notes = [_base_note(choice)]
        missing = [column for column in FIELD_NAMES if result.columns is not None and column not in result.columns]
        if missing:
            noun = "column" if len(missing) == 1 else "columns"
            notes.append(f"The file has no {', '.join(missing)} {noun}; those fields keep their current values.")
        notes += _file_notes(bv, result, moved_from)
        if shifted_from is not None:
            notes.append(_shift_note(shifted_from, here))
        shift = common_shift(base, remote) if result.image_base is None else None
        if shift is not None:
            notes.append(
                f"Every located item in the file is {shift:+#x} away from its address in the base list. The file "
                "may come from a copy loaded at another image base (CSV files carry no image base; use JSON "
                "between such copies). Check the addresses in the Merge Preview before applying."
            )
        if not (merge.added or merge.changed or merge.removed):
            adapter.record_merge(bv, remote)
            _message(bv, "Merge Changes", f"Nothing to merge: the list already contains the changes in {name}.")
            return
        preview = merge_preview_markdown(
            merge, local, title=f"Merge preview: {name}", notes=notes, link_addresses=True, max_rows=REPORT_ROW_LIMIT
        )
        _show_markdown(bv, "Work List: Merge Preview", preview, preview)
        text = [f"Merging {name}: {_merge_summary(merge, prefer, resolutions)}", *_removed_lines(merge, local)]
        text += ["", *notes, "", "The Merge Preview report lists the changes; choose No to read it first."]
        text += ["The current list is kept as a backup (Restore Backup... brings it back).", "", "Apply these changes?"]
        if not _confirm("Merge Changes", "\n".join(text)):
            raise _Cancelled()
        before = {item.id: item.addr for item in local}
        touched = set(merge.added) | set(merge.changed) | set(merge.removed)
        addresses = {before.get(item_id) for item_id in touched}
        addresses |= {item.addr for item in merge.merged if item.id in touched}
        adapter.backup_current(bv, f"before merging {name}")
        store.replace_all(merge.merged)
        _save(bv, store, addresses)
        adapter.record_merge(bv, remote)
    _message(bv, "Merge Changes", f"Merged {name}: {_merge_summary(merge, prefer, resolutions)}")


@_command("Restore Backup")
def restore_backup(bv: Any) -> None:
    backups = adapter.describe_backups(bv)
    if not backups:
        _message(bv, "Restore Backup", "There is no backup of the work list in this database.")
        return
    labels, results = [], []
    for number, (_, raw, info) in enumerate(backups, start=1):
        details = ["newest"] if number == 1 else []
        if info is not None and info.saved:
            details.append(_saved(info.saved))
        if info is not None and info.origin:
            details.append(info.origin)
        name = f"Backup {number}" + (f" ({', '.join(details)})" if details else "")
        try:
            decoded = adapter.read_stored(bv, raw)
        except ParseError as exc:
            labels.append(f"{name}: cannot be read ({exc})")
            results.append(None)
            continue
        unreadable = f", {decoded.skipped} unreadable" if decoded.skipped else ""
        first = f": {decoded.items[0].title}, ..." if decoded.items else ""
        labels.append(f"{name}: {_plural(len(decoded.items), 'item')}{unreadable}{first}")
        results.append(decoded)
    chosen = results[_ask_choice("Backup to restore:", "Work List: Restore Backup", labels)]
    if chosen is None:
        raise WorkListError("this backup cannot be read")
    action = _ask_choice(
        f"Restore the backup ({_plural(len(chosen.items), 'item')}):",
        "Work List: Restore Backup",
        ["Add the backup's items that are missing from the list", "Replace the whole list with the backup"],
    )
    with _exclusive(bv):
        store = _load(bv)
        if action == 0:
            summary = store.add_new(chosen.items)
            if summary.added:
                _save(bv, store, [store.get(item_id).addr for item_id in summary.added])
            text = f"Added {_plural(len(summary.added), 'work item')} from the backup."
            if summary.conflicting:
                text += f" {_plural(len(summary.conflicting), 'item')} differ from the list and were left as they are."
        else:
            if not _confirm(
                "Restore Backup",
                f"Replace the list ({_plural(len(store), 'item')}) with the backup "
                f"({_plural(len(chosen.items), 'item')})?\nThe current list is backed up first.",
            ):
                raise _Cancelled()
            before = [item.addr for item in store.items()]
            adapter.backup_current(bv, "before restoring a backup")
            store.replace_all(chosen.items)
            _save(bv, store, before + [item.addr for item in chosen.items])
            text = f"The list was replaced by the backup ({_plural(len(chosen.items), 'item')})."
    _message(bv, "Restore Backup", text)


# ------------------------------------------------------------------ validity


@_guard
def _has_items(bv: Any, *args: Any) -> bool:
    """Any work item; the context of an address command (``addr``) is accepted and ignored."""
    snapshot = adapter.peek(bv)
    return snapshot is not None and len(snapshot) > 0


@_guard
def _has_located_items(bv: Any, *args: Any) -> bool:
    snapshot = adapter.peek(bv)
    return snapshot is not None and snapshot.has_located_items()


@_guard
def _has_item_at(bv: Any, addr: int) -> bool:
    snapshot = adapter.peek(bv)
    return snapshot is not None and snapshot.has_address(addr)


@_guard
def _has_item_near(bv: Any, addr: int) -> bool:
    """An item at ``addr`` or in the function containing it (see :func:`_items_near`)."""
    snapshot = adapter.peek(bv)
    if snapshot is None or not len(snapshot):
        return False
    if snapshot.has_address(addr):
        return True
    func = adapter.containing_function(bv, addr)
    if func is None:
        return False
    return snapshot.has_function(int(func.start)) or snapshot.has_address_in(adapter.function_ranges(func))


@_guard
def _has_items_in_function(bv: Any, func: Any) -> bool:
    """An item recorded with the function or whose address lies in it."""
    snapshot = adapter.peek(bv)
    if snapshot is None or not len(snapshot):
        return False
    return snapshot.has_function(int(func.start)) or snapshot.has_address_in(adapter.function_ranges(func))


# --------------------------------------------------------------- the sidebar

SIDEBAR_COLUMNS = ("Status", "Priority", "Title", "Address", "Function", "Owner", "Labels")


@dataclass(frozen=True)
class SidebarRow:
    """One line of the sidebar table; ``cells`` follow :data:`SIDEBAR_COLUMNS`."""

    item_id: str
    addr: int | None
    cells: tuple[str, ...]
    sort_keys: tuple[Any, ...]


@dataclass(frozen=True)
class SidebarData:
    """What the sidebar shows of one stored list, read once per revision.

    ``message`` is set (and nothing else is shown) when the list cannot be used;
    ``functions`` maps item ids to the names of their functions.
    """

    items: tuple[WorkItem, ...] = ()
    functions: Any = None
    problem: str | None = None
    message: str | None = None


def sidebar_data(bv: Any) -> SidebarData:
    """Read the stored list and the function names of its items (the expensive part of a refresh)."""
    try:
        store, report = adapter.load_store(bv)
    except Exception as exc:  # pragma: no cover - load_store does not raise for stored data
        return SidebarData(message=f"The work list cannot be read: {exc}")
    if report.read_only:
        return SidebarData(message="This list was written by a newer Work List; update Work List to see it.")
    items = store.items()
    name_of = _function_namer(bv, items)
    return SidebarData(tuple(items), {item.id: name_of(item) for item in items}, report.problem)


def sidebar_filter(data: SidebarData, query: str = "", open_only: bool = True) -> tuple[list[SidebarRow], str]:
    """Rows for the sidebar and a status line, from data already read (pure Python, no view access)."""
    if data.message is not None:
        return [], data.message
    try:
        criteria = parse_query(query) if query.strip() else Filter()
    except ValidationError as exc:
        return [], f"Search: {exc}"
    functions = data.functions or {}

    def name_of(item: WorkItem) -> str:
        return functions.get(item.id, "")

    found = criteria.apply(data.items, name_of)
    if open_only:
        found = [item for item in found if item.is_open]
    ordered = REPORT_ORDER.apply(found)
    rows = []
    for item in ordered:
        function = name_of(item)
        cells = (
            item.status.label,
            item.priority.label,
            item.title,
            format_address(item.addr),
            function,
            item.owner,
            ", ".join(item.labels),
        )
        keys = (
            item.status.rank,
            -item.priority.rank,
            item.title.casefold(),
            # Fixed-width hex sorts in numeric order and, unlike an int of 2**63 or more,
            # fits in a QVariant; "" puts the items without an address first.
            f"{item.addr:016x}" if item.addr is not None else "",
            function.casefold(),
            item.owner.casefold(),
            ", ".join(item.labels).casefold(),
        )
        rows.append(SidebarRow(item.id, item.addr, cells, keys))
    status = f"{len(rows)} of {_plural(len(data.items), 'work item')} shown"
    if data.problem:
        status += " - " + data.problem
    return rows, status


def sidebar_rows(bv: Any, query: str = "", open_only: bool = True) -> tuple[list[SidebarRow], str]:
    """Rows for the sidebar and a status line (counts, or why nothing is shown)."""
    return sidebar_filter(sidebar_data(bv), query, open_only)


def _qt_address(addr: int | None) -> str | None:
    """An address as Qt item data: hex text, since a QVariant cannot hold an int of 2**63 or more."""
    return None if addr is None else f"{addr:x}"


def _address_from_qt(value: Any) -> int | None:
    """The address stored by :func:`_qt_address` (None for anything else)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(value, 16)
    except ValueError:
        return None


def _sidebar_icon(QImage: Any, QPainter: Any, QColor: Any, QPen: Any) -> Any:
    """A 56x56 grayscale checklist icon (Binary Ninja tints it for the theme)."""
    icon = QImage(56, 56, QImage.Format_RGB32)
    icon.fill(0)
    painter = QPainter()
    painter.begin(icon)
    pen = QPen(QColor(255, 255, 255, 255))
    pen.setWidth(4)
    painter.setPen(pen)
    for row in range(3):
        top = 8 + row * 16
        painter.drawRect(6, top, 10, 10)
        painter.drawLine(24, top + 5, 50, top + 5)
    painter.drawLine(8, 13, 11, 16)
    painter.drawLine(11, 16, 16, 9)
    painter.end()
    return icon


def _register_sidebar() -> bool:
    """Add the Work List sidebar when the Binary Ninja UI is running; False otherwise."""
    if not _ui_enabled():
        return False
    try:
        import binaryninjaui as ui
        from PySide6.QtCore import Qt, QTimer
        from PySide6.QtGui import QColor, QImage, QPainter, QPen
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QCheckBox,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QMenu,
            QTableWidget,
            QTableWidgetItem,
            QVBoxLayout,
        )
    except Exception:
        return False

    class _SortItem(QTableWidgetItem):
        def __lt__(self, other: Any) -> bool:
            mine, theirs = self.data(Qt.UserRole + 1), other.data(Qt.UserRole + 1)
            if mine is None or theirs is None:
                return QTableWidgetItem.__lt__(self, other)
            return mine < theirs

    class WorkListSidebarWidget(ui.SidebarWidget):
        """Table of work items: filter box, double-click to navigate, right-click actions."""

        def __init__(self, name: str, frame: Any, data: Any) -> None:
            ui.SidebarWidget.__init__(self, name)
            self.bv = data
            self._token: Any = object()
            self._shown: Any = None  # what the table shows, to skip rebuilding it when nothing changed
            self._data: SidebarData | None = None  # the list as read, reused while it is unchanged
            self._data_key: Any = None  # (revision token, image base) the data was read at
            self.search = QLineEdit(self)
            self.search.setPlaceholderText("Search: words, status:open, label:x, owner:name, fn:name")
            self._debounce = QTimer(self)  # refresh once typing pauses, not on every key
            self._debounce.setSingleShot(True)
            self._debounce.setInterval(250)
            self._debounce.timeout.connect(self.refresh)
            self.search.textChanged.connect(lambda _text: self._debounce.start())
            self.open_only = QCheckBox("Open items only", self)
            self.open_only.setChecked(True)
            self.open_only.toggled.connect(lambda _checked: self.refresh())
            self.table = QTableWidget(0, len(SIDEBAR_COLUMNS), self)
            self.table.setHorizontalHeaderLabels(list(SIDEBAR_COLUMNS))
            self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.table.setSelectionMode(QAbstractItemView.SingleSelection)
            self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            self.table.verticalHeader().setVisible(False)
            self._sort: tuple[int, Any] | None = None  # None: report order (open first, by priority)
            header = self.table.horizontalHeader()
            header.setSectionsClickable(True)
            header.setSortIndicatorShown(False)
            header.sectionClicked.connect(self.sort_by)
            self.table.setContextMenuPolicy(Qt.CustomContextMenu)
            self.table.customContextMenuRequested.connect(self._menu)
            self.table.cellDoubleClicked.connect(lambda row, _column: self.activate(row))
            self.status = QLabel("", self)
            self.status.setTextFormat(Qt.PlainText)  # the status quotes stored data: never render it as HTML
            self.status.setWordWrap(True)
            top = QHBoxLayout()
            top.addWidget(self.search)
            top.addWidget(self.open_only)
            layout = QVBoxLayout()
            layout.addLayout(top)
            layout.addWidget(self.table)
            layout.addWidget(self.status)
            self.setLayout(layout)
            self.timer = QTimer(self)
            self.timer.setInterval(1500)
            self.timer.timeout.connect(self._poll)
            self.timer.start()
            self.refresh()

        def notifyViewChanged(self, view_frame: Any) -> None:  # noqa: N802 (Binary Ninja callback)
            data = None
            if view_frame is not None:
                with contextlib.suppress(Exception):
                    data = view_frame.getCurrentViewInterface().getData()
            self.bv = data
            self._shown = None
            self._data = None
            self.refresh()

        def _poll(self) -> None:
            if self.bv is None:
                return
            with contextlib.suppress(Exception):
                token = adapter.revision_token(self.bv)
                if token != self._token:
                    self.refresh()

        def selected_id(self) -> str | None:
            """The id of the selected item, or None."""
            chosen = self.table.selectedItems()
            if not chosen:
                return None
            item_id, _ = self._row_item(chosen[0].row())
            return item_id

        def select_id(self, item_id: str | None) -> bool:
            """Select the row of ``item_id``; False if it is not shown."""
            if item_id is None:
                return False
            for row in range(self.table.rowCount()):
                if self._row_item(row)[0] == item_id:
                    self.table.selectRow(row)
                    return True
            return False

        def _current_data(self, force: bool) -> SidebarData:
            """The list and its function names, read again only when the list or the base changed."""
            try:
                key: Any = (adapter.revision_token(self.bv), adapter.view_base(self.bv))
                self._token = key[0]
            except Exception:
                key = object()  # unknown: read the list again
            if force or self._data is None or key != self._data_key:
                self._data = sidebar_data(self.bv)
                self._data_key = key
            return self._data

        def refresh(self, force: bool = False) -> None:
            """Show the rows; keep the selected item and the scroll position.

            The list is read again only when its revision token or the image base
            changed (or ``force``); typing a search or toggling the check box filters
            the rows already read.  Nothing is rebuilt when the rows did not change
            (the revision poll, an action that changed nothing shown).
            """
            if self.bv is None:
                self.table.setRowCount(0)
                self._shown = None
                self._data = None
                self.status.setText("Open a binary to see its work list.")
                return
            try:
                self._show(force)
            except Exception as exc:
                # A Qt slot or createWidget must never raise: show the problem instead.
                logger = adapter.get_logger(self.bv)
                logger.log_error(f"the Work List sidebar cannot be shown:\n{traceback.format_exc()}")
                self.table.setRowCount(0)
                self._shown = None
                self.status.setText(f"The work list cannot be shown: {exc}")

        def _show(self, force: bool) -> None:
            data = self._current_data(force)
            rows, status = sidebar_filter(data, self.search.text(), self.open_only.isChecked())
            shown = (tuple((row.item_id, row.addr, row.cells) for row in rows), status)
            if shown == self._shown:
                return
            selected = self.selected_id()
            scroll = self.table.verticalScrollBar().value()
            self.table.setRowCount(0)
            self.table.setRowCount(len(rows))
            for index, row in enumerate(rows):
                for column, text in enumerate(row.cells):
                    cell = _SortItem(text)
                    cell.setData(Qt.UserRole + 1, row.sort_keys[column])
                    if column == 0:
                        cell.setData(Qt.UserRole, row.item_id)
                    if column == 3:
                        cell.setData(Qt.UserRole, _qt_address(row.addr))
                    self.table.setItem(index, column, cell)
            if self._sort is not None:
                self.table.sortItems(*self._sort)
            self.table.resizeColumnsToContents()
            self.status.setText(status)
            self._shown = shown
            self.select_id(selected)
            self.table.verticalScrollBar().setValue(scroll)

        def sort_by(self, column: int) -> None:
            """Sort by a column; clicking the same column again reverses the order."""
            order = Qt.AscendingOrder
            if self._sort is not None and self._sort == (column, Qt.AscendingOrder):
                order = Qt.DescendingOrder
            self._sort = (column, order)
            header = self.table.horizontalHeader()
            header.setSortIndicatorShown(True)
            header.setSortIndicator(column, order)
            self.table.sortItems(column, order)

        def _row_item(self, row: int) -> tuple[str | None, int | None]:
            first, address = self.table.item(row, 0), self.table.item(row, 3)
            if first is None:
                return None, None
            return first.data(Qt.UserRole), _address_from_qt(address.data(Qt.UserRole)) if address is not None else None

        def activate(self, row: int) -> None:
            """Double-click: go to the item's address, or edit an item without one."""
            item_id, addr = self._row_item(row)
            if item_id is None:
                return
            if addr is not None:
                self._navigate(row)
            else:
                self._run("Edit Item", lambda: edit_item_by_id(self.bv, item_id))

        def _navigate(self, row: int) -> None:
            _, addr = self._row_item(row)
            if addr is not None and self.bv is not None:
                adapter.navigate(self.bv, addr)

        def _go_to(self, addr: int) -> None:
            if self.bv is not None:
                adapter.navigate(self.bv, addr)

        def _run(self, title: str, action: Callable[[], None]) -> None:
            _command(title)(lambda _bv: action())(self.bv)
            self.refresh()

        def _status_action(self, item_id: str, status: Status) -> Callable[[], None]:
            return lambda: self._run("Set Status", lambda: set_status_by_id(self.bv, item_id, status))

        def build_menu(self, row: int) -> Any:
            """The context menu for a table row (row -1: no item under the cursor)."""
            item_id, addr = self._row_item(row) if row >= 0 else (None, None)
            menu = QMenu(self)
            if item_id is not None:
                if addr is not None:
                    menu.addAction("Go to Address", lambda: self._go_to(addr))  # the rows may be rebuilt while the menu is open
                menu.addAction("Edit...", lambda: self._run("Edit Item", lambda: edit_item_by_id(self.bv, item_id)))
                statuses = menu.addMenu("Set Status")
                for status in Status:
                    statuses.addAction(status.label, self._status_action(item_id, status))
                menu.addAction(
                    "Delete...", lambda: self._run("Delete Item", lambda: delete_item_by_id(self.bv, item_id))
                )
                menu.addSeparator()
            menu.addAction("Add General Item...", lambda: self._run("Add Item", lambda: add_general_item(self.bv)))
            menu.addAction("Refresh", lambda: self.refresh(force=True))
            return menu

        def _menu(self, position: Any) -> None:
            menu = self.build_menu(self.table.rowAt(position.y()))
            menu.exec(self.table.viewport().mapToGlobal(position))

    class WorkListSidebarType(ui.SidebarWidgetType):
        def __init__(self) -> None:
            ui.SidebarWidgetType.__init__(self, _sidebar_icon(QImage, QPainter, QColor, QPen), TITLE)

        def createWidget(self, frame: Any, data: Any) -> Any:  # noqa: N802 (Binary Ninja callback)
            return WorkListSidebarWidget(TITLE, frame, data)

        def defaultLocation(self) -> Any:  # noqa: N802
            return ui.SidebarWidgetLocation.RightContent

        def contextSensitivity(self) -> Any:  # noqa: N802
            return ui.SidebarContextSensitivity.SelfManagedSidebarContext

    try:
        ui.Sidebar.addSidebarWidgetType(WorkListSidebarType())
    except Exception as exc:
        adapter.get_logger().log_warn(f"could not add the Work List sidebar: {exc}")
        return False
    return True


# -------------------------------------------------------------- registration

Command = tuple[str, str, str, Callable[..., None], Any]


def command_table() -> list[Command]:
    """``(kind, name, description, action, is_valid)`` for every command."""
    table: list[Command] = [
        ("address", MENU + "Add Item Here...", "Add a work item for this address", add_item_here, None),
        (
            "function",
            MENU + "Add Item for Function...",
            "Add a work item for this function",
            add_item_for_function,
            None,
        ),
        ("global", MENU + "Add General Item...", "Add a work item that has no address", add_general_item, None),
        (
            "address",
            MENU + "Edit Item Here...",
            "Edit a work item at this address (or in this function)",
            edit_item_here,
            _has_item_near,
        ),
        (
            "address",
            MENU + "Set Status Here...",
            "Change the status of a work item at this address (or in this function)",
            set_status_here,
            _has_item_near,
        ),
        (
            "address",
            MENU + "Move Item Here...",
            "Give a work item this address (and its function)",
            move_item_here,
            _has_items,
        ),
        (
            "address",
            MENU + "Delete Item Here...",
            "Delete a work item at this address (or in this function)",
            delete_item_here,
            _has_item_near,
        ),
        ("global", MENU + "Edit Item...", "Choose a work item and edit it", edit_item, _has_items),
        ("global", MENU + "Set Status...", "Choose a work item and change its status", set_status, _has_items),
        ("global", MENU + "Delete Item...", "Choose a work item and delete it", delete_item, _has_items),
        (
            "function",
            MENU + "Set Status of Items in Function...",
            "Change the status of every work item in this function",
            set_status_in_function,
            _has_items_in_function,
        ),
        ("global", MENU + "Go to Item...", "Choose a work item and go to its address", go_to_item, _has_located_items),
        (
            "address",
            MENU + "Next Open Item",
            "Go to the next address with an open work item",
            next_open_item,
            _has_located_items,
        ),
        (
            "address",
            MENU + "Previous Open Item",
            "Go to the previous address with an open work item",
            previous_open_item,
            _has_located_items,
        ),
        ("global", MENU + "Show Work List", "Show every work item", show_work_list, None),
        ("global", MENU + "Show Open Items", "Show the items that are to do or in progress", show_open_items, None),
        ("global", MENU + "Show My Items", "Show the items of the default owner", show_my_items, None),
        (
            "global",
            MENU + "Show Items with Label...",
            "Choose a label and show its work items",
            show_label_items,
            _has_items,
        ),
        (
            "function",
            MENU + "Show Items in Function",
            "Show the work items of this function",
            show_function_items,
            None,
        ),
        (
            "range",
            MENU + "Show Items in Selection",
            "Show the work items in the selected address range",
            show_selection_items,
            None,
        ),
        (
            "global",
            MENU + "Search...",
            "Show the work items matching words and field criteria such as status:open",
            search_items,
            _has_items,
        ),
        (
            "global",
            MENU + "Filter...",
            "Show the work items matching a status, priority, owner, labels or function",
            filter_items,
            _has_items,
        ),
        ("global", MENU + "Sync Tags", "Make the 'Work List' tags match the open items", sync_tags_command, None),
        (
            "global",
            MENU + "Refresh Function Links",
            "Recompute the function of every work item from its address",
            refresh_function_links,
            _has_items,
        ),
        (
            "global",
            MENU + "Remove Done Items...",
            "Delete the done and won't-fix items (a backup is kept)",
            remove_done_items,
            _has_items,
        ),
    ]
    for fmt in _FORMATS:
        name = f"{MENU}Export\\{fmt.label}..."
        table.append(("global", name, f"Export the work list as {fmt.label}", EXPORT_COMMANDS[fmt.name], _has_items))
    table += [
        (
            "global",
            MENU + "Import Items...",
            "Add the items of a Work List JSON or CSV file that are not in the list yet",
            import_items,
            None,
        ),
        (
            "global",
            MENU + "Merge Changes...",
            "Three-way merge of a Work List JSON or CSV file into the list",
            merge_changes,
            None,
        ),
        (
            "global",
            MENU + "Restore Backup...",
            "Bring back items from a backup of the work list",
            restore_backup,
            None,
        ),
    ]
    return table


def _register_settings() -> None:
    settings = bn.Settings()
    settings.register_group(SETTINGS_GROUP, TITLE)
    for key, properties in SETTINGS:
        # Binary Ninja refuses (returns False for) a setting that is already registered,
        # for example by a second installed copy: that is not a failure.
        if not settings.register_setting(key, json.dumps(properties)) and not settings.contains(key):
            adapter.get_logger().log_warn(f"could not register the setting {key}")


_REGISTER = {
    "global": "register",
    "address": "register_for_address",
    "function": "register_for_function",
    "range": "register_for_range",
}

API_MODULE_NAME = "work_list_api"
"""Name under which :mod:`.api` is importable by scripts (``import work_list_api``)."""


def register() -> bool:
    """Register settings, commands, the scripting API and the sidebar once.

    Later calls do nothing and return False.
    """
    global _REGISTERED
    if _REGISTERED:
        return False
    _REGISTERED = True
    _register_settings()
    for kind, name, description, action, is_valid in command_table():
        getattr(bn.PluginCommand, _REGISTER[kind])(name, description, action, is_valid)
    from . import api

    sys.modules.setdefault(API_MODULE_NAME, api)
    _register_sidebar()
    return True
