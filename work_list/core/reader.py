"""Bounds-checked byte reading and text decoding for untrusted input.

:class:`ByteReader` never returns short data: every read either delivers exactly the
requested number of bytes or raises :class:`~.errors.ParseError`.  :func:`decode_text`
turns file or metadata contents into ``str`` with a hard size limit, byte order mark
detection and strict decoding.
"""

from __future__ import annotations

import codecs
from typing import Any, Sequence

from .errors import ParseError

__all__ = ["MAX_INDEX_LENGTH", "MAX_INPUT_BYTES", "ByteReader", "decode_text", "decode_text_detailed"]

MAX_INPUT_BYTES = 64 * 1024 * 1024
"""Largest document (in bytes, or characters for ``str`` input) that is parsed."""

MAX_INDEX_LENGTH = 1 << 20
"""Largest stored index of exports or backups (in bytes, or characters for ``str``) that is parsed.

A valid index is tiny: at most 8 export entries, or 32 backup entries whose origin is at
most 200 characters long.
"""

# Longest first: the UTF-32-LE mark starts with the UTF-16-LE mark.
_BYTE_ORDER_MARKS: tuple[tuple[bytes, str, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32-le", "UTF-32"),
    (codecs.BOM_UTF32_BE, "utf-32-be", "UTF-32"),
    (codecs.BOM_UTF8, "utf-8", "UTF-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le", "UTF-16"),
    (codecs.BOM_UTF16_BE, "utf-16-be", "UTF-16"),
)


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ParseError(f"invalid byte count {value!r}")
    return value


class ByteReader:
    """Sequential reader over an immutable byte string with strict bounds checks."""

    __slots__ = ("_data", "_pos")

    def __init__(self, data: bytes | bytearray | memoryview, *, max_size: int | None = None) -> None:
        if isinstance(data, memoryview):
            data = data.tobytes()
        elif isinstance(data, bytearray):
            data = bytes(data)
        elif not isinstance(data, bytes):
            raise TypeError(f"ByteReader needs bytes, not {type(data).__name__}")
        if max_size is not None:
            limit = _count(max_size)
            if len(data) > limit:
                raise ParseError(f"input is {len(data)} bytes long; the limit is {limit} bytes")
        self._data = data
        self._pos = 0

    def __repr__(self) -> str:
        return f"<ByteReader offset={self._pos} size={len(self._data)}>"

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def offset(self) -> int:
        return self._pos

    @property
    def remaining(self) -> int:
        return len(self._data) - self._pos

    def at_end(self) -> bool:
        return self._pos >= len(self._data)

    def _need(self, count: Any) -> int:
        count = _count(count)
        if count > self.remaining:
            raise ParseError(
                f"unexpected end of input at offset {self._pos}: "
                f"{count} bytes needed, {self.remaining} available"
            )
        return count

    def seek(self, offset: Any) -> None:
        offset = _count(offset)
        if offset > len(self._data):
            raise ParseError(f"offset {offset} is beyond the end of the input ({len(self._data)} bytes)")
        self._pos = offset

    def peek(self, count: int) -> bytes:
        count = self._need(count)
        return self._data[self._pos : self._pos + count]

    def read(self, count: int) -> bytes:
        chunk = self.peek(count)
        self._pos += len(chunk)
        return chunk

    def skip(self, count: int) -> None:
        self._pos += self._need(count)

    def read_u8(self) -> int:
        return self.read(1)[0]

    def read_uint(self, size: int, byteorder: str = "little") -> int:
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 8:
            raise ParseError(f"unsupported integer size {size!r}")
        if byteorder not in ("little", "big"):
            raise ParseError(f"unsupported byte order {byteorder!r}")
        return int.from_bytes(self.read(size), byteorder)

    def startswith(self, prefix: bytes) -> bool:
        return self._data.startswith(prefix, self._pos)

    def consume(self, prefix: bytes) -> bool:
        """Skip ``prefix`` if the remaining input starts with it."""
        if prefix and self.startswith(prefix):
            self._pos += len(prefix)
            return True
        return False

    def read_rest(self) -> bytes:
        chunk = self._data[self._pos :]
        self._pos = len(self._data)
        return chunk


def decode_text(data: Any, *, max_bytes: int = MAX_INPUT_BYTES, what: str = "input") -> str:
    """Decode ``data`` (``str`` or bytes) into text.

    Bytes may start with a UTF-8, UTF-16 or UTF-32 byte order mark; without one they
    must be UTF-8.  Decoding is strict.  A leading U+FEFF is removed from ``str``
    input as well.  Input longer than ``max_bytes`` is rejected before decoding.
    """
    return decode_text_detailed(data, max_bytes=max_bytes, what=what)[0]


def decode_text_detailed(
    data: Any,
    *,
    max_bytes: int = MAX_INPUT_BYTES,
    what: str = "input",
    fallback_encodings: Sequence[str] = (),
) -> tuple[str, str | None]:
    """:func:`decode_text` that may fall back to other encodings.

    Returns ``(text, encoding)``: ``encoding`` is None when the input was ``str``,
    had a byte order mark or was valid UTF-8, otherwise the first entry of
    ``fallback_encodings`` that decoded the bytes strictly.  Unknown codec names are
    skipped.  If nothing decodes, :class:`~.errors.ParseError` reports the UTF-8
    error.
    """
    limit = _count(max_bytes)
    if isinstance(data, str):
        if len(data) > limit:
            raise ParseError(f"{what} is {len(data)} characters long; the limit is {limit}")
        return (data[1:] if data.startswith("\ufeff") else data), None
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ParseError(f"{what} must be text or bytes, not {type(data).__name__}")
    reader = ByteReader(data, max_size=limit)
    encoding, label, skipped = "utf-8", "UTF-8", 0
    has_mark = False
    for mark, name, mark_label in _BYTE_ORDER_MARKS:
        if reader.consume(mark):
            encoding, label, skipped, has_mark = name, mark_label, len(mark), True
            break
    payload = reader.read_rest()
    try:
        return payload.decode(encoding), None
    except UnicodeDecodeError as exc:
        error = ParseError(f"{what} is not valid {label} (byte offset {exc.start + skipped})")
    if not has_mark:
        for fallback in fallback_encodings:
            if not isinstance(fallback, str):
                continue
            try:
                return payload.decode(fallback), fallback
            except (UnicodeDecodeError, LookupError):
                continue
    raise error
