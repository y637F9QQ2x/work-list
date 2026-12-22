"""Test configuration: the fake ``binaryninja``, ``binaryninjaui`` and ``PySide6`` must win over real ones.

This runs before any test module is imported: the fake package directory, the
repository root and the tests directory (for ``_support``) go to the front of
``sys.path``, and any already imported real modules of those names are dropped
from ``sys.modules``.  The tests never start the real Qt: the sidebar is tested
with the stand-ins in ``tests/fake_binaryninja/PySide6`` and ``binaryninjaui``.
"""

from __future__ import annotations

import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TESTS_DIR)
FAKE_DIR = os.path.join(TESTS_DIR, "fake_binaryninja")
_FAKED = ("binaryninja", "binaryninjaui", "PySide6", "shiboken6")

for _path in (TESTS_DIR, REPO_ROOT, FAKE_DIR):
    while _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)
for _name in [name for name in sys.modules if name.split(".")[0] in _FAKED]:
    del sys.modules[_name]

import binaryninja  # noqa: E402  (the fake, by construction)
import pytest  # noqa: E402
from PySide6 import QtWidgets  # noqa: E402  (the fake as well)

assert getattr(binaryninja, "FAKE", False), "the real binaryninja module was imported"
assert getattr(QtWidgets, "FAKE", False), "the real PySide6 was imported"
assert os.path.abspath(QtWidgets.__file__).startswith(FAKE_DIR), "the real PySide6 was imported"

from _support import Clock, Ids  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_fake_api():
    """Every test starts with an empty fake API state and empty adapter caches."""
    binaryninja.reset()
    _clear_adapter_caches()
    yield
    binaryninja.reset()
    _clear_adapter_caches()


_ADAPTER_CACHES = (
    "_LOGGERS", "_SESSION_LOCKS", "_SNAPSHOTS", "_REPORTED", "_PROTECTED", "_DECODED", "_INDEXES", "_UNCOPIED",
)


def _clear_adapter_caches() -> None:
    for name, module in list(sys.modules.items()):
        if name.endswith("work_list.bn_adapter") and module is not None:
            for cache in _ADAPTER_CACHES:
                getattr(module, cache).clear()


@pytest.fixture
def bn():
    return binaryninja


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ids() -> Ids:
    return Ids()


@pytest.fixture
def view() -> binaryninja.FakeBinaryView:
    """A 0x1000-byte PE-like view at 0x400000 with three functions (two overlapping)."""
    file = binaryninja.FakeFileMetadata("C:/samples/sample.exe.bndb", "C:/samples/sample.exe")
    bv = binaryninja.FakeBinaryView(bytes(range(256)) * 16, file=file, start=0x400000, view_type="PE")
    bv.add_function(0x400100, 0x80, "main")
    bv.add_function(0x400200, 0x40, "helper")
    bv.add_function(0x400220, 0x10, "inner")  # inside helper (shared code)
    bv.add_section(".text", 0x400000, 0x1000)
    return bv
