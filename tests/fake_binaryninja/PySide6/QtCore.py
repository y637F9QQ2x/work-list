"""Fake ``PySide6.QtCore``: Qt constants, synchronous signals, points, rectangles and timers."""

from __future__ import annotations

from typing import Any, Callable

FAKE = True


class Qt:
    """The enum values the sidebar uses (the numbers of Qt 6)."""

    DisplayRole = 0
    UserRole = 0x0100
    PlainText = 0
    RichText = 1
    AutoText = 2
    CustomContextMenu = 3
    AscendingOrder = 0
    DescendingOrder = 1


class Signal:
    """A signal of one object: ``connect`` slots, ``emit`` calls them in order."""

    def __init__(self) -> None:
        self.slots: list[Callable[..., Any]] = []

    def connect(self, slot: Callable[..., Any]) -> None:
        self.slots.append(slot)

    def emit(self, *args: Any) -> None:
        for slot in list(self.slots):
            slot(*args)


class QPoint:
    def __init__(self, x: int = 0, y: int = 0) -> None:
        self._x, self._y = int(x), int(y)

    def x(self) -> int:
        return self._x

    def y(self) -> int:
        return self._y

    def __eq__(self, other: object) -> bool:
        return isinstance(other, QPoint) and (self._x, self._y) == (other._x, other._y)

    def __hash__(self) -> int:
        return hash((self._x, self._y))

    def __repr__(self) -> str:
        return f"QPoint({self._x}, {self._y})"


class QRect:
    def __init__(self, x: int = 0, y: int = 0, width: int = 0, height: int = 0) -> None:
        self._x, self._y, self._width, self._height = int(x), int(y), int(width), int(height)

    def x(self) -> int:
        return self._x

    def y(self) -> int:
        return self._y

    def width(self) -> int:
        return self._width

    def height(self) -> int:
        return self._height

    def center(self) -> QPoint:
        return QPoint(self._x + (self._width - 1) // 2, self._y + (self._height - 1) // 2)


class QObject:
    def __init__(self, parent: Any = None) -> None:
        self._parent = parent

    def parent(self) -> Any:
        return self._parent


class QTimer(QObject):
    """A timer that never fires by itself: tests call ``timeout.emit()``."""

    def __init__(self, parent: Any = None) -> None:
        QObject.__init__(self, parent)
        self.timeout = Signal()
        self._interval = 0
        self._single_shot = False
        self._active = False

    def setInterval(self, msec: int) -> None:  # noqa: N802
        self._interval = int(msec)

    def interval(self) -> int:
        return self._interval

    def setSingleShot(self, single_shot: bool) -> None:  # noqa: N802
        self._single_shot = bool(single_shot)

    def isSingleShot(self) -> bool:  # noqa: N802
        return self._single_shot

    def start(self) -> None:
        self._active = True

    def stop(self) -> None:
        self._active = False

    def isActive(self) -> bool:  # noqa: N802
        return self._active
