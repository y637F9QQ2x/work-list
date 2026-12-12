"""Descriptions of backups: when a backup was made and why.

Backups are whole stored values kept in a few rotating metadata slots.  To tell them
apart, a small index records for every backup the digest of its value, the UTC time it
was made and its origin (for example "before merging theirs.json")::

    {"format": "work-list-backups", "entries": [{"digest": "...", "saved": "...", "origin": "..."}]}

Entries are matched to backups by digest, so the index stays right even when the slots
were rotated by a version that did not know it.  Everything here is pure standard
library code.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

from .errors import ParseError, ValidationError
from .models import _SINGLE_LINE_FORBIDDEN, describe, normalize_timestamp
from .reader import MAX_INDEX_LENGTH
from .store import parse_json

__all__ = [
    "BACKUP_INDEX_FORMAT",
    "MAX_BACKUP_ENTRIES",
    "MAX_INDEX_LENGTH",
    "MAX_ORIGIN_LENGTH",
    "BackupInfo",
    "clean_origin",
    "decode_backup_index",
    "encode_backup_index",
    "remember_backup",
    "value_digest",
]

BACKUP_INDEX_FORMAT = "work-list-backups"
MAX_BACKUP_ENTRIES = 32
MAX_ORIGIN_LENGTH = 200
_DIGEST = re.compile(r"[0-9a-f]{32}", re.ASCII)


@dataclass(frozen=True)
class BackupInfo:
    """What is known about one backup: its value's digest, when it was made, and why."""

    digest: str
    saved: str = ""
    origin: str = ""


def value_digest(value: Any) -> str:
    """32 hex digits identifying a stored metadata value (text, bytes, numbers, lists, dicts)."""
    if isinstance(value, str):
        data = b"s" + value.encode("utf-8", errors="surrogatepass")
    elif isinstance(value, (bytes, bytearray)):
        data = b"b" + bytes(value)
    else:
        try:
            text = json.dumps(value, sort_keys=True, ensure_ascii=True, default=repr, allow_nan=True)
        except (TypeError, ValueError, RecursionError):
            text = f"<{type(value).__name__}>"
        data = b"j" + text.encode("ascii")
    return hashlib.sha256(data).hexdigest()[:32]


def clean_origin(text: Any) -> str:
    """``text`` as one safe line of at most :data:`MAX_ORIGIN_LENGTH` characters.

    Control characters, line separators, bidirectional formatting characters and
    lone surrogates become spaces; runs of whitespace become one space.
    """
    if not isinstance(text, str):
        return ""
    line = " ".join(_SINGLE_LINE_FORBIDDEN.sub(" ", text).split())
    if len(line) > MAX_ORIGIN_LENGTH:
        line = line[: MAX_ORIGIN_LENGTH - 3] + "..."
    return line


def encode_backup_index(entries: Iterable[BackupInfo]) -> str:
    """JSON text of the backup index (at most :data:`MAX_BACKUP_ENTRIES` entries)."""
    rows = []
    for entry in entries:
        if not isinstance(entry, BackupInfo):
            raise TypeError(f"expected a BackupInfo, not {type(entry).__name__}")
        if _DIGEST.fullmatch(entry.digest) is None:
            raise ValidationError(f"invalid backup digest {describe(entry.digest)}")
        saved = normalize_timestamp(entry.saved, "saved")
        rows.append({"digest": entry.digest, "saved": saved, "origin": clean_origin(entry.origin)})
        if len(rows) >= MAX_BACKUP_ENTRIES:
            break
    return json.dumps({"format": BACKUP_INDEX_FORMAT, "entries": rows}, ensure_ascii=True, separators=(",", ":"))


def _entry(raw: Any) -> BackupInfo:
    if not isinstance(raw, dict):
        raise ParseError(f"a backup entry must be an object, not {type(raw).__name__}")
    digest = raw.get("digest")
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise ParseError(f"invalid backup digest {describe(digest)}")
    try:
        saved = normalize_timestamp(raw.get("saved", ""), "saved")
    except ValidationError as exc:
        raise ParseError(str(exc)) from None
    return BackupInfo(digest, saved, clean_origin(raw.get("origin", "")))


def decode_backup_index(text: Any) -> list[BackupInfo]:
    """Entries of :func:`encode_backup_index` output; invalid entries are dropped.

    Raises :class:`ParseError` when the value is not a backup index at all, or is
    longer than :data:`~.reader.MAX_INDEX_LENGTH`.
    """
    if isinstance(text, (bytes, bytearray)):
        if len(text) > MAX_INDEX_LENGTH:
            raise ParseError(f"the backup index is {len(text)} bytes long; the limit is {MAX_INDEX_LENGTH}")
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError:
            raise ParseError("the backup index is not UTF-8") from None
    if not isinstance(text, str):
        raise ParseError(f"the backup index must be text, not {type(text).__name__}")
    if len(text) > MAX_INDEX_LENGTH:
        raise ParseError(f"the backup index is {len(text)} characters long; the limit is {MAX_INDEX_LENGTH}")
    raw = parse_json(text)
    if not isinstance(raw, dict) or raw.get("format") != BACKUP_INDEX_FORMAT:
        raise ParseError("not a Work List backup index")
    rows = raw.get("entries")
    if not isinstance(rows, list):
        raise ParseError("the backup index has no entry list")
    result: list[BackupInfo] = []
    seen: set[str] = set()
    for row in rows[: MAX_BACKUP_ENTRIES * 4]:
        try:
            entry = _entry(row)
        except ParseError:
            continue
        if entry.digest not in seen:
            seen.add(entry.digest)
            result.append(entry)
    return result[:MAX_BACKUP_ENTRIES]


def remember_backup(entries: Iterable[BackupInfo], info: BackupInfo, keep: Iterable[str]) -> list[BackupInfo]:
    """``info`` first, then the older entries whose backups still exist (digests in ``keep``)."""
    alive = set(keep) | {info.digest}
    result = [info]
    for entry in entries:
        if entry.digest in alive and all(entry.digest != other.digest for other in result):
            result.append(entry)
    return result[:MAX_BACKUP_ENTRIES]
