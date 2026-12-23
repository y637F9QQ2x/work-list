"""Glue between Binary Ninja and the pure Work List core.

This module and ``plugin.py`` are the only ones that import ``binaryninja``.
Views are used through a small duck-typed surface: ``query_metadata``,
``store_metadata``, ``remove_metadata``, ``metadata`` (or ``handle``, to list the
metadata keys without reading the values), ``file``,
``image_base``/``start``, ``get_functions_containing``, ``get_function_at``,
``get_symbol_at``, ``is_valid_offset``, the tag APIs of views and functions,
``navigate`` and the undo-action APIs (``begin_undo_actions``,
``forget_undo_actions``, ``revert_undo_actions``; ``undoable_transaction`` where
they are missing).

Metadata keys (see :mod:`.core.layout` for the values):

* :data:`ITEM_METADATA_PREFIX` + id: one value per work item, so that a change
  rewrites one small value and Binary Ninja's key-by-key merge of collaboration
  snapshots combines changes to different items;
* :data:`INDEX_METADATA_KEY`: the order of the items (a hint: the item values
  decide which items exist);
* :data:`REVISION_METADATA_KEY`: a random token rewritten with every save, so
  menu-state checks can tell whether the list changed without reading it;
* :data:`METADATA_KEY`: the whole list as one schema-2 document (an older
  single-document layout); it is read and converted to the per-item layout with the
  next change (a copy is kept as a backup);
* :data:`EXPORTS_METADATA_KEY` and ``work_list.export.<revision>``: the lists
  recently exported or merged (possible bases of a three-way merge);
* :data:`BASE_METADATA_KEY`: a merge base in the older single-document layout (read only);
* :data:`BACKUP_METADATA_KEY` (and ``.1`` to ``.7``): copies of stored lists that
  could not be read completely and of lists replaced by a merge, a clean-up or a
  restore; :data:`BACKUP_INFO_METADATA_KEY` records when and why each was made.
"""

from __future__ import annotations

import codecs
import contextlib
import locale
import os
import secrets
import shutil
import stat
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Iterator

import binaryninja

from .core.backups import BackupInfo, decode_backup_index, encode_backup_index, remember_backup, value_digest
from .core.errors import NewerSchemaError, ParseError, ValidationError, WorkListError
from .core.exporters import load_csv, load_json
from .core.layout import (
    Assembled,
    IndexIds,
    StoredItem,
    assemble,
    backup_document,
    decode_index,
    decode_item,
    inexact_backup_values,
    plan_save,
)
from .core.lineage import (
    BaseSnapshot,
    ExportEntry,
    decode_export_index,
    encode_export_index,
    latest_merge,
    relocate,
    remember,
    revision_of,
)
from .core.models import MAX_ADDRESS, WorkItem, describe, new_item_id, parse_address, utc_now
from .core.reader import MAX_INPUT_BYTES, decode_text
from .core.store import CURRENT_SCHEMA, MAX_ITEMS, LoadResult, WorkListStore, decode_document, encode_document
from .core.tags import plan_tags

__all__ = [
    "BACKUP_INFO_METADATA_KEY",
    "BACKUP_METADATA_KEY",
    "BASE_METADATA_KEY",
    "EXPORTS_METADATA_KEY",
    "INDEX_METADATA_KEY",
    "ITEM_METADATA_PREFIX",
    "LOGGER_NAME",
    "METADATA_KEY",
    "REVISION_METADATA_KEY",
    "TAG_ICON",
    "TAG_TYPE_NAME",
    "AdapterError",
    "LoadReport",
    "Snapshot",
    "SyncCancelled",
    "TagSyncSummary",
    "address_names",
    "backup_current",
    "containing_function",
    "describe_backups",
    "detect_format",
    "ensure_tag_type",
    "export_revisions",
    "function_names",
    "function_ranges",
    "function_start",
    "get_logger",
    "list_backups",
    "load_base",
    "load_store",
    "location_of",
    "merge_candidates",
    "module_name",
    "navigate",
    "parse_location",
    "peek",
    "read_file_bytes",
    "read_items_file",
    "read_stored",
    "record_export",
    "record_merge",
    "relocate_incoming",
    "resolve_functions",
    "revision_token",
    "save_base",
    "save_store",
    "session_lock",
    "sync_tags",
    "view_base",
    "write_text_file",
]

METADATA_KEY = "work_list.document"
ITEM_METADATA_PREFIX = "work_list.item."
INDEX_METADATA_KEY = "work_list.items"
REVISION_METADATA_KEY = "work_list.revision"
BASE_METADATA_KEY = "work_list.base"
EXPORTS_METADATA_KEY = "work_list.exports"
EXPORT_METADATA_PREFIX = "work_list.export."
BACKUP_METADATA_KEY = "work_list.document.backup"
BACKUP_INFO_METADATA_KEY = "work_list.backups"
MAX_BACKUPS = 8
BACKUP_KEYS: tuple[str, ...] = (BACKUP_METADATA_KEY,) + tuple(
    f"{BACKUP_METADATA_KEY}.{number}" for number in range(1, MAX_BACKUPS)
)
TAG_TYPE_NAME = "Work List"
TAG_ICON = "\U0001f4dd"
LOGGER_NAME = "Work List"
MAX_NAME_LOOKUPS = 2 * MAX_ITEMS
UTF8_BOM = b"\xef\xbb\xbf"
FALLBACK_ENCODINGS = ("cp1252",)
"""Tried (after the system code page) for CSV files that are not UTF-8."""

ORIGIN_UNREADABLE = "stored items that could not be read"
ORIGIN_UPGRADE = "the list as stored before the change to one value per item"
ORIGIN_OLDER_VERSION = "a list written by an older Work List version"

_CACHE_LIMIT = 32
_LOGGERS: dict[int, Any] = {}
_LOGGERS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[int, threading.Lock] = {}
_SESSION_LOCKS_GUARD = threading.Lock()
_SNAPSHOTS: dict[int, Snapshot] = {}
_SNAPSHOTS_GUARD = threading.Lock()
_REPORTED: dict[int, Any] = {}
_REPORTED_GUARD = threading.Lock()
_UNCOPIED: dict[int, Any] = {}  # per session: the unreadable values no backup copy could be made of
_PROTECTED: dict[int, Any] = {}
_PROTECTED_GUARD = threading.Lock()
_DECODED: dict[int, dict[str, tuple[Any, StoredItem | _Failure]]] = {}
_INDEXES: dict[int, tuple[Any, IndexIds | _Failure]] = {}
_DECODED_GUARD = threading.Lock()


class AdapterError(WorkListError):
    """A file or the view refused an operation."""


class SyncCancelled(WorkListError):
    """The user cancelled a running tag synchronisation."""


# -------------------------------------------------------------------- logging


class _ModuleLogger:
    """Fallback that prefixes messages and uses the module-level log functions."""

    def __init__(self, bn: Any) -> None:
        self._bn = bn

    def _emit(self, name: str, message: str) -> None:
        func = getattr(self._bn, name, None)
        if callable(func):
            func(f"[{LOGGER_NAME}] {message}")

    def log_debug(self, message: str) -> None:
        self._emit("log_debug", message)

    def log_info(self, message: str) -> None:
        self._emit("log_info", message)

    def log_warn(self, message: str) -> None:
        self._emit("log_warn", message)

    def log_error(self, message: str) -> None:
        self._emit("log_error", message)


def _session_id(bv: Any) -> int:
    try:
        value = bv.file.session_id
    except Exception:
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def get_logger(bv: Any = None) -> Any:
    """Per-session ``binaryninja.log.Logger`` named "Work List" (cached)."""
    session = _session_id(bv) if bv is not None else 0
    with _LOGGERS_GUARD:
        cached = _LOGGERS.get(session)
        if cached is not None:
            return cached
        try:
            from binaryninja.log import Logger

            created: Any = Logger(session, LOGGER_NAME)
        except Exception:
            created = _ModuleLogger(binaryninja)
        _LOGGERS[session] = created
        return created


