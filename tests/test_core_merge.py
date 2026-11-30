"""Three-way merge: every add/modify/delete combination, field-level merging, determinism."""

from __future__ import annotations

from dataclasses import replace

import pytest

from _support import make_item
from work_list.core.errors import MergeError
from work_list.core.merge import SCALAR_FIELDS, Conflict, ConflictKind, MergeResult, Side, three_way_merge
from work_list.core.models import MAX_LABELS, Priority, Status

BASE = make_item("x", "Original title", addr=0x401000, owner="alice", labels=["a", "b"], notes="base notes",
                 created="2026-01-01T00:00:00Z", updated="2026-01-01T00:00:00Z")
LATER = "2026-02-01T00:00:00Z"
LATEST = "2026-03-01T00:00:00Z"


def edit(item, updated=LATER, **changes):
    return replace(item, updated=updated, **changes)


def ids(items):
    return [item.id for item in items]


class TestAdditions:
    def test_added_locally(self):
        new = make_item("n")
        result = three_way_merge([], [new], [])
        assert result.merged == [new] and result.clean
        assert (result.added, result.removed, result.changed) == ([], [], [])

    def test_added_remotely(self):
        new = make_item("n")
        result = three_way_merge([], [], [new])
        assert result.merged == [new] and result.added == ["n"] and result.clean

    def test_add_add_identical_is_not_a_conflict(self):
        local = make_item("n", "Same", updated="2026-01-05T00:00:00Z")
        remote = replace(local, updated="2026-01-09T00:00:00Z")
        result = three_way_merge([], [local], [remote])
        assert result.clean and result.merged == [remote]  # same content, later timestamp kept
        assert result.changed == []  # a newer timestamp alone is no change

    def test_add_add_identical_keeps_local_when_it_is_newer(self):
        local = make_item("n", "Same", updated="2026-01-09T00:00:00Z")
        remote = replace(local, updated="2026-01-05T00:00:00Z")
        assert three_way_merge([], [local], [remote]).merged[0] is local

    def test_add_add_with_different_content_conflicts(self):
        local = make_item("n", "Mine", status="done", labels=["l"], updated=LATER)
        remote = make_item("n", "Theirs", status="done", labels=["r"], updated=LATEST)
        result = three_way_merge([], [local], [remote])
        (conflict,) = result.conflicts
        assert conflict == Conflict("n", ConflictKind.ADD_ADD, None, local, remote, ("title",), Side.LOCAL)
        merged = result.merged[0]
        assert merged.title == "Mine" and merged.status is Status.DONE
        assert merged.labels == ["l", "r"]  # without a base, labels are combined
        assert merged.updated == LATEST
        assert result.changed == ["n"] and not result.clean

    def test_add_add_prefer_remote(self):
        local = make_item("n", "Mine")
        remote = make_item("n", "Theirs")
        result = three_way_merge([], [local], [remote], prefer="remote")
        assert result.merged[0].title == "Theirs" and result.conflicts[0].resolution is Side.REMOTE

    def test_add_add_differing_only_in_labels_or_created_merges_cleanly(self):
        local = make_item("n", "Same", labels=["a"], created="2026-01-02T00:00:00Z")
        remote = make_item("n", "Same", labels=["b"], created="2026-01-01T00:00:00Z")
        result = three_way_merge([], [local], [remote])
        assert result.clean
        assert result.merged[0].labels == ["a", "b"] and result.merged[0].created == "2026-01-01T00:00:00Z"

    def test_add_add_created_unknown_on_one_side(self):
        local = make_item("n", "Same", created="")
        remote = make_item("n", "Same", created="2026-01-04T00:00:00Z", labels=["x"])
        assert three_way_merge([], [local], [remote]).merged[0].created == "2026-01-04T00:00:00Z"


