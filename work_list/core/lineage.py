"""Which earlier list a file descends from: revisions, merge bases, relocation.

A three-way merge needs the common ancestor of the two lists.  Work List records
every list it exports (a bounded history) and the last file it merged, and writes
two header values into its JSON exports:

* ``revision``: the content revision of the exported list, and
* ``base_revision``: the revision of the list the exporting copy last merged.

A revision is a hash of the items with their addresses made relative to the image
base, so copies loaded at different bases compute the same revision for the same
content.  :func:`choose_base` uses these values to pick the snapshot a file
descends from; for files without them (CSV, hand-written or older JSON) it picks
the recorded snapshot that differs least from the file.

:func:`complete_partial` makes a file with missing CSV columns mean "these fields
did not change" instead of "these fields were cleared", and :func:`relocate`
moves addresses when the image base differs.  Everything here is pure standard
library code.
"""

from __future__ import annotations

import enum
import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Sequence

from .errors import ParseError, ValidationError
from .models import (
    CONTENT_FIELDS,
    FIELD_NAMES,
    MAX_ADDRESS,
    WorkItem,
    describe,
    normalize_timestamp,
    relocate_address,
)
from .reader import MAX_INDEX_LENGTH
from .store import MAX_ITEMS, REVISION_PATTERN, parse_json

__all__ = [
    "EXPORT_INDEX_FORMAT",
    "MAX_INDEX_LENGTH",
    "MAX_SNAPSHOTS",
    "BaseChoice",
    "BaseSnapshot",
    "ExportEntry",
    "MatchReason",
    "ORIGINS",
    "choose_base",
    "common_shift",
    "complete_partial",
    "decode_export_index",
    "diff_size",
    "encode_export_index",
    "follow_functions",
    "latest_merge",
    "relocate",
    "remember",
    "revision_of",
    "snapshot_from",
]

MAX_SNAPSHOTS = 8
"""How many exported lists are remembered as possible merge bases."""

EXPORT_INDEX_FORMAT = "work-list-exports"
_REVISION_LENGTH = 32
_ADDRESS_FIELDS = ("addr", "func_addr")


def _relative(value: int | None, image_base: int | None) -> int | None:
    if value is None or image_base is None:
        return value
    return (value - image_base) & MAX_ADDRESS


def revision_of(items: Iterable[WorkItem], image_base: int | None = None) -> str:
    """Content revision: 32 hex digits of SHA-256 over the items sorted by id.

    With ``image_base`` the addresses are hashed relative to it, so the same list
    in a rebased copy has the same revision.  Item order does not matter.
    """
    entries = []
    for item in sorted(items, key=lambda entry: entry.id):
        data = item.to_dict()
        for name in _ADDRESS_FIELDS:
            data[name] = _relative(data[name], image_base)
        entries.append(data)
    text = json.dumps(entries, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:_REVISION_LENGTH]


def relocate(items: Iterable[WorkItem], delta: int) -> list[WorkItem]:
    """The items with every address moved by ``delta`` (modulo 2**64)."""
    if isinstance(delta, bool) or not isinstance(delta, int):
        raise TypeError("delta must be an integer")
    result = []
    for item in items:
        if delta and (item.addr is not None or item.func_addr is not None):
            item = replace(
                item, addr=relocate_address(item.addr, delta), func_addr=relocate_address(item.func_addr, delta)
            )
        result.append(item)
    return result


# ------------------------------------------------------------- base selection


@dataclass(frozen=True)
class BaseSnapshot:
    """A list this copy exported (``origin`` "export") or last merged ("merge").

    ``image_base`` is the image base the list was recorded at (its ``items`` may since
    have been moved to the current base); a file without an image base of its own,
    such as a CSV export, has the addresses of that base.
    """

    revision: str
    items: tuple[WorkItem, ...]
    saved: str = ""
    origin: str = "export"
    image_base: int | None = None


class MatchReason(enum.Enum):
    REVISION = "revision"
    """The file says (or its content shows) that it is one of the recorded lists."""
    BASE_REVISION = "base_revision"
    """The file was exported by a copy that had merged one of the recorded lists."""
    CLOSEST = "closest"
    """The file carries no usable revision; the recorded list closest to it is used."""
    NONE = "none"
    """Nothing recorded matches: there is no base."""


