"""How a work list is laid out in database metadata: one value per item plus an index.

Binary Ninja stores metadata as key/value pairs, and Enterprise collaboration merges
the snapshots of two analysts key by key.  A list kept in a single value would keep
only one side's list when both changed it, and every change would rewrite (and
snapshot) the whole list.  So every item has its own value::

    {"format": "work-list-item", "schema": 2, "image_base": B, "item": {<WorkItem.to_dict()>}}

and one index value gives the order of the items::

    {"format": "work-list-index", "schema": 2, "ids": ["<id>", ...]}

The set of items is the set of item values: the index is only an ordering hint, so
an item added by another copy whose index change lost a merge is still part of the
list (it is shown after the indexed items, oldest first).  Each item value records
the image base its addresses refer to, so an item that did not change since a rebase
does not have to be rewritten.

:func:`assemble` turns stored values into the list, :func:`plan_save` computes the
values a save has to write or remove, and :func:`backup_document` turns stored values
(readable or not) into one document for a backup.  Values that cannot be read are
never part of the list and are never written or removed by a save.  Everything here
is pure standard library code; the key names are chosen by the caller.
"""

from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

from .errors import CapacityError, NewerSchemaError, ParseError, SchemaError, ValidationError
from .models import WorkItem, describe, relocate_address, validate_address, validate_id
from .reader import MAX_INPUT_BYTES, decode_text
from .store import CURRENT_SCHEMA, FORMAT_NAME, MAX_ITEMS, _dump_document, parse_json

__all__ = [
    "INDEX_FORMAT",
    "ITEM_FORMAT",
    "MAX_INDEX_VALUE_LENGTH",
    "MAX_ITEM_VALUE_LENGTH",
    "Assembled",
    "IndexIds",
    "SavePlan",
    "StoredItem",
    "assemble",
    "backup_document",
    "decode_index",
    "decode_index_counted",
    "decode_item",
    "encode_index",
    "encode_item",
    "inexact_backup_values",
    "order_items",
    "plan_save",
]

ITEM_FORMAT = "work-list-item"
INDEX_FORMAT = "work-list-index"
_MAX_RAW_DEPTH = 16

MAX_ITEM_VALUE_LENGTH = 1 << 20
"""Longest item value (characters, or bytes for bytes) that is parsed.

The longest valid value is about 225,000 characters: every text field at its limit
in characters that are escaped to twelve (astral characters as surrogate pairs).
"""

MAX_INDEX_VALUE_LENGTH = 8 << 20
"""Longest stored index (characters, or bytes for bytes) that is parsed.

The longest valid index is about 6,700,000 characters: the most items a list holds,
each with an id of the longest length.
"""

_BACKUP_PARSE_BUDGET = 8 << 20
"""Characters of unreadable values a backup parses in total; later values are kept as text."""


@dataclass(frozen=True)
class StoredItem:
    """A decoded item value: the item as stored and the image base its addresses refer to."""

    item: WorkItem
    image_base: int | None = None

    def at(self, image_base: int | None) -> WorkItem:
        """The item with its addresses moved to ``image_base`` (unchanged if a base is unknown)."""
        if self.image_base is None or image_base is None or self.image_base == image_base:
            return self.item
        delta = image_base - self.image_base
        return _moved(self.item, delta)


def _moved(item: WorkItem, delta: int) -> WorkItem:
    if item.addr is None and item.func_addr is None:
        return item
    return replace(item, addr=relocate_address(item.addr, delta), func_addr=relocate_address(item.func_addr, delta))


