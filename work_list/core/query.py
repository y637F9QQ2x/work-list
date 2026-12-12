"""Search syntax: free words plus ``field:value`` criteria, turned into a Filter.

Examples::

    decrypt key                 both words (in any searchable text)
    status:open priority:high+  open items of high or critical priority
    label:crypto label:"to check"
    owner:alice  owner:-        owned by alice / unassigned
    owner:"none"                owned by someone called none (owner:none is unassigned)
    fn:DecryptBlob              items in a function whose name contains it

Recognised fields: ``status`` (a status, ``open`` or ``closed``; several separated
by commas), ``priority``/``prio`` (priorities separated by commas, ``high+``
meaning high or above), ``owner`` (``-`` or ``none`` unquoted: unassigned),
``label``/``tag`` (repeatable: all must match) and ``fn``/``function``.  Values may
be double-quoted (``\\"`` and ``\\\\`` escape inside quotes); a quoted value is
taken literally.  A ``word:with:colons`` whose prefix is not a field name is an
ordinary search word.  Everything here is pure standard library code.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Iterable, Iterator

from .errors import ValidationError
from .models import Priority, Status, describe
from .store import MAX_SEARCH_LENGTH, Filter

__all__ = ["FIELD_ALIASES", "build_query", "parse_query", "tokenize"]

FIELD_ALIASES = MappingProxyType(
    {
        "status": "status",
        "priority": "priority",
        "prio": "priority",
        "owner": "owner",
        "label": "label",
        "tag": "label",
        "fn": "function",
        "function": "function",
    }
)
"""Search field names (and aliases) and the criterion each one sets."""

_OPEN = (Status.TODO, Status.IN_PROGRESS)
_CLOSED = (Status.DONE, Status.WONTFIX)
_UNASSIGNED = ("-", "none")


def tokenize(text: str) -> list[tuple[str | None, str]]:
    """``(field or None, value)`` pairs; field names are lower-case canonical names."""
    return [(field, value) for field, value, _ in _scan(text)]


def _scan(text: str) -> Iterator[tuple[str | None, str, bool]]:
    """``(field or None, value, quoted)``; ``quoted`` is True when the value had a quoted part."""
    if not isinstance(text, str):
        raise ValidationError(f"a search must be text, not {type(text).__name__}")
    if len(text) > MAX_SEARCH_LENGTH:
        raise ValidationError(f"the search is longer than {MAX_SEARCH_LENGTH} characters")
    pos, end = 0, len(text)
    while pos < end:
        if text[pos].isspace():
            pos += 1
            continue
        start = pos
        field = None
        colon = -1
        while pos < end and not text[pos].isspace() and text[pos] != '"':
            if text[pos] == ":" and colon < 0:
                colon = pos
            pos += 1
        if colon >= 0 and text[start:colon].lower() in FIELD_ALIASES:
            field = FIELD_ALIASES[text[start:colon].lower()]
            prefix = text[colon + 1 : pos]
        else:
            prefix = text[start:pos]
        quoted = pos < end and text[pos] == '"'
        if quoted:
            part, pos = _quoted(text, pos)
            value = prefix + part
            while pos < end and not text[pos].isspace():
                value += text[pos]
                pos += 1
        else:
            value = prefix
        if field is None:
            for word in value.split():
                yield None, word, quoted
        else:
            yield field, value, quoted


def _quoted(text: str, pos: int) -> tuple[str, int]:
    """The value of the quoted string starting at ``text[pos] == '"'`` and the position after it."""
    pos += 1
    value = []
    while pos < len(text):
        char = text[pos]
        if char == "\\" and pos + 1 < len(text) and text[pos + 1] in '"\\':
            value.append(text[pos + 1])
            pos += 2
            continue
        if char == '"':
            return "".join(value), pos + 1
        value.append(char)
        pos += 1
    raise ValidationError("the search has an unterminated quote")


def _statuses(value: str) -> set[Status]:
    result: set[Status] = set()
    for part in value.split(","):
        key = part.strip().lower()
        if not key:
            continue
        if key == "open":
            result.update(_OPEN)
        elif key == "closed":
            result.update(_CLOSED)
        else:
            result.add(Status.parse(part))
    if not result:
        raise ValidationError("status: needs a value such as open, todo or done")
    return result


def _priorities(value: str) -> set[Priority]:
    result: set[Priority] = set()
    for part in value.split(","):
        key = part.strip()
        if not key:
            continue
        if key.endswith("+"):
            lowest = Priority.parse(key[:-1])
            result.update(member for member in Priority if member.rank >= lowest.rank)
        else:
            result.add(Priority.parse(key))
    if not result:
        raise ValidationError("priority: needs a value such as high or high+")
    return result


def parse_query(text: str) -> Filter:
    """The :class:`~.store.Filter` for a search in the syntax described above."""
    statuses: set[Status] = set()
    priorities: set[Priority] = set()
    owner: str | None = None
    function: str | None = None
    labels: list[str] = []
    words: list[str] = []
    for field, value, quoted in _scan(text):
        if field is None:
            words.append(value)
        elif field == "status":
            statuses |= _statuses(value)
        elif field == "priority":
            priorities |= _priorities(value)
        elif field == "owner":
            if owner is not None:
                raise ValidationError("owner: may be given only once")
            # owner:- and owner:none mean unassigned; quoted, they are owners of that name.
            unassigned = not value.strip() or (not quoted and value.strip().lower() in _UNASSIGNED)
            owner = "" if unassigned else value
        elif field == "label":
            if not value.strip():
                raise ValidationError("label: needs a label")
            labels.append(value)
        else:
            if function is not None:
                raise ValidationError("fn: may be given only once")
            if not value.strip():
                raise ValidationError("fn: needs (part of) a function name")
            function = value
    return Filter(
        status=sorted(statuses, key=lambda member: member.rank) or None,
        priority=sorted(priorities, key=lambda member: member.rank) or None,
        owner=owner,
        label=labels or None,
        function=function,
        search_text=" ".join(words) or None,
    )


def _quote(value: str, *, always: bool = False) -> str:
    if value and not always and not any(char.isspace() or char == '"' or char == "\\" for char in value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_query(
    *,
    status: str = "",
    priority: str = "",
    owner: str | None = None,
    labels: Iterable[str] = (),
    function: str = "",
    words: str = "",
) -> str:
    """Search text for the given criteria (the inverse of :func:`parse_query`).

    ``status`` and ``priority`` are raw values such as ``"open"`` or ``"high+"``;
    ``owner`` None means any owner and ``""`` unassigned.  An owner whose name is
    one of the unassigned aliases (``-``, ``none``) is quoted, so it stays that
    owner.
    """
    parts = []
    if status:
        parts.append("status:" + _quote(status))
    if priority:
        parts.append("priority:" + _quote(priority))
    if owner is not None:
        if owner.strip():
            parts.append("owner:" + _quote(owner, always=owner.strip().lower() in _UNASSIGNED))
        else:
            parts.append("owner:-")
    for label in labels:
        if not isinstance(label, str) or not label.strip():
            raise ValidationError(f"invalid label {describe(label)}")
        parts.append("label:" + _quote(label.strip()))
    if function.strip():
        parts.append("fn:" + _quote(function.strip()))
    if words.strip():
        parts.append(" ".join(words.split()))
    query = " ".join(parts)
    parse_query(query)  # every query built here must be readable
    return query
