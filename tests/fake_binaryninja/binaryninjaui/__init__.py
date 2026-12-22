"""A small stand-in for the ``binaryninjaui`` module, for the Work List sidebar tests.

Like the real module, it loads only inside the Binary Ninja UI: importing it raises
ImportError unless a test called ``binaryninja.set_ui_module_loadable(True)`` (and
the fake UI is enabled).  Its widgets are the fake ``PySide6`` ones of this folder.
"""

from __future__ import annotations

import types
from typing import Any

import binaryninja as _bn

if not _bn.ui_module_loadable():
    raise ImportError("Cannot load binaryninjaui module from headless context.", name="binaryninjaui")

from PySide6.QtWidgets import QWidget  # noqa: E402  (the fake, after the check above)

FAKE = True


class SidebarWidget(QWidget):
    def __init__(self, name: str) -> None:
        QWidget.__init__(self)
        self.name = name


class SidebarWidgetType:
    def __init__(self, icon: Any, name: str) -> None:
        self.icon, self.name = icon, name


class Sidebar:
    types: list[Any] = []

    @classmethod
    def addSidebarWidgetType(cls, widget_type: Any) -> None:  # noqa: N802
        cls.types.append(widget_type)


SidebarWidgetLocation = types.SimpleNamespace(RightContent="right")
SidebarContextSensitivity = types.SimpleNamespace(SelfManagedSidebarContext="self")