class TestModifications:
    def test_nothing_changed(self):
        result = three_way_merge([BASE], [BASE], [BASE])
        assert result.merged == [BASE] and result.clean and not (result.added or result.removed or result.changed)

    def test_changed_locally_only(self):
        local = edit(BASE, status="in_progress")
        result = three_way_merge([BASE], [local], [BASE])
        assert result.merged == [local] and result.clean and result.changed == []

    def test_changed_remotely_only(self):
        remote = edit(BASE, priority="critical")
        result = three_way_merge([BASE], [BASE], [remote])
        assert result.merged == [remote] and result.clean and result.changed == ["x"]

    def test_timestamp_only_changes_are_not_changes(self):
        remote = replace(BASE, updated=LATEST)
        result = three_way_merge([BASE], [BASE], [remote])
        assert result.clean and result.merged[0].same_content(BASE)

    def test_same_change_on_both_sides(self):
        local = edit(BASE, status="done", updated=LATER)
        remote = edit(BASE, status="done", updated=LATEST)
        result = three_way_merge([BASE], [local], [remote])
        assert result.clean and result.merged[0].status is Status.DONE and result.merged[0].updated == LATEST

    def test_different_fields_merge_without_conflict(self):
        local = edit(BASE, status="in_progress", notes="local notes", updated=LATER)
        remote = edit(BASE, priority="high", owner="bob", addr=0x402000, updated=LATEST)
        result = three_way_merge([BASE], [local], [remote])
        assert result.clean
        merged = result.merged[0]
        assert merged.status is Status.IN_PROGRESS and merged.notes == "local notes"
        assert merged.priority is Priority.HIGH and merged.owner == "bob" and merged.addr == 0x402000
        assert merged.title == BASE.title and merged.created == BASE.created and merged.updated == LATEST
        assert result.changed == ["x"]

    def test_modify_modify_conflict(self):
        local = edit(BASE, title="Local title", status="done")
        remote = edit(BASE, title="Remote title", priority="low", updated=LATEST)
        result = three_way_merge([BASE], [local], [remote])
        (conflict,) = result.conflicts
        assert conflict.kind is ConflictKind.MODIFY_MODIFY and conflict.fields == ("title",)
        assert (conflict.base, conflict.local, conflict.remote) == (BASE, local, remote)
        merged = result.merged[0]
        assert merged.title == "Local title"  # conflicting field: preferred side
        assert merged.status is Status.DONE and merged.priority is Priority.LOW  # one-sided changes: kept
        assert merged.updated == LATEST

    def test_modify_modify_prefer_remote(self):
        local = edit(BASE, title="Local title", notes="L")
        remote = edit(BASE, title="Remote title", notes="R")
        result = three_way_merge([BASE], [local], [remote], prefer=Side.REMOTE)
        assert result.conflicts[0].fields == ("title", "notes")
        assert result.merged[0].title == "Remote title" and result.merged[0].notes == "R"
        assert result.conflicts[0].resolution is Side.REMOTE

    def test_every_scalar_field_can_conflict(self):
        local = edit(BASE, title="L", addr=1, func_addr=2, status="done", priority="low", owner="l", notes="l")
        remote = edit(BASE, title="R", addr=3, func_addr=4, status="wontfix", priority="high", owner="r", notes="r")
        result = three_way_merge([BASE], [local], [remote])
        assert result.conflicts[0].fields == SCALAR_FIELDS
        assert result.merged[0].content_key()[1:] == local.content_key()[1:]

    def test_labels_merge_as_sets(self):
        local = edit(BASE, labels=["a", "local"])  # removed b, added local
        remote = edit(BASE, labels=["a", "b", "remote"], notes="changed")  # added remote
        result = three_way_merge([BASE], [local], [remote])
        assert result.clean and result.merged[0].labels == ["a", "local", "remote"]

    def test_labels_removed_on_both_sides(self):
        local = edit(BASE, labels=["b"], owner="x")
        remote = edit(BASE, labels=["b"], notes="y")
        assert three_way_merge([BASE], [local], [remote]).merged[0].labels == ["b"]

    def test_label_overflow_becomes_a_conflict(self):
        local = edit(BASE, labels=[f"l{n}" for n in range(MAX_LABELS)])
        remote = edit(BASE, labels=[f"r{n}" for n in range(MAX_LABELS)])
        result = three_way_merge([BASE], [local], [remote])
        assert result.conflicts[0].fields == ("labels",)
        assert result.merged[0].labels == local.labels
        flipped = three_way_merge([BASE], [local], [remote], prefer="remote")
        assert flipped.merged[0].labels == remote.labels

    def test_created_conflict_keeps_the_earliest(self):
        local = edit(BASE, created="2025-06-01T00:00:00Z", notes="l")
        remote = edit(BASE, created="2025-01-01T00:00:00Z", owner="r")
        result = three_way_merge([BASE], [local], [remote])
        assert result.clean and result.merged[0].created == "2025-01-01T00:00:00Z"

    def test_created_changed_on_one_side(self):
        local = edit(BASE, created="2025-06-01T00:00:00Z", notes="l")
        remote = edit(BASE, owner="r")
        assert three_way_merge([BASE], [local], [remote]).merged[0].created == "2025-06-01T00:00:00Z"