def session_lock(bv: Any) -> threading.Lock:
    """Lock that serialises Work List changes on one file session."""
    key = _session_id(bv)
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SESSION_LOCKS[key] = lock
        return lock


def _bounded_put(cache: dict[int, Any], session: int, value: Any) -> None:
    if len(cache) >= _CACHE_LIMIT and session not in cache:
        cache.clear()
    cache[session] = value


# ------------------------------------------------------------------- metadata


class _Unreadable:
    """A stored value Binary Ninja could not convert to Python (see :func:`_query`).

    Values are equal when the reasons are, so that the caches and the reports that
    compare stored values keep working; it is never treated as a copy of another
    value (:func:`_backup`, :func:`_is_backed_up`).
    """

    __slots__ = ("reason",)

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Unreadable) and other.reason == self.reason

    def __hash__(self) -> int:
        return hash(("_Unreadable", self.reason))

    def __repr__(self) -> str:
        return f"<unreadable stored value: {self.reason}>"


def _query(bv: Any, key: str) -> Any:
    """The stored value, None when the key does not exist, or an :class:`_Unreadable`.

    Converting a stored value can fail (a deeply nested array raises RecursionError,
    an unknown type TypeError, undecodable text UnicodeDecodeError); such a value is
    returned as an :class:`_Unreadable`, which every decoder rejects like any other
    value that is not text, so it is reported, kept in place and never mistaken for
    a missing key.  A view without ``query_metadata`` still raises AttributeError.
    """
    query = bv.query_metadata
    try:
        return query(key)
    except KeyError:
        return None
    except Exception as exc:
        return _Unreadable(f"{type(exc).__name__}: {exc}"[:200])


def _present(value: Any) -> bool:
    """True for a stored value that can be copied (neither missing nor unreadable)."""
    return value is not None and not isinstance(value, _Unreadable)


def _remove(bv: Any, key: str) -> None:
    remover = getattr(bv, "remove_metadata", None)
    if callable(remover):
        with contextlib.suppress(Exception):
            remover(key)


def view_base(bv: Any) -> int | None:
    """The image base the view's addresses are relative to (None if unknown).

    ``image_base`` follows rebasing but not segments added later, so it is
    preferred over ``start``.
    """
    for attribute in ("image_base", "start"):
        try:
            value = getattr(bv, attribute)
        except Exception:
            continue
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < (1 << 64):
            return int(value)
    return None


def _decode_stored(raw: Any) -> LoadResult:
    if isinstance(raw, (str, bytes, bytearray)):
        return decode_document(raw, strict=False)
    raise ParseError(f"the stored value is a {type(raw).__name__}, not text")


def _same_value(first: Any, second: Any) -> bool:
    return type(first) is type(second) and first == second


class _Failure:
    """A decode that raised :class:`ParseError`, remembered so the same value is not parsed again.

    Only the class and the arguments of the error are kept: the error's traceback would
    keep the frames of the failed parse (and what they had decoded) alive.
    :meth:`error` makes a new error of the same class to raise.
    """

    __slots__ = ("kind", "args")

    def __init__(self, exc: ParseError) -> None:
        self.kind = type(exc)
        self.args = exc.args

    def error(self) -> ParseError:
        return self.kind(*self.args)


@dataclass(frozen=True)
class _Layout:
    """The stored values of one list: index, item values by id and the old single document."""

    index: Any = None
    values: dict[str, Any] = field(default_factory=dict)
    legacy: Any = None

    @property
    def per_item(self) -> bool:
        """True when the list is stored one value per item (else only ``legacy`` may hold it)."""
        return self.index is not None or bool(self.values)

    @property
    def governing(self) -> Any:
        """The value whose schema decides whether this version may change the list."""
        return self.index if self.per_item else self.legacy


def _metadata_keys(bv: Any) -> list[str] | None:
    """Every metadata key of the view, read without converting any value (None: not possible).

    ``BinaryView.metadata`` converts every stored value to Python - the backups,
    the remembered exports and the metadata of other plugins included - so the
    keys are listed from the native key/value store instead (iterating a
    dictionary ``Metadata`` yields its keys only).
    """
    try:
        handle = bv.handle
    except Exception:
        return None
    if handle is None:
        return None
    try:
        from binaryninja import _binaryninjacore as core
        from binaryninja.metadata import Metadata

        native = core.BNBinaryViewGetMetadata(handle)
        if not native:
            return None
        store = Metadata(handle=native)
        if not store.is_dict:
            return None
        return [key for key in store if isinstance(key, str)]
    except Exception:
        return None


def _item_values(bv: Any, index_raw: Any) -> dict[str, Any]:
    """Every stored item value by id.

    The keys are enumerated so that items whose index entry was lost in a
    collaboration merge are found: by name only where Binary Ninja allows it (then
    only the item values are read), else through ``bv.metadata``.  Without
    enumeration the index names the items.
    """
    size = len(ITEM_METADATA_PREFIX)
    keys = _metadata_keys(bv)
    if keys is not None:
        found = {}
        for key in keys:
            if key.startswith(ITEM_METADATA_PREFIX) and len(key) > size:
                raw = _query(bv, key)
                if raw is not None:
                    found[key[size:]] = raw
        return found
    try:
        everything = bv.metadata
    except Exception:
        everything = None
    if isinstance(everything, dict):
        return {
            key[size:]: value
            for key, value in everything.items()
            if isinstance(key, str) and key.startswith(ITEM_METADATA_PREFIX) and len(key) > size
        }
    ids: list[str] = []
    if index_raw is not None:
        with contextlib.suppress(ParseError):
            ids = decode_index(index_raw)
    result = {}
    for item_id in ids:
        raw = _query(bv, ITEM_METADATA_PREFIX + item_id)
        if raw is not None:
            result[item_id] = raw
    return result


def _read_layout(bv: Any) -> _Layout:
    index = _query(bv, INDEX_METADATA_KEY)
    return _Layout(index, _item_values(bv, index), _query(bv, METADATA_KEY))


def _decoder(
    bv: Any,
) -> tuple[Callable[[str, Any], StoredItem], dict[str, tuple[Any, StoredItem | _Failure]]]:
    """A decoder of item values that reuses the outcome for unchanged values (per session).

    Values that cannot be decoded are remembered too: the same error is raised again
    without parsing the value again.
    """
    with _DECODED_GUARD:
        previous = _DECODED.get(_session_id(bv), {})
    fresh: dict[str, tuple[Any, StoredItem | _Failure]] = {}

    def decode(item_id: str, raw: Any) -> StoredItem:
        cached = previous.get(item_id)
        outcome: StoredItem | _Failure
        if cached is not None and _same_value(cached[0], raw):
            fresh[item_id] = cached
            outcome = cached[1]
        else:
            try:
                outcome = decode_item(raw, item_id)
            except ParseError as exc:
                outcome = _Failure(exc)
            fresh[item_id] = (raw, outcome)
        if isinstance(outcome, _Failure):
            raise outcome.error()
        return outcome

    return decode, fresh


def _index_ids(bv: Any, raw: Any) -> IndexIds:
    """:func:`decode_index` of a stored index, reusing the outcome for an unchanged value (per session).

    An index that cannot be read is remembered too, so it is not parsed again by every
    load and save while it is unchanged.  Entries the index drops (invalid, repeated or
    past the item limit) are logged as a warning when the value is decoded, not again
    while it is unchanged; they only order the items, so no item is lost.  The result's
    ``dropped`` says how many there are, so a save can rewrite the index cleanly.
    """
    session = _session_id(bv)
    with _DECODED_GUARD:
        cached = _INDEXES.get(session)
    outcome: IndexIds | _Failure
    if cached is not None and _same_value(cached[0], raw):
        outcome = cached[1]
    else:
        try:
            outcome = decode_index(raw)
        except ParseError as exc:
            outcome = _Failure(exc)
        else:
            dropped = outcome.dropped
            if dropped:
                entries = "entry" if dropped == 1 else "entries"
                get_logger(bv).log_warn(
                    f"the stored item index has {dropped} {entries} that cannot be used (invalid, repeated or "
                    f"past {MAX_ITEMS} ids) and are ignored; the index only orders the items, so no item is lost"
                )
        with _DECODED_GUARD:
            _bounded_put(_INDEXES, session, (raw, outcome))
    if isinstance(outcome, _Failure):
        raise outcome.error()
    ids = IndexIds(outcome)  # a copy: the cached list stays as it was decoded
    ids.dropped = outcome.dropped
    return ids


