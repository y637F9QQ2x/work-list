"""Work item model: enums, field validation and normalisation, timestamps.

A :class:`WorkItem` validates and normalises every field when it is created, so an
existing instance is always valid.  Instances are immutable (``labels`` is a
read-only list), which makes them safe to share between a store, a merge result and
the caller.  Everything here is pure standard-library Python.
"""

from __future__ import annotations

import enum
import math
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any

from .errors import ParseError, ValidationError

__all__ = [
    "CONTENT_FIELDS",
    "EDITABLE_FIELDS",
    "FIELD_NAMES",
    "MAX_ADDRESS",
    "MAX_EPOCH_SECONDS",
    "MAX_ID_LENGTH",
    "MAX_LABELS",
    "MAX_LABEL_LENGTH",
    "MAX_NOTES_LENGTH",
    "MAX_OWNER_LENGTH",
    "MAX_TITLE_LENGTH",
    "SHORT_ID_LENGTH",
    "Labels",
    "Priority",
    "Status",
    "WorkItem",
    "changed_fields",
    "describe",
    "format_address",
    "new_item_id",
    "normalize_labels",
    "normalize_spreadsheet_timestamp",
    "normalize_timestamp",
    "relocate_address",
    "parse_address",
    "parse_labels",
    "timestamp_from_epoch",
    "utc_now",
    "validate_address",
    "validate_id",
]

MAX_ID_LENGTH = 64
MAX_TITLE_LENGTH = 256
MAX_OWNER_LENGTH = 64
MAX_LABEL_LENGTH = 64
MAX_LABELS = 32
MAX_NOTES_LENGTH = 16_384
MAX_ADDRESS = (1 << 64) - 1
MAX_EPOCH_SECONDS = 253_402_300_799
"""9999-12-31T23:59:59Z, the last second :mod:`datetime` can represent."""
SHORT_ID_LENGTH = 8

_MAX_TIMESTAMP_LENGTH = 40
_MAX_ADDRESS_TEXT_LENGTH = 64
_MAX_LABEL_INPUTS = MAX_LABELS * 8
_MAX_ENUM_TEXT_LENGTH = 32

FIELD_NAMES: tuple[str, ...] = (
    "id",
    "title",
    "addr",
    "func_addr",
    "status",
    "priority",
    "owner",
    "labels",
    "notes",
    "created",
    "updated",
)
"""Every field of a :class:`WorkItem`, in declaration (and serialisation) order."""

CONTENT_FIELDS: tuple[str, ...] = FIELD_NAMES[:-1]
"""The fields that make up an item's content: everything except ``updated``."""

EDITABLE_FIELDS: frozenset[str] = frozenset(
    {"title", "addr", "func_addr", "status", "priority", "owner", "labels", "notes"}
)
"""Fields a store lets callers change (``id`` and the timestamps are managed)."""

_FIELD_SET = frozenset(FIELD_NAMES)

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*", re.ASCII)
_ADDRESS_RE = re.compile(r"(?:0[xX])?([0-9A-Fa-f]+(?:[_`][0-9A-Fa-f]+)*)", re.ASCII)
_TIMESTAMP_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})"
    r"(?:[.,]([0-9]{1,9}))?)?(?:([Zz])|([+-])([0-9]{2}):?([0-9]{2}))?",
    re.ASCII,
)
_SHEET_TIME = r"(?:[ Tt]+([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?(?:\s*([AaPp])\.?[Mm]\.?)?)?"
# Dates as spreadsheets write them: year first (2026/1/31, 2026.01.31) ...
_SHEET_YMD_RE = re.compile(r"([0-9]{4})([/.-])([0-9]{1,2})\2([0-9]{1,2})" + _SHEET_TIME, re.ASCII)
# ... or year last, day and month in either order (1/31/2026, 31.01.2026).
_SHEET_XXY_RE = re.compile(r"([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{4})" + _SHEET_TIME, re.ASCII)
# C0/C1 controls, line and paragraph separators, bidirectional embeddings, overrides
# and isolates ("Trojan Source"), and lone surrogates (which cannot be encoded).
_SINGLE_LINE_FORBIDDEN = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)
# Notes may contain tabs and newlines (carriage returns are normalised away first).
_NOTES_FORBIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_LABEL_SEPARATORS = re.compile(r"[,;]")
_ENUM_SEPARATORS = re.compile(r"[\s\-]+")
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def describe(value: Any, limit: int = 40) -> str:
    """Short, safe description of an arbitrary (possibly huge) value for messages."""
    if isinstance(value, str):
        text = repr(value[:limit])
        return text + "..." if len(value) > limit else text
    if value is None or isinstance(value, (bool, float)):
        return repr(value)
    if isinstance(value, int):
        if value.bit_length() > 128:
            return f"an integer of {value.bit_length()} bits"
        return repr(value)
    return f"a value of type {type(value).__name__}"


