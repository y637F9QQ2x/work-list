"""Export work items as CSV, JSON, Markdown and plain text; read CSV and JSON back.

* JSON is the store's own document format (:func:`~.store.encode_document`), pretty
  printed, UTF-8 friendly (``ensure_ascii=False``) and newline terminated.
* CSV follows RFC 4180: a header row, comma separators, CRLF record ends, fields
  quoted when they contain ``"``, ``,``, CR or LF.  Addresses are written as
  ``0x...``, labels joined with ``;``.  With ``formula_guard`` (the default) cells
  that a spreadsheet would treat as a formula (starting with ``=``, ``+``, ``-``,
  ``@``, ``|``, their full-width forms, tab or CR) get a leading apostrophe; cells
  starting with an apostrophe get one too, so the import side can undo the guard
  unambiguously.  Reading also accepts what spreadsheets write back: semicolon or
  tab separators, another encoding than UTF-8 (when the caller names fallbacks)
  and dates such as ``2026/01/31 12:00``.
* Markdown and plain text are reports; they are not read back.
"""

from __future__ import annotations

import re
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from .errors import CapacityError, ParseError, ValidationError
from .merge import Conflict, ConflictKind, MergeResult
from .models import (
    FIELD_NAMES,
    Priority,
    Status,
    WorkItem,
    changed_fields,
    describe,
    format_address,
    normalize_spreadsheet_timestamp,
    parse_address,
    parse_labels,
)
from .reader import MAX_INPUT_BYTES, decode_text_detailed
from .store import (
    CURRENT_SCHEMA,
    MAX_ITEMS,
    LoadResult,
    _build_index,
    _Diagnostics,
    decode_document,
    encode_document,
)

__all__ = [
    "CSV_COLUMNS",
    "MAX_CSV_COLUMNS",
    "MAX_CSV_FIELD_LENGTH",
    "POLL_ROWS",
    "conflicts_to_markdown",
    "describe_conflict",
    "field_text",
    "format_csv_records",
    "from_csv",
    "from_json",
    "guard_cell",
    "load_csv",
    "load_json",
    "merge_preview_markdown",
    "parse_csv_records",
    "to_csv",
    "to_json",
    "to_markdown",
    "to_text",
    "unguard_cell",
]

CSV_COLUMNS: tuple[str, ...] = FIELD_NAMES
MAX_CSV_COLUMNS = 64
MAX_CSV_FIELD_LENGTH = 65_536
POLL_ROWS = 256
"""Rows (and notes sections) :func:`to_markdown` writes between two calls of its ``poll``."""

# ASCII and full-width formula starters (= + - @ |), tab, CR and the apostrophe.
_FORMULA_TRIGGERS = frozenset("=+-@|\t\r'\uff1d\uff0b\uff0d\uff20\uff5c")
_CSV_NEEDS_QUOTES = re.compile(r'[",\r\n]')
_CSV_QUOTED = re.compile(r'"([^"]*(?:""[^"]*)*)"')
_CSV_DELIMITERS = ",;\t"
_CSV_PLAIN = MappingProxyType(
    {delimiter: re.compile('[^' + re.escape(delimiter) + '"\r\n]*') for delimiter in _CSV_DELIMITERS}
)
_SCAN_WINDOW = 1 << 20
"""Characters one regular expression or ``find`` call of :func:`_detect_delimiter` examines at most."""
_LINE_BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
"""The characters :meth:`str.splitlines` splits at."""
_NON_SPACE = re.compile(r"\S")  # the complement of str.isspace
_LINE_BREAK = re.compile("[" + _LINE_BREAKS + "]")
_LAST_BREAK = re.compile(".*[" + _LINE_BREAKS + "]", re.DOTALL)
_HEX_TOKEN = re.compile(r"(?<![0-9A-Za-z_])0[xX][0-9A-Fa-f]{1,16}(?![0-9A-Za-z_])")
_MAX_NOTE_LINKS = 20
_TIMESTAMP_FIELDS = ("created", "updated")
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>|~&#])")
_BACKTICK_RUNS = re.compile(r"`+")

IdFactory = Callable[[], str]