def _assembled(bv: Any, layout: _Layout, base: int | None) -> tuple[Assembled, IndexIds | None, str | None]:
    """``(assembled list, index ids or None, why the index cannot be read or None)``.

    Raises :class:`NewerSchemaError` when the index was written with a newer schema.
    """
    index_ids: IndexIds | None = None
    index_error: str | None = None
    if layout.index is not None:
        try:
            index_ids = _index_ids(bv, layout.index)
        except NewerSchemaError:
            raise
        except ParseError as exc:
            index_error = str(exc)
    decode, fresh = _decoder(bv)
    result = assemble(index_ids, layout.values, base, decode=decode)
    with _DECODED_GUARD:
        _bounded_put(_DECODED, _session_id(bv), fresh)
    return result, index_ids, index_error


# -------------------------------------------------------------------- backups


def _backup_entries(bv: Any) -> list[BackupInfo]:
    raw = _query(bv, BACKUP_INFO_METADATA_KEY)
    if raw is None:
        return []
    try:
        return decode_backup_index(raw)
    except ParseError:
        return []


def _is_backed_up(bv: Any, raw: Any) -> bool:
    if not _present(raw):
        return False  # an unreadable value cannot be copied, so no slot holds it
    return any(_same_value(_query(bv, key), raw) for key in BACKUP_KEYS)


def _backup(bv: Any, raw: Any, origin: str = "") -> bool:
    """Keep ``raw`` in the newest backup slot (older backups move down); True if written.

    Nothing is written when one of the slots already holds the value.  ``origin``
    says why the backup was made; it is recorded with the time in
    :data:`BACKUP_INFO_METADATA_KEY`.  Slots whose value cannot be read are not
    moved or overwritten: the readable backups move down past them and past empty
    slots (so no backup is kept twice), and one bad slot cannot make every later
    backup fail.  Only when every slot is unreadable is the newest one overwritten.
    """
    if not _present(raw):
        get_logger(bv).log_error(f"could not back up the stored work list: the stored value cannot be read ({raw!r})")
        return False
    try:
        existing = [_query(bv, key) for key in BACKUP_KEYS]
        if any(_same_value(value, raw) for value in existing):
            return False
        slots = [key for key, value in zip(BACKUP_KEYS, existing) if not isinstance(value, _Unreadable)]
        slots = slots or [BACKUP_KEYS[0]]
        values = ([raw] + [value for value in existing if _present(value)])[: len(slots)]
        for index in range(len(values) - 1, -1, -1):
            bv.store_metadata(slots[index], values[index])
        for key in slots[len(values) :]:
            if _present(existing[BACKUP_KEYS.index(key)]):
                _remove(bv, key)  # its backup moved to a newer slot
    except Exception as exc:
        get_logger(bv).log_error(f"could not back up the stored work list: {exc}")
        return False
    try:
        kept = [value_digest(value) for value in values]
        info = BackupInfo(kept[0], utc_now(), origin)
        entries = remember_backup(_backup_entries(bv), info, kept)
        bv.store_metadata(BACKUP_INFO_METADATA_KEY, encode_backup_index(entries))
    except Exception as exc:
        get_logger(bv).log_warn(f"could not record when the backup was made: {exc}")
    return True


def _warn_inexact(bv: Any, unreadable: dict[str, Any]) -> None:
    """Warn when a backup could not keep some unreadable stored values exactly."""
    inexact = inexact_backup_values(unreadable)
    if inexact:
        which = "value that cannot be read is" if inexact == 1 else "values that cannot be read are"
        get_logger(bv).log_warn(
            f"{inexact} stored work item {which} "
            "not kept exactly in the backup (parts nested too deeply or of a kind JSON cannot hold are described "
            "instead); the stored values themselves are left unchanged"
        )


def backup_current(bv: Any, origin: str = "") -> bool:
    """Back up the stored list before it is replaced wholesale.

    Returns True when a backup was written, False when nothing is stored or a backup
    slot already holds the stored list.  Raises :class:`AdapterError` when the list
    cannot be backed up, so that the caller changes nothing.  A list stored one
    value per item is backed up as one document (values that cannot be read
    included as they are).
    """
    layout = _read_layout(bv)
    if not layout.per_item and layout.legacy is None:
        return False
    if layout.per_item:
        base = view_base(bv)
        try:
            assembled, _, _ = _assembled(bv, layout, base)
            unreadable = {key: layout.values[key] for key in assembled.unreadable}
            value = backup_document(assembled.items, unreadable, base)
        except WorkListError as exc:
            get_logger(bv).log_error(f"could not back up the stored work list: {exc}")
            raise AdapterError(f"could not back up the stored work list ({exc}); nothing was changed") from None
        _warn_inexact(bv, unreadable)
    else:
        value = layout.legacy
    if _backup(bv, value, origin):
        return True
    if _is_backed_up(bv, value):
        return False  # a backup slot already holds this list
    raise AdapterError("could not back up the stored work list (see the log); nothing was changed")


def read_stored(bv: Any, raw: Any) -> LoadResult:
    """Decode a stored document (such as a backup) leniently, moved to the view's image base."""
    result, _ = _relocated(_decode_stored(raw), view_base(bv))
    return result


def list_backups(bv: Any) -> list[tuple[str, Any]]:
    """``(key, stored value)`` of every backup that can be read, newest first."""
    result = []
    for key in BACKUP_KEYS:
        try:
            value = _query(bv, key)
        except Exception:
            continue
        if _present(value):
            result.append((key, value))
    return result


def describe_backups(bv: Any) -> list[tuple[str, Any, BackupInfo | None]]:
    """``(key, stored value, when and why it was made or None)`` of every backup, newest first."""
    known = {entry.digest: entry for entry in _backup_entries(bv)}
    return [(key, value, known.get(value_digest(value))) for key, value in list_backups(bv)]


# --------------------------------------------------------------- the list


def _first_report(bv: Any, raw: Any) -> bool:
    """True the first time a given stored value is seen in this session."""
    session = _session_id(bv)
    with _REPORTED_GUARD:
        if session in _REPORTED and _same_value(_REPORTED[session], raw):
            return False
        _bounded_put(_REPORTED, session, raw)
        return True


def _remember_copied(bv: Any, problems: Any, copied: bool) -> None:
    """Record whether the unreadable values first seen as ``problems`` were copied to a backup."""
    session = _session_id(bv)
    with _REPORTED_GUARD:
        if copied:
            _UNCOPIED.pop(session, None)
        else:
            _bounded_put(_UNCOPIED, session, problems)


def _copied(bv: Any, problems: Any) -> bool:
    """False when no backup copy could be made of the unreadable values ``problems`` in this session."""
    session = _session_id(bv)
    with _REPORTED_GUARD:
        return not (session in _UNCOPIED and _same_value(_UNCOPIED[session], problems))