# --------------------------------------------------------------------- enums


def _enum_key(text: str) -> str:
    key = text.strip().casefold().replace("'", "").replace("\u2019", "")
    return _ENUM_SEPARATORS.sub("_", key)


class Status(enum.Enum):
    """Workflow state of an item.  Members sort in workflow order (see :attr:`rank`)."""

    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    WONTFIX = "wontfix"

    @property
    def label(self) -> str:
        """Human-readable name, e.g. ``"In progress"``."""
        return _STATUS_LABELS[self]

    @property
    def rank(self) -> int:
        return _STATUS_RANK[self]

    @property
    def is_open(self) -> bool:
        """``TODO`` and ``IN_PROGRESS`` items still need work."""
        return self is Status.TODO or self is Status.IN_PROGRESS

    @classmethod
    def parse(cls, value: Any) -> Status:
        """Accept a member, its value or name, or its label (case-insensitive)."""
        if isinstance(value, Status):
            return value
        if not isinstance(value, str):
            raise ValidationError(f"status must be a string, not {type(value).__name__}")
        found = _STATUS_KEYS.get(value)
        if found is None and len(value) <= _MAX_ENUM_TEXT_LENGTH:
            found = _STATUS_KEYS.get(_enum_key(value))
        if found is None:
            raise ValidationError(
                f"unknown status {describe(value)}; expected one of: "
                + ", ".join(member.value for member in Status)
            )
        return found


