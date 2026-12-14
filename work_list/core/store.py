"""In-memory work list: CRUD, filtering, sorting and the versioned JSON document.

Document layout (schema 2, the current one)::

    {"format": "work-list", "schema": 2, "items": [<WorkItem.to_dict()>, ...]}

Optional schema-2 header keys: ``image_base`` (the image base the addresses refer
to, so a rebased view can move them), ``revision`` (the content revision of an
exported list, see :mod:`.lineage`) and ``base_revision`` (the revision of the list
the exporting copy last merged).  Readers that do not know them ignore them.

Schema 1 documents (``{"version": 1, "items": [...]}`` with ``address``,
``function``, ``state``, numeric ``priority``, ``assignee``, comma-separated
``tags``, ``note`` and a Unix ``timestamp`` per item) are upgraded on load.

Decoding is defensive: size, nesting depth, integer length and item count are
capped, duplicate JSON keys are rejected, and every problem raises
:class:`~.errors.ParseError`.  In lenient mode (``strict=False``) invalid items are
skipped and reported as warnings instead.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Callable, Iterable, Iterator, Mapping

from .errors import (
    CapacityError,
    DuplicateIdError,
    NewerSchemaError,
    NotFoundError,
    ParseError,
    SchemaError,
    ValidationError,
    WorkListError,
)
from .models import (
    EDITABLE_FIELDS,
    FIELD_NAMES,
    MAX_OWNER_LENGTH,
    Priority,
    Status,
    WorkItem,
    describe,
    format_address,
    new_item_id,
    normalize_timestamp,
    parse_address,
    timestamp_from_epoch,
    utc_now,
    validate_address,
    validate_id,
)
from .reader import MAX_INPUT_BYTES, decode_text

__all__ = [
    "CURRENT_SCHEMA",
    "FORMAT_NAME",
    "MAX_ITEMS",
    "MAX_JSON_DEPTH",
    "SORT_KEYS",
    "Filter",
    "ImportSummary",
    "LoadResult",
    "REVISION_PATTERN",
    "Sort",
    "WorkListStore",
    "decode_document",
    "encode_document",
    "load_document_object",
    "migrate_document",
    "parse_json",
    "upgrade_item_v1",
]

FORMAT_NAME = "work-list"
CURRENT_SCHEMA = 2
MAX_ITEMS = 100_000
MAX_JSON_DEPTH = 32
MAX_WARNINGS = 50
MAX_SEARCH_LENGTH = 1024
_MAX_INT_DIGITS = 24
_MAX_FLOAT_LENGTH = 64
_MAX_FILTER_VALUES = 64
_MAX_ID_ATTEMPTS = 16
_MAX_FUNCTION_NAME_LENGTH = 1024

REVISION_PATTERN = re.compile(r"[0-9a-f]{8,64}", re.ASCII)
"""Revisions are 8 to 64 lowercase hex digits."""

Clock = Callable[[], str]
IdFactory = Callable[[], str]


# ------------------------------------------------------------------- results


@dataclass(frozen=True)
class LoadResult:
    """Outcome of decoding a document: the items plus what had to be skipped.

    ``columns`` is the set of item fields the input provided (None: all of them,
    as in every JSON document; a CSV file may lack columns).  ``image_base``,
    ``revision`` and ``base_revision`` are the optional document header values.
    ``encoding`` names the fallback encoding used when the bytes were not UTF-8.
    """

    items: list[WorkItem]
    warnings: list[str] = field(default_factory=list)
    schema: int = CURRENT_SCHEMA
    skipped: int = 0
    columns: frozenset[str] | None = None
    image_base: int | None = None
    revision: str | None = None
    base_revision: str | None = None
    encoding: str | None = None

    @property
    def migrated(self) -> bool:
        """True when the input used an older schema and was upgraded."""
        return self.schema != CURRENT_SCHEMA


@dataclass(frozen=True)
class ImportSummary:
    """Ids handled by :meth:`WorkListStore.add_new`."""

    added: list[str]
    unchanged: list[str]
    conflicting: list[str]


class _Diagnostics:
    """Collects warnings (capped) and counts skipped items during a lenient load."""

    __slots__ = ("_messages", "_dropped", "skipped")

    def __init__(self) -> None:
        self._messages: list[str] = []
        self._dropped = 0
        self.skipped = 0

    def warn(self, message: str) -> None:
        if len(self._messages) < MAX_WARNINGS:
            self._messages.append(message)
        else:
            self._dropped += 1

    def messages(self) -> list[str]:
        if self._dropped:
            return self._messages + [f"... and {self._dropped} more warnings"]
        return list(self._messages)


# ------------------------------------------------------------ filter / sort


def _member_set(enum_type: Any, value: Any, name: str) -> frozenset[Any] | None:
    if value is None:
        return None
    if isinstance(value, (enum_type, str)):
        return frozenset({enum_type.parse(value)})
    try:
        members = list(_bounded(value, name))
    except TypeError:
        raise ValidationError(f"{name} filter must be a value or a collection of values") from None
    if not members:
        return None
    return frozenset(enum_type.parse(member) for member in members)


def _bounded(values: Iterable[Any], name: str) -> Iterator[Any]:
    for index, value in enumerate(values):
        if index >= _MAX_FILTER_VALUES:
            raise ValidationError(f"{name} filter has more than {_MAX_FILTER_VALUES} values")
        yield value


def _text_criterion(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} filter must be a string, not {type(value).__name__}")
    if len(value) > limit:
        raise ValidationError(f"{name} filter is longer than {limit} characters")
    return value.strip().casefold()


@dataclass(frozen=True)
class Filter:
    """Criteria an item must all meet (unset criteria match everything).

    * ``status`` / ``priority``: a member, its name/value/label, or a collection of
      them (the item must have one of them).
    * ``owner``: case-insensitive exact match; ``""`` selects unassigned items.
    * ``label``: one label or a collection; the item must carry all of them
      (case-insensitive).
    * ``function``: text that must occur (case-insensitively) in the name of the
      item's function.
    * ``search_text``: whitespace-separated terms that must all occur
      (case-insensitively) in the id, title, owner, notes, labels, status and
      priority (values and display names), the hex addresses or the function name
      of the item.

    Function names are not part of an item: :meth:`matches` and :meth:`apply`
    take them from the caller.  The fields hold the normalised criteria after
    construction.
    """

    status: Any = None
    priority: Any = None
    owner: Any = None
    label: Any = None
    search_text: Any = None
    function: Any = None

    def __post_init__(self) -> None:
        put = object.__setattr__
        put(self, "status", _member_set(Status, self.status, "status"))
        put(self, "priority", _member_set(Priority, self.priority, "priority"))
        if self.owner is not None:
            put(self, "owner", _text_criterion(self.owner, "owner", MAX_OWNER_LENGTH * 4))
        if self.label is not None:
            raw = [self.label] if isinstance(self.label, str) else self.label
            try:
                labels = [_text_criterion(entry, "label", 256) for entry in _bounded(raw, "label")]
            except TypeError:
                raise ValidationError("label filter must be a string or a collection of strings") from None
            labels = [entry for entry in labels if entry]
            put(self, "label", frozenset(labels) if labels else None)
        if self.search_text is not None:
            terms = tuple(_text_criterion(self.search_text, "search", MAX_SEARCH_LENGTH).split())
            put(self, "search_text", terms or None)
        if self.function is not None:
            put(self, "function", _text_criterion(self.function, "function", _MAX_FUNCTION_NAME_LENGTH) or None)

    @property
    def is_empty(self) -> bool:
        return all(
            value is None
            for value in (self.status, self.priority, self.owner, self.label, self.search_text, self.function)
        )

    def matches(self, item: WorkItem, function_name: str = "") -> bool:
        """True if ``item`` (whose function is called ``function_name``) meets every criterion."""
        if self.status is not None and item.status not in self.status:
            return False
        if self.priority is not None and item.priority not in self.priority:
            return False
        if self.owner is not None and item.owner.casefold() != self.owner:
            return False
        if self.label is not None and not self.label <= {label.casefold() for label in item.labels}:
            return False
        if self.function is not None and self.function not in function_name.casefold():
            return False
        if self.search_text is not None:
            haystack = _haystack(item, function_name)
            return all(term in haystack for term in self.search_text)
        return True

    def apply(
        self, items: Iterable[WorkItem], function_name_of: Callable[[WorkItem], str] | None = None
    ) -> list[WorkItem]:
        """The matching items; ``function_name_of`` gives the function name of an item."""
        if function_name_of is None:
            return [item for item in items if self.matches(item)]
        return [item for item in items if self.matches(item, function_name_of(item) or "")]


def _haystack(item: WorkItem, function_name: str = "") -> str:
    parts = [item.id, item.title, item.owner, item.notes, *item.labels]
    parts += [item.status.value, item.status.label, item.priority.value, item.priority.label]
    parts += [format_address(item.addr), format_address(item.func_addr), function_name]
    return "\n".join(parts).casefold()


SORT_KEYS: tuple[str, ...] = (
    "id",
    "title",
    "addr",
    "func_addr",
    "status",
    "priority",
    "owner",
    "created",
    "updated",
)

_SORT_VALUE: Any = MappingProxyType(
    {
        "id": lambda item: item.id,
        "title": lambda item: (item.title.casefold(), item.title),
        "addr": lambda item: item.addr,
        "func_addr": lambda item: item.func_addr,
        "status": lambda item: item.status.rank,
        "priority": lambda item: item.priority.rank,
        "owner": lambda item: (item.owner.casefold(), item.owner),
        "created": lambda item: item.created,
        "updated": lambda item: item.updated,
    }
)
_SORT_MISSING: Any = MappingProxyType(
    {
        "addr": lambda item: item.addr is None,
        "func_addr": lambda item: item.func_addr is None,
        "owner": lambda item: not item.owner,
        "created": lambda item: not item.created,
        "updated": lambda item: not item.updated,
    }
)


def _parse_sort_key(value: Any) -> tuple[str, bool]:
    if not isinstance(value, str):
        raise ValidationError(f"sort keys must be strings, not {type(value).__name__}")
    text = value.strip().lower()
    descending = text.startswith("-")
    name = text[1:] if descending else text
    if name not in _SORT_VALUE:
        raise ValidationError(f"unknown sort key {describe(value)}; expected one of: " + ", ".join(SORT_KEYS))
    return name, descending


def _tie_break(item: WorkItem) -> tuple[bool, str, str]:
    return (not item.created, item.created, item.id)


@dataclass(frozen=True)
class Sort:
    """Ordering of items.

    ``key`` is one of :data:`SORT_KEYS` or a sequence of them (most significant
    first); a ``-`` prefix sorts that key in descending order and ``reverse``
    flips every key.  Status and priority sort by rank, text case-insensitively.
    Items without a value for a key (no address, no owner, unknown timestamp) come
    last in either direction.  Ties are broken by creation time, then id, so the
    order is fully deterministic.  After construction ``key`` is a tuple.
    """

    key: Any = "created"
    reverse: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.reverse, bool):
            raise ValidationError("reverse must be True or False")
        raw = [self.key] if isinstance(self.key, str) else self.key
        try:
            keys = [_parse_sort_key(entry) for entry in _bounded(raw, "sort")]
        except TypeError:
            raise ValidationError("sort key must be a string or a sequence of strings") from None
        if not keys:
            raise ValidationError("at least one sort key is required")
        object.__setattr__(self, "key", tuple(("-" if desc else "") + name for name, desc in keys))

    def apply(self, items: Iterable[WorkItem]) -> list[WorkItem]:
        result = sorted(items, key=_tie_break)
        for entry in reversed(self.key):
            name, descending = _parse_sort_key(entry)
            descending = descending != self.reverse
            missing = _SORT_MISSING.get(name)
            if missing is None:
                result.sort(key=_SORT_VALUE[name], reverse=descending)
                continue
            present = [item for item in result if not missing(item)]
            absent = [item for item in result if missing(item)]
            present.sort(key=_SORT_VALUE[name], reverse=descending)
            result = present + absent
        return result


# --------------------------------------------------------------------- store


class WorkListStore:
    """Ordered collection of :class:`WorkItem` objects keyed by id.

    ``clock`` returns the current time as a timestamp string and ``id_factory`` a
    new id; both are injectable for deterministic tests.  Items are immutable, so
    the store hands out its own objects without copying.
    """

    __slots__ = ("_items", "_clock", "_id_factory", "_max_items")

    def __init__(
        self,
        items: Iterable[WorkItem] = (),
        *,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
        max_items: int = MAX_ITEMS,
    ) -> None:
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 0:
            raise ValueError("max_items must be a non-negative integer")
        self._clock: Clock = clock if clock is not None else utc_now
        self._id_factory: IdFactory = id_factory if id_factory is not None else new_item_id
        self._max_items = max_items
        self._items: dict[str, WorkItem] = _build_index(items, max_items)

    # -- container protocol ----------------------------------------------------

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[WorkItem]:
        return iter(list(self._items.values()))

    def __contains__(self, item_id: object) -> bool:
        return isinstance(item_id, str) and item_id in self._items

    def __repr__(self) -> str:
        return f"<WorkListStore {len(self._items)} items>"

    @property
    def max_items(self) -> int:
        return self._max_items

    def items(self) -> list[WorkItem]:
        return list(self._items.values())

    def ids(self) -> list[str]:
        return list(self._items)

    # -- helpers -----------------------------------------------------------------

    def _now(self) -> str:
        stamp = normalize_timestamp(self._clock(), "clock value")
        if not stamp:
            raise ValidationError("the clock returned an empty timestamp")
        return stamp

    def _fresh_id(self) -> str:
        for _ in range(_MAX_ID_ATTEMPTS):
            candidate = validate_id(self._id_factory())
            if candidate not in self._items:
                return candidate
        raise WorkListError(f"could not generate an unused item id in {_MAX_ID_ATTEMPTS} attempts")

    def _check_room(self, extra: int) -> None:
        if len(self._items) + extra > self._max_items:
            raise CapacityError(f"a work list holds at most {self._max_items} items")

    # -- CRUD --------------------------------------------------------------------

    def create(
        self,
        title: str,
        *,
        addr: int | None = None,
        func_addr: int | None = None,
        status: Status | str = Status.TODO,
        priority: Priority | str = Priority.MEDIUM,
        owner: str = "",
        labels: Iterable[str] = (),
        notes: str = "",
        item_id: str | None = None,
    ) -> WorkItem:
        """Create, store and return a new item stamped with the current time."""
        self._check_room(1)
        if item_id is None:
            item_id = self._fresh_id()
        elif validate_id(item_id) in self._items:
            raise DuplicateIdError(f"an item with id {item_id!r} already exists")
        now = self._now()
        item = WorkItem(
            id=item_id,
            title=title,
            addr=addr,
            func_addr=func_addr,
            status=status,
            priority=priority,
            owner=owner,
            labels=labels,  # type: ignore[arg-type]  (any iterable; normalised by WorkItem)
            notes=notes,
            created=now,
            updated=now,
        )
        self._items[item.id] = item
        return item

    def add(self, item: WorkItem) -> WorkItem:
        """Store an existing item unchanged (its id must be new)."""
        _require_item(item)
        if item.id in self._items:
            raise DuplicateIdError(f"an item with id {item.id!r} already exists")
        self._check_room(1)
        self._items[item.id] = item
        return item

    def get(self, item_id: str) -> WorkItem:
        item = self.find(item_id)
        if item is None:
            raise NotFoundError(f"no work item has the id {describe(item_id)}")
        return item

    def find(self, item_id: str) -> WorkItem | None:
        return self._items.get(item_id) if isinstance(item_id, str) else None

    def update(self, item_id: str, **changes: Any) -> WorkItem:
        """Change editable fields of an item.

        A change that leaves the content as it was returns the stored item
        untouched.  Otherwise ``updated`` becomes the current time (never earlier
        than the previous value).
        """
        current = self.get(item_id)
        for name in changes:
            if name not in EDITABLE_FIELDS:
                if name in FIELD_NAMES:
                    raise ValidationError(f"field {name!r} cannot be changed")
                raise ValidationError(f"unknown field {describe(name)}")
        candidate = replace(current, **changes)
        if candidate == current:
            return current
        now = self._now()
        candidate = replace(candidate, updated=max(now, current.updated))
        self._items[current.id] = candidate
        return candidate

    def delete(self, item_id: str) -> WorkItem:
        item = self.get(item_id)
        del self._items[item.id]
        return item

    def upsert(self, item: WorkItem) -> WorkItem:
        """Replace the item with the same id in place, or append it."""
        _require_item(item)
        if item.id not in self._items:
            self._check_room(1)
        self._items[item.id] = item
        return item

    def replace_all(self, items: Iterable[WorkItem]) -> None:
        """Replace the whole content atomically (nothing changes on error)."""
        self._items = _build_index(items, self._max_items)

    def clear(self) -> None:
        self._items = {}

    def add_new(self, items: Iterable[WorkItem]) -> ImportSummary:
        """Add the items whose ids are not in the store; never change existing ones.

        Items whose id exists with the same content are reported as unchanged, with
        different content as conflicting.  All-or-nothing: on error nothing is added.
        """
        incoming = list(_build_index(items, MAX_ITEMS).values())
        added = [item for item in incoming if item.id not in self._items]
        self._check_room(len(added))
        unchanged, conflicting = [], []
        for item in incoming:
            existing = self._items.get(item.id)
            if existing is None:
                continue
            (unchanged if existing.same_content(item) else conflicting).append(item.id)
        for item in added:
            self._items[item.id] = item
        return ImportSummary([item.id for item in added], unchanged, conflicting)

    # -- queries -----------------------------------------------------------------

    def filter(
        self,
        criteria: Filter | None = None,
        *,
        function_name_of: Callable[[WorkItem], str] | None = None,
        **kwargs: Any,
    ) -> list[WorkItem]:
        """Items matching ``criteria`` or the keyword criteria of :class:`Filter`."""
        if criteria is not None and kwargs:
            raise TypeError("pass either a Filter or keyword criteria, not both")
        if criteria is None:
            criteria = Filter(**kwargs)
        elif not isinstance(criteria, Filter):
            raise TypeError(f"criteria must be a Filter, not {type(criteria).__name__}")
        return criteria.apply(self._items.values(), function_name_of)

    def sort(
        self, key: Any = "created", reverse: bool = False, items: Iterable[WorkItem] | None = None
    ) -> list[WorkItem]:
        """Sorted copy of ``items`` (default: all items); see :class:`Sort`."""
        return Sort(key, reverse).apply(self._items.values() if items is None else items)

    def query(self, criteria: Filter | None = None, order: Sort | None = None) -> list[WorkItem]:
        selected = self.filter(criteria) if criteria is not None else self.items()
        return order.apply(selected) if order is not None else selected

    def at_address(self, addr: int) -> list[WorkItem]:
        target = validate_address(addr, "addr")
        return [item for item in self._items.values() if item.addr == target]

    def in_function(self, func_addr: int, ranges: Iterable[tuple[int, int]] = ()) -> list[WorkItem]:
        """Items of the function starting at ``func_addr``.

        An item belongs to it when its function address or its address is the
        start, or when its address lies in one of ``ranges`` (``(start, end)``
        pairs, end exclusive: the function's address ranges).
        """
        target = validate_address(func_addr, "func_addr")
        spans = _spans(ranges)
        return [
            item
            for item in self._items.values()
            if item.func_addr == target
            or item.addr == target
            or (item.addr is not None and any(start <= item.addr < end for start, end in spans))
        ]

    def in_range(self, start: int, end: int) -> list[WorkItem]:
        """Items whose address lies in ``start`` .. ``end`` (end exclusive)."""
        spans = _spans([(start, end)])
        return [
            item
            for item in self._items.values()
            if item.addr is not None and any(low <= item.addr < high for low, high in spans)
        ]

    def counts(self) -> dict[Status, int]:
        result = {status: 0 for status in Status}
        for item in self._items.values():
            result[item.status] += 1
        return result

    # -- persistence -------------------------------------------------------------

    def to_document(self) -> dict[str, Any]:
        return _document(self._items.values())

    def dump(self, *, indent: int | None = None, ensure_ascii: bool = True) -> str:
        return encode_document(self._items.values(), indent=indent, ensure_ascii=ensure_ascii)

    @classmethod
    def load(
        cls,
        data: Any,
        *,
        strict: bool = False,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
        max_items: int = MAX_ITEMS,
    ) -> tuple[WorkListStore, LoadResult]:
        result = decode_document(data, strict=strict, max_items=max_items)
        return cls(result.items, clock=clock, id_factory=id_factory, max_items=max_items), result


def _spans(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Validated ``(start, end)`` pairs; empty ranges are dropped."""
    result = []
    for index, entry in enumerate(ranges):
        if index >= MAX_ITEMS:
            raise ValidationError(f"more than {MAX_ITEMS} address ranges")
        try:
            start, end = entry
        except (TypeError, ValueError):
            raise ValidationError("an address range must be a (start, end) pair") from None
        low = validate_address(start, "range start")
        high = validate_address(end, "range end")
        if low is None or high is None:
            raise ValidationError("an address range needs a start and an end")
        if low < high:
            result.append((low, high))
    return result


def _require_item(item: Any) -> None:
    if not isinstance(item, WorkItem):
        raise TypeError(f"expected a WorkItem, not {type(item).__name__}")


def _build_index(items: Iterable[WorkItem], limit: int) -> dict[str, WorkItem]:
    index: dict[str, WorkItem] = {}
    for item in items:
        _require_item(item)
        if item.id in index:
            raise DuplicateIdError(f"the id {item.id!r} appears more than once")
        if len(index) >= limit:
            raise CapacityError(f"a work list holds at most {limit} items")
        index[item.id] = item
    return index


# ------------------------------------------------------------------ encoding


def _header_value(name: str, value: Any) -> Any:
    if name == "image_base":
        return validate_address(value, "image_base")
    if not isinstance(value, str) or REVISION_PATTERN.fullmatch(value) is None:
        raise ValidationError(f"{name} must be 8 to 64 lowercase hex digits, not {describe(value)}")
    return value


def _document(items: Iterable[WorkItem], extras: Mapping[str, Any] | None = None) -> dict[str, Any]:
    entries = [item.to_dict() for item in _build_index(items, MAX_ITEMS).values()]
    document: dict[str, Any] = {"format": FORMAT_NAME, "schema": CURRENT_SCHEMA}
    for name in _OPTIONAL_HEADER_KEYS:
        value = extras.get(name) if extras else None
        if value is not None:
            document[name] = _header_value(name, value)
    document["items"] = entries
    return document


def _dumps(value: Any, indent: int | None, ensure_ascii: bool) -> str:
    if indent is None:
        return json.dumps(value, ensure_ascii=ensure_ascii, separators=(",", ":"), allow_nan=False)
    return json.dumps(value, ensure_ascii=ensure_ascii, indent=indent, allow_nan=False)


def _dump_document(document: Mapping[str, Any], *, indent: int | None, ensure_ascii: bool) -> str:
    """``json.dumps`` of a document whose last key is ``items``, one item at a time.

    The result is byte-identical to ``json.dumps(document, ensure_ascii=...,
    allow_nan=False)`` with ``separators=(",", ":")`` (``indent`` None) or with
    ``indent``.  The C encoder holds the GIL for a whole call, so the items are
    encoded one per call: no single call works on more than one item.  Anything
    else (no trailing ``items`` list, an indent that is not a non-negative
    integer) is encoded in one call.
    """
    keys = list(document)
    entries = document.get("items") if keys and keys[-1] == "items" else None
    regular = indent is None or (isinstance(indent, int) and not isinstance(indent, bool) and indent >= 0)
    if not isinstance(entries, list) or not regular:
        return _dumps(document, indent, ensure_ascii)
    header = _dumps({key: document[key] for key in keys[:-1]}, indent, ensure_ascii)
    if indent is None:
        opening = "{" if header == "{}" else header[:-1] + ","
        parts = [_dumps(entry, None, ensure_ascii) for entry in entries]
        return opening + '"items":[' + ",".join(parts) + "]}"
    step = " " * indent
    opening = "{\n" if header == "{}" else header[:-2] + ",\n"
    if not entries:
        return opening + step + '"items": []\n}'
    inner = "\n" + step * 2
    # Encoded strings contain no raw line breaks, so every line break starts a new line.
    parts = [step * 2 + _dumps(entry, indent, ensure_ascii).replace("\n", inner) for entry in entries]
    return opening + step + '"items": [\n' + ",\n".join(parts) + "\n" + step + "]\n}"


def encode_document(
    items: Iterable[WorkItem],
    *,
    indent: int | None = None,
    ensure_ascii: bool = True,
    image_base: int | None = None,
    revision: str | None = None,
    base_revision: str | None = None,
) -> str:
    """Serialise items as a schema-2 document (optionally with header values).

    Raises :class:`DuplicateIdError` or :class:`CapacityError` for input that
    :func:`decode_document` would refuse, so everything written can be read back.
    """
    extras = {"image_base": image_base, "revision": revision, "base_revision": base_revision}
    document = _document(items, extras)
    text = _dump_document(document, indent=indent, ensure_ascii=ensure_ascii)
    size = len(text) if ensure_ascii else len(text.encode("utf-8"))
    if size > MAX_INPUT_BYTES:
        raise CapacityError(f"the work list document would be {size} bytes; the limit is {MAX_INPUT_BYTES}")
    return text


# ------------------------------------------------------------------ decoding

_DEPTH_WINDOW = 1 << 20
"""Characters one regular expression or ``find`` call of :func:`_check_depth` examines at most."""

_BRACKET = re.compile(r"[\[\]{}]")
# The rest of a string body: up to its closing quote, a backslash that is the last
# character examined, or the end of the examined window.  The pattern matches the empty
# string and its alternatives cannot overlap, so it never fails and never backtracks.
_STRING_BODY = re.compile(r'[^"\\]*(?:\\.[^"\\]*)*', re.DOTALL)


def _check_depth(text: str, limit: int) -> None:
    """Reject nesting deeper than ``limit`` before ``json`` recurses into it.

    Brackets inside strings do not count, and brackets after an unterminated string
    are not counted either: ``json`` stops with an error at that string before it
    reaches them.  The text is scanned in windows of :data:`_DEPTH_WINDOW`
    characters (a string carries its state from one window to the next), so no
    single regular expression call holds the GIL over a large input.  Runs in linear
    time.
    """
    window = _DEPTH_WINDOW
    assert window >= 2, "a window must hold a backslash and the character it escapes"
    size = len(text)
    depth = 0
    in_string = False
    pos = 0
    while pos < size:
        end = min(size, pos + window)
        if not in_string:
            quote = text.find('"', pos, end)
            stop = end if quote < 0 else quote
            for bracket in _BRACKET.finditer(text, pos, stop):
                if bracket.group() in "[{":
                    depth += 1
                    if depth > limit:
                        raise ParseError(f"JSON nesting is deeper than {limit} levels")
                else:
                    depth -= 1
            if quote < 0:
                pos = end
            else:
                pos = quote + 1
                in_string = True
            continue
        body = _STRING_BODY.match(text, pos, end)
        assert body is not None  # the pattern also matches the empty string
        stop = body.end()
        if stop == end:
            pos = end
        elif text[stop] == '"':
            in_string = False
            pos = stop + 1
        elif end == size:
            break  # an unterminated string that ends in a lone backslash
        else:
            pos = stop  # a backslash ends the window: the next window holds what it escapes


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ParseError(f"duplicate JSON key {describe(key)}")
        result[key] = value
    return result


def _parse_int(text: str) -> int:
    if len(text.lstrip("-")) > _MAX_INT_DIGITS:
        raise ParseError(f"JSON integer with more than {_MAX_INT_DIGITS} digits")
    return int(text)


def _parse_float(text: str) -> float:
    if len(text) > _MAX_FLOAT_LENGTH:
        raise ParseError("JSON number is too long")
    value = float(text)
    if not math.isfinite(value):  # 1e999 overflows to inf, which no JSON writer accepts
        raise ParseError("JSON number is out of range")
    return value


def _reject_constant(name: str) -> Any:
    raise ParseError(f"{name} is not valid JSON")


def parse_json(text: str, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """``json.loads`` with depth, number and duplicate-key limits; only raises ParseError."""
    if not isinstance(text, str):
        raise ParseError(f"JSON input must be text, not {type(text).__name__}")
    _check_depth(text, max_depth)
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_int=_parse_int,
            parse_float=_parse_float,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ParseError(f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}") from None
    except (RecursionError, MemoryError):  # pragma: no cover - prevented by _check_depth / size caps
        raise ParseError("JSON input is too complex") from None


def _schema_of(raw: dict[str, Any]) -> int:
    """Schema 1 documents carry ``"version": 1``; later ones ``"schema": N``."""
    has_schema, has_version = "schema" in raw, "version" in raw
    if has_schema and has_version:
        raise SchemaError("the document has both 'schema' and 'version' keys")
    if not has_schema and not has_version:
        raise SchemaError("the document has no schema version")
    value = raw["schema" if has_schema else "version"]
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaError(f"the schema version must be an integer, not {describe(value)}")
    if has_version:
        if value != 1:
            raise SchemaError(f"unsupported document version {describe(value)}")
        return 1
    if value > CURRENT_SCHEMA:
        raise NewerSchemaError(
            f"the document uses schema {value}, which is newer than the supported schema "
            f"{CURRENT_SCHEMA}; update Work List to read it"
        )
    if value < 2:
        raise SchemaError(f"unsupported schema version {describe(value)}")
    return value


_OPTIONAL_HEADER_KEYS: tuple[str, ...] = ("image_base", "revision", "base_revision")
_HEADER_KEYS = MappingProxyType(
    {
        1: frozenset({"version", "items"}),
        2: frozenset({"format", "schema", "items", *_OPTIONAL_HEADER_KEYS}),
    }
)


def _header_extras(raw: dict[str, Any], version: int, strict: bool, diagnostics: _Diagnostics) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    if version < 2:
        return extras
    for name in _OPTIONAL_HEADER_KEYS:
        if raw.get(name) is None:
            continue
        try:
            extras[name] = _header_value(name, raw[name])
        except ValidationError as exc:
            if strict:
                raise ParseError(str(exc)) from None
            diagnostics.warn(f"ignored the document key {name!r}: {exc}")
    return extras


def _check_header(
    raw: dict[str, Any], version: int, strict: bool, diagnostics: _Diagnostics, max_items: int
) -> list[Any]:
    allowed = _HEADER_KEYS[version]
    unknown = sorted(describe(key) for key in raw if key not in allowed)
    if unknown:
        if strict:
            raise ParseError(f"unknown document key {unknown[0]}")
        diagnostics.warn("ignored unknown document keys: " + ", ".join(unknown[:10]))
    if version >= 2:
        if "format" not in raw:
            raise ParseError("the document has no 'format' key")
        if raw["format"] != FORMAT_NAME:
            raise ParseError(f"the document format is {describe(raw['format'])}, not {FORMAT_NAME!r}")
    if "items" not in raw:
        raise ParseError("the document has no 'items' list")
    items = raw["items"]
    if not isinstance(items, list):
        raise ParseError(f"'items' must be a list, not {type(items).__name__}")
    if len(items) > max_items:
        raise ParseError(f"the document has {len(items)} items; the limit is {max_items}")
    return items


_V1_FIELDS = frozenset(
    {"id", "title", "address", "function", "state", "priority", "assignee", "tags", "note", "timestamp"}
)
_V1_STATES = MappingProxyType(
    {
        "open": "todo",
        "todo": "todo",
        "in-progress": "in_progress",
        "in_progress": "in_progress",
        "closed": "done",
        "done": "done",
        "wontfix": "wontfix",
    }
)
_V1_PRIORITIES = MappingProxyType({1: "low", 2: "medium", 3: "high", 4: "critical"})


def _v1_address(value: Any, name: str) -> int | None:
    try:
        if isinstance(value, str):
            return parse_address(value, name)
        return validate_address(value, name)
    except ValidationError as exc:
        raise ParseError(str(exc)) from None


def _v1_text(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ParseError(f"{key} must be a string, not {type(value).__name__}")
    return value


def upgrade_item_v1(entry: Any, *, strict: bool = True) -> dict[str, Any]:
    """Convert one schema-1 item into the schema-2 mapping (values not yet validated)."""
    if not isinstance(entry, dict):
        raise ParseError(f"an item must be an object, not {type(entry).__name__}")
    if strict:
        for key in entry:
            if key not in _V1_FIELDS:
                raise ParseError(f"unknown field {describe(key)}")
    for key in ("id", "title"):
        if key not in entry:
            raise ParseError(f"missing required field {key!r}")
    state = entry.get("state", "open")
    if not isinstance(state, str) or state.strip().lower() not in _V1_STATES:
        raise ParseError(f"unknown state {describe(state)}")
    priority = entry.get("priority", 2)
    if isinstance(priority, bool) or not isinstance(priority, int) or priority not in _V1_PRIORITIES:
        raise ParseError(f"priority must be an integer from 1 to 4, not {describe(priority)}")
    tags = entry.get("tags")
    if tags is None:
        labels: list[str] = []
    elif isinstance(tags, str):
        labels = [part.strip() for part in tags.split(",") if part.strip()]
    else:
        raise ParseError(f"tags must be a comma-separated string, not {type(tags).__name__}")
    stamp = entry.get("timestamp")
    try:
        when = "" if stamp is None else timestamp_from_epoch(stamp)
    except ValidationError as exc:
        raise ParseError(str(exc)) from None
    return {
        "id": entry["id"],
        "title": entry["title"],
        "addr": _v1_address(entry.get("address"), "address"),
        "func_addr": _v1_address(entry.get("function"), "function"),
        "status": _V1_STATES[state.strip().lower()],
        "priority": _V1_PRIORITIES[priority],
        "owner": _v1_text(entry, "assignee"),
        "labels": labels,
        "notes": _v1_text(entry, "note"),
        "created": when,
        "updated": when,
    }


_ITEM_UPGRADES: Any = MappingProxyType({1: upgrade_item_v1})
"""``version -> function`` turning an item of that schema into the next schema."""

_ITEM_FIELDS: Any = MappingProxyType({1: _V1_FIELDS, 2: frozenset(FIELD_NAMES)})


def _load(raw: Any, strict: bool, max_items: int) -> tuple[list[WorkItem], _Diagnostics, int, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise ParseError(f"a work list document must be a JSON object, not {type(raw).__name__}")
    version = _schema_of(raw)
    diagnostics = _Diagnostics()
    entries = _check_header(raw, version, strict, diagnostics, max_items)
    extras = _header_extras(raw, version, strict, diagnostics)
    known = _ITEM_FIELDS[version]
    items: list[WorkItem] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, start=1):
        try:
            if not strict and isinstance(entry, dict):
                unknown = sorted(describe(key) for key in entry if key not in known)
                if unknown:
                    diagnostics.warn(f"item {number}: ignored unknown fields " + ", ".join(unknown[:10]))
            for step in range(version, CURRENT_SCHEMA):
                entry = _ITEM_UPGRADES[step](entry, strict=strict)
            item = WorkItem.from_dict(entry, strict=strict)
            if item.id in seen:
                raise ParseError(f"duplicate id {item.id!r}")
        except ParseError as exc:
            if strict:
                raise ParseError(f"item {number}: {exc}") from None
            diagnostics.warn(f"item {number} skipped: {exc}")
            diagnostics.skipped += 1
            continue
        seen.add(item.id)
        items.append(item)
    return items, diagnostics, version, extras


def load_document_object(raw: Any, *, strict: bool = True, max_items: int = MAX_ITEMS) -> LoadResult:
    """Validate an already parsed document (any supported schema)."""
    items, diagnostics, version, extras = _load(raw, strict, max_items)
    return LoadResult(
        items=items,
        warnings=diagnostics.messages(),
        schema=version,
        skipped=diagnostics.skipped,
        image_base=extras.get("image_base"),
        revision=extras.get("revision"),
        base_revision=extras.get("base_revision"),
    )


def decode_document(data: Any, *, strict: bool = True, max_items: int = MAX_ITEMS) -> LoadResult:
    """Parse a document from ``str`` or bytes (see :func:`~.reader.decode_text`)."""
    text = decode_text(data, what="work list document")
    return load_document_object(parse_json(text), strict=strict, max_items=max_items)


def migrate_document(raw: Any, *, strict: bool = True) -> dict[str, Any]:
    """Return ``raw`` (any supported schema) as a normalised current-schema document."""
    items, _, _, extras = _load(raw, strict, MAX_ITEMS)
    return _document(items, extras)