@dataclass(frozen=True)
class LoadReport:
    """What :func:`load_store` found: ``result`` is None when nothing was stored.

    ``read_only`` means the stored list was written with a newer schema; it must
    not be replaced (:func:`save_store` refuses to).  ``first`` is True the first
    time this stored value was read in the session (to show problems once).
    ``relocated_from`` is the image base the stored addresses referred to when
    they were moved to the view's current base.  ``kept_in_place`` means stored
    items that cannot be read stay unchanged in the database (the per-item layout).
    """

    result: LoadResult | None = None
    error: str | None = None
    backed_up: bool = False
    read_only: bool = False
    first: bool = False
    relocated_from: int | None = None
    kept_in_place: bool = False
    copied: bool = True

    @property
    def problem(self) -> str | None:
        """A sentence about stored items that could not be read, or None."""
        if self.error is not None and not self.read_only:
            return f"The stored work list cannot be read ({self.error}). {_KEPT}"
        if self.result is not None and self.result.skipped:
            count = self.result.skipped
            noun = "item cannot" if count == 1 else "items cannot"
            text = f"{count} stored work {noun} be read and are left out (see the log). "
            if self.kept_in_place and not self.copied:
                text += "They are kept unchanged in the database; no backup copy of them could be made (see the log)."
            elif self.kept_in_place:
                text += "They are kept unchanged in the database, and a copy is kept under the metadata key "
                text += f"'{BACKUP_METADATA_KEY}' (Restore Backup... reads it)."
            else:
                text += _KEPT
            return text
        return None


_KEPT = f"The stored data is kept under the metadata key '{BACKUP_METADATA_KEY}' (Restore Backup... reads it)."


def _protect(bv: Any, raw: Any) -> None:
    with _PROTECTED_GUARD:
        _bounded_put(_PROTECTED, _session_id(bv), raw)


def _check_writable(bv: Any, layout: _Layout) -> None:
    raw = layout.governing
    if raw is None:
        return
    with _PROTECTED_GUARD:
        protected = _PROTECTED.get(_session_id(bv))
    if protected is not None and _same_value(protected, raw):
        raise _newer_error()


def _newer_error() -> AdapterError:
    return AdapterError(
        "the stored work list was written by a newer version of Work List and is left unchanged; "
        "update Work List to change it"
    )


class Snapshot:
    """Decoded form of one stored list, cached per session by content.

    Work items are immutable, so the cached decode can be reused as long as the
    stored values, the revision token and the image base are the same; callers get
    copies of the lists.  An ``unusable`` snapshot remembers that the stored values
    cannot be read (``failure`` says why), so they are not parsed again while they
    are unchanged; it has no items and is never handed out.
    """

    __slots__ = (
        "raw",
        "token",
        "base",
        "unusable",
        "failure",
        "items",
        "_warnings",
        "_schema",
        "_skipped",
        "_image_base",
        "_addresses",
        "_functions",
    )

    def __init__(
        self,
        raw: Any,
        result: LoadResult,
        token: Any = None,
        base: int | None = None,
        *,
        failure: _Failure | None = None,
    ) -> None:
        self.raw = raw
        self.token = token
        self.base = base
        self.unusable = failure is not None
        self.failure = failure
        self.items: tuple[WorkItem, ...] = tuple(result.items)
        self._warnings = tuple(result.warnings)
        self._schema = result.schema
        self._skipped = result.skipped
        self._image_base = result.image_base
        self._addresses = sorted({item.addr for item in self.items if item.addr is not None})
        self._functions = frozenset(item.func_addr for item in self.items if item.func_addr is not None)

    def __len__(self) -> int:
        return len(self.items)

    def has_address(self, addr: int) -> bool:
        index = _bisect(self._addresses, addr)
        return index < len(self._addresses) and self._addresses[index] == addr

    def has_function(self, start: int) -> bool:
        return start in self._functions or self.has_address(start)

    def has_address_in(self, ranges: Iterable[tuple[int, int]]) -> bool:
        """True if an item address lies in one of the ``(start, end)`` ranges."""
        for start, end in ranges:
            index = _bisect(self._addresses, start)
            if index < len(self._addresses) and self._addresses[index] < end:
                return True
        return False

    def has_located_items(self) -> bool:
        return bool(self._addresses)

    def result(self) -> LoadResult:
        return LoadResult(
            list(self.items), list(self._warnings), self._schema, self._skipped, image_base=self._image_base
        )


def _bisect(values: list[int], target: int) -> int:
    low, high = 0, len(values)
    while low < high:
        middle = (low + high) // 2
        if values[middle] < target:
            low = middle + 1
        else:
            high = middle
    return low


def _remember(
    bv: Any, raw: Any, result: LoadResult, token: Any, base: int | None, *, failure: _Failure | None = None
) -> Snapshot:
    snapshot = Snapshot(raw, result, token, base, failure=failure)
    with _SNAPSHOTS_GUARD:
        _bounded_put(_SNAPSHOTS, _session_id(bv), snapshot)
    return snapshot


def _remember_failure(bv: Any, raw: Any, token: Any, base: int | None, failure: _Failure) -> None:
    """Remember that ``raw`` cannot be read (an unusable snapshot, see :class:`Snapshot`)."""
    _remember(bv, raw, LoadResult([]), token, base, failure=failure)


def _cached(bv: Any, raw: Any, base: int | None) -> Snapshot | None:
    """The remembered decode of ``raw`` at ``base`` (never an unusable snapshot)."""
    with _SNAPSHOTS_GUARD:
        cached = _SNAPSHOTS.get(_session_id(bv))
    if cached is not None and not cached.unusable and cached.base == base and _same_value(cached.raw, raw):
        return cached
    return None


def _unusable(bv: Any, raw: Any, base: int | None) -> Snapshot | None:
    """The remembered failure to read ``raw`` at ``base``, or None."""
    with _SNAPSHOTS_GUARD:
        cached = _SNAPSHOTS.get(_session_id(bv))
    if cached is not None and cached.unusable and cached.base == base and _same_value(cached.raw, raw):
        return cached
    return None


def _relocated(result: LoadResult, base: int | None) -> tuple[LoadResult, int | None]:
    """``result`` moved to ``base`` and the base it was moved from (None: not moved)."""
    stored = result.image_base
    if stored is None or base is None or stored == base:
        return result, None
    return replace(result, items=relocate(result.items, base - stored), image_base=base), stored


def _newer_report(bv: Any, raw: Any, exc: ParseError, *, backup: bool) -> LoadReport:
    first = _first_report(bv, raw)
    backed_up = _backup(bv, raw, ORIGIN_UNREADABLE) if first and backup else False
    _protect(bv, raw)
    if first:
        get_logger(bv).log_error(f"the stored work list cannot be read ({exc}); it is left unchanged.")
    return LoadReport(error=str(exc), backed_up=backed_up, read_only=True, first=first)


def _load_document(
    bv: Any, layout: _Layout, base: int | None, token: Any, store_args: dict[str, Any]
) -> tuple[WorkListStore, LoadReport]:
    """The list kept as one document (the older single-document layout)."""
    raw = layout.legacy
    logger = get_logger(bv)
    cached = _cached(bv, layout, base)
    failed = _unusable(bv, layout, base) if cached is None else None
    moved_from = None
    try:
        if cached is not None:
            result = cached.result()
        elif failed is not None and failed.failure is not None:
            raise failed.failure.error()  # the same stored text: the same error, without parsing it again
        else:
            result, moved_from = _relocated(_decode_stored(raw), base)
    except NewerSchemaError as exc:
        _remember_failure(bv, layout, token, base, _Failure(exc))
        return WorkListStore(**store_args), _newer_report(bv, raw, exc, backup=True)
    except ParseError as exc:
        _remember_failure(bv, layout, token, base, _Failure(exc))
        first = _first_report(bv, raw)
        backed_up = _backup(bv, raw, ORIGIN_UNREADABLE) if first else False
        if first:
            logger.log_error(
                f"the stored work list cannot be read ({exc}); an empty list is used instead. "
                f"The stored data is kept under the metadata key '{BACKUP_METADATA_KEY}'."
            )
        return WorkListStore(**store_args), LoadReport(error=str(exc), backed_up=backed_up, first=first)
    noteworthy = bool(result.skipped or result.warnings or result.migrated or moved_from is not None)
    first = _first_report(bv, raw) if noteworthy else False
    backed_up = _backup(bv, raw, ORIGIN_UNREADABLE) if result.skipped and first else False
    if first:
        if result.skipped:
            logger.log_warn(
                f"{result.skipped} stored work items cannot be read and are left out; the stored "
                f"data is kept under the metadata key '{BACKUP_METADATA_KEY}'."
            )
        for message in result.warnings:
            logger.log_warn(message)
        if result.migrated:
            logger.log_info(
                f"read a schema {result.schema} work list; it is written in schema {CURRENT_SCHEMA} "
                "the next time it changes"
            )
        if moved_from is not None:
            logger.log_info(
                f"the image base changed from {moved_from:#x} to {base:#x}; the work item addresses were "
                "moved by the difference (they are saved that way with the next change)"
            )
    store = WorkListStore(result.items, **store_args)
    if cached is None:
        _remember(bv, layout, result, token, base)
    return store, LoadReport(result=result, backed_up=backed_up, first=first, relocated_from=moved_from)