@dataclass(frozen=True)
class BaseChoice:
    """The chosen base; ``shift`` is the amount the file's addresses must be moved by.

    The shift is not zero when the file has no image base of its own and the base was
    recorded at another image base than the current one (the view was rebased since).
    """

    snapshot: BaseSnapshot | None
    reason: MatchReason
    candidates: int = 0
    shift: int = 0

    @property
    def items(self) -> list[WorkItem]:
        return list(self.snapshot.items) if self.snapshot is not None else []


_COMPARED = tuple(name for name in CONTENT_FIELDS if name not in ("id", "created"))


def diff_size(first: Iterable[WorkItem], second: Iterable[WorkItem], fields: Iterable[str] | None = None) -> int:
    """Number of ids that are in only one of the lists or differ in content.

    Only ``fields`` are compared (default: all content fields); ``created`` is never
    compared, since it does not change and spreadsheets rewrite it.
    """
    wanted = _COMPARED if fields is None else tuple(name for name in _COMPARED if name in set(fields))
    left = {item.id: item for item in first}
    right = {item.id: item for item in second}
    count = len(left.keys() ^ right.keys())
    for item_id in left.keys() & right.keys():
        mine, theirs = left[item_id], right[item_id]
        if any(getattr(mine, name) != getattr(theirs, name) for name in wanted):
            count += 1
    return count


def choose_base(
    candidates: Sequence[BaseSnapshot],
    remote: Iterable[WorkItem],
    *,
    revision: str | None = None,
    base_revision: str | None = None,
    image_base: int | None = None,
    columns: Iterable[str] | None = None,
    file_has_base: bool = True,
) -> BaseChoice:
    """Pick the snapshot ``remote`` descends from.

    ``candidates`` are ordered newest first.  In order: the snapshot named by the
    file's ``revision`` or with the same content as the file, the one named by its
    ``base_revision``, then (for files without a matching revision) the snapshot
    sharing at least one id with the file that implies the fewest remote changes
    (the newest on ties).  ``image_base`` is the current image base, which the
    snapshot items and (when ``file_has_base``) the remote addresses refer to;
    ``columns`` are the fields the file provided (see
    :attr:`~.store.LoadResult.columns`), the only ones compared when looking for the
    closest snapshot.

    A file without an image base of its own (``file_has_base`` False, as for CSV)
    has the addresses of the base the snapshot it descends from was recorded at, so
    for every candidate the remote addresses are first moved by the difference
    between the current base and the candidate's; the chosen one's difference is
    returned as :attr:`BaseChoice.shift`.
    """
    remote_items = list(remote)
    by_revision: dict[str, BaseSnapshot] = {}
    for snapshot in candidates:
        if not isinstance(snapshot, BaseSnapshot):
            raise TypeError(f"expected a BaseSnapshot, not {type(snapshot).__name__}")
        by_revision.setdefault(snapshot.revision, snapshot)
    count = len(by_revision)
    moved: dict[int, tuple[list[WorkItem], str]] = {}

    def shift_for(snapshot: BaseSnapshot) -> int:
        if file_has_base or image_base is None or snapshot.image_base is None:
            return 0
        return image_base - snapshot.image_base

    def remote_for(shift: int) -> tuple[list[WorkItem], str]:
        if shift not in moved:
            items = relocate(remote_items, shift) if shift else remote_items
            moved[shift] = (items, revision_of(items, image_base))
        return moved[shift]

    def chosen(snapshot: BaseSnapshot, reason: MatchReason) -> BaseChoice:
        return BaseChoice(snapshot, reason, count, shift_for(snapshot))

    if revision is not None and revision in by_revision:
        return chosen(by_revision[revision], MatchReason.REVISION)
    for snapshot in by_revision.values():
        if remote_for(shift_for(snapshot))[1] == snapshot.revision:
            return chosen(snapshot, MatchReason.REVISION)
    if base_revision is not None and base_revision in by_revision:
        return chosen(by_revision[base_revision], MatchReason.BASE_REVISION)
    remote_ids = {item.id for item in remote_items}
    best: tuple[int, BaseSnapshot] | None = None
    for snapshot in by_revision.values():
        if not remote_ids & {item.id for item in snapshot.items}:
            continue
        score = diff_size(snapshot.items, remote_for(shift_for(snapshot))[0], columns)
        if best is None or score < best[0]:
            best = (score, snapshot)
    if best is not None:
        return chosen(best[1], MatchReason.CLOSEST)
    return BaseChoice(None, MatchReason.NONE, count)


