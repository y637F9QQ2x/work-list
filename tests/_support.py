"""Helpers shared by the tests: deterministic clocks/ids and random item generators."""

from __future__ import annotations

import itertools
import random
import string
from datetime import datetime, timedelta, timezone
from typing import Any

from work_list.core.models import MAX_ADDRESS, Priority, Status, WorkItem

EPOCH = "2026-01-01T00:00:00Z"


class Clock:
    """Deterministic clock: call ``n`` returns ``start`` plus ``n`` seconds."""

    def __init__(self, start: str = EPOCH, step: int = 1) -> None:
        self._moment = datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self._step = step
        self.calls = 0

    def __call__(self) -> str:
        value = self._moment + timedelta(seconds=self.calls * self._step)
        self.calls += 1
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class Ids:
    """Deterministic id factory: ``id0001``, ``id0002``, ..."""

    def __init__(self, prefix: str = "id") -> None:
        self._counter = itertools.count(1)
        self.prefix = prefix

    def __call__(self) -> str:
        return f"{self.prefix}{next(self._counter):04d}"


def make_item(item_id: str = "a1", title: str = "Item", **fields: Any) -> WorkItem:
    """An item with fixed timestamps unless given."""
    fields.setdefault("created", EPOCH)
    fields.setdefault("updated", fields["created"])
    return WorkItem(id=item_id, title=title, **fields)


# Characters that exercise escaping: separators, quotes, markup, formula triggers,
# non-ASCII letters, emoji (astral plane), zero-width and combining characters.
TRICKY = ",;\"'`|*_[]<>&#~\\=+-@ \xe9\xdf\u4e2d\u0645\U0001f4dd\u200b\u0301"
SAFE_TEXT = string.ascii_letters + string.digits + TRICKY


def random_text(rng: random.Random, low: int, high: int, alphabet: str = SAFE_TEXT) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(low, high)))


def random_title(rng: random.Random) -> str:
    title = random_text(rng, 1, 40).strip()
    return title or "t"


def random_label(rng: random.Random) -> str:
    alphabet = string.ascii_letters + string.digits + "-_.:/ \xe9\u4e2d"
    label = random_text(rng, 1, 12, alphabet).strip()
    return label or "l"


def random_notes(rng: random.Random) -> str:
    alphabet = SAFE_TEXT + "\n\t```"
    return random_text(rng, 0, 80, alphabet)


def random_timestamp(rng: random.Random) -> str:
    if rng.random() < 0.1:
        return ""
    moment = datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=rng.randrange(10**8))
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def random_address(rng: random.Random) -> int | None:
    roll = rng.random()
    if roll < 0.25:
        return None
    if roll < 0.3:
        return rng.choice([0, MAX_ADDRESS])
    return rng.randrange(0x400000, 0x500000)


def random_item(rng: random.Random, item_id: str | None = None) -> WorkItem:
    created = random_timestamp(rng)
    return WorkItem(
        id=item_id or f"r{rng.getrandbits(48):012x}",
        title=random_title(rng),
        addr=random_address(rng),
        func_addr=random_address(rng),
        status=rng.choice(list(Status)),
        priority=rng.choice(list(Priority)),
        owner=rng.choice(["", "alice", "Bob", "\xe9milie", "x" * 64]),
        labels=[random_label(rng) for _ in range(rng.randint(0, 5))],
        notes=random_notes(rng),
        created=created,
        updated=max(created, random_timestamp(rng)),
    )


def random_items(rng: random.Random, count: int) -> list[WorkItem]:
    return [random_item(rng, f"i{index:04d}") for index in range(count)]


JSON_TOKENS = ['{', '}', '[', ']', ',', ':', '"', '\\', 'null', '2', '3', '-1', '"format"', '"schema"', '"item"',
               '"ids"', '"work-list-item"', '"work-list-index"', '"image_base"', '"id"', '"title"', '"\\ud800"']
"""Fragments inserted by :func:`json_mutations`."""


def json_mutations(rng: random.Random, text: str, iterations: int = 2000):
    """``iterations`` mutated copies of ``text``: inserted JSON fragments, deletions, random characters."""
    for _ in range(iterations):
        chars = list(text)
        for _ in range(rng.randint(1, 4)):
            position = rng.randrange(len(chars) + 1)
            roll = rng.random()
            if roll < 0.4:
                chars[position:position] = rng.choice(JSON_TOKENS)
            elif roll < 0.7 and chars:
                del chars[position : position + rng.randint(1, 6)]
            else:
                chars[position:position] = chr(rng.randrange(0x30000))
        yield "".join(chars)


def mutate(rng: random.Random, item: WorkItem) -> WorkItem:
    """A copy of ``item`` with one to three random content changes."""
    from dataclasses import replace

    changes: dict[str, Any] = {}
    for _ in range(rng.randint(1, 3)):
        field = rng.choice(["title", "addr", "status", "priority", "owner", "labels", "notes"])
        if field == "title":
            changes["title"] = random_title(rng)
        elif field == "addr":
            changes["addr"] = random_address(rng)
        elif field == "status":
            changes["status"] = rng.choice(list(Status))
        elif field == "priority":
            changes["priority"] = rng.choice(list(Priority))
        elif field == "owner":
            changes["owner"] = rng.choice(["", "carol", "dave"])
        elif field == "labels":
            changes["labels"] = [random_label(rng) for _ in range(rng.randint(0, 4))]
        else:
            changes["notes"] = random_notes(rng)
    return replace(item, **changes)