def _load_items(
    bv: Any, layout: _Layout, base: int | None, token: Any, store_args: dict[str, Any]
) -> tuple[WorkListStore, LoadReport]:
    """The list kept one value per item."""
    logger = get_logger(bv)
    try:
        assembled, _, index_error = _assembled(bv, layout, base)
    except NewerSchemaError as exc:
        return WorkListStore(**store_args), _newer_report(bv, layout.index, exc, backup=False)
    warnings = assembled.warnings()
    if index_error is not None:
        warnings.append(f"the stored item order cannot be read ({index_error}); the items are listed oldest first")
    unreadable = {item_id: layout.values[item_id] for item_id in assembled.unreadable}
    result = LoadResult(assembled.items, warnings, CURRENT_SCHEMA, len(unreadable), image_base=base)
    moved_from = assembled.moved_from[0] if assembled.moved_from else None
    problems = (unreadable, index_error, assembled.moved_from, layout.legacy)
    noteworthy = bool(unreadable or index_error or assembled.moved_from or layout.legacy is not None)
    first = _first_report(bv, problems) if noteworthy else False
    backed_up = False
    copied = _copied(bv, problems) if unreadable else True
    if first:
        if unreadable:
            copied = False
            try:
                text = backup_document([], unreadable, base)
            except WorkListError as exc:
                logger.log_error(f"could not back up the stored work items that cannot be read: {exc}")
            else:
                _warn_inexact(bv, unreadable)
                backed_up = _backup(bv, text, ORIGIN_UNREADABLE)
                copied = backed_up or _is_backed_up(bv, text)
            _remember_copied(bv, problems, copied)
            newer = f" ({len(assembled.newer)} written by a newer Work List)" if assembled.newer else ""
            where = f"copied under the metadata key '{BACKUP_METADATA_KEY}'" if copied else "not copied to a backup"
            logger.log_warn(
                f"{len(unreadable)} stored work items cannot be read{newer} and are left out; they are kept "
                f"unchanged in the database and {where}."
            )
        for message in warnings:
            logger.log_warn(message)
        if assembled.moved_from:
            moved = ", ".join(f"{value:#x}" for value in assembled.moved_from)
            logger.log_info(
                f"the image base changed from {moved} to {base:#x}; the work item addresses were moved by "
                "the difference"
            )
        if layout.legacy is not None:
            _backup(bv, layout.legacy, ORIGIN_OLDER_VERSION)
            logger.log_warn(
                f"the metadata key '{METADATA_KEY}' holds a list written by an older Work List version next to "
                "the current list; it is kept as a backup (Restore Backup... brings its items back) and removed "
                "with the next change"
            )
    _remember(bv, layout, result, token, base)
    store = WorkListStore(result.items, **store_args)
    report = LoadReport(
        result=result,
        backed_up=backed_up,
        first=first,
        relocated_from=moved_from,
        kept_in_place=True,
        copied=copied,
    )
    return store, report


def load_store(
    bv: Any,
    *,
    clock: Callable[[], str] | None = None,
    id_factory: Callable[[], str] | None = None,
) -> tuple[WorkListStore, LoadReport]:
    """Read the stored list (lenient).  Never raises for bad stored data.

    An unreadable document gives an empty store; a partly readable one the
    readable items.  The stored data that cannot be read is backed up first (item
    values that cannot be read also stay where they are).  When the view's image
    base differs from the one an item was saved with, its addresses are moved by
    the difference.
    """
    store_args: dict[str, Any] = {"clock": clock, "id_factory": id_factory}
    token = _query(bv, REVISION_METADATA_KEY)  # before the layout, as in peek: a save in between leaves it stale
    layout = _read_layout(bv)
    if not layout.per_item and layout.legacy is None:
        return WorkListStore(**store_args), LoadReport()
    base = view_base(bv)
    if layout.per_item:
        return _load_items(bv, layout, base, token, store_args)
    return _load_document(bv, layout, base, token, store_args)


def save_store(bv: Any, store: WorkListStore) -> None:
    """Store the list, one value per item (refused while the stored list has a newer schema).

    Only the values of items that changed are written, values of deleted items are
    removed, and the index is rewritten when the order or the set of items changed
    or it has entries that cannot be used; values that cannot be read are left alone.  A list still kept as one document
    (the older single-document layout) is converted, and the document is kept as a
    backup.
    """
    layout = _read_layout(bv)
    _check_writable(bv, layout)
    base = view_base(bv)
    items = store.items()
    stored: dict[str, StoredItem] = {}
    keep: list[str] = []
    stored_index: IndexIds | None = None
    if layout.per_item:
        try:
            assembled, stored_index, _ = _assembled(bv, layout, base)
        except NewerSchemaError:
            raise _newer_error() from None
        stored, keep = assembled.stored, list(assembled.unreadable)
        if stored_index is not None and stored_index.dropped:
            stored_index = None  # entries that cannot be used: write a clean index, so they are not reported again
    elif layout.legacy is not None:
        try:
            _decode_stored(layout.legacy)  # a document of a newer version must not be converted
        except NewerSchemaError:
            raise _newer_error() from None
        except ParseError:
            pass  # unreadable: it is kept as a backup below
    plan = plan_save(items, stored, stored_index, base, keep=keep)
    removed = set(plan.removals)
    values = {key: value for key, value in layout.values.items() if key not in removed}
    values.update(plan.writes)
    if layout.per_item or layout.legacy is None:  # converting an older document is never refused
        size, before = _stored_size(values.values()), _stored_size(layout.values.values())
        if size > MAX_INPUT_BYTES and size > before:  # a list that shrinks can always be saved
            raise AdapterError(
                f"the work list would take {size} characters, more than can be exported or backed up "
                f"({MAX_INPUT_BYTES}); nothing was changed"
            )
    for item_id, text in plan.writes.items():
        bv.store_metadata(ITEM_METADATA_PREFIX + item_id, text)
    if plan.index is not None:
        bv.store_metadata(INDEX_METADATA_KEY, plan.index)
    for item_id in plan.removals:
        _remove(bv, ITEM_METADATA_PREFIX + item_id)
    changed = not plan.empty
    legacy = layout.legacy
    if legacy is not None:
        origin = ORIGIN_OLDER_VERSION if layout.per_item else ORIGIN_UPGRADE
        _backup(bv, legacy, origin)
        if _is_backed_up(bv, legacy):
            _remove(bv, METADATA_KEY)
            legacy = None
            changed = True
        else:
            get_logger(bv).log_error(
                f"the list in the metadata key '{METADATA_KEY}' could not be backed up, so it is left in place"
            )
    token = _query(bv, REVISION_METADATA_KEY)
    if changed or token is None:
        token = new_item_id()
        bv.store_metadata(REVISION_METADATA_KEY, token)
    now = _Layout(plan.index if plan.index is not None else layout.index, values, legacy)
    _remember(bv, now, LoadResult(items, skipped=len(keep), image_base=base), token, base)