def _dumps(document: Mapping[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _schema(raw: Mapping[str, Any], what: str) -> None:
    value = raw.get("schema")
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaError(f"the {what} has no valid schema number ({describe(value)})")
    if value > CURRENT_SCHEMA:
        raise NewerSchemaError(
            f"the {what} uses schema {value}, which is newer than the supported schema {CURRENT_SCHEMA}; "
            "update Work List to read it"
        )
    if value < CURRENT_SCHEMA:
        raise SchemaError(f"unsupported {what} schema {describe(value)}")


def _object(raw: Any, what: str, expected_format: str, max_length: int) -> dict[str, Any]:
    if isinstance(raw, (str, bytes, bytearray)):
        # The length is checked before anything is decoded or parsed.
        data = parse_json(decode_text(raw, max_bytes=max_length, what=what))
    else:
        raise ParseError(f"the {what} is a {type(raw).__name__}, not text")
    if not isinstance(data, dict):
        raise ParseError(f"the {what} must be a JSON object, not {type(data).__name__}")
    if data.get("format") != expected_format:
        raise ParseError(f"the {what} format is {describe(data.get('format'))}, not {expected_format!r}")
    _schema(data, what)
    return data


# ------------------------------------------------------------------- items


def encode_item(item: WorkItem, image_base: int | None = None) -> str:
    """The stored value of one item (compact ASCII JSON)."""
    if not isinstance(item, WorkItem):
        raise TypeError(f"expected a WorkItem, not {type(item).__name__}")
    document: dict[str, Any] = {"format": ITEM_FORMAT, "schema": CURRENT_SCHEMA}
    base = validate_address(image_base, "image_base")
    if base is not None:
        document["image_base"] = base
    document["item"] = item.to_dict()
    return _dumps(document)


def decode_item(raw: Any, expected_id: str | None = None) -> StoredItem:
    """Decode an item value (see :func:`encode_item`).

    Header keys this version does not know are ignored; unknown item fields too.
    ``expected_id`` is the id named by the value's key, which the item must have.
    Raises :class:`ParseError` (:class:`NewerSchemaError` for a newer schema).
    """
    data = _object(raw, "item value", ITEM_FORMAT, MAX_ITEM_VALUE_LENGTH)
    try:
        base = validate_address(data.get("image_base"), "image_base")
    except ValidationError as exc:
        raise ParseError(str(exc)) from None
    if "item" not in data:
        raise ParseError("the item value has no 'item' object")
    item = WorkItem.from_dict(data["item"], strict=False)
    if expected_id is not None and item.id != expected_id:
        raise ParseError(f"the item id {describe(item.id)} does not match its key ({describe(expected_id)})")
    return StoredItem(item, base)


# ------------------------------------------------------------------- index


def encode_index(ids: Iterable[str]) -> str:
    """The stored index: the item ids in list order (each once)."""
    ordered: list[str] = []
    seen: set[str] = set()
    for item_id in ids:
        validate_id(item_id)
        if item_id in seen:
            raise ValidationError(f"the id {item_id!r} appears more than once")
        if len(ordered) >= MAX_ITEMS:
            raise CapacityError(f"a work list holds at most {MAX_ITEMS} items")
        seen.add(item_id)
        ordered.append(item_id)
    return _dumps({"format": INDEX_FORMAT, "schema": CURRENT_SCHEMA, "ids": ordered})


class IndexIds(list):  # type: ignore[type-arg]
    """The ids :func:`decode_index` returns: a list of str that also says how many entries were dropped."""

    dropped: int = 0


def decode_index(raw: Any) -> list[str]:
    """The ids of a stored index; invalid and repeated entries are dropped.

    Raises :class:`ParseError` when the value is not an index at all
    (:class:`NewerSchemaError` when it was written with a newer schema).  The result
    is an :class:`IndexIds` list whose ``dropped`` attribute counts the invalid
    entries, the repeated ids and the entries past :data:`MAX_ITEMS`.  The index only
    orders the items, so a dropped entry loses no item; the caller reports the count.
    """
    data = _object(raw, "item index", INDEX_FORMAT, MAX_INDEX_VALUE_LENGTH)
    entries = data.get("ids")
    if not isinstance(entries, list):
        raise ParseError("the item index has no 'ids' list")
    result = IndexIds()
    seen: set[str] = set()
    dropped = max(len(entries) - MAX_ITEMS, 0)
    for entry in entries[:MAX_ITEMS]:
        try:
            item_id = validate_id(entry)
        except ValidationError:
            dropped += 1
            continue
        if item_id in seen:
            dropped += 1
            continue
        seen.add(item_id)
        result.append(item_id)
    result.dropped = dropped
    return result


def decode_index_counted(raw: Any) -> tuple[list[str], int]:
    """``(ids, dropped)``: :func:`decode_index` and the number of entries it dropped."""
    ids = decode_index(raw)
    return list(ids), getattr(ids, "dropped", 0)


# ---------------------------------------------------------------- assembly


@dataclass(frozen=True)
class Assembled:
    """The list made from stored values.

    ``items`` are moved to the requested image base; ``stored`` maps every readable id
    to its decoded value; ``unreadable`` maps the ids of values that cannot be read to
    the reason (those values must be left as they are).  ``moved_from`` lists the image
    bases items were moved from.
    """

    items: list[WorkItem]
    stored: dict[str, StoredItem] = field(default_factory=dict)
    unreadable: dict[str, str] = field(default_factory=dict)
    newer: tuple[str, ...] = ()
    moved_from: tuple[int, ...] = ()

    def warnings(self) -> list[str]:
        return [f"stored work item {describe(item_id)} skipped: {reason}" for item_id, reason in self.unreadable.items()]


def _creation_order(item: WorkItem) -> tuple[bool, str, str]:
    return (not item.created, item.created, item.id)


def order_items(index_ids: Sequence[str] | None, items: Iterable[WorkItem]) -> list[WorkItem]:
    """``items`` in index order; items the index does not name follow, oldest first."""
    by_id = {item.id: item for item in items}
    ordered: list[WorkItem] = []
    for item_id in index_ids or ():
        item = by_id.pop(item_id, None)
        if item is not None:
            ordered.append(item)
    ordered.extend(sorted(by_id.values(), key=_creation_order))
    return ordered


def assemble(
    index_ids: Sequence[str] | None,
    values: Mapping[str, Any],
    image_base: int | None,
    *,
    decode: Callable[[str, Any], StoredItem] | None = None,
) -> Assembled:
    """Build the list from ``values`` (item id -> stored value) and the index order.

    ``decode`` decodes one value (default :func:`decode_item`); a caller may pass a
    caching decoder.  At most :data:`MAX_ITEMS` items are used; further values are
    reported as unreadable.
    """
    decoder = decode if decode is not None else (lambda item_id, raw: decode_item(raw, item_id))
    stored: dict[str, StoredItem] = {}
    unreadable: dict[str, str] = {}
    newer: list[str] = []
    for item_id in sorted(values):
        try:
            validate_id(item_id)
            entry = decoder(item_id, values[item_id])
        except ValidationError as exc:
            unreadable[item_id] = str(exc)
            continue
        except NewerSchemaError as exc:
            unreadable[item_id] = str(exc)
            newer.append(item_id)
            continue
        except ParseError as exc:
            unreadable[item_id] = str(exc)
            continue
        stored[item_id] = entry
    ordered = order_items(index_ids, (entry.item for entry in stored.values()))
    if len(ordered) > MAX_ITEMS:
        for item in ordered[MAX_ITEMS:]:
            unreadable[item.id] = f"a work list holds at most {MAX_ITEMS} items"
            del stored[item.id]
        ordered = ordered[:MAX_ITEMS]
    items: list[WorkItem] = []
    moved: list[int] = []
    for item in ordered:
        entry = stored[item.id]
        if entry.image_base is not None and image_base is not None and entry.image_base != image_base:
            if entry.image_base not in moved:
                moved.append(entry.image_base)
        items.append(entry.at(image_base))
    return Assembled(items, stored, unreadable, tuple(newer), tuple(moved))


# -------------------------------------------------------------------- saving


@dataclass(frozen=True)
class SavePlan:
    """What a save writes: item values by id, ids whose values go, and the new index (None: unchanged)."""

    writes: dict[str, str]
    removals: list[str]
    index: str | None

    @property
    def empty(self) -> bool:
        return not self.writes and not self.removals and self.index is None


def plan_save(
    items: Sequence[WorkItem],
    stored: Mapping[str, StoredItem],
    stored_index: Sequence[str] | None,
    image_base: int | None,
    *,
    keep: Iterable[str] = (),
) -> SavePlan:
    """The changes that make the stored values hold ``items``.

    An item whose stored value has the same content (at ``image_base``) is not
    rewritten, so a save after a change of one item writes one value.  Stored items
    missing from ``items`` are removed, except the ids in ``keep`` (values that could
    not be read).  The index is rewritten when the order or the set of ids changed.
    """
    for item in items:
        if not isinstance(item, WorkItem):
            raise TypeError(f"expected a WorkItem, not {type(item).__name__}")
    ids = [item.id for item in items]
    if len(set(ids)) != len(ids):
        raise ValidationError("the list contains an id more than once")
    if len(ids) > MAX_ITEMS:
        raise CapacityError(f"a work list holds at most {MAX_ITEMS} items")
    kept = set(keep)
    writes: dict[str, str] = {}
    for item in items:
        current = stored.get(item.id)
        if current is not None and current.at(image_base) == item:
            continue
        writes[item.id] = encode_item(item, image_base)
    wanted = set(ids)
    removals = [item_id for item_id in sorted(stored) if item_id not in wanted and item_id not in kept]
    index = None if stored_index is not None and list(stored_index) == ids else encode_index(ids)
    return SavePlan(writes, removals, index)


# -------------------------------------------------------------------- backups


def _plain(value: Any, depth: int = 0, inexact: list[None] | None = None) -> Any:
    """A JSON-ready copy of a stored metadata value.

    Bytes that are UTF-8 become text; other bytes are kept as base64 in
    ``{"unreadable": true, "encoding": "base64", "data": ...}``, so no byte is lost.
    What JSON cannot hold exactly (nesting deeper than :data:`_MAX_RAW_DEPTH`, numbers
    that are not finite, keys that are not text, values of other types) is described
    instead, and each such change is appended to ``inexact``.
    """
    if depth > _MAX_RAW_DEPTH:
        _note(inexact)
        return describe(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        _note(inexact)
        return repr(value)
    if isinstance(value, (bytes, bytearray)):
        data = bytes(value)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return {"unreadable": True, "encoding": "base64", "data": base64.b64encode(data).decode("ascii")}
    if isinstance(value, (list, tuple)):
        return [_plain(entry, depth + 1, inexact) for entry in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, entry in value.items():
            if not isinstance(key, str):
                _note(inexact)  # str(key) may also collide with another key
            result[str(key)] = _plain(entry, depth + 1, inexact)
        return result
    _note(inexact)
    return describe(value)


def _note(inexact: list[None] | None) -> None:
    if inexact is not None:
        inexact.append(None)


def inexact_backup_values(unreadable: Mapping[str, Any]) -> int:
    """How many of the ``unreadable`` stored values :func:`backup_document` cannot keep exactly.

    Text and bytes are always kept exactly; a value of another type is described
    where JSON cannot hold it (see :func:`_plain`).
    """
    count = 0
    for value in unreadable.values():
        if isinstance(value, (str, bytes, bytearray)):
            continue
        inexact: list[None] = []
        _plain(value, 0, inexact)
        count += bool(inexact)
    return count


_ITEM_HEADER = frozenset({"format", "schema", "image_base", "item"})


def _bare_item(entry: dict[str, Any], image_base: int | None) -> bool:
    """True when an item value's header says nothing the backup document does not.

    Only then is its ``item`` mapping kept alone; a value of a newer schema, recorded
    at another image base or with other header keys is kept whole (header included).
    """
    schema, base = entry.get("schema"), entry.get("image_base")
    return (
        isinstance(entry.get("item"), dict)
        and entry.get("format") == ITEM_FORMAT
        and type(schema) is int
        and schema == CURRENT_SCHEMA
        and (base is None if image_base is None else type(base) is int and base == image_base)
        and set(entry) <= _ITEM_HEADER
    )


def _readable_entry(raw: Any, *, parse: bool = True) -> tuple[Any, int]:
    """An unreadable item value as it goes into a backup document, and the characters parsed.

    Text is kept as its JSON if it parses; text longer than any item value, text that
    does not parse and text that is not to be parsed (``parse`` false) is kept as it is.
    """
    if parse and isinstance(raw, (str, bytes, bytearray)):
        try:
            text = decode_text(raw, max_bytes=MAX_ITEM_VALUE_LENGTH, what="item value")
        except ParseError:
            return _plain(raw), 0
        try:
            return parse_json(text), len(text)
        except ParseError:
            return _plain(raw), len(text)
    return _plain(raw), 0


def backup_document(
    items: Iterable[WorkItem], unreadable: Mapping[str, Any], image_base: int | None = None
) -> str:
    """One schema-2 document with ``items`` and the ``unreadable`` stored values.

    The unreadable values are kept as entries of the item list (decoded JSON where
    possible), so reading the backup reports them as entries that cannot be read
    while the backup still holds their data.  An item value keeps its header unless
    the header matches the document (see :func:`_bare_item`); bytes that are not
    UTF-8 are kept as base64.  :func:`inexact_backup_values` counts the values that
    JSON cannot hold exactly.  Text is written as it is (not as
    ``\\u`` escapes, which make CJK text about six times longer); only a document
    that cannot be UTF-8 encoded (an unpaired surrogate taken from an unreadable
    value) is escaped.  Raises :class:`CapacityError` for documents longer than the
    input limit, which :func:`~.store.decode_document` applies to text by characters.
    Parsed values take far more memory than their text, so at most about
    :data:`_BACKUP_PARSE_BUDGET` characters of them are parsed; the rest are kept as text.
    """
    entries: list[Any] = [item.to_dict() for item in items]
    base = validate_address(image_base, "image_base")
    parsed = 0  # characters handed to the JSON parser
    least = 0  # characters the entries kept as text take in the backup at the least
    for item_id in sorted(unreadable):
        entry, size = _readable_entry(unreadable[item_id], parse=parsed < _BACKUP_PARSE_BUDGET)
        parsed += size
        if isinstance(entry, dict) and _bare_item(entry, base):
            entry = entry["item"]  # an item value whose header the document repeats
        if isinstance(entry, str):
            least += len(entry) + 2  # written with its quotes, escapes only add to it
            if least > MAX_INPUT_BYTES:
                raise CapacityError(
                    f"the backup would be more than {MAX_INPUT_BYTES} characters long; the limit is {MAX_INPUT_BYTES}"
                )
        entries.append(entry)
    document: dict[str, Any] = {"format": FORMAT_NAME, "schema": CURRENT_SCHEMA}
    if base is not None:
        document["image_base"] = base
    document["items"] = entries
    text = _dump_document(document, indent=None, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = _dump_document(document, indent=None, ensure_ascii=True)
    if len(text) > MAX_INPUT_BYTES:
        raise CapacityError(f"the backup would be {len(text)} characters long; the limit is {MAX_INPUT_BYTES}")
    return text
