"""Revisions, merge-base selection, partial CSV completion, relocation and the export index."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from _support import make_item
from work_list.core.errors import ParseError
from work_list.core.lineage import (
    EXPORT_INDEX_FORMAT,
    MAX_INDEX_LENGTH,
    MAX_SNAPSHOTS,
    BaseChoice,
    BaseSnapshot,
    ExportEntry,
    MatchReason,
    choose_base,
    common_shift,
    complete_partial,
    decode_export_index,
    diff_size,
    encode_export_index,
    follow_functions,
    latest_merge,
    relocate,
    remember,
    revision_of,
    snapshot_from,
)
from work_list.core.merge import three_way_merge
from work_list.core.models import FIELD_NAMES, MAX_ADDRESS, Status


def snap(revision, *items, origin="export", saved=""):
    return BaseSnapshot(revision, tuple(items), saved, origin)


class TestRevision:
    def test_order_does_not_matter_and_content_does(self):
        a, b = make_item("a", "A"), make_item("b", "B")
        assert revision_of([a, b]) == revision_of([b, a])
        assert len(revision_of([a])) == 32 and all(char in "0123456789abcdef" for char in revision_of([a]))
        assert revision_of([a]) != revision_of([replace(a, title="A2")])
        assert revision_of([a]) != revision_of([replace(a, updated="2027-01-01T00:00:00Z")])
        assert revision_of([]) == revision_of(())

    def test_addresses_are_hashed_relative_to_the_image_base(self):
        here = [make_item("a", addr=0x401000, func_addr=0x400F00)]
        there = [make_item("a", addr=0x11000, func_addr=0x10F00)]
        assert revision_of(here, 0x400000) == revision_of(there, 0x10000)
        assert revision_of(here) != revision_of(there)
        wrapped = [make_item("a", addr=0x10)]
        assert revision_of(wrapped, 0x20) == revision_of([make_item("a", addr=MAX_ADDRESS - 0xF)], 0)


class TestRelocate:
    def test_moves_both_addresses(self):
        items = [make_item("a", addr=0x401000, func_addr=0x400F00), make_item("b"), make_item("c", addr=0x10)]
        moved = relocate(items, -0x3F0000)
        assert [(item.addr, item.func_addr) for item in moved] == [(0x11000, 0x10F00), (None, None), ((0x10 - 0x3F0000) & MAX_ADDRESS, None)]
        assert relocate(moved, 0x3F0000) == items
        assert relocate(items, 0)[0] is items[0]
        assert moved[1] is items[1]  # items without addresses are not copied

    def test_rejects_non_integers(self):
        with pytest.raises(TypeError):
            relocate([], 1.5)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            relocate([], True)  # type: ignore[arg-type]


class TestChooseBase:
    def test_declared_revision_wins(self):
        old = snap("1" * 32, make_item("x", "X"))
        new = snap("2" * 32, make_item("x", "X"), make_item("y", "Y"))
        remote = [make_item("x", "X edited")]
        choice = choose_base([new, old], remote, revision="1" * 32)
        assert choice == BaseChoice(old, MatchReason.REVISION, 2) and choice.items == [make_item("x", "X")]

    def test_identical_content_is_recognised_without_a_declaration(self):
        items = [make_item("x", "X", addr=0x401000)]
        recorded = snap(revision_of(items, 0x400000), *items)
        assert choose_base([recorded], items, image_base=0x400000).reason is MatchReason.REVISION

    def test_base_revision_is_next(self):
        merged = snap("3" * 32, make_item("x", "X"), origin="merge")
        other = snap("4" * 32, make_item("x", "X"), make_item("y", "Y"))
        choice = choose_base([other, merged], [make_item("x", "changed")], revision="9" * 32, base_revision="3" * 32)
        assert choice.snapshot is merged and choice.reason is MatchReason.BASE_REVISION

    def test_closest_snapshot_without_revisions(self):
        s0 = snap("a" * 32, make_item("x", "X"))
        s1 = snap("b" * 32, make_item("x", "X"), make_item("y", "Y"))
        remote = [make_item("x", "X edited")]
        assert choose_base([s1, s0], remote).snapshot is s0  # S1 would imply y was deleted remotely
        assert choose_base([s1, s0], remote).reason is MatchReason.CLOSEST
        tie_newer = snap("c" * 32, make_item("x", "X"))
        assert choose_base([tie_newer, s0], remote).snapshot is tie_newer  # ties: the newest

    def test_unrelated_snapshots_are_not_used(self):
        unrelated = snap("d" * 32, make_item("other"))
        choice = choose_base([unrelated], [make_item("x")])
        assert choice == BaseChoice(None, MatchReason.NONE, 1) and choice.items == []
        assert choose_base([], [make_item("x")]).reason is MatchReason.NONE

    def test_duplicate_revisions_keep_the_first(self):
        first = snap("e" * 32, make_item("x", "first"))
        second = snap("e" * 32, make_item("x", "second"))
        assert choose_base([first, second], [], revision="e" * 32).snapshot is first

    def test_rejects_other_objects(self):
        with pytest.raises(TypeError):
            choose_base(["not a snapshot"], [])  # type: ignore[list-item]

    def test_diff_size(self):
        a, b, c = make_item("a"), make_item("b"), make_item("c")
        assert diff_size([a, b], [a, b]) == 0
        assert diff_size([a, b], [a, replace(b, title="x"), c]) == 2
        assert diff_size([a, replace(b, updated="2027-01-01T00:00:00Z")], [a, b]) == 0  # updated alone is no change

    def test_closest_snapshot_compares_only_the_file_columns(self):
        s0 = snap("a" * 32, make_item("x", "X", notes="n0"), make_item("y", "Y", notes="n0"))
        s1 = snap("b" * 32, make_item("x", "X", notes="n1"), make_item("y", "Y", notes="n1"))
        narrow = [make_item("x", "X edited"), make_item("y", "Y")]  # no notes column: notes are ""
        assert choose_base([s1, s0], narrow).snapshot is s1  # every snapshot differs in notes: newest
        old_titles = snap("c" * 32, make_item("x", "X"), make_item("y", "Old Y", notes="n1"))
        assert choose_base([old_titles, s0], narrow, columns={"id", "title"}).snapshot is s0

    def test_created_is_not_compared(self):
        recorded = make_item("x", "X", created="2026-01-31T12:00:37Z")
        truncated = make_item("x", "X", created="2026-01-31T12:00:00Z")
        assert diff_size([recorded], [truncated]) == 0
        assert diff_size([recorded], [replace(truncated, notes="x")], ["id", "title"]) == 0
        assert diff_size([recorded], [replace(truncated, notes="x")], ["notes"]) == 1

    def test_snapshot_from(self):
        item = make_item("a")
        assert snapshot_from("f" * 32, [item], saved="2026-01-01T00:00:00Z", origin="merge") == BaseSnapshot("f" * 32, (item,), "2026-01-01T00:00:00Z", "merge")


class TestCompletePartial:
    def test_missing_columns_take_the_base_values(self):
        base = make_item("a1", "Title", addr=0x401000, status="done", notes="important", created="2025-01-01T00:00:00Z", updated="2025-06-01T00:00:00Z")
        remote = [make_item("a1", "New title", created="", updated="")]
        (completed,) = complete_partial(remote, {"id", "title"}, [base], [base])
        assert (completed.title, completed.addr, completed.status, completed.notes) == ("New title", 0x401000, Status.DONE, "important")
        assert (completed.created, completed.updated) == (base.created, base.updated)
        merged = three_way_merge([base], [base], [completed])
        assert merged.clean and merged.merged[0].notes == "important" and merged.merged[0].title == "New title"

    def test_local_is_used_when_the_base_lacks_the_item(self):
        local = make_item("a1", "L", owner="me")
        (completed,) = complete_partial([make_item("a1", "R")], ["id", "title"], [], [local])
        assert completed.owner == "me"

    def test_new_items_keep_their_defaults(self):
        remote = [make_item("new", "N")]
        assert complete_partial(remote, ["id", "title"], [], []) == remote

    def test_created_never_changes_once_known(self):
        base = make_item("a1", created="2025-01-01T00:00:37Z")
        remote = [make_item("a1", created="2025-01-01T00:00:00Z", updated="2025-02-01T00:00:00Z")]
        (completed,) = complete_partial(remote, None, [base], [])
        assert completed.created == "2025-01-01T00:00:37Z" and completed.updated == "2025-02-01T00:00:00Z"

    def test_unknown_created_stays_unknown(self):
        base = make_item("a1", "Old", created="", updated="")
        remote = [make_item("a1", "New", created="2026-01-01T00:00:00Z")]
        (completed,) = complete_partial(remote, None, [base], [])
        assert completed.created == "2026-01-01T00:00:00Z"

    def test_unknown_updated_is_filled(self):
        base = make_item("a1", created="2025-01-01T00:00:00Z", updated="2025-03-01T00:00:00Z")
        (completed,) = complete_partial([make_item("a1", created="", updated="")], None, [base], [])
        assert completed.updated == "2025-03-01T00:00:00Z"

    def test_updated_is_never_before_created(self):
        base = make_item("a1", created="2025-05-01T00:00:00Z", updated="2025-05-01T00:00:00Z")
        remote = [make_item("a1", created="2025-01-01T00:00:00Z", updated="2025-02-01T00:00:00Z")]
        (completed,) = complete_partial(remote, None, [base], [])
        assert completed.created == completed.updated == "2025-05-01T00:00:00Z"

    def test_unknown_columns_are_an_error(self):
        with pytest.raises(ValueError, match="unknown fields: bogus"):
            complete_partial([], ["id", "bogus"], [], [])

    def test_all_columns_present_changes_nothing_but_created(self):
        item = make_item("a1", "T")
        assert complete_partial([item], FIELD_NAMES, [item], [item]) == [item]


class TestExportIndex:
    def test_round_trip(self):
        entries = [ExportEntry("a" * 32, "2026-01-01T00:00:00Z", 3, "merge"), ExportEntry("b" * 32, "", 0)]
        text = encode_export_index(entries)
        assert json.loads(text)["format"] == EXPORT_INDEX_FORMAT
        assert decode_export_index(text) == entries
        assert decode_export_index(text.encode("utf-8")) == entries

    def test_encode_limits_and_checks(self):
        many = [ExportEntry(f"{n:032x}") for n in range(MAX_SNAPSHOTS + 3)]
        assert len(json.loads(encode_export_index(many))["entries"]) == MAX_SNAPSHOTS
        with pytest.raises(TypeError):
            encode_export_index(["x"])  # type: ignore[list-item]

    @pytest.mark.parametrize(
        "row",
        [
            "not an object",
            {"revision": "XYZ"},
            {"revision": "a" * 32, "count": -1},
            {"revision": "a" * 32, "count": True},
            {"revision": "a" * 32, "saved": "yesterday"},
            {"revision": "a" * 32, "origin": "somewhere"},
        ],
    )
    def test_invalid_entries_are_dropped(self, row):
        text = json.dumps({"format": EXPORT_INDEX_FORMAT, "entries": [row, {"revision": "b" * 32}]})
        assert decode_export_index(text) == [ExportEntry("b" * 32)]

    def test_duplicates_are_dropped(self):
        text = json.dumps({"format": EXPORT_INDEX_FORMAT, "entries": [{"revision": "a" * 32, "count": 1}, {"revision": "a" * 32, "count": 2}]})
        assert decode_export_index(text) == [ExportEntry("a" * 32, "", 1)]

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            (b"\xff", "not UTF-8"),
            (5, "must be text"),
            ("[]", "not a Work List export index"),
            ('{"format": "other"}', "not a Work List export index"),
            (json.dumps({"format": EXPORT_INDEX_FORMAT}), "no entry list"),
            ("{", "invalid JSON"),
        ],
    )
    def test_invalid_indexes(self, value, message):
        with pytest.raises(ParseError, match=message):
            decode_export_index(value)

    def test_oversized_indexes_are_refused_before_parsing(self, monkeypatch):
        from work_list.core import lineage as lineage_module

        assert MAX_INDEX_LENGTH == 1 << 20
        monkeypatch.setattr(lineage_module, "parse_json", lambda text: pytest.fail("parsed"))
        with pytest.raises(ParseError, match=f"the export index is {MAX_INDEX_LENGTH + 1} characters long; the limit"):
            decode_export_index(" " * (MAX_INDEX_LENGTH + 1))
        with pytest.raises(ParseError, match=f"the export index is {MAX_INDEX_LENGTH + 1} bytes long; the limit"):
            decode_export_index(b" " * (MAX_INDEX_LENGTH + 1))
        with pytest.raises(ParseError, match="limit"):
            decode_export_index(bytearray(b"\xff" * (MAX_INDEX_LENGTH + 1)))  # refused before decoding
        monkeypatch.undo()
        text = encode_export_index([ExportEntry("a" * 32, "2026-01-01T00:00:00Z", 3, "merge")])
        assert decode_export_index(text.ljust(MAX_INDEX_LENGTH)) == [ExportEntry("a" * 32, "2026-01-01T00:00:00Z", 3, "merge")]

    def test_remember_keeps_the_newest_merge(self):
        merged = ExportEntry("0" * 32, origin="merge")
        entries = [merged]
        dropped_all = []
        for n in range(1, 12):
            entries, dropped = remember(entries, ExportEntry(f"{n:032x}"))
            dropped_all += dropped
        assert len(entries) == MAX_SNAPSHOTS and merged in entries
        assert entries[0].revision == f"{11:032x}"
        assert dropped_all == [f"{n:032x}" for n in range(1, 5)]
        assert latest_merge(entries) is merged
        newer_merge = ExportEntry("f" * 32, origin="merge")
        entries, dropped = remember(entries, newer_merge)
        assert latest_merge(entries) is newer_merge and dropped == ["0" * 32]  # an older merge may go
        assert [entry.revision for entry in entries[1:]] == [f"{n:032x}" for n in range(11, 4, -1)]
        assert latest_merge([]) is None

    def test_remember_moves_an_existing_revision_to_the_front(self):
        a, b = ExportEntry("a" * 32), ExportEntry("b" * 32)
        entries, dropped = remember([a, b], ExportEntry("b" * 32, "2026-01-01T00:00:00Z", 1))
        assert [entry.revision for entry in entries] == ["b" * 32, "a" * 32] and dropped == []


# ----------------------------------------------------------- rebased views


class TestFilesWithoutAnImageBase:
    """A CSV file has the addresses of the base its list was recorded at, not the current one."""

    def _rebased(self):
        recorded = [make_item("x", "X", addr=0x400110, func_addr=0x400100), make_item("y", "Y", addr=0x400200)]
        # The snapshot was recorded at 0x400000; the adapter moved its items to the new base 0x10000.
        moved = relocate(recorded, 0x10000 - 0x400000)
        snapshot = BaseSnapshot(revision_of(recorded, 0x400000), tuple(moved), "", "export", 0x400000)
        return recorded, moved, snapshot

    def test_content_match_after_a_rebase(self):
        recorded, moved, snapshot = self._rebased()
        choice = choose_base([snapshot], recorded, image_base=0x10000, file_has_base=False)
        assert choice.reason is MatchReason.REVISION and choice.shift == 0x10000 - 0x400000
        assert relocate(recorded, choice.shift) == moved

    def test_closest_match_after_a_rebase(self):
        recorded, moved, snapshot = self._rebased()
        edited = [replace(recorded[0], title="X edited"), recorded[1]]
        other = BaseSnapshot("1" * 32, (make_item("x", "Other", addr=0x10110), make_item("y", "Other")), "", "export", 0x10000)
        choice = choose_base([other, snapshot], edited, image_base=0x10000, file_has_base=False)
        assert choice.snapshot is snapshot and choice.reason is MatchReason.CLOSEST and choice.shift == -0x3F0000
        merge = three_way_merge(choice.items, moved, relocate(edited, choice.shift))
        assert merge.changed == ["x"] and merge.merged[0].addr == 0x10110 and merge.merged[0].func_addr == 0x10100

    def test_named_revision_after_a_rebase(self):
        recorded, _, snapshot = self._rebased()
        choice = choose_base([snapshot], [], revision=snapshot.revision, image_base=0x10000, file_has_base=False)
        assert choice.reason is MatchReason.REVISION and choice.shift == -0x3F0000

    def test_no_shift_when_it_cannot_be_known(self):
        recorded, _, snapshot = self._rebased()
        assert choose_base([snapshot], recorded, image_base=0x10000).shift == 0  # the file has a base
        unknown = replace(snapshot, image_base=None)
        assert choose_base([unknown], recorded, image_base=0x10000, file_has_base=False).shift == 0
        assert choose_base([snapshot], recorded, image_base=None, file_has_base=False).shift == 0
        assert choose_base([], recorded, image_base=0x10000, file_has_base=False) == BaseChoice(None, MatchReason.NONE, 0)


class TestCommonShift:
    def test_shift(self):
        base = [make_item("a", addr=0x400110), make_item("b", addr=0x400200), make_item("c")]
        assert common_shift(base, relocate(base, 0x1000)) == 0x1000
        assert common_shift(base, relocate(base, -0x1000)) == -0x1000

    def test_no_shift(self):
        base = [make_item("a", addr=0x400110), make_item("b", addr=0x400200)]
        assert common_shift(base, base) is None
        assert common_shift(base, [replace(base[0], addr=0x400999), base[1]]) is None  # one item moved
        assert common_shift(base, relocate(base[:1], 0x10)) is None  # a single item proves nothing
        assert common_shift(base, [make_item("z", addr=1)]) is None
        assert common_shift(base, [replace(base[0], addr=None), replace(base[1], addr=None)]) is None


class TestFollowFunctions:
    FUNCTIONS = {0x400110: 0x400100, 0x400210: 0x400200, 0x400900: None}

    def _start(self, addr):
        return self.FUNCTIONS.get(addr)

    def test_a_moved_address_takes_its_function(self):
        reference = make_item("x", addr=0x400110, func_addr=0x400100)
        moved = replace(reference, addr=0x400210)
        (result,) = follow_functions([moved], None, [reference], self._start)
        assert (result.addr, result.func_addr) == (0x400210, 0x400200)
        (outside,) = follow_functions([replace(reference, addr=0x400900)], None, [reference], self._start)
        assert outside.func_addr is None
        (cleared,) = follow_functions([replace(reference, addr=None)], None, [reference], self._start)
        assert (cleared.addr, cleared.func_addr) == (None, None)

    def test_a_changed_function_is_kept(self):
        reference = make_item("x", addr=0x400110, func_addr=0x400100)
        both = replace(reference, addr=0x400210, func_addr=0x400220)
        assert follow_functions([both], None, [reference], self._start) == [both]
        unchanged = replace(reference, title="only the title")
        assert follow_functions([unchanged], None, [reference], self._start)[0] is unchanged

    def test_files_without_a_function_column(self):
        reference = make_item("x", addr=0x400110, func_addr=0x400100)
        columns = frozenset({"id", "title", "addr"})
        stale = replace(reference, addr=0x400210, func_addr=0x400220)  # filled in from the base: not the file's
        (result,) = follow_functions([stale], columns, [reference], self._start)
        assert result.func_addr == 0x400200
        new = make_item("n", addr=0x400110)
        assert follow_functions([new], columns, [], self._start)[0].func_addr == 0x400100
        assert follow_functions([new], None, [], self._start) == [new]  # the file said "no function"
        general = make_item("g")
        assert follow_functions([general], columns, [], self._start) == [general]
        already = make_item("k", addr=0x400110, func_addr=0x400100)
        assert follow_functions([already], columns, [], self._start)[0] is already
