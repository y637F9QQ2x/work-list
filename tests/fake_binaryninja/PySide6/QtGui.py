"""Fake ``PySide6.QtGui``: an image, a colour, a pen and a painter that records what it draws."""

from __future__ import annotations

from typing import Any

FAKE = True


class QColor:
    def __init__(self, red: int = 0, green: int = 0, blue: int = 0, alpha: int = 255) -> None:
        self.rgba = (int(red), int(green), int(blue), int(alpha))


class QImage:
    Format_Invalid = 0
    Format_RGB32 = 4

    def __init__(self, width: int = 0, height: int = 0, image_format: int = Format_Invalid) -> None:
        self._width, self._height, self._format = int(width), int(height), image_format
        self.filled: Any = None

    def width(self) -> int:
        return self._width

    def height(self) -> int:
        return self._height

    def format(self) -> int:
        return self._format

    def isNull(self) -> bool:  # noqa: N802
        return self._width <= 0 or self._height <= 0 or self._format == QImage.Format_Invalid

    def fill(self, value: Any) -> None:
        self.filled = value


class QPen:
    def __init__(self, color: Any = None) -> None:
        self.color = color
        self.width = 1

    def setWidth(self, width: int) -> None:  # noqa: N802
        self.width = int(width)


class QPainter:
    """Records the drawing calls; drawing outside ``begin``/``end`` is an error, as in Qt."""

    def __init__(self) -> None:
        self.device: Any = None
        self.pen: Any = None
        self.operations: list[tuple[Any, ...]] = []

    def begin(self, device: Any) -> bool:
        self.device = device
        return True

    def isActive(self) -> bool:  # noqa: N802
        return self.device is not None

    def setPen(self, pen: Any) -> None:  # noqa: N802
        self.pen = pen

    def _draw(self, *operation: Any) -> None:
        if self.device is None:
            raise RuntimeError("QPainter: not active")
        self.operations.append(operation)

    def drawRect(self, x: int, y: int, width: int, height: int) -> None:  # noqa: N802
        self._draw("rect", x, y, width, height)

    def drawLine(self, x1: int, y1: int, x2: int, y2: int) -> None:  # noqa: N802
        self._draw("line", x1, y1, x2, y2)

    def end(self) -> bool:
        active = self.device is not None
        self.device = None
        return active
