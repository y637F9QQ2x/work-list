"""Search syntax: tokenizing, parsing into a Filter, and building queries from form values."""

from __future__ import annotations

import pytest

from _support import make_item
from work_list.core.errors import ValidationError
from work_list.core.models import Priority, Status
from work_list.core.query import FIELD_ALIASES, build_query, parse_query, tokenize
from work_list.core.store import MAX_SEARCH_LENGTH, Filter


class TestTokenize:
    def test_words_and_fields(self):
        assert tokenize('  decrypt status:open,done  prio:high+ tag:"to check" owner:- fn:Dec a:b x"y z" ') == [
            (None, "decrypt"),
            ("status", "open,done"),
            ("priority", "high+"),
            ("label", "to check"),
            ("owner", "-"),
            ("function", "Dec"),
            (None, "a:b"),
            (None, "xy"),
            (None, "z"),
        ]

    def test_field_names_are_case_insensitive(self):
        assert tokenize("STATUS:Done Label:X") == [("status", "Done"), ("label", "X")]

    def test_quotes_and_escapes(self):
        assert tokenize(r'label:"say \"hi\" \\ there"') == [("label", 'say "hi" \\ there')]
        assert tokenize('label:"a"b') == [("label", "ab")]
        assert tokenize('label:"x\\y"') == [("label", "x\\y")]  # other backslashes stay

    def test_errors(self):
        with pytest.raises(ValidationError, match="unterminated quote"):
            tokenize('label:"open')
        with pytest.raises(ValidationError, match="longer than"):
            tokenize("x" * (MAX_SEARCH_LENGTH + 1))
        with pytest.raises(ValidationError, match="must be text"):
            tokenize(5)  # type: ignore[arg-type]

    def test_aliases(self):
        assert set(FIELD_ALIASES.values()) == {"status", "priority", "owner", "label", "function"}


class TestParseQuery:
    def test_full_query(self):
        criteria = parse_query('status:open priority:high+ label:crypto label:"to check" owner:Alice fn:Dec words here')
        assert criteria == Filter(
            status=[Status.TODO, Status.IN_PROGRESS],
            priority=[Priority.HIGH, Priority.CRITICAL],
            owner="Alice",
            label=["crypto", "to check"],
            function="Dec",
            search_text="words here",
        )

    @pytest.mark.parametrize(
        ("text", "statuses"),
        [
            ("status:closed", {Status.DONE, Status.WONTFIX}),
            ("status:todo,in_progress", {Status.TODO, Status.IN_PROGRESS}),
            ('status:"in progress"', {Status.IN_PROGRESS}),
            ("status:done status:wontfix", {Status.DONE, Status.WONTFIX}),
            ("status:done,,", {Status.DONE}),
        ],
    )
    def test_statuses(self, text, statuses):
        assert parse_query(text).status == frozenset(statuses)

    @pytest.mark.parametrize(
        ("text", "priorities"),
        [
            ("priority:low+", set(Priority)),
            ("priority:critical", {Priority.CRITICAL}),
            ("prio:low,high", {Priority.LOW, Priority.HIGH}),
            ("priority:medium+", {Priority.MEDIUM, Priority.HIGH, Priority.CRITICAL}),
        ],
    )
    def test_priorities(self, text, priorities):
        assert parse_query(text).priority == frozenset(priorities)

    @pytest.mark.parametrize("text", ["owner:-", "owner:none", "owner:", "owner:NONE"])
    def test_unassigned(self, text):
        assert parse_query(text).owner == ""

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("status:paused", "unknown status"),
            ("status:", "needs a value"),
            ("status:,", "needs a value"),
            ("priority:urgent", "unknown priority"),
            ("priority:", "needs a value"),
            ("priority:urgent+", "unknown priority"),
            ("owner:a owner:b", "only once"),
            ("label:", "needs a label"),
            ('label:" "', "needs a label"),
            ("fn:a fn:b", "only once"),
            ("fn:", "needs"),
        ],
    )
    def test_errors(self, text, message):
        with pytest.raises(ValidationError, match=message):
            parse_query(text)

    def test_empty_query_matches_everything(self):
        assert parse_query("").is_empty and parse_query("   ").is_empty

    def test_matching_items(self):
        items = [
            make_item("a1", "Decrypt blob", status="in_progress", priority="high", labels=["crypto"], owner="alice"),
            make_item("b2", "Parse header", status="done", priority="low"),
        ]
        names = {"a1": "DecryptBlob", "b2": "parse_header"}
        found = parse_query("fn:decrypt status:open").apply(items, lambda item: names[item.id])
        assert [item.id for item in found] == ["a1"]
        assert [item.id for item in parse_query("parse_header").apply(items, lambda item: names[item.id])] == ["b2"]
        assert [item.id for item in parse_query("done low").apply(items)] == ["b2"]


class TestBuildQuery:
    def test_round_trip(self):
        query = build_query(
            status="open",
            priority="high+",
            owner="Alice Smith",
            labels=["to check", 'say "x"', "plain"],
            function=" Main ",
            words="  hello   world ",
        )
        assert query == 'status:open priority:high+ owner:"Alice Smith" label:"to check" label:"say \\"x\\"" label:plain fn:Main hello world'
        assert parse_query(query) == Filter(
            status=[Status.TODO, Status.IN_PROGRESS],
            priority=[Priority.HIGH, Priority.CRITICAL],
            owner="Alice Smith",
            label=["to check", 'say "x"', "plain"],
            function="Main",
            search_text="hello world",
        )

    def test_unassigned_and_empty(self):
        assert build_query(owner="") == "owner:-"
        assert build_query(owner="  ") == "owner:-"
        assert build_query() == ""
        assert build_query(function="  ", words=" ") == ""
        assert build_query(labels=["back\\slash"]) == 'label:"back\\\\slash"'
        assert parse_query(build_query(labels=["back\\slash"])).label == frozenset({"back\\slash"})

    @pytest.mark.parametrize("owner", ["none", "None", "NONE", "-", "Alice Smith", " none "])
    def test_owners_named_like_the_unassigned_aliases_round_trip(self, owner):
        query = build_query(owner=owner)
        assert parse_query(query).owner == Filter(owner=owner).owner != ""  # that owner, not unassigned
        assert parse_query(query).matches(make_item("a", owner=owner.strip()))
        assert not parse_query(query).matches(make_item("b"))

    def test_quoted_owner_values_are_literal(self):
        assert parse_query('owner:"none"').owner == "none"
        assert parse_query('owner:"-"').owner == "-"
        assert build_query(owner="none") == 'owner:"none"' and build_query(owner="-") == 'owner:"-"'
        assert parse_query("owner:none").owner == "" and parse_query("owner:-").owner == ""  # unquoted: unassigned
        assert parse_query('owner:""').owner == ""  # an empty owner is unassigned either way

    @pytest.mark.parametrize("label", ["", "  ", 5])
    def test_invalid_labels(self, label):
        with pytest.raises(ValidationError, match="invalid label"):
            build_query(labels=[label])

    def test_invalid_values_are_reported(self):
        with pytest.raises(ValidationError, match="unknown status"):
            build_query(status="paused")