class Priority(enum.Enum):
    """Importance of an item.  Members sort from ``LOW`` to ``CRITICAL``."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def label(self) -> str:
        return _PRIORITY_LABELS[self]

    @property
    def rank(self) -> int:
        return _PRIORITY_RANK[self]

    @classmethod
    def parse(cls, value: Any) -> Priority:
        """Accept a member or its value/name/label (case-insensitive)."""
        if isinstance(value, Priority):
            return value
        if not isinstance(value, str):
            raise ValidationError(f"priority must be a string, not {type(value).__name__}")
        found = _PRIORITY_KEYS.get(value)
        if found is None and len(value) <= _MAX_ENUM_TEXT_LENGTH:
            found = _PRIORITY_KEYS.get(_enum_key(value))
        if found is None:
            raise ValidationError(
                f"unknown priority {describe(value)}; expected one of: "
                + ", ".join(member.value for member in Priority)
            )
        return found


_STATUS_LABELS = MappingProxyType(
    {Status.TODO: "To do", Status.IN_PROGRESS: "In progress", Status.DONE: "Done", Status.WONTFIX: "Won't fix"}
)
_STATUS_RANK = MappingProxyType({member: index for index, member in enumerate(Status)})
_STATUS_KEYS = MappingProxyType(
    {
        "todo": Status.TODO,
        "to_do": Status.TODO,
        "in_progress": Status.IN_PROGRESS,
        "inprogress": Status.IN_PROGRESS,
        "done": Status.DONE,
        "wontfix": Status.WONTFIX,
        "wont_fix": Status.WONTFIX,
    }
)
_PRIORITY_LABELS = MappingProxyType(
    {Priority.LOW: "Low", Priority.MEDIUM: "Medium", Priority.HIGH: "High", Priority.CRITICAL: "Critical"}
)
_PRIORITY_RANK = MappingProxyType({member: index for index, member in enumerate(Priority)})
_PRIORITY_KEYS = MappingProxyType({member.value: member for member in Priority})


# --------------------------------------------------------------- timestamps


def _format_moment(moment: datetime) -> str:
    # Explicit formatting: strftime("%Y") does not zero-pad years below 1000 everywhere.
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}Z"
    )


def utc_now() -> str:
    """The current time as a canonical timestamp (``YYYY-MM-DDTHH:MM:SSZ``)."""
    return _format_moment(datetime.now(timezone.utc))


def normalize_timestamp(value: Any, field_name: str = "timestamp") -> str:
    """Return ``value`` as a canonical UTC timestamp ``YYYY-MM-DDTHH:MM:SSZ``.

    Accepts ISO 8601 / RFC 3339 date-times (``T`` or space separator, optional
    seconds, optional fractional seconds which are truncated, ``Z`` or
    ``+HH:MM``/``-HHMM`` offsets; no offset means UTC).  The empty string means
    "unknown" and is returned unchanged.
    """
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string, not {type(value).__name__}")
    text = value.strip()
    if not text:
        return ""
    match = _TIMESTAMP_RE.fullmatch(text) if len(text) <= _MAX_TIMESTAMP_LENGTH else None
    if match is None:
        raise ValidationError(
            f"{field_name} {describe(value)} is not an ISO 8601 timestamp such as 2026-01-31T12:00:00Z"
        )
    year, month, day, hour, minute = map(int, match.groups()[:5])
    second = int(match.group(6) or 0)
    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        raise ValidationError(f"{field_name} {describe(value)} is not a valid date and time") from None
    if len(text) == 20 and text[10] == "T" and text[19] == "Z":
        return text  # already canonical
    sign = match.group(9)
    if sign:
        hours, minutes = int(match.group(10)), int(match.group(11))
        if hours > 23 or minutes > 59:
            raise ValidationError(f"{field_name} {describe(value)} has an invalid UTC offset")
        offset = timedelta(hours=hours, minutes=minutes)
        try:
            moment = moment - offset if sign == "+" else moment + offset
        except OverflowError:
            raise ValidationError(f"{field_name} {describe(value)} is out of range") from None
    return _format_moment(moment)


def _sheet_moment(value: str, field_name: str, groups: tuple[Any, ...], year: int, month: int, day: int) -> str:
    hour = int(groups[0]) if groups[0] is not None else 0
    minute = int(groups[1]) if groups[1] is not None else 0
    second = int(groups[2]) if groups[2] is not None else 0
    meridiem = groups[3]
    if meridiem is not None:
        if not 1 <= hour <= 12:
            raise ValidationError(f"{field_name} {describe(value)} has an invalid 12-hour time")
        hour = hour % 12 + (12 if meridiem in "Pp" else 0)
    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        raise ValidationError(f"{field_name} {describe(value)} is not a valid date and time") from None
    return _format_moment(moment)


def normalize_spreadsheet_timestamp(value: Any, field_name: str = "timestamp") -> str:
    """Like :func:`normalize_timestamp`, but also accept what spreadsheets write.

    Besides ISO 8601 this reads ``2026/1/31 12:00``, ``2026.01.31``, ``1/31/2026
    1:05 PM`` and ``31.01.2026 12:00:30`` (seconds and the time are optional; no
    offset means UTC).  A date with the year last is read as month/day or
    day/month only when one of the two numbers is above 12; ``1/2/2026`` is
    ambiguous and raises :class:`ValidationError`.
    """
    try:
        return normalize_timestamp(value, field_name)
    except ValidationError:
        if not isinstance(value, str):
            raise
    text = value.strip()
    if len(text) > _MAX_TIMESTAMP_LENGTH:
        raise ValidationError(f"{field_name} {describe(value)} is not a date and time")
    match = _SHEET_YMD_RE.fullmatch(text)
    if match is not None:
        year, month, day = int(match.group(1)), int(match.group(3)), int(match.group(4))
        return _sheet_moment(value, field_name, match.groups()[4:], year, month, day)
    match = _SHEET_XXY_RE.fullmatch(text)
    if match is None:
        raise ValidationError(
            f"{field_name} {describe(value)} is not a date and time such as 2026-01-31T12:00:00Z "
            "or 2026/01/31 12:00"
        )
    first, second, year = int(match.group(1)), int(match.group(3)), int(match.group(4))
    if first > 12:
        day, month = first, second
    elif second > 12 or first == second:
        month, day = first, second
    else:
        raise ValidationError(
            f"{field_name} {describe(value)} is ambiguous (day/month or month/day); "
            "write it as 2026-01-31T12:00:00Z"
        )
    return _sheet_moment(value, field_name, match.groups()[4:], year, month, day)


def timestamp_from_epoch(seconds: Any) -> str:
    """Canonical timestamp for a Unix time in seconds (fractions are truncated)."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValidationError(f"a Unix time must be a number, not {type(seconds).__name__}")
    if isinstance(seconds, float):
        if not math.isfinite(seconds) or not 0 <= seconds <= MAX_EPOCH_SECONDS:
            raise ValidationError(f"Unix time {describe(seconds)} is out of range")
        seconds = int(seconds)
    if not 0 <= seconds <= MAX_EPOCH_SECONDS:
        raise ValidationError(f"Unix time {describe(seconds)} is out of range")
    return _format_moment(_UTC_EPOCH + timedelta(seconds=seconds))


# ---------------------------------------------------------------- addresses