def common_shift(first: Iterable[WorkItem], second: Iterable[WorkItem]) -> int | None:
    """The address difference shared by all located items present in both lists.

    Returns the difference (``second`` minus ``first``) when at least two items with
    an address in both lists all differ by the same nonzero amount, which suggests
    the lists were recorded at different image bases; None otherwise.
    """
    located = {item.id: item.addr for item in first if item.addr is not None}
    found: int | None = None
    count = 0
    for item in second:
        before = located.get(item.id)
        if item.addr is None or before is None:
            continue
        delta = item.addr - before
        if found is not None and delta != found:
            return None
        found = delta
        count += 1
    if count < 2 or not found:
        return None
    return found


# --------------------------------------------------------- partial columns


def complete_partial(
    remote: Iterable[WorkItem],
    columns: Iterable[str] | None,
    base: Iterable[WorkItem],
    local: Iterable[WorkItem],
) -> list[WorkItem]:
    """Fill the fields a file did not provide, so that "missing" means "unchanged".

    ``columns`` lists the fields the file had (None: all).  A missing field takes
    the value of the same item in ``base``, else in ``local``; an item in neither
    keeps its defaults.  ``created`` never changes once an item exists, so it is
    always taken from base or local when they have one (spreadsheets also drop
    the seconds from timestamps), and an unknown ``updated`` is filled the same
    way.
    """
    present = frozenset(FIELD_NAMES) if columns is None else frozenset(columns)
    unknown = present - frozenset(FIELD_NAMES)
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    missing = [name for name in FIELD_NAMES if name not in present and name != "id"]
    base_map = {item.id: item for item in base}
    local_map = {item.id: item for item in local}
    result = []
    for item in remote:
        source = base_map.get(item.id) or local_map.get(item.id)
        if source is None:
            result.append(item)
            continue
        changes: dict[str, Any] = {name: getattr(source, name) for name in missing}
        if source.created:
            changes["created"] = source.created
        if not item.updated and "updated" not in changes:
            changes["updated"] = source.updated
        if changes.get("updated", item.updated) < changes.get("created", item.created):
            changes["updated"] = changes.get("created", item.created)
        result.append(replace(item, **changes))
    return result


def follow_functions(
    remote: Iterable[WorkItem],
    columns: Iterable[str] | None,
    references: Iterable[WorkItem],
    function_start: Callable[[int], int | None],
) -> list[WorkItem]:
    """Give items whose address changed the function containing the new address.

    ``references`` are the known versions of the items (the merge base, else the
    local list).  An item whose ``addr`` differs from its reference while its
    ``func_addr`` is the reference's (or was not in the file: ``columns`` lacks it)
    gets ``function_start(addr)`` (None for no address), the rule the edit form
    follows.  An item without a reference gets it when the file had no ``func_addr``
    column.  Other items are returned unchanged.
    """
    present = frozenset(FIELD_NAMES) if columns is None else frozenset(columns)
    provided = "func_addr" in present
    known = {item.id: item for item in references}
    result = []
    for item in remote:
        reference = known.get(item.id)
        if reference is None:
            follows = not provided and item.addr is not None
        else:
            follows = item.addr != reference.addr and (not provided or item.func_addr == reference.func_addr)
        if follows:
            start = function_start(item.addr) if item.addr is not None else None
            if start != item.func_addr:
                item = replace(item, func_addr=start)
        result.append(item)
    return result


# ------------------------------------------------------------- export index


ORIGINS = ("export", "merge")
"""Where a remembered list came from: this copy exported it, or merged it from a file."""


@dataclass(frozen=True)
class ExportEntry:
    """One remembered list: its revision, when it was recorded, its size and origin."""

    revision: str
    saved: str = ""
    count: int = 0
    origin: str = "export"