def _items(items: Iterable[WorkItem]) -> list[WorkItem]:
    return list(_build_index(items, MAX_ITEMS).values())


# ---------------------------------------------------------------------- JSON


def to_json(
    items: Iterable[WorkItem],
    *,
    indent: int = 2,
    image_base: int | None = None,
    revision: str | None = None,
    base_revision: str | None = None,
) -> str:
    """Pretty-printed schema-2 document, newline terminated (header values optional)."""
    text = encode_document(
        items,
        indent=indent,
        ensure_ascii=False,
        image_base=image_base,
        revision=revision,
        base_revision=base_revision,
    )
    return text + "\n"


def load_json(data: Any, *, strict: bool = False) -> LoadResult:
    """Read a Work List JSON document (any supported schema)."""
    return decode_document(data, strict=strict)


def from_json(data: Any, *, strict: bool = True) -> list[WorkItem]:
    return load_json(data, strict=strict).items


# ----------------------------------------------------------------------- CSV


def guard_cell(value: str) -> str:
    """Prefix ``value`` with ``'`` if a spreadsheet could evaluate it (reversible)."""
    return "'" + value if value and value[0] in _FORMULA_TRIGGERS else value


def unguard_cell(value: str) -> str:
    """Undo :func:`guard_cell`."""
    if len(value) >= 2 and value[0] == "'" and value[1] in _FORMULA_TRIGGERS:
        return value[1:]
    return value


def _csv_cell(value: str) -> str:
    if _CSV_NEEDS_QUOTES.search(value):
        return '"' + value.replace('"', '""') + '"'
    return value


def format_csv_records(rows: Iterable[Iterable[str]]) -> str:
    """RFC 4180 text for ``rows`` (CRLF after every record)."""
    return "".join(",".join(_csv_cell(cell) for cell in row) + "\r\n" for row in rows)


