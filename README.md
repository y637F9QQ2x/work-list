# Work List

Structured analysis TODO tracker in BNDB.

Work List keeps a list of work items - things still to analyse, verify, rename or
document - inside the Binary Ninja database. Each item can point at an address and
its function, so the list travels with the `.bndb` file and every item leads back to
the code it is about.

## Installation

- **Extension Manager:** `Plugins > Manage Extensions`, search for `Work List` and
  install it (once it is listed there).
- **Manually:** clone or unpack this repository into the Binary Ninja user plugin
  folder (`Plugins > Open Plugin Folder...`) and restart Binary Ninja:

  ```
  git clone https://github.com/y637F9QQ2x/work-list
  ```

The folder name does not matter. Work List requires Binary Ninja build 10601 or newer
with Python 3 (3.10 or newer); there are no dependencies beyond the Python standard
library.

## Where to find it

- **Menus:** every command is under **Plugins > Work List** in the main menu and in
  the right-click menu of the disassembly, graph, IL and linear views.
- **Command palette and keys:** all commands can be run from the command palette
  (`Ctrl+P` / `Cmd+P`) and bound to keys in the Keybindings preferences (for example
  `Work List\Next Open Item`).
- **Sidebar:** the **Work List** sidebar (checklist icon, right side) shows the list
  as a table that stays up to date (see [Sidebar](#sidebar)).

Commands only appear where they can do something: `Edit Item Here...`,
`Set Status Here...` and `Delete Item Here...` need an item at the address or in the
function that contains it; `Set Status of Items in Function...` needs items in the
function; `Edit Item...`, `Set Status...`, `Delete Item...`, `Move Item Here...`,
`Show Items with Label...`, `Search...`, `Filter...`, `Refresh Function Links`,
`Remove Done Items...` and the exports need a non-empty list; `Go to Item...`,
`Next Open Item` and `Previous Open Item` need items with an address. The other
commands are always available.

## Work items

| Field | Content |
|---|---|
| Title | Required, one line, up to 256 characters |
| Address | Optional; set from the address the command was run on, changeable in the edit form |
| Function | Start of the function containing the address, if there is one (follows the address) |
| Status | To do, In progress, Done or Won't fix |
| Priority | Low, Medium, High or Critical |
| Owner | Optional, up to 64 characters |
| Labels | Up to 32 labels of up to 64 characters (no `,` or `;`), stored sorted; labels that differ only in case count as one (the first spelling is kept) |
| Notes | Free text with line breaks, up to 16384 characters |
| Created / Updated | UTC timestamps (`2026-01-31T12:00:00Z`), set automatically |

Every item also has an id: 32 random hex digits for items created by Work List (the
first 8 are shown in reports and choice lists); imported ids may be any 1 to 64 ASCII
letters, digits, `.`, `_`, `:` or `-`. Control characters, Unicode bidirectional
override/isolate characters and unpaired surrogates are rejected in all text fields
(notes may contain tabs and line breaks). Leading and trailing whitespace is removed.
Saving an edit that changes nothing does not touch the item or its `Updated` time.

## Commands

**Adding and editing**

- `Add Item Here...` (address) opens a form with title, status, priority, owner,
  labels (comma-separated) and notes. The item gets the address and the start of the
  function that contains it.
- `Add Item for Function...` (function) does the same for the function's start address.
- `Add General Item...` adds an item without an address.
- `Edit Item Here...`, `Set Status Here...` and `Delete Item Here...` (address) work on
  the items at the address; where there are none (IL views often report a different
  address for a line than the instruction an item was created at), on the items of
  the function that contains the address. With several items you choose one. The
  status question names the item's id, title, address and function (for example
  `New status for 1a2b3c4d "Check key schedule" at 0x401120 in main (now To do):`),
  and the status question, the delete confirmation and the edit form's title say so
  when the item was found in the function rather than at the address.
- `Edit Item...`, `Set Status...` and `Delete Item...` let you choose from the whole
  list. The edit form also has an **Address** field: type another address (hex, a
  symbol or an expression such as `main+0x10`, as in Binary Ninja's Go To dialog) to
  move the item (its function follows), or clear it to make it a general item. The
  item keeps its id and history.
- `Move Item Here...` (address) gives a chosen item this address and its function.
- `Set Status of Items in Function...` (function) changes the status of every item of
  the function at once (with a confirmation when more than one item changes).
- `Remove Done Items...` deletes every done and won't-fix item after a confirmation;
  the list before the clean-up is kept as a backup (if that backup cannot be made,
  nothing is deleted). The backup and the deletion run in a cancellable background task.
- `Refresh Function Links` recomputes the function of every item from its address
  (after functions were created, removed or changed, or for imported items), in a
  cancellable background task.

If a form entry is invalid (for example an empty title or a label with `;`), the form
opens again with everything you typed and the problem named at the top. Deleting asks
for confirmation; deleted items cannot be brought back with Undo.

New items get the owner and priority from the settings below.

**Finding items**

- `Go to Item...` navigates to a chosen item; `Next Open Item` and
  `Previous Open Item` (address) go to the next or previous address with an open item
  (wrapping around at the end).
- `Show Work List`, `Show Open Items` (to do and in progress), `Show My Items` (owner
  is the `work_list.defaultOwner` setting), `Show Items with Label...`,
  `Show Items in Function` (function; items recorded with the function or whose address
  lies in it), `Show Items in Selection` (the selected address range), `Search...` and
  `Filter...` open a Markdown report: a summary line, a table of the items and each
  item's notes. Items are sorted by status (to do, in progress, done, won't fix), then
  by priority (highest first), then by address. Addresses and function names are
  `binaryninja://?expr=` links, which Binary Ninja reports open in the view; addresses
  inside a function also show `function+offset`, data addresses their symbol, and
  hexadecimal addresses mentioned in notes are linked below the notes. Items without
  a recorded function show the function that contains their address. Reports list at
  most 2000 items (the summary counts all of them; narrow the report with a search,
  or export the list). An empty report says why (for example "No open work items.
  (3 items done or won't fix.)").
- `Search...` takes words and field criteria, see [Search syntax](#search-syntax).
  `Filter...` asks for status, priority, owner, labels, function name and words in a
  form and shows the equivalent search in the report title.

**Tags**

- Open items are marked with a tag of the type "Work List" at their address (text such
  as `To do, High: Check key schedule [1a2b3c4d]`). Inside a function the tag is an
  address tag of that function, so it is shown inline in disassembly, graph and IL
  views and listed with the function's tags; outside functions it is a data tag. With
  the setting `work_list.tagOpenItems` (on by default) the tags are updated after
  every change made with Work List; after the first change in a session, and the first
  change after the setting was off, a background task also checks every other tag
  (until that check has succeeded, the next change starts it again).
- Tag changes made by Work List are not part of Binary Ninja's undo history, just like
  the changes of the list itself, so `Undo` never brings back tags of items that were
  changed or deleted, and never removes tags of items that are still open.
- `Sync Tags` makes all tags of this type match the list on demand: tags where no open
  item is are removed, tags of other types are not touched, and addresses that are not
  valid in the view are skipped. The command runs as a cancellable background task;
  cancelling it reverts the changes it made.

**Export, import and merge**

- `Plugins > Work List > Export > CSV...`, `Plugins > Work List > Export > JSON...` and
  `Plugins > Work List > Export > Markdown...` write the whole list to a file (in a
  cancellable background task; the file is written to a temporary file first and then
  renamed, so cancelling or a failed write leaves an existing file as it was). A new
  file gets the usual permissions (the umask applies on Linux and macOS); a file that
  is replaced keeps its permissions. An export never changes what a later merge treats
  as deleted: CSV and JSON exports are only *remembered* as possible merge bases (see
  [Merging](#merging)); a list too large to be remembered is still exported, and the
  message says so.
- `Import Items...` reads a Work List JSON or CSV file and adds the items whose ids are
  not in the list yet (in a cancellable background task). Existing items are never
  changed; the message says how many were already present and how many have the same
  id but different content. Items of a CSV file without a `func_addr` column get the
  function that contains their address, and the addresses of a CSV file that comes
  from a list exported before the view was rebased are moved to the current image base
  (see [Merging](#merging)).
- `Merge Changes...` performs a three-way merge of a JSON or CSV file into the list
  (see [Merging](#merging)).
- `Restore Backup...` brings back items from a backup: either only the items that are
  missing from the list, or the whole backed-up list (the current list is backed up
  first; if that backup cannot be made, the list is not replaced). Each backup is
  listed with the time it was made and why (for example
  `Backup 1 (newest, 2026-01-31 12:00:00 UTC, before merging theirs.json): 12 items: ...`).

While one of these background tasks runs, other Work List commands on the same file are
refused with a message; they can be run again when it has finished.

## Sidebar

The Work List sidebar shows the items of the current file in a table (status,
priority, title, address, function, owner, labels). Type a search in the box at the
top (same syntax as `Search...`) and untick **Open items only** to see done items as
well. Double-click a row to go to its address (an item without one opens for
editing); right-click for **Go to Address**, **Edit...**, **Set Status**,
**Delete...** and **Add General Item...**. Click a column header to sort by it
(again to reverse; until then the table is in report order). The table follows changes made by commands, scripts or other
windows within about two seconds. Updates keep the selected item and the scroll position,
and the table is only rebuilt when the rows it shows changed.

## Search syntax

`Search...`, `Filter...`, the sidebar and the scripting API use the same syntax:
words that must all occur (case-insensitively) in the id, title, owner, notes,
labels, status or priority (values and display names such as `in progress` or
`high`), the hexadecimal addresses or the function name of an item, plus criteria:

| Criterion | Meaning |
|---|---|
| `status:open` | to do or in progress (`closed`: done or won't fix; or `todo`, `in_progress`, `done`, `wontfix`; several separated by commas) |
| `priority:high+` | high or critical (`priority:low,medium`: one of these; alias `prio:`) |
| `label:crypto` | carries the label (repeat for several; alias `tag:`) |
| `owner:alice` | owned by alice (`owner:-` or `owner:none`: unassigned; `owner:"none"`: the owner named none) |
| `fn:Decrypt` | in a function whose name contains `Decrypt` (alias `function:`) |

Values with spaces are written in double quotes (`label:"to check"`); a quoted value is
taken literally. A word with a colon whose prefix is not one of these names (such as
`a:b`) is an ordinary word.

## File formats

**JSON** is the format the list is stored in:
`{"format": "work-list", "schema": 2, "items": [...]}`, one object per item with the
fields `id`, `title`, `addr`, `func_addr` (integers or `null`), `status`, `priority`,
`owner`, `labels`, `notes`, `created` and `updated`. The header may also contain
`image_base` (the image base the addresses refer to), `revision` (the content revision
of an exported list) and `base_revision` (the revision of the list the exporting copy
last merged); readers that do not know them ignore them. Exports are indented UTF-8.

**CSV** follows RFC 4180: a header row with the same column names, comma separators,
CRLF line ends and quoted fields where needed. Addresses are written as `0x...` and
labels are joined with `;`. Files are written in UTF-8 with a byte order mark so that
spreadsheet applications detect the encoding. Cells that a spreadsheet would treat as
a formula (starting with `=`, `+`, `-`, `@`, `|`, their full-width forms, tab or
carriage return) get a leading apostrophe, and so do cells that start with an
apostrophe; the import removes it again (setting `work_list.csvFormulaGuard`).

When reading CSV, column names are case-insensitive and may come in any order; only
`title` is required (and `id` for a merge). Rows without an id get a new one on
import, status defaults to `todo` and priority to `medium`; status and priority also
accept the display names (`In progress`, `Won't fix`, ...). Addresses are hexadecimal
with or without `0x` (`_` and WinDbg-style `` ` `` separators are accepted). Unknown
columns are ignored. Files saved again by a spreadsheet are understood:

- semicolon- or tab-separated files (detected from the header line);
- files in the system code page instead of UTF-8 (for example Excel's
  "CSV (Comma delimited)" on Japanese or Western Windows): they are read with the
  system code page, else as Windows-1252, and the message says so - check the
  non-ASCII text;
- timestamps as spreadsheets write them: `2026/01/31 12:00`, `2026.01.31`,
  `1/31/2026 1:05 PM`, `31.01.2026 12:00:30`, ISO 8601 without seconds or with a UTC
  offset (`Z`, `+02:00`, `-0500`; none means UTC). A date such as `1/2/2026`, where
  day and month cannot be told apart, and any other unreadable timestamp is treated as
  unknown (with a warning) instead of rejecting the row.

**Markdown** exports contain the same report as `Show Work List` (all items), without
links. They cannot be imported.

Imported JSON files may be UTF-8 (with or without byte order mark), UTF-16 or UTF-32
with a byte order mark. `Import Items...` skips entries that cannot be read and lists
them in the log.

## Merging

`Merge Changes...` merges the changes made in another copy of the list, matching items
by id against a base - the common ancestor of both lists. Work List remembers the last
eight lists it exported as CSV or JSON and the last file it merged, and picks the base
the incoming file descends from:

1. the list named by the file's `revision` (or with exactly the file's content): the
   file is one of this database's exports, possibly edited;
2. the list named by the file's `base_revision`: the file was exported by a copy that
   had merged one of this database's lists;
3. for files without these values (CSV, older or hand-made JSON): the remembered list
   that differs least from the file.

If nothing matches, there is no base and nothing is deleted: items with the same id and
different content are conflicts. With the base, for every item:

- added or changed on one side only: that side's version is used;
- deleted on one side and unchanged on the other: the item is deleted;
- changed on both sides: fields changed on one side are combined; a field changed to
  different values on both sides is a conflict. The address and the function merge
  together, so an item never gets the address of one side and the function of the
  other;
- labels are merged as sets (additions and removals from both sides are kept);
- deleted on one side and changed on the other: conflict.

When the file changes the address of an item but not its function (or has no
`func_addr` column), the item gets the function that contains the new address, as in
the edit form; a function changed together with the address is kept.

A CSV file that lacks columns (for example after columns were hidden or deleted in a
spreadsheet) keeps the current values of the missing fields instead of clearing them,
and `created` never changes. A file with entries that cannot be read, or with rows
without an id, is refused, because those entries would count as deleted.

If there are conflicts, the Merge Conflicts report lists them with the full values of
both sides; you choose to keep your version for every conflict, take the file's
version for every conflict, decide for each conflict, or cancel to read the report
first. When deciding for each conflict, every question but the last also offers to
keep your version, or take the file's, for that conflict and all remaining ones.
Before anything changes, the Merge Preview report lists the items that will be added,
changed (with the changed fields) or removed, and the confirmation names the removed
items and the base that was used. Like the other reports, both reports list at most
2000 conflicts or items per section (the counts include all of them). The list before
the merge is kept as a backup (`Restore Backup...` brings it back). After a merge, the merged file becomes the
base that the next JSON exports name in `base_revision`.

The merge works best when two copies exchange JSON files back and forth: export, let
the other side merge and continue, merge their export, and so on. Copies opened at
different image bases can exchange JSON files: addresses are moved to the local image
base when the file is read. CSV files carry no image base: the addresses of a CSV file
are taken to be those of the image base its base list was recorded at, so a CSV export
merged back after the view was rebased is moved to the current base (the confirmation
says so). Use JSON between copies loaded at different bases; when every address in a
CSV file differs from the base list by the same amount, the confirmation warns that the
file may come from such a copy.

## Scripting API

Scripts and other plugins can use Work List through `work_list_api`, which is
importable once Work List is loaded:

```python
import work_list_api as wl

item = wl.add_item(bv, "Check this memcpy", addr=here, labels=["memcpy"], priority="high")
wl.add_items(bv, [{"title": f"Call at {a:#x}", "addr": a} for a in addresses])  # one save
for item in wl.query(bv, "status:open label:memcpy"):
    print(item.short_id, item.title, hex(item.addr))
wl.set_status(bv, item.id, "done")
wl.update_item(bv, item.id, addr=other)   # the function follows the address
wl.delete_item(bv, item.id)
```

Available: `items`, `get_item`, `query` (search syntax), `add_item`, `add_items`,
`update_item`, `set_status`, `delete_item` and `sync_tags`. Every call takes the
per-file lock (waiting up to 10 seconds for a running Work List operation, then
raising `work_list_api.BusyError`), refuses lists written by a newer Work List, saves
once and updates the tags when `work_list.tagOpenItems` is on. Items are immutable
`WorkItem` objects; errors derive from `WorkListError`. Function addresses default to
the function containing `addr`, owner and priority to the settings.

## Settings

The settings are in **Settings > Work List**.

| Setting | Title | Default | Meaning |
|---|---|---|---|
| `work_list.defaultOwner` | Default Owner | empty | Owner filled in for new items, and whose items `Show My Items` lists. |
| `work_list.defaultPriority` | Default Priority | `medium` | Priority preselected for new items. |
| `work_list.tagOpenItems` | Update Tags Automatically | on | Keep the "Work List" tags at the addresses of open items up to date after every change (not part of the undo history). |
| `work_list.csvFormulaGuard` | Protect CSV Cells From Formula Evaluation | on | Add (on export) and remove (on import) the apostrophe in front of CSV cells that could be evaluated as formulas. |

## Storage and robustness

The list is stored in the metadata of the view the command runs on (normally the
analysis view), so it is saved with the database. Every item is one JSON value under
the key `work_list.item.<id>` (with the image base its addresses refer to), and
`work_list.items` holds the order of the items. A change writes only the values of
the items it changed (plus the order when items were added, deleted or reordered), so
database snapshots grow by the changed items only. Reading the list lists the metadata
keys without converting their values and then reads only the item values, so backups,
remembered exports and other plugins' metadata do not slow the commands down. Other keys: `work_list.revision` (a
token rewritten by every save that changed something, so menus can tell whether the
list changed without reading it), `work_list.exports` and
`work_list.export.<revision>` (the remembered exports and merged files, whole lists),
`work_list.base` (a merge base in an older single-document layout, still read),
`work_list.document.backup` with `.1` to `.7` (backups, newest first) and
`work_list.backups` (when and why each backup was made).

- With Binary Ninja Enterprise collaboration, Binary Ninja merges the metadata of two
  analysts' snapshots key by key, so changes to different items are combined: items
  added, edited or deleted on either side are all kept. The item values decide which
  items exist; an item whose place in the order was lost in the merge is listed after
  the others (oldest first) until the next change writes the order again.
- A list stored as one JSON document under `work_list.document` (an older layout) is
  read as before and stored one value per item with the next change; the document is
  kept as a backup. Tools that only know the single document do not see a list stored
  per item; a document written next to it is kept as a backup (`Restore Backup...`
  brings its items back) and removed with the next change.
- Documents and item values carry a schema number. Schema 1 documents
  (`{"version": 1, ...}` with the item fields `address`, `function`, `state`, a
  numeric `priority` from 1 to 4, `assignee`, comma-separated `tags`, `note` and a Unix
  `timestamp`) are read and converted to schema 2 with the next change. A list written
  with a newer schema is left unchanged: the commands refuse to use it until Work List
  is updated.
- Every item records the image base. When the view is rebased or the file is opened at
  another base, the item addresses are moved by the difference when the list is read
  (the log says so); an item is saved at the current base the next time it changes.
- If stored items cannot be read (or were written by a newer Work List), the readable
  items are used, and a message box (once per session) and a warning line in every
  report say so. The values that cannot be read are left unchanged in the database -
  no save overwrites or removes them - and a copy is kept as a backup. A list stored
  as one document that cannot be read completely is copied to a backup before it is
  replaced. Lists replaced by a merge, a clean-up or a restore are backed up as well
  (when that backup cannot be made, the list is left as it is and the command says
  so); the eight newest distinct backups are kept, and `Restore Backup...` reads them.
  A stored value that Binary Ninja itself cannot convert is treated like a value that
  cannot be read.
- Input is limited to 64 MiB, 100000 items, a JSON nesting depth of 32, 24-digit
  integers, 64 CSV columns and 65536 characters per CSV field (stored lists of exports
  and backups to 1 MiB); duplicate JSON keys, `NaN` and `Infinity` are rejected.
  Invalid input produces an error message, not a crash. Reports show at most 2000
  characters of each item's notes and stop adding notes after about two million
  characters (the export keeps everything).
- Commands that change the list hold a per-file lock; a second command started while
  one is running is refused with a message.
- Choice lists with characters outside Latin-1 (Japanese, Chinese, Cyrillic titles...)
  are shown in a Unicode selection dialog in the UI; where that is not available they
  fall back to Binary Ninja's choice input with `\uXXXX` escapes, and each entry also
  shows the id, status, priority, address, function and labels.

## Limitations

- An item changed by two analysts at the same time keeps one side's version when
  collaboration snapshots are merged (Binary Ninja merges per key, not per field);
  exchange JSON files with `Merge Changes...` to merge such items field by field.
- Work List changes, and the tag changes Work List makes, are not part of Binary
  Ninja's undo history.
- `Merge Changes...` and `Restore Backup...` ask their questions between their steps
  and do their work in the command itself rather than in a background task, so
  merging a very large file or restoring a very large backup makes Binary Ninja wait
  until they have finished.
- Reports list at most 2000 items and shorten long notes (see above); export the list
  to read everything. Markdown exports cannot be imported.
- CSV files carry no image base: use JSON between copies loaded at different image
  bases (see [Merging](#merging)).

## Prior art

Work List is a modest helper built on ideas and tools that others created before it,
and it owes them sincere thanks:

- Jordan Wiens of Vector 35 described the idea in the Binary Ninja
  [work-list feature request](https://github.com/Vector35/binaryninja-api/issues/2373):
  collect functions, cross-references, tags and notes in a list, check them off, and
  save the list in the database. Work List is an independent, partial attempt at that
  request as an extension, not the feature Vector 35 may build.
- Binary Ninja's own [tags and bookmarks](https://docs.binary.ninja/guide/index.html#tagsbookmarks)
  (Vector 35) already mark and list addresses of interest. The tags Work List sets are
  ordinary Binary Ninja tags, and the extension relies on that API throughout.
- [binaryninja-bookmarks](https://github.com/joshwatson/binaryninja-bookmarks) by Josh
  Watson (MIT license, now archived) brought bookmarks to Binary Ninja before tags were
  built in.
- [Notepad](https://github.com/jonpalmisc/bn-notepad) by Jon Palmisciano (MIT license,
  now archived) keeps free-form notes inside Binary Ninja.
- [Ghidra](https://github.com/NationalSecurityAgency/ghidra) by the National Security
  Agency (Apache-2.0) has a Bookmarks window with note bookmarks and categories, and
  [IDA Pro](https://docs.hex-rays.com/core/user-interface/concepts/subviews) by Hex-Rays
  (proprietary) has a Bookmarks window with descriptions and folders; both are mature
  ways to mark and revisit places in a program.
- The OWASP Foundation's public
  [CSV Injection](https://community.owasp.org/attacks/CSV_Injection) guidance
  (CC BY-SA 4.0) describes the risk that the CSV formula guard addresses. The guard is
  a small, partial application of that advice, and OWASP itself notes that no CSV
  sanitization is safe for every spreadsheet application.

What Work List adds is narrow: a status, a priority, an owner and labels for each item,
reports and a sidebar for them, and CSV/JSON exchange with a three-way merge. It does
not aim to replace any of the tools above.

No code from these projects is used; this implementation follows the public Binary
Ninja API documentation, and the public RFC 4180 (CSV) and RFC 3339 (timestamp)
documentation for its file formats. Work List is not affiliated with or endorsed by
Vector 35, Josh Watson, Jon Palmisciano, the National Security Agency, Hex-Rays or the
OWASP Foundation.

## Development

The plugin is split into a pure Python core (`work_list/core`, standard library only)
and the Binary Ninja glue (`work_list/bn_adapter.py`, `work_list/plugin.py`,
`work_list/api.py`).

```
python -m pip install pytest "coverage[toml]"
python -m pytest tests/
python -m coverage run -m pytest tests/ && python -m coverage report
```

The tests run against a stand-in for the Binary Ninja API in `tests/fake_binaryninja`
that mirrors the signatures of the real one. They include seeded fuzzing of every
parser (2000 iterations each), round-trip tests for JSON and CSV, CSV checks against
Python's `csv` module and each rule of the RFC 4180 grammar, RFC 3339 timestamp
cases, property tests of the merge and of the per-item storage, collaboration
snapshots merged key by key, and end-to-end merges between copies at different image
bases and after a rebase. The sidebar tests use small stand-ins for `PySide6` and
`binaryninjaui` in the same folder and never load the real Qt, so they run everywhere;
painting, layout and real scrolling are checked inside Binary Ninja only. The coverage
report fails below 90% line and branch coverage of the core. The suite runs on Python
3.10 to 3.13.

| Environment variable | Effect |
|---|---|
| `BN_PYTHON_DIR` | The `python` folder of a Binary Ninja installation: `tests/test_api_conformance.py` compares the stand-in API with its sources (the usual install folders are tried without it; the test is skipped where none is found). |
| `WORK_LIST_PERF` | Set to any value to also check elapsed-time budgets (for example that parsing JSON stays linear); without it the timed tests run their work and functional checks only. |

## License

Work List bundles no third-party code or data. The stand-in for the Binary Ninja API
that the tests use (`tests/fake_binaryninja`) was written for this project; it follows
the names, signatures and enum values of the public Binary Ninja Python API (MIT
License, Copyright (c) Vector 35 Inc.) so that the tests see the same interface.

MIT, see [LICENSE](LICENSE).