def _stored_size(values: Iterable[Any]) -> int:
    """The characters the stored item values take (at least what a backup of their items takes)."""
    return sum(len(value) for value in values if isinstance(value, (str, bytes, bytearray)))


def revision_token(bv: Any) -> Any:
    """The token rewritten by every save that changed something (None before the first save)."""
    return _query(bv, REVISION_METADATA_KEY)


def peek(bv: Any) -> Snapshot | None:
    """Cached snapshot of the stored list, or None if there is none or it is unreadable.

    While the revision token is unchanged the stored values are not read at all,
    which keeps menu-state checks cheap for large lists.  Stored values that cannot
    be read are remembered as well, so the checks do not parse them again either.
    """
    token = _query(bv, REVISION_METADATA_KEY)
    base = view_base(bv)
    if token is not None:
        with _SNAPSHOTS_GUARD:
            cached = _SNAPSHOTS.get(_session_id(bv))
        if cached is not None and cached.base == base and _same_value(cached.token, token):
            return None if cached.unusable else cached
    layout = _read_layout(bv)
    if not layout.per_item and layout.legacy is None:
        return None
    failed = _unusable(bv, layout, base)
    if failed is not None and failed.failure is not None:
        if not _same_value(failed.token, token):
            _remember_failure(bv, layout, token, base, failed.failure)  # the next check takes the token path
        return None
    cached = _cached(bv, layout, base)
    if cached is not None:
        if not _same_value(cached.token, token):
            return _remember(bv, layout, cached.result(), token, base)
        return cached
    try:
        if layout.per_item:
            assembled, _, _ = _assembled(bv, layout, base)
            result = LoadResult(assembled.items, skipped=len(assembled.unreadable), image_base=base)
        else:
            result, _ = _relocated(_decode_stored(layout.legacy), base)
    except ParseError as exc:
        _remember_failure(bv, layout, token, base, _Failure(exc))
        return None
    return _remember(bv, layout, result, token, base)


# --------------------------------------------------------------- merge bases


def _entries(bv: Any) -> list[ExportEntry]:
    raw = _query(bv, EXPORTS_METADATA_KEY)
    if raw is None:
        return []
    try:
        return decode_export_index(raw)
    except ParseError as exc:
        get_logger(bv).log_warn(f"the list of recorded exports cannot be read ({exc}); it is started again")
        return []


def _record(bv: Any, items: Iterable[WorkItem], origin: str) -> str:
    entries_before = _entries(bv)
    listed = list(items)
    base = view_base(bv)
    revision = revision_of(listed, base)
    key = EXPORT_METADATA_PREFIX + revision
    if not _present(_query(bv, key)):
        # Text as it is (not \u escapes): the size limit then matches the UTF-8 size of a
        # JSON export, and read back as text it is limited by characters.
        bv.store_metadata(key, encode_document(listed, image_base=base, revision=revision, ensure_ascii=False))
    entry = ExportEntry(revision, utc_now(), len(listed), origin)
    entries, dropped = remember(entries_before, entry)
    bv.store_metadata(EXPORTS_METADATA_KEY, encode_export_index(entries))
    for old in dropped:
        _remove(bv, EXPORT_METADATA_PREFIX + old)
    return revision


def export_revisions(bv: Any, items: Iterable[WorkItem]) -> tuple[str, str | None]:
    """``(revision, base_revision)`` to write into an export of ``items``."""
    current = latest_merge(_entries(bv))
    legacy = None if current is not None else _legacy_base(bv)
    base_revision = current.revision if current is not None else (legacy.revision if legacy else None)
    return revision_of(items, view_base(bv)), base_revision


def record_export(bv: Any, items: Iterable[WorkItem]) -> str:
    """Remember an exported list as a possible merge base; returns its revision."""
    return _record(bv, items, "export")


def record_merge(bv: Any, items: Iterable[WorkItem]) -> str:
    """Remember the list of a merged file (the base the next exports name)."""
    return _record(bv, items, "merge")


def _load_snapshot(bv: Any, raw: Any) -> tuple[list[WorkItem], int | None] | None:
    """The items of a recorded list moved to the view's base, and the base it was recorded at."""
    try:
        decoded = _decode_stored(raw)
    except ParseError as exc:
        get_logger(bv).log_warn(f"a recorded export cannot be read ({exc}); it is ignored")
        return None
    moved, _ = _relocated(decoded, view_base(bv))
    return moved.items, decoded.image_base


def _legacy_base(bv: Any) -> BaseSnapshot | None:
    raw = _query(bv, BASE_METADATA_KEY)
    if raw is None:
        return None
    loaded = _load_snapshot(bv, raw)
    if loaded is None:
        return None
    items, recorded_at = loaded
    return BaseSnapshot(revision_of(items, view_base(bv)), tuple(items), "", "merge", recorded_at)


def merge_candidates(bv: Any) -> list[BaseSnapshot]:
    """Every recorded list that can serve as a merge base, newest first."""
    result = []
    for entry in _entries(bv):
        raw = _query(bv, EXPORT_METADATA_PREFIX + entry.revision)
        if raw is None:
            continue
        loaded = _load_snapshot(bv, raw)
        if loaded is not None:
            items, recorded_at = loaded
            result.append(BaseSnapshot(entry.revision, tuple(items), entry.saved, entry.origin, recorded_at))
    legacy = _legacy_base(bv)
    if legacy is not None and all(snapshot.revision != legacy.revision for snapshot in result):
        result.append(legacy)
    return result


def load_base(bv: Any) -> list[WorkItem]:
    """The list of the last merged file ([] if there is none)."""
    for snapshot in merge_candidates(bv):
        if snapshot.origin == "merge":
            return list(snapshot.items)
    return []


def save_base(bv: Any, items: Iterable[WorkItem]) -> None:
    """Record ``items`` as the last merged list (see :func:`record_merge`)."""
    record_merge(bv, items)


def relocate_incoming(bv: Any, result: LoadResult) -> tuple[list[WorkItem], int | None]:
    """The items of a read file moved to the view's image base, and the file's base if moved."""
    moved, stored = _relocated(result, view_base(bv))
    return moved.items, stored


# ------------------------------------------------------------------ locations


def _start_of(func: Any) -> int | None:
    try:
        start = func.start
    except Exception:
        return None
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        return None
    return int(start)


def _functions_containing(bv: Any, addr: int) -> list[Any]:
    try:
        return [func for func in (bv.get_functions_containing(addr) or []) if _start_of(func) is not None]
    except Exception:
        return []


def _choose(functions: list[Any], addr: int) -> Any:
    """The function at ``addr``, else the nearest starting below it, else the lowest."""
    by_start: dict[int, Any] = {}
    for func in functions:
        by_start.setdefault(_start_of(func), func)  # type: ignore[arg-type]
    starts = sorted(by_start)
    if not starts:
        return None
    if addr in by_start:
        return by_start[addr]
    below = [start for start in starts if start <= addr]
    return by_start[below[-1] if below else starts[0]]


def containing_function(bv: Any, addr: int) -> Any:
    """The function :func:`function_start` picks for ``addr`` (None outside functions)."""
    return _choose(_functions_containing(bv, addr), addr)


def function_start(bv: Any, addr: int) -> int | None:
    """Start of the function containing ``addr``.

    With several candidates the function starting at ``addr`` wins, then the
    nearest one starting below it, then the lowest start.
    """
    func = _choose(_functions_containing(bv, addr), addr)
    return _start_of(func) if func is not None else None


def parse_location(bv: Any, text: str, here: int = 0) -> int | None:
    """An address typed by the user: empty means none, else hex, a symbol or an expression.

    Binary Ninja's expression parser (``bv.parse_expression``) is tried first, so
    ``main``, ``main+0x10`` or ``.text`` work as in the Go To dialog; without it the
    text must be hexadecimal.  Raises :class:`ValidationError`.
    """
    if not isinstance(text, str):
        raise ValidationError(f"address must be text, not {type(text).__name__}")
    if not text.strip():
        return None
    parser = getattr(bv, "parse_expression", None)
    if callable(parser):
        try:
            value = parser(text.strip(), here)
        except Exception:
            value = None
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_ADDRESS:
            return int(value)
    try:
        return parse_address(text, "address")
    except ValidationError:
        raise ValidationError(
            f"address {describe(text.strip())} is not a hexadecimal address, symbol or expression"
        ) from None