def _line_of(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def parse_csv_records(
    text: str,
    *,
    max_records: int = MAX_ITEMS + 1,
    max_fields: int = MAX_CSV_COLUMNS,
    max_field_length: int = MAX_CSV_FIELD_LENGTH,
    delimiter: str = ",",
) -> list[list[str]]:
    """Split RFC 4180 text into records.

    Records end with CRLF, LF or CR.  Quoted fields may contain separators, line
    breaks and doubled quotes.  A quote inside an unquoted field, text after a
    closing quote, an unterminated quote and every limit violation raise
    :class:`ParseError`.  A final line break does not start a new record; blank
    lines elsewhere come back as ``[""]``.  ``delimiter`` is ``,`` (RFC 4180),
    ``;`` or a tab.
    """
    if not isinstance(text, str):
        raise ParseError(f"CSV input must be text, not {type(text).__name__}")
    plain = _CSV_PLAIN.get(delimiter) if isinstance(delimiter, str) else None
    if plain is None:
        raise ValueError(f"unsupported CSV delimiter {delimiter!r}")
    ends = delimiter + "\r\n"
    records: list[list[str]] = []
    record: list[str] = []
    end = len(text)
    pos = 0
    if end == 0:
        return records
    while True:
        if pos < end and text[pos] == '"':
            # A legal field is at most 2 * max_field_length + 2 characters long (every
            # doubled quote gives one character), so the match never scans further.
            cap = pos + 2 * max_field_length + 2
            match = _CSV_QUOTED.match(text, pos, min(end, cap))
            if match is None or (match.end() == cap and cap < end and text[cap] == '"'):
                # Nothing closes the field within the bound, or its "closing" quote is
                # the first half of a doubled quote that straddles the bound.
                if cap < end:
                    raise ParseError(
                        f"a field on line {_line_of(text, pos)} is longer than {max_field_length} characters"
                    )
                raise ParseError(f"unterminated quoted field starting on line {_line_of(text, pos)}")
            value = match.group(1).replace('""', '"')
            pos = match.end()
            if pos < end and text[pos] not in ends:
                raise ParseError(f"unexpected text after a closing quote on line {_line_of(text, pos)}")
        else:
            # One character more than a legal field: the length check below rejects it.
            match = plain.match(text, pos, min(end, pos + max_field_length + 1))
            assert match is not None  # the pattern also matches the empty string
            value = match.group()
            pos = match.end()
            if pos < end and text[pos] == '"':
                raise ParseError(f"unexpected quote inside an unquoted field on line {_line_of(text, pos)}")
        if len(value) > max_field_length:
            raise ParseError(f"a field on line {_line_of(text, pos)} is longer than {max_field_length} characters")
        record.append(value)
        if len(record) > max_fields:
            raise ParseError(f"a record on line {_line_of(text, pos)} has more than {max_fields} fields")
        if pos >= end:
            records.append(record)
            break
        char = text[pos]
        pos += 1
        if char == delimiter:
            continue
        if char == "\r" and pos < end and text[pos] == "\n":
            pos += 1
        records.append(record)
        record = []
        if len(records) > max_records:
            raise ParseError(f"the CSV input has more than {max_records} records")
        if pos >= end:
            break
    if len(records) > max_records:
        raise ParseError(f"the CSV input has more than {max_records} records")
    return records


def to_csv(items: Iterable[WorkItem], *, formula_guard: bool = True) -> str:
    """CSV with a header row and one record per item (see module docs)."""
    rows: list[list[str]] = [list(CSV_COLUMNS)]
    for item in _items(items):
        cells = [
            item.id,
            item.title,
            format_address(item.addr),
            format_address(item.func_addr),
            item.status.value,
            item.priority.value,
            item.owner,
            ";".join(item.labels),
            item.notes,
            item.created,
            item.updated,
        ]
        rows.append([guard_cell(cell) for cell in cells] if formula_guard else cells)
    text = format_csv_records(rows)
    size = len(text.encode("utf-8"))
    if size > MAX_INPUT_BYTES:
        raise CapacityError(f"the CSV export would be {size} bytes; the limit is {MAX_INPUT_BYTES}")
    return text


def _csv_header(record: list[str], strict: bool, diagnostics: _Diagnostics, need_id: bool) -> list[str | None]:
    columns: list[str | None] = []
    seen: set[str] = set()
    for cell in record:
        name = cell.strip().lower()
        if name in seen:
            raise ParseError(f"the CSV header repeats the column {describe(cell)}")
        if name not in CSV_COLUMNS:
            if strict:
                raise ParseError(f"unknown CSV column {describe(cell)}")
            diagnostics.warn(f"ignored unknown CSV column {describe(cell)}")
            columns.append(None)
            continue
        seen.add(name)
        columns.append(name)
    required = ("id", "title") if need_id else ("title",)
    for name in required:
        if name not in seen:
            needed = " (it is needed to match items)" if name == "id" else ""
            raise ParseError(f"the CSV header has no {name!r} column{needed}")
    return columns


def _detect_delimiter(text: str) -> str:
    """``,`` unless the header line has no comma but semicolons or tabs.

    The header line is the first line (as :meth:`str.splitlines` splits) that is not
    blank.  The text is scanned in windows of :data:`_SCAN_WINDOW` characters, so no
    single call works on a whole large input and no list of lines is built.  Every
    match is one character long, so the windows need no overlap.
    """
    window = _SCAN_WINDOW
    size = len(text)
    pos = 0
    tab = False  # a tab in the leading whitespace of the current line
    start = -1
    while pos < size:  # find the first character that is not whitespace
        end = min(size, pos + window)
        found = _NON_SPACE.search(text, pos, end)
        stop = found.start() if found is not None else end
        last_break = _LAST_BREAK.match(text, pos, stop)
        line_from = pos
        if last_break is not None:
            tab = False
            line_from = last_break.end()
        tab = tab or text.find("\t", line_from, stop) >= 0
        if found is not None:
            start = found.start()
            break
        pos = end
    if start < 0:
        return ","
    semicolon = False
    pos = start
    while pos < size:  # the rest of that line
        end = min(size, pos + window)
        line_break = _LINE_BREAK.search(text, pos, end)
        stop = line_break.start() if line_break is not None else end
        if text.find(",", pos, stop) >= 0:
            return ","
        semicolon = semicolon or text.find(";", pos, stop) >= 0
        tab = tab or text.find("\t", pos, stop) >= 0
        if line_break is not None:
            break
        pos = end
    if semicolon:
        return ";"
    return "\t" if tab else ","


def _csv_timestamps(values: dict[str, str], strict: bool, notes: list[str]) -> dict[str, str]:
    result = {}
    for name in _TIMESTAMP_FIELDS:
        try:
            result[name] = normalize_spreadsheet_timestamp(values.get(name, ""), name)
        except ValidationError as exc:
            if strict:
                raise ParseError(str(exc)) from None
            notes.append(f"{exc}; it is treated as unknown")
            result[name] = ""
    return result


def _csv_item(
    values: dict[str, str], id_factory: IdFactory | None, strict: bool = True, notes: list[str] | None = None
) -> WorkItem:
    item_id = values.get("id", "").strip()
    if not item_id:
        if id_factory is None:
            raise ParseError("the id is empty")
        item_id = id_factory()
    status = values.get("status", "").strip()
    priority = values.get("priority", "").strip()
    try:
        stamps = _csv_timestamps(values, strict, notes if notes is not None else [])
        return WorkItem(
            id=item_id,
            title=values["title"],
            addr=parse_address(values.get("addr", ""), "addr"),
            func_addr=parse_address(values.get("func_addr", ""), "func_addr"),
            status=Status.parse(status) if status else Status.TODO,
            priority=Priority.parse(priority) if priority else Priority.MEDIUM,
            owner=values.get("owner", ""),
            labels=parse_labels(values.get("labels", "")),
            notes=values.get("notes", ""),
            created=stamps["created"],
            updated=max(stamps["updated"], stamps["created"]) if stamps["updated"] else "",
        )
    except ValidationError as exc:
        raise ParseError(str(exc)) from None


def load_csv(
    data: Any,
    *,
    formula_guard: bool = True,
    strict: bool = False,
    id_factory: IdFactory | None = None,
    encodings: Iterable[str] = (),
) -> LoadResult:
    """Read CSV written by :func:`to_csv`, by a spreadsheet or by hand.

    The header must contain a ``title`` column and, unless ``id_factory`` is given
    (it then supplies ids for rows with an empty id), an ``id`` column.  Column
    names are case-insensitive and may come in any order; other columns of
    :data:`CSV_COLUMNS` are optional (status defaults to ``todo``, priority to
    ``medium``) and :attr:`LoadResult.columns` tells which ones were present.
    Unknown columns are an error when ``strict`` and ignored otherwise.  Invalid
    rows raise when ``strict`` and are skipped otherwise; in lenient mode a
    timestamp that cannot be read becomes unknown (with a warning) instead.

    A header line without commas but with semicolons or tabs selects that
    separator.  Bytes that are not UTF-8 (and have no byte order mark) are decoded
    with the first of ``encodings`` that works, with a warning.
    """
    text, encoding = decode_text_detailed(data, what="CSV input", fallback_encodings=tuple(encodings))
    records = parse_csv_records(text, delimiter=_detect_delimiter(text))
    diagnostics = _Diagnostics()
    if encoding is not None:
        diagnostics.warn(f"the file is not UTF-8 and was read as {encoding}; check its non-ASCII text")
    # Records whose cells are all whitespace are blank, as for the separator detection.
    header_index = next((index for index, record in enumerate(records) if any(cell.strip() for cell in record)), None)
    if header_index is None:
        raise ParseError("the CSV input has no header row")
    columns = _csv_header(records[header_index], strict, diagnostics, id_factory is None)
    present = frozenset(name for name in columns if name is not None)
    items: list[WorkItem] = []
    seen: set[str] = set()
    for number, record in enumerate(records[header_index + 1 :], start=1):
        if record == [""]:
            continue
        try:
            if len(record) != len(columns):
                raise ParseError(f"it has {len(record)} fields, the header has {len(columns)}")
            values = {
                name: unguard_cell(cell) if formula_guard else cell
                for name, cell in zip(columns, record)
                if name is not None
            }
            notes: list[str] = []
            item = _csv_item(values, id_factory, strict, notes)
            if item.id in seen:
                raise ParseError(f"duplicate id {item.id!r}")
        except ParseError as exc:
            if strict:
                raise ParseError(f"row {number}: {exc}") from None
            diagnostics.warn(f"row {number} skipped: {exc}")
            diagnostics.skipped += 1
            continue
        for note in notes:
            diagnostics.warn(f"row {number}: {note}")
        seen.add(item.id)
        items.append(item)
    return LoadResult(
        items=items,
        warnings=diagnostics.messages(),
        schema=CURRENT_SCHEMA,
        skipped=diagnostics.skipped,
        columns=present,
        encoding=encoding,
    )


def from_csv(
    data: Any,
    *,
    formula_guard: bool = True,
    strict: bool = True,
    id_factory: IdFactory | None = None,
) -> list[WorkItem]:
    return load_csv(data, formula_guard=formula_guard, strict=strict, id_factory=id_factory).items


# ------------------------------------------------------------------ reports


def _md(text: str) -> str:
    """Escape Markdown/HTML syntax in inline text and fold line breaks."""
    return _MD_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def _fence(text: str) -> str:
    longest = max((len(run) for run in _BACKTICK_RUNS.findall(text)), default=0)
    return "`" * max(3, longest + 1)


def _summary(items: list[WorkItem]) -> str:
    counts = {status: 0 for status in Status}
    for item in items:
        counts[item.status] += 1
    parts = ", ".join(f"{counts[status]} {status.label.lower()}" for status in Status)
    noun = "item" if len(items) == 1 else "items"
    return f"{len(items)} {noun} ({parts})"


def _address_md(addr: int | None, link: bool, name: str | None = None) -> str:
    if addr is None:
        return ""
    text = f"`{addr:#x}`"
    if isinstance(name, str) and name.strip():
        text += " " + _md(name)
    return f"[{text}](binaryninja://?expr={addr:#x})" if link else text


def _note_links(notes: str) -> str:
    """Links to the hexadecimal addresses mentioned in ``notes`` ("" if none)."""
    found: list[str] = []
    for match in _HEX_TOKEN.finditer(notes):
        value = int(match.group()[2:], 16)
        text = f"{value:#x}"
        if text not in found:
            found.append(text)
        if len(found) >= _MAX_NOTE_LINKS:
            break
    return ", ".join(f"[`{text}`](binaryninja://?expr={text})" for text in found)


def _function_md(addr: int | None, names: Mapping[int, str], link: bool) -> str:
    if addr is None:
        return ""
    name = names.get(addr)
    if not isinstance(name, str) or not name.strip():
        return _address_md(addr, link)
    text = _md(name)
    return f"[{text}](binaryninja://?expr={addr:#x})" if link else text


def _function_of(item: WorkItem, resolved: Mapping[str, int]) -> int | None:
    return item.func_addr if item.func_addr is not None else resolved.get(item.id)


def _limit(value: int | None, name: str = "max_rows") -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer or None")
    return value


def _cut_notes(notes: str, limit: int | None) -> tuple[str, int]:
    """``(the first limit characters of notes, how many characters were left out)``."""
    if limit is None or len(notes) <= limit:
        return notes, 0
    return notes[:limit], len(notes) - limit


def _left_out(count: int) -> str:
    noun = "character" if count == 1 else "characters"
    return f"... ({count} more {noun}; export the list to read them)"


def _notes_md(notes: str, limit: int | None) -> list[str]:
    """Lines showing ``notes`` in a code fence, cut to ``limit`` characters (with a note saying so)."""
    shown, rest = _cut_notes(notes, limit)
    fence = _fence(shown)
    lines = [fence, *shown.split("\n"), fence]
    if rest:
        lines += ["", _left_out(rest)]
    return lines


def _over_budget(used: int, budget: int | None) -> bool:
    return budget is not None and used > budget


def to_markdown(
    items: Iterable[WorkItem],
    *,
    title: str = "Work List",
    function_names: Mapping[int, str] | None = None,
    link_addresses: bool = False,
    empty_message: str = "No work items.",
    max_rows: int | None = None,
    address_names: Mapping[int, str] | None = None,
    resolved_functions: Mapping[str, int] | None = None,
    warnings: Iterable[str] = (),
    max_note_chars: int | None = None,
    max_detail_chars: int | None = None,
    poll: Callable[[], None] | None = None,
) -> str:
    """Markdown report: summary, a table of the items, then each item's notes.

    All user text is escaped; notes are shown in code fences longer than any
    backtick run they contain.  ``function_names`` maps function start addresses to
    display names; ``resolved_functions`` maps item ids to the function start of
    items without a function address; ``address_names`` maps addresses to a name
    shown next to them (a symbol, or ``function+offset``).  With
    ``link_addresses`` addresses (also those mentioned in notes) become
    ``binaryninja://?expr=`` links, which Binary Ninja reports open in the view.
    ``max_rows`` limits the table (the summary still counts every item);
    ``empty_message`` is shown when there are no items and ``warnings`` above the
    summary.  For reports shown in the UI, ``max_note_chars`` cuts each item's
    notes and ``max_detail_chars`` stops adding notes sections once their text
    exceeds it (both say so in the report); None shows everything.  ``poll`` is
    called every :data:`POLL_ROWS` rows and notes sections; it may raise (for
    example when the user cancelled the export) to stop the work.
    """
    entries = _items(items)
    limit = _limit(max_rows)
    note_limit = _limit(max_note_chars, "max_note_chars")
    budget = _limit(max_detail_chars, "max_detail_chars")
    names = function_names or {}
    labels_of = address_names or {}
    resolved = resolved_functions or {}
    lines = [f"# {_md(title)}", ""]
    for warning in warnings:
        lines += [f"**Warning:** {_md(warning)}", ""]
    if not entries:
        lines.append(_md(empty_message))
        return "\n".join(lines) + "\n"
    lines += [_summary(entries), ""]
    shown = entries if limit is None else entries[:limit]
    lines.append("| ID | Status | Priority | Title | Address | Function | Owner | Labels | Updated |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row, item in enumerate(shown):
        if poll is not None and row % POLL_ROWS == 0:
            poll()
        cells = [
            f"`{item.short_id}`",
            _md(item.status.label),
            item.priority.label,
            _md(item.title),
            _address_md(item.addr, link_addresses, labels_of.get(item.addr) if item.addr is not None else None),
            _function_md(_function_of(item, resolved), names, link_addresses),
            _md(item.owner),
            _md(", ".join(item.labels)),
            item.updated,
        ]
        lines.append("| " + " | ".join(cells) + " |")
    if len(shown) < len(entries):
        lines += [
            "",
            f"Only the first {len(shown)} of {len(entries)} items are listed. Narrow the report with a search, "
            "or export the list to see every item.",
        ]
    noted = [item for item in shown if item.notes]
    if noted:
        lines += ["", "## Notes"]
        used = 0
        for index, item in enumerate(noted):
            if poll is not None and index % POLL_ROWS == 0:
                poll()
            if _over_budget(used, budget):
                rest = len(noted) - index
                noun = "item is" if rest == 1 else "items are"
                lines += ["", f"The notes of {rest} more {noun} not shown here; export the list to read them."]
                break
            section = ["", f"### `{item.short_id}` {_md(item.title)}", "", *_notes_md(item.notes, note_limit)]
            links = _note_links(_cut_notes(item.notes, note_limit)[0]) if link_addresses else ""
            if links:
                section += ["", "Addresses in the notes: " + links]
            lines += section
            used += sum(len(line) + 1 for line in section)
    return "\n".join(lines) + "\n"


def to_text(
    items: Iterable[WorkItem],
    *,
    title: str = "Work List",
    function_names: Mapping[int, str] | None = None,
    empty_message: str = "",
    max_rows: int | None = None,
    resolved_functions: Mapping[str, int] | None = None,
    warnings: Iterable[str] = (),
) -> str:
    """Plain-text report with one line per item (used where Markdown is not shown).

    The first line is the title and summary; ``warnings`` and, without items,
    ``empty_message`` (if not empty) follow it.
    """
    entries = _items(items)
    limit = _limit(max_rows)
    names = function_names or {}
    resolved = resolved_functions or {}
    lines = [f"{' '.join(title.split())}: {_summary(entries)}"]
    lines += [f"Warning: {' '.join(warning.split())}" for warning in warnings]
    if not entries and empty_message.strip():
        lines.append(" ".join(empty_message.split()))
    shown = entries if limit is None else entries[:limit]
    for item in shown:
        where = format_address(item.addr) or "-"
        line = f"{item.short_id:<8}  {item.status.label:<11}  {item.priority.label:<8}  {where:<18}  {item.title}"
        extras = []
        func_addr = _function_of(item, resolved)
        if func_addr is not None:
            name = names.get(func_addr)
            label = " ".join(name.split()) if isinstance(name, str) and name.strip() else format_address(func_addr)
            extras.append(f"function {label}")
        if item.owner:
            extras.append(f"owner {item.owner}")
        if item.labels:
            extras.append("labels " + ", ".join(item.labels))
        if extras:
            line += "  (" + "; ".join(extras) + ")"
        lines.append(line)
    if len(shown) < len(entries):
        lines.append(f"... and {len(entries) - len(shown)} more items")
    return "\n".join(lines) + "\n"


_CONFLICT_TEXT = MappingProxyType(
    {
        ConflictKind.ADD_ADD: "added on both sides with different content",
        ConflictKind.MODIFY_MODIFY: "changed on both sides",
        ConflictKind.MODIFY_DELETE: "changed here, deleted in the other list",
        ConflictKind.DELETE_MODIFY: "deleted here, changed in the other list",
    }
)


def describe_conflict(conflict: Conflict) -> str:
    """One line about a conflict, e.g. ``changed on both sides (title, notes)``."""
    if not isinstance(conflict, Conflict):
        raise TypeError(f"expected a Conflict, not {type(conflict).__name__}")
    text = _CONFLICT_TEXT[conflict.kind]
    return f"{text} ({', '.join(conflict.fields)})" if conflict.fields else text


def _value_text(item: WorkItem, name: str, limit: int | None = 60) -> str:
    value = getattr(item, name)
    if isinstance(value, (Status, Priority)):
        return value.label
    if name in ("addr", "func_addr"):
        return format_address(value) or "none"
    if name == "labels":
        return ", ".join(value) or "none"
    text = " ".join(str(value).split())
    if limit is not None and len(text) > limit:
        return text[: limit - 3] + "..."
    return text or "empty"


def field_text(item: WorkItem, name: str, limit: int | None = 60) -> str:
    """One field of ``item`` as short display text (cut to ``limit`` characters)."""
    if not isinstance(item, WorkItem):
        raise TypeError(f"expected a WorkItem, not {type(item).__name__}")
    if name not in FIELD_NAMES:
        raise ValueError(f"unknown field {name!r}")
    return _value_text(item, name, limit)


def _full_value_md(item: WorkItem | None, name: str, max_note_chars: int | None = None) -> list[str]:
    """Lines showing one field of ``item`` completely (notes in a code fence, cut to ``max_note_chars``)."""
    if item is None:
        return ["deleted"]
    if name == "notes":
        if not item.notes:
            return ["empty"]
        return _notes_md(item.notes, max_note_chars)
    return [_md(_value_text(item, name, None))]


def _side_md(item: WorkItem | None, fields: tuple[str, ...]) -> str:
    if item is None:
        return "deleted"
    if not fields:
        return _md(item.title)
    return "; ".join(f"{name}: {_md(_value_text(item, name))}" for name in fields)


def _more_rows(shown: int, total: int, noun: str) -> list[str]:
    if shown >= total:
        return []
    return ["", f"Only the first {shown} of {total} {noun} are listed here."]


def conflicts_to_markdown(
    conflicts: Iterable[Conflict],
    *,
    title: str = "Merge conflicts",
    max_rows: int | None = None,
    max_note_chars: int | None = None,
    max_detail_chars: int | None = None,
) -> str:
    """Markdown table describing merge conflicts ("mine" = local, "theirs" = remote).

    ``max_rows`` limits the table and the details to the first conflicts (the
    summary still counts all of them).  For reports shown in the UI,
    ``max_note_chars`` cuts the notes shown in the details and
    ``max_detail_chars`` stops adding details once their text exceeds it (both say
    so in the report); None shows everything.
    """
    entries = list(conflicts)
    for entry in entries:
        if not isinstance(entry, Conflict):
            raise TypeError(f"expected a Conflict, not {type(entry).__name__}")
    limit = _limit(max_rows)
    note_limit = _limit(max_note_chars, "max_note_chars")
    budget = _limit(max_detail_chars, "max_detail_chars")
    lines = [f"# {_md(title)}", ""]
    if not entries:
        lines.append("No conflicts.")
        return "\n".join(lines) + "\n"
    noun = "conflict" if len(entries) == 1 else "conflicts"
    lines += [f"{len(entries)} {noun}. Mine is this list, theirs is the other list.", ""]
    shown = entries if limit is None else entries[:limit]
    lines.append("| ID | Conflict | Fields | Mine | Theirs |")
    lines.append("| --- | --- | --- | --- | --- |")
    for entry in shown:
        cells = [
            f"`{entry.item_id[:8]}`",
            _CONFLICT_TEXT[entry.kind],
            ", ".join(entry.fields) or "-",
            _side_md(entry.local, entry.fields),
            _side_md(entry.remote, entry.fields),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    lines += _more_rows(len(shown), len(entries), "conflicts")
    lines += ["", "## Details"]
    used = 0
    for index, entry in enumerate(shown):
        if _over_budget(used, budget):
            rest = len(shown) - index
            noun = "conflict is" if rest == 1 else "conflicts are"
            lines += ["", f"The details of {rest} more {noun} not shown here; the table above lists them."]
            break
        subject = entry.local or entry.remote
        heading = _md(subject.title) if subject is not None else ""
        section = ["", f"### `{entry.item_id[:8]}` {heading}".rstrip()]
        for name in entry.fields or ("title",):
            section += ["", f"**{name}**, mine:", "", *_full_value_md(entry.local, name, note_limit)]
            section += ["", f"**{name}**, theirs:", "", *_full_value_md(entry.remote, name, note_limit)]
        lines += section
        used += sum(len(line) + 1 for line in section)
    return "\n".join(lines) + "\n"


def _preview_row(item: WorkItem, detail: str, link: bool) -> str:
    cells = [f"`{item.short_id}`", _md(item.title), detail, _address_md(item.addr, link)]
    return "| " + " | ".join(cells) + " |"


def merge_preview_markdown(
    merge: MergeResult,
    local: Iterable[WorkItem],
    *,
    title: str = "Merge preview",
    notes: Iterable[str] = (),
    link_addresses: bool = False,
    max_rows: int | None = None,
) -> str:
    """Markdown list of what a merge would add, change (with the fields) and remove.

    ``local`` is the list before the merge; ``notes`` are lines shown below the
    title (which base was used, ignored columns...).  ``max_rows`` limits each
    section's table (its heading still counts every item).
    """
    if not isinstance(merge, MergeResult):
        raise TypeError(f"expected a MergeResult, not {type(merge).__name__}")
    limit = _limit(max_rows)
    before = {item.id: item for item in local}
    after = {item.id: item for item in merge.merged}
    lines = [f"# {_md(title)}", ""]
    for note in notes:
        lines += [_md(note), ""]
    lines.append(
        f"{len(merge.added)} added, {len(merge.changed)} changed, {len(merge.removed)} removed, "
        f"{len(merge.conflicts)} conflicts."
    )
    sections = (
        ("Removed", merge.removed, before, lambda item: _md(item.status.label)),
        (
            "Changed",
            merge.changed,
            after,
            lambda item: "; ".join(
                f"{name}: {_md(_value_text(before[item.id], name))} -> {_md(_value_text(item, name))}"
                for name in changed_fields(before[item.id], item)
            ),
        ),
        ("Added", merge.added, after, lambda item: _md(item.status.label)),
    )
    for heading, ids, source, detail in sections:
        if not ids:
            continue
        column = "Changes" if heading == "Changed" else "Status"
        lines += ["", f"## {heading} ({len(ids)})", "", f"| ID | Title | {column} | Address |", "| --- | --- | --- | --- |"]
        shown = ids if limit is None else ids[:limit]
        lines += [_preview_row(source[item_id], detail(source[item_id]), link_addresses) for item_id in shown]
        lines += _more_rows(len(shown), len(ids), "items")
    return "\n".join(lines) + "\n"