class TestDeletions:
    def test_deleted_locally_unchanged_remotely(self):
        result = three_way_merge([BASE], [], [BASE])
        assert result.merged == [] and result.clean and result.removed == []

    def test_deleted_remotely_unchanged_locally(self):
        result = three_way_merge([BASE], [BASE], [])
        assert result.merged == [] and result.clean and result.removed == ["x"]

    def test_deleted_remotely_with_only_a_new_timestamp_locally(self):
        result = three_way_merge([BASE], [replace(BASE, updated=LATEST)], [])
        assert result.merged == [] and result.clean

    def test_deleted_on_both_sides(self):
        result = three_way_merge([BASE], [], [])
        assert result.merged == [] and result.clean and result.removed == []

    def test_modify_delete_conflict(self):
        local = edit(BASE, status="done", notes="finished")
        result = three_way_merge([BASE], [local], [])
        (conflict,) = result.conflicts
        assert conflict.kind is ConflictKind.MODIFY_DELETE
        assert (conflict.base, conflict.local, conflict.remote) == (BASE, local, None)
        assert conflict.fields == ("status", "notes")
        assert result.merged == [local]  # local preferred: the modified item survives
        dropped = three_way_merge([BASE], [local], [], prefer="remote")
        assert dropped.merged == [] and dropped.removed == ["x"] and dropped.conflicts[0].resolution is Side.REMOTE

    def test_delete_modify_conflict(self):
        remote = edit(BASE, title="Renamed remotely")
        result = three_way_merge([BASE], [], [remote])
        (conflict,) = result.conflicts
        assert conflict.kind is ConflictKind.DELETE_MODIFY
        assert (conflict.base, conflict.local, conflict.remote) == (BASE, None, remote)
        assert conflict.fields == ("title",)
        assert result.merged == []  # local preferred: it stays deleted
        kept = three_way_merge([BASE], [], [remote], prefer="remote")
        assert kept.merged == [remote] and kept.added == ["x"]


class TestWholeLists:
    def test_mixed_scenario(self):
        base = [
            make_item("keep", "Keep"),
            make_item("local-edit", "Local edit"),
            make_item("remote-edit", "Remote edit"),
            make_item("both-edit", "Both edit"),
            make_item("local-del", "Local delete"),
            make_item("remote-del", "Remote delete"),
            make_item("both-del", "Both delete"),
        ]
        by_id = {item.id: item for item in base}
        local = [
            by_id["keep"],
            edit(by_id["local-edit"], status="done"),
            by_id["remote-edit"],
            edit(by_id["both-edit"], title="Local version"),
            by_id["remote-del"],
            make_item("local-new", "Local new"),
        ]
        remote = [
            make_item("remote-new", "Remote new"),
            by_id["keep"],
            by_id["local-edit"],
            edit(by_id["remote-edit"], priority="critical"),
            edit(by_id["both-edit"], title="Remote version"),
            by_id["local-del"],
        ]
        result = three_way_merge(base, local, remote)
        assert ids(result.merged) == ["keep", "local-edit", "remote-edit", "both-edit", "local-new", "remote-new"]
        assert [(c.item_id, c.kind) for c in result.conflicts] == [("both-edit", ConflictKind.MODIFY_MODIFY)]
        assert result.added == ["remote-new"]
        assert result.removed == ["remote-del"]
        assert result.changed == ["remote-edit"]
        merged = {item.id: item for item in result.merged}
        assert merged["local-edit"].status is Status.DONE
        assert merged["remote-edit"].priority is Priority.CRITICAL
        assert merged["both-edit"].title == "Local version"

    def test_order_is_local_then_remote_additions(self):
        local = [make_item("b"), make_item("a")]
        remote = [make_item("d"), make_item("a"), make_item("c")]
        assert ids(three_way_merge([], local, remote).merged) == ["b", "a", "d", "c"]

    def test_inputs_may_be_any_iterables(self):
        result = three_way_merge(iter([BASE]), (item for item in [BASE]), tuple([edit(BASE, owner="z")]))
        assert result.merged[0].owner == "z"

    def test_deterministic(self):
        local = [edit(BASE, title="L"), make_item("n1")]
        remote = [edit(BASE, title="R"), make_item("n2")]
        first = three_way_merge([BASE], local, remote)
        assert all(three_way_merge([BASE], local, remote) == first for _ in range(5))
        assert isinstance(first, MergeResult)

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (([make_item("a"), make_item("a")], [], []), "base contains the id 'a' more than once"),
            (([], [make_item("a"), make_item("a")], []), "local contains the id 'a' more than once"),
            (([], [], ["not an item"]), "remote contains str instead of a WorkItem"),
            (([], "text", []), "local must be a list of work items"),
            (([], [], 5), "remote must be a list of work items"),
            (({"a": 1}, [], []), "base must be a list of work items"),
        ],
    )
    def test_invalid_inputs(self, args, message):
        with pytest.raises(MergeError, match=message):
            three_way_merge(*args)

    @pytest.mark.parametrize("prefer", ["LOCAL", " remote ", Side.LOCAL])
    def test_prefer_spellings(self, prefer):
        three_way_merge([], [], [], prefer=prefer)

    @pytest.mark.parametrize("prefer", ["mine", "", None, 1])
    def test_invalid_prefer(self, prefer):
        with pytest.raises(MergeError, match="prefer must be"):
            three_way_merge([], [], [], prefer=prefer)