def validate_address(value: Any, field_name: str = "address") -> int | None:
    """``None`` or an integer in ``0..2**64-1`` (returned as a plain ``int``)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field_name} must be an integer or None, not {type(value).__name__}")
    if not 0 <= value <= MAX_ADDRESS:
        raise ValidationError(f"{field_name} {describe(value)} is outside 0..0xffffffffffffffff")
    return int(value)


def parse_address(value: Any, field_name: str = "address") -> int | None:
    """Parse a hexadecimal address; empty text means "no address".

    Accepted: optional ``0x`` prefix, hex digits, ``_`` or WinDbg-style backtick
    separators between digit groups (``0x1400_01000``, ``00000001`40001000``).
    """
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be text, not {type(value).__name__}")
    text = value.strip()
    if not text:
        return None
    match = _ADDRESS_RE.fullmatch(text) if len(text) <= _MAX_ADDRESS_TEXT_LENGTH else None
    if match is None:
        raise ValidationError(f"{field_name} {describe(value)} is not a hexadecimal address")
    number = int(match.group(1).replace("_", "").replace("`", ""), 16)
    if number > MAX_ADDRESS:
        raise ValidationError(f"{field_name} {describe(value)} does not fit in 64 bits")
    return number


def relocate_address(value: int | None, delta: int) -> int | None:
    """``value`` moved by ``delta`` (modulo 2**64, like a rebase); None stays None."""
    if value is None:
        return None
    return (value + delta) & MAX_ADDRESS


def format_address(value: int | None) -> str:
    """``0x...`` for an address, the empty string for ``None``."""
    return "" if value is None else f"{value:#x}"


# --------------------------------------------------------------------- text


def validate_id(value: Any) -> str:
    """Ids: 1-64 ASCII letters, digits, ``.``, ``_``, ``:`` or ``-``; first is alphanumeric."""
    if not isinstance(value, str):
        raise ValidationError(f"id must be a string, not {type(value).__name__}")
    if not 1 <= len(value) <= MAX_ID_LENGTH or _ID_RE.fullmatch(value) is None:
        raise ValidationError(
            f"id {describe(value)} must be 1-{MAX_ID_LENGTH} letters, digits, '.', '_', ':' or '-' "
            "and start with a letter or digit"
        )
    return value


def new_item_id() -> str:
    """A random 128-bit id as 32 lowercase hex digits."""
    return uuid.uuid4().hex


def _single_line(value: Any, field_name: str, limit: int, *, required: bool) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string, not {type(value).__name__}")
    text = value.strip()
    if required and not text:
        raise ValidationError(f"{field_name} must not be empty")
    if len(text) > limit:
        raise ValidationError(f"{field_name} is {len(text)} characters long; the limit is {limit}")
    bad = _SINGLE_LINE_FORBIDDEN.search(text)
    if bad is not None:
        raise ValidationError(f"{field_name} must not contain the character U+{ord(bad.group()):04X}")
    return text


def _notes(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"notes must be a string, not {type(value).__name__}")
    text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > MAX_NOTES_LENGTH:
        raise ValidationError(f"notes are {len(text)} characters long; the limit is {MAX_NOTES_LENGTH}")
    bad = _NOTES_FORBIDDEN.search(text)
    if bad is not None:
        raise ValidationError(f"notes must not contain the character U+{ord(bad.group()):04X}")
    return text


def _label(value: Any) -> str:
    text = _single_line(value, "a label", MAX_LABEL_LENGTH, required=True)
    if _LABEL_SEPARATORS.search(text):
        raise ValidationError(f"label {describe(text)} must not contain ',' or ';'")
    return text


def _label_order(label: str) -> tuple[str, str]:
    return (label.casefold(), label)


class Labels(list):
    """Read-only, sorted, duplicate-free list of labels.

    It compares equal to a plain ``list`` with the same strings and serialises as a
    JSON array, but every mutating method raises ``TypeError``.
    """

    __slots__ = ()

    def _read_only(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("work item labels are read-only; use dataclasses.replace(item, labels=...)")

    append = extend = insert = remove = pop = clear = sort = reverse = _read_only
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _read_only

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(tuple(self))

    def __reduce__(self) -> tuple[Any, ...]:
        return (Labels, (list(self),))

    def __copy__(self) -> Labels:
        return self

    def __deepcopy__(self, memo: Any) -> Labels:
        return self

    def __repr__(self) -> str:
        return list.__repr__(self)


def normalize_labels(value: Any) -> Labels:
    """Validate labels, drop duplicates and sort them (case-insensitively).

    Labels that differ only in case are duplicates: the first spelling is kept.
    """
    if value is None:
        return Labels()
    # Even a Labels instance is re-checked: anyone can construct one directly.
    if isinstance(value, (str, bytes, bytearray, dict)):
        raise ValidationError(f"labels must be a list of strings, not {type(value).__name__}")
    try:
        iterator = iter(value)
    except TypeError:
        raise ValidationError(f"labels must be a list of strings, not {type(value).__name__}") from None
    found: dict[str, str] = {}
    for index, entry in enumerate(iterator):
        if index >= _MAX_LABEL_INPUTS:
            raise ValidationError(f"too many labels (the limit is {MAX_LABELS})")
        label = _label(entry)
        found.setdefault(label.casefold(), label)
    if len(found) > MAX_LABELS:
        raise ValidationError(f"{len(found)} labels given; the limit is {MAX_LABELS}")
    return Labels(sorted(found.values(), key=_label_order))


def parse_labels(text: Any) -> Labels:
    """Labels from text separated by commas or semicolons (empty parts are ignored)."""
    if not isinstance(text, str):
        raise ValidationError(f"labels must be text, not {type(text).__name__}")
    parts = [part.strip() for part in _LABEL_SEPARATORS.split(text)]
    return normalize_labels(part for part in parts if part)


# ---------------------------------------------------------------- work item


@dataclass(frozen=True)
class WorkItem:
    """One entry of a work list.

    Every field is validated and normalised on construction (``dataclasses.replace``
    re-validates).  ``created``/``updated`` are canonical UTC timestamps or ``""``
    when unknown.  ``labels`` becomes a sorted, read-only :class:`Labels` list.
    """

    id: str
    title: str
    addr: int | None = None
    func_addr: int | None = None
    status: Status = Status.TODO
    priority: Priority = Priority.MEDIUM
    owner: str = ""
    labels: list[str] = field(default_factory=list)
    notes: str = ""
    created: str = ""
    updated: str = ""

    def __post_init__(self) -> None:
        put = object.__setattr__
        put(self, "id", validate_id(self.id))
        put(self, "title", _single_line(self.title, "title", MAX_TITLE_LENGTH, required=True))
        put(self, "addr", validate_address(self.addr, "addr"))
        put(self, "func_addr", validate_address(self.func_addr, "func_addr"))
        put(self, "status", Status.parse(self.status))
        put(self, "priority", Priority.parse(self.priority))
        put(self, "owner", _single_line(self.owner, "owner", MAX_OWNER_LENGTH, required=False))
        put(self, "labels", normalize_labels(self.labels))
        put(self, "notes", _notes(self.notes))
        put(self, "created", normalize_timestamp(self.created, "created"))
        put(self, "updated", normalize_timestamp(self.updated, "updated"))

    @property
    def short_id(self) -> str:
        return self.id[:SHORT_ID_LENGTH]

    @property
    def is_open(self) -> bool:
        return self.status.is_open

    def content_key(self) -> tuple[Any, ...]:
        """Every field except ``updated``; equal keys mean equal content."""
        return tuple(getattr(self, name) for name in CONTENT_FIELDS)

    def same_content(self, other: WorkItem) -> bool:
        return self.content_key() == other.content_key()

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready mapping in :data:`FIELD_NAMES` order."""
        return {
            "id": self.id,
            "title": self.title,
            "addr": self.addr,
            "func_addr": self.func_addr,
            "status": self.status.value,
            "priority": self.priority.value,
            "owner": self.owner,
            "labels": list(self.labels),
            "notes": self.notes,
            "created": self.created,
            "updated": self.updated,
        }

    @classmethod
    def from_dict(cls, data: Any, *, strict: bool = True) -> WorkItem:
        """Build an item from a mapping such as :meth:`to_dict` produces.

        ``id`` and ``title`` are required, other fields default.  Unknown keys raise
        :class:`ParseError` when ``strict`` and are ignored otherwise.  Any invalid
        value raises :class:`ParseError`.
        """
        if not isinstance(data, dict):
            raise ParseError(f"an item must be an object, not {type(data).__name__}")
        if strict:
            for key in data:
                if key not in _FIELD_SET:
                    raise ParseError(f"unknown field {describe(key)}")
        for key in ("id", "title"):
            if key not in data:
                raise ParseError(f"missing required field {key!r}")
        if "labels" in data and not isinstance(data["labels"], list):
            raise ParseError(f"labels must be a list, not {type(data['labels']).__name__}")
        values = {name: data[name] for name in FIELD_NAMES if name in data}
        try:
            return cls(**values)
        except ValidationError as exc:
            raise ParseError(str(exc)) from None


def changed_fields(before: WorkItem, after: WorkItem) -> tuple[str, ...]:
    """Content fields (not ``updated``) whose values differ between two items."""
    return tuple(name for name in CONTENT_FIELDS if getattr(before, name) != getattr(after, name))
