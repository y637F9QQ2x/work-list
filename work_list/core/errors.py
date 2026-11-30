"""Exception hierarchy of the Work List core.

Every error raised on purpose by the core derives from :class:`WorkListError`, so
callers can catch one type.  Parsers only ever raise :class:`ParseError` (or its
subclass :class:`SchemaError`) for bad input, never ``IndexError``, ``KeyError``,
``RecursionError`` or similar.
"""

from __future__ import annotations

__all__ = [
    "CapacityError",
    "DuplicateIdError",
    "MergeError",
    "NewerSchemaError",
    "NotFoundError",
    "ParseError",
    "SchemaError",
    "ValidationError",
    "WorkListError",
]


class WorkListError(Exception):
    """Base class of every error raised by the Work List core."""


class ValidationError(WorkListError, ValueError):
    """A field value is invalid (wrong type, too long, forbidden characters...)."""


class ParseError(WorkListError, ValueError):
    """Serialized input is malformed or exceeds a hard limit."""


class SchemaError(ParseError):
    """A document has no schema version, or one that this code cannot read."""


class NewerSchemaError(SchemaError):
    """A document was written with a newer schema than this code supports."""


class NotFoundError(WorkListError, LookupError):
    """No work item has the requested id."""


class DuplicateIdError(WorkListError, ValueError):
    """Two work items share an id."""


class CapacityError(WorkListError, ValueError):
    """An operation would exceed a hard limit (number of items, document size)."""


class MergeError(WorkListError, ValueError):
    """The inputs of a merge are inconsistent (for example an id appears twice)."""