def location_of(bv: Any, addr: int) -> tuple[int, int | None]:
    """``(address, function start or None)`` for a new item at ``addr``."""
    return int(addr), function_start(bv, addr)


def function_ranges(func: Any) -> list[tuple[int, int]]:
    """The ``(start, end)`` address ranges of a function (end exclusive)."""
    try:
        ranges = list(func.address_ranges)
    except Exception:
        ranges = []
    result = []
    for entry in ranges:
        start = getattr(entry, "start", None)
        end = getattr(entry, "end", None)
        if start is None and isinstance(entry, tuple) and len(entry) == 2:
            start, end = entry
        if isinstance(start, int) and isinstance(end, int) and 0 <= start < end:
            result.append((int(start), int(end)))
    return result


POLL_INTERVAL = 64
"""Lookups between two calls of the ``poll`` callback of the name lookups below."""


def _poll_every(poll: Callable[[], None] | None, count: int) -> None:
    """Call ``poll`` (which may raise to stop the work) once every :data:`POLL_INTERVAL` steps."""
    if poll is not None and count % POLL_INTERVAL == 0:
        poll()


def function_names(
    bv: Any, addresses: Iterable[int | None], *, poll: Callable[[], None] | None = None
) -> dict[int, str]:
    """Names of the functions starting at ``addresses``.

    ``poll`` is called every :data:`POLL_INTERVAL` lookups; it may raise (for example
    when the user cancelled the task) to stop the lookups.
    """
    wanted = sorted({addr for addr in addresses if isinstance(addr, int)})[:MAX_NAME_LOOKUPS]
    names: dict[int, str] = {}
    for count, addr in enumerate(wanted):
        _poll_every(poll, count)
        try:
            func = bv.get_function_at(addr)
            name = getattr(func, "name", None) if func is not None else None
        except Exception:
            continue
        if isinstance(name, str) and name.strip():
            names[addr] = name
    return names


def resolve_functions(
    bv: Any, items: Iterable[WorkItem], *, poll: Callable[[], None] | None = None
) -> dict[str, int]:
    """Function starts of the items that have an address but no function address.

    ``poll`` works as in :func:`function_names`.
    """
    result: dict[str, int] = {}
    for count, item in enumerate(items):
        _poll_every(poll, count)
        if item.func_addr is None and item.addr is not None and len(result) < MAX_NAME_LOOKUPS:
            start = function_start(bv, item.addr)
            if start is not None:
                result[item.id] = start
    return result


def address_names(
    bv: Any,
    items: Iterable[WorkItem],
    function_names_: dict[int, str],
    resolved: dict[str, int],
    *,
    poll: Callable[[], None] | None = None,
) -> dict[int, str]:
    """Display names of item addresses: ``function+offset`` inside a function, else the symbol.

    ``poll`` works as in :func:`function_names`.
    """
    result: dict[int, str] = {}
    for count, item in enumerate(items):
        _poll_every(poll, count)
        addr = item.addr
        if addr is None or addr in result or len(result) >= MAX_NAME_LOOKUPS:
            continue
        start = item.func_addr if item.func_addr is not None else resolved.get(item.id)
        if start is not None and start in function_names_:
            if addr != start and start < addr:
                result[addr] = f"{function_names_[start]}+{addr - start:#x}"
            continue
        try:
            symbol = bv.get_symbol_at(addr)
            name = getattr(symbol, "name", None) if symbol is not None else None
        except Exception:
            continue
        if isinstance(name, str) and name.strip():
            result[addr] = name
    return result


def module_name(bv: Any) -> str:
    """Base name of the analysed file, for report titles and default file names."""
    file = getattr(bv, "file", None)
    for attribute in ("original_filename", "filename"):
        candidate = getattr(file, attribute, None)
        if isinstance(candidate, str) and candidate.strip():
            name = os.path.basename(candidate.strip().replace("\\", "/"))
            if name:
                return name
    return "binary"


def navigate(bv: Any, addr: int) -> bool:
    """Show ``addr`` in the UI; False if the view cannot navigate (headless)."""
    try:
        return bool(bv.navigate(bv.view, addr))
    except Exception:
        return False


# ----------------------------------------------------------------------- tags


@dataclass(frozen=True)
class TagSyncSummary:
    added: int = 0
    removed: int = 0
    unchanged: int = 0
    skipped: int = 0
    """Addresses that should have a tag but are not valid in the view."""


def ensure_tag_type(bv: Any) -> Any:
    tag_type = bv.get_tag_type(TAG_TYPE_NAME)
    if tag_type is None:
        tag_type = bv.create_tag_type(TAG_TYPE_NAME, TAG_ICON)
    return tag_type


def _is_ours(tag: Any) -> bool:
    try:
        return tag.type.name == TAG_TYPE_NAME
    except Exception:
        return False


def _texts(tags: Iterable[Any]) -> list[str]:
    return [str(tag.data) for tag in tags if _is_ours(tag)]


@dataclass
class _Placement:
    """Our tags at one address: data tags and address tags per function."""

    data: list[str]
    functions: list[tuple[Any, list[str]]]
    target: Any

    def count(self) -> int:
        return len(self.data) + sum(len(texts) for _, texts in self.functions)

    def matches(self, wanted: list[str]) -> bool:
        expected = sorted(wanted)
        if self.target is None:
            return sorted(self.data) == expected and not any(texts for _, texts in self.functions)
        others = [texts for func, texts in self.functions if func is not self.target]
        mine = next((texts for func, texts in self.functions if func is self.target), [])
        return not self.data and not any(others) and sorted(mine) == expected


def _placement(bv: Any, addr: int) -> _Placement:
    functions = _functions_containing(bv, addr)
    try:
        data = _texts(bv.get_tags_at(addr, False))
    except Exception:
        data = []
    tagged = []
    for func in functions:
        try:
            texts = _texts(func.get_tags_at(addr, auto=False))
        except Exception:
            texts = []
        tagged.append((func, texts))
    return _Placement(data, tagged, _choose(functions, addr))


def _tagged_addresses(bv: Any) -> set[int]:
    """Every address that carries a tag of our type (data, address or function tags)."""
    tag_type = bv.get_tag_type(TAG_TYPE_NAME)
    if tag_type is None:
        return set()
    by_type = getattr(bv, "tags_by_type", None)
    pairs = by_type(tag_type) if callable(by_type) else bv.get_tags(False)
    return {int(addr) for addr, tag in pairs if _is_ours(tag)}


@contextlib.contextmanager
def _undo_group(bv: Any) -> Iterator[None]:
    transaction = getattr(bv, "undoable_transaction", None)
    if not callable(transaction):
        yield
        return
    with transaction():
        yield


@contextlib.contextmanager
def _untracked(bv: Any) -> Iterator[None]:
    """Apply tag changes without adding them to the undo history.

    The tags are derived from the list, and changes of the list are not part of the
    undo history; an undoable tag change could be undone without its list change,
    leaving tags that disagree with the list.  The changes are recorded with
    ``begin_undo_actions`` and then forgotten (kept, but not undoable); on an error or
    a cancellation they are reverted instead.  Views without these APIs fall back to
    one undo step (``undoable_transaction``).
    """
    begin = getattr(bv, "begin_undo_actions", None)
    forget = getattr(bv, "forget_undo_actions", None)
    revert = getattr(bv, "revert_undo_actions", None)
    if not (callable(begin) and callable(forget) and callable(revert)):
        with _undo_group(bv):
            yield
        return
    state = begin()
    try:
        yield
    except BaseException:
        revert(state)
        raise
    forget(state)