def encode_export_index(entries: Iterable[ExportEntry]) -> str:
    """JSON for the list of remembered exports (newest first, at most MAX_SNAPSHOTS)."""
    rows = []
    for entry in list(entries)[:MAX_SNAPSHOTS]:
        if not isinstance(entry, ExportEntry):
            raise TypeError(f"expected an ExportEntry, not {type(entry).__name__}")
        rows.append({"revision": entry.revision, "saved": entry.saved, "count": entry.count, "origin": entry.origin})
    return json.dumps({"format": EXPORT_INDEX_FORMAT, "entries": rows}, separators=(",", ":"))


def _entry(raw: Any) -> ExportEntry:
    if not isinstance(raw, dict):
        raise ParseError(f"an export entry must be an object, not {type(raw).__name__}")
    revision = raw.get("revision")
    if not isinstance(revision, str) or REVISION_PATTERN.fullmatch(revision) is None:
        raise ParseError(f"invalid revision {describe(revision)}")
    saved = raw.get("saved", "")
    count = raw.get("count", 0)
    if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= MAX_ITEMS:
        raise ParseError(f"invalid item count {describe(count)}")
    try:
        saved = normalize_timestamp(saved, "saved")
    except ValidationError as exc:
        raise ParseError(str(exc)) from None
    origin = raw.get("origin", "export")
    if origin not in ORIGINS:
        raise ParseError(f"invalid origin {describe(origin)}")
    return ExportEntry(revision, saved, count, origin)


def decode_export_index(text: Any) -> list[ExportEntry]:
    """Entries of :func:`encode_export_index` output; invalid entries are dropped.

    Raises :class:`ParseError` when the text is not such an index at all, or is
    longer than :data:`~.reader.MAX_INDEX_LENGTH`.
    """
    if isinstance(text, (bytes, bytearray)):
        if len(text) > MAX_INDEX_LENGTH:
            raise ParseError(f"the export index is {len(text)} bytes long; the limit is {MAX_INDEX_LENGTH}")
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError:
            raise ParseError("the export index is not UTF-8") from None
    if not isinstance(text, str):
        raise ParseError(f"the export index must be text, not {type(text).__name__}")
    if len(text) > MAX_INDEX_LENGTH:
        raise ParseError(f"the export index is {len(text)} characters long; the limit is {MAX_INDEX_LENGTH}")
    raw = parse_json(text)
    if not isinstance(raw, dict) or raw.get("format") != EXPORT_INDEX_FORMAT:
        raise ParseError("not a Work List export index")
    rows = raw.get("entries")
    if not isinstance(rows, list):
        raise ParseError("the export index has no entry list")
    result: list[ExportEntry] = []
    seen: set[str] = set()
    for row in rows[: MAX_SNAPSHOTS * 4]:
        try:
            entry = _entry(row)
        except ParseError:
            continue
        if entry.revision not in seen:
            seen.add(entry.revision)
            result.append(entry)
    return result[:MAX_SNAPSHOTS]


def remember(entries: Sequence[ExportEntry], entry: ExportEntry) -> tuple[list[ExportEntry], list[str]]:
    """Put ``entry`` first and keep at most :data:`MAX_SNAPSHOTS` entries.

    The newest ``merge`` entry is never dropped (it is the base the next exports
    name).  Returns the new list and the revisions that dropped out.
    """
    ordered = [entry] + [other for other in entries if other.revision != entry.revision]
    newest_merge = next((other for other in ordered if other.origin == "merge"), None)
    kept: list[ExportEntry] = []
    dropped: list[str] = []
    room = MAX_SNAPSHOTS - (1 if newest_merge is not None else 0)
    for other in ordered:
        if other is newest_merge:
            kept.append(other)
        elif room > 0:
            kept.append(other)
            room -= 1
        else:
            dropped.append(other.revision)
    return kept, dropped


def latest_merge(entries: Iterable[ExportEntry]) -> ExportEntry | None:
    """The newest entry recorded by a merge, or None."""
    return next((entry for entry in entries if entry.origin == "merge"), None)


def snapshot_from(
    revision: str, items: Iterable[WorkItem], *, saved: str = "", origin: str = "export"
) -> BaseSnapshot:
    return BaseSnapshot(revision, tuple(items), saved, origin)