def sync_tags(
    bv: Any,
    items: Iterable[WorkItem],
    addresses: Iterable[int] | None = None,
    *,
    is_cancelled: Callable[[], bool] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> TagSyncSummary:
    """Make the user tags of type "Work List" match the open items.

    Every open item with an address gets one tag there (see
    :func:`~.core.tags.tag_text`): an address tag of the function containing the
    address (so it shows in disassembly, graph and IL views), or a data tag
    where no function contains it.  Tags of this type at other addresses, and
    tags of the wrong kind, are removed.  With ``addresses`` only those addresses
    are updated.  Addresses whose tags are already right are not touched.  The
    changes are not added to the undo history (see :func:`_untracked`), so Undo
    cannot make the tags disagree with the list; a cancelled synchronisation
    reverts its changes.  ``is_cancelled`` is polled and ``progress(done, total)``
    reported while the tags are read (the first half) and while they are changed
    (the second half).
    """
    plan = plan_tags(items)
    if addresses is None:
        targets = sorted(set(plan) | _tagged_addresses(bv))
    else:
        targets = sorted({int(addr) for addr in addresses if isinstance(addr, int) and not isinstance(addr, bool)})
    placements: dict[int, _Placement] = {}
    for index, addr in enumerate(targets):
        if is_cancelled is not None and is_cancelled():
            raise SyncCancelled("tag synchronisation cancelled")  # nothing was changed yet
        if progress is not None:
            progress(index, 2 * len(targets))
        placements[addr] = _placement(bv, addr)
    pending = [addr for addr in targets if not placements[addr].matches(plan.get(addr, []))]
    pending_set = set(pending)
    unchanged = sum(1 for addr in targets if plan.get(addr) and addr not in pending_set)
    if not pending:
        return TagSyncSummary(unchanged=unchanged)
    added = removed = skipped = 0
    with _untracked(bv):
        if any(plan.get(addr) for addr in pending):
            ensure_tag_type(bv)
        for index, addr in enumerate(pending):
            if is_cancelled is not None and is_cancelled():
                raise SyncCancelled("tag synchronisation cancelled")
            if progress is not None:
                progress(len(pending) + index, 2 * len(pending))
            placement = placements[addr]
            if placement.data:
                bv.remove_user_data_tags_of_type(addr, TAG_TYPE_NAME)
            for func, texts in placement.functions:
                if texts:
                    func.remove_user_address_tags_of_type(addr, TAG_TYPE_NAME)
            removed += placement.count()
            wanted = plan.get(addr, [])
            if not wanted:
                continue
            if not bv.is_valid_offset(addr):
                skipped += 1
                continue
            for text in wanted:
                if placement.target is not None:
                    placement.target.add_tag(TAG_TYPE_NAME, text, addr)
                else:
                    bv.add_tag(addr, TAG_TYPE_NAME, text, user=True)
                added += 1
    return TagSyncSummary(added=added, removed=removed, unchanged=unchanged, skipped=skipped)


# ---------------------------------------------------------------------- files


def read_file_bytes(path: str, limit: int = MAX_INPUT_BYTES) -> bytes:
    """Read at most ``limit`` bytes; larger files raise ParseError."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise AdapterError(f"cannot read {path}: {exc.strerror or exc}") from None
    if len(data) > limit:
        raise ParseError(f"{os.path.basename(path)} is larger than {limit} bytes")
    return data


def detect_format(path: str, text: str) -> str:
    """``"json"`` or ``"csv"``: by extension, else by the first character."""
    extension = os.path.splitext(path)[1].lower()
    if extension == ".json":
        return "json"
    if extension == ".csv":
        return "csv"
    return "json" if text.lstrip().startswith("{") else "csv"


def fallback_encodings() -> tuple[str, ...]:
    """Encodings tried for CSV files that are not UTF-8: the system code page, then cp1252."""
    candidates = []
    with contextlib.suppress(Exception):
        candidates.append(locale.getpreferredencoding(False))
    candidates.extend(FALLBACK_ENCODINGS)
    result: list[str] = []
    for name in candidates:
        try:
            canonical = codecs.lookup(name).name
        except (LookupError, TypeError):
            continue
        if canonical not in result and not canonical.startswith("utf"):
            result.append(canonical)
    return tuple(result)


def read_items_file(
    path: str,
    *,
    formula_guard: bool = True,
    id_factory: Callable[[], str] | None = new_item_id,
    encodings: Iterable[str] | None = None,
) -> LoadResult:
    """Items of a Work List JSON or CSV file (lenient: bad entries become warnings).

    ``id_factory`` gives ids to CSV rows without one (None: such rows are
    skipped).  CSV files that are not UTF-8 are read with ``encodings`` (default:
    :func:`fallback_encodings`).
    """
    data = read_file_bytes(path)
    name = os.path.basename(path)
    try:
        text: str | None = decode_text(data, what=name)
    except ParseError:
        if os.path.splitext(path)[1].lower() == ".json":
            raise
        text = None  # not UTF-8: only CSV may use another encoding
    if text is not None and detect_format(path, text) == "json":
        return load_json(text, strict=False)
    chosen = fallback_encodings() if encodings is None else tuple(encodings)
    try:
        return load_csv(data, strict=False, formula_guard=formula_guard, id_factory=id_factory, encodings=chosen)
    except ParseError as exc:
        raise ParseError(f"{name}: {exc}") from None


_TEMPORARY_ATTEMPTS = 100
_TEMPORARY_PREFIX = ".work-list-"
_TEMPORARY_SUFFIX = ".tmp"


def _create_temporary(directory: str) -> tuple[int, str]:
    """Open a new temporary file in ``directory`` the way ``open(path, "wb")`` creates one.

    Its permissions are 0o666 minus the umask (applied by the system), like any
    file the user creates; ``tempfile.mkstemp`` would always make it 0o600.
    ``O_EXCL`` guarantees that the returned name is a file this call created.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0) | getattr(os, "O_CLOEXEC", 0)
    for _ in range(_TEMPORARY_ATTEMPTS):
        name = os.path.join(directory, f"{_TEMPORARY_PREFIX}{secrets.token_hex(8)}{_TEMPORARY_SUFFIX}")
        try:
            return os.open(name, flags, 0o666), name
        except FileExistsError:
            continue
    raise AdapterError(f"cannot create a temporary file in {directory}")


def _discard_temporary(path: str, directory: str) -> None:
    """Delete the temporary file write_text_file created a moment ago, and nothing else.

    This is the only place where Work List deletes a file; the allowlist in
    tests/test_engineering_rules.py keeps it that way.  write_text_file calls it
    only with the name _create_temporary returned for this very write (a new file,
    thanks to ``O_EXCL``, never a file of the user).  As a second safeguard, a path
    that is not directly inside ``directory`` or not named like such a temporary
    file (``.work-list-<random>.tmp``) is left alone.
    """
    name = os.path.basename(path)
    if os.path.dirname(path) != directory:
        return
    if not (name.startswith(_TEMPORARY_PREFIX) and name.endswith(_TEMPORARY_SUFFIX)):
        return
    with contextlib.suppress(OSError):  # copymode may have made it read-only, which Windows cannot delete
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    with contextlib.suppress(OSError):
        os.unlink(path)


def write_text_file(path: str, text: str, *, bom: bool = False) -> None:
    """Write UTF-8 text atomically (temporary file in the same folder, then rename).

    A new file gets the permissions ``open`` would give it; a file that is replaced
    keeps its permissions.
    """
    directory = os.path.dirname(os.path.abspath(path))
    data = (UTF8_BOM if bom else b"") + text.encode("utf-8")
    handle, temporary = _create_temporary(directory)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.exists(path):
            with contextlib.suppress(OSError):
                shutil.copymode(path, temporary)
        os.replace(temporary, path)
    except BaseException:
        _discard_temporary(temporary, directory)  # only the file created above
        raise
