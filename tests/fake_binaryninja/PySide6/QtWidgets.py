"""Fake ``PySide6.QtWidgets``: the widgets of the Work List sidebar, holding plain state.

Signals are called synchronously.  The table has a fixed geometry: rows are
:data:`ROW_HEIGHT` pixels high and :data:`VISIBLE_ROWS` of them fit in its
viewport, so the vertical scroll bar (scrolling per item, Qt's default) ranges
over ``0 .. rowCount - VISIBLE_ROWS``.  Item data is held like a ``QVariant``:
an ``int`` outside the signed 64-bit range is refused with ``OverflowError``.
"""

from __future__ import annotations

import functools
from typing import Any, Callable

from .QtCore import QObject, QPoint, QRect, Qt, Signal

FAKE = True

ROW_HEIGHT = 30
VISIBLE_ROWS = 10
_INT64 = (-(1 << 63), (1 << 63) - 1)


class QWidget(QObject):
    def __init__(self, parent: Any = None) -> None:
        QObject.__init__(self, parent)
        self._layout: Any = None
        self._size = (640, 480)
        self._visible = False

    def setLayout(self, layout: Any) -> None:  # noqa: N802
        self._layout = layout

    def layout(self) -> Any:
        return self._layout

    def resize(self, width: int, height: int) -> None:
        self._size = (int(width), int(height))

    def width(self) -> int:
        return self._size[0]

    def height(self) -> int:
        return self._size[1]

    def show(self) -> None:
        self._visible = True

    def close(self) -> bool:
        self._visible = False
        return True

    def isVisible(self) -> bool:  # noqa: N802
        return self._visible


class _BoxLayout:
    def __init__(self, parent: Any = None) -> None:
        self.children: list[Any] = []

    def addWidget(self, widget: Any) -> None:  # noqa: N802
        self.children.append(widget)

    def addLayout(self, layout: Any) -> None:  # noqa: N802
        self.children.append(layout)


class QHBoxLayout(_BoxLayout):
    pass


class QVBoxLayout(_BoxLayout):
    pass


class QLabel(QWidget):
    def __init__(self, text: str = "", parent: Any = None) -> None:
        QWidget.__init__(self, parent)
        self._text = str(text)
        self._format = Qt.AutoText
        self._word_wrap = False

    def setText(self, text: str) -> None:  # noqa: N802
        self._text = str(text)

    def text(self) -> str:
        return self._text

    def setTextFormat(self, text_format: int) -> None:  # noqa: N802
        self._format = text_format

    def textFormat(self) -> int:  # noqa: N802
        return self._format

    def setWordWrap(self, on: bool) -> None:  # noqa: N802
        self._word_wrap = bool(on)

    def wordWrap(self) -> bool:  # noqa: N802
        return self._word_wrap


class QLineEdit(QWidget):
    def __init__(self, parent: Any = None) -> None:
        QWidget.__init__(self, parent)
        self.textChanged = Signal()
        self._text = ""
        self._placeholder = ""

    def setPlaceholderText(self, text: str) -> None:  # noqa: N802
        self._placeholder = str(text)

    def placeholderText(self) -> str:  # noqa: N802
        return self._placeholder

    def setText(self, text: str) -> None:  # noqa: N802
        text = str(text)
        if text != self._text:
            self._text = text
            self.textChanged.emit(text)

    def text(self) -> str:
        return self._text


class QCheckBox(QWidget):
    def __init__(self, text: str = "", parent: Any = None) -> None:
        QWidget.__init__(self, parent)
        self.toggled = Signal()
        self._text = str(text)
        self._checked = False

    def text(self) -> str:
        return self._text

    def setChecked(self, checked: bool) -> None:  # noqa: N802
        checked = bool(checked)
        if checked != self._checked:
            self._checked = checked
            self.toggled.emit(checked)

    def isChecked(self) -> bool:  # noqa: N802
        return self._checked


class QAction(QObject):
    def __init__(self, text: str = "", parent: Any = None, slot: Callable[[], Any] | None = None, menu: Any = None) -> None:
        QObject.__init__(self, parent)
        self.triggered = Signal()
        self._text = str(text)
        self._menu = menu
        if slot is not None:
            self.triggered.connect(slot)

    def text(self) -> str:
        return self._text

    def menu(self) -> Any:
        return self._menu

    def isSeparator(self) -> bool:  # noqa: N802
        return self._text == "" and self._menu is None and not self.triggered.slots

    def trigger(self) -> None:
        self.triggered.emit()


class QMenu(QWidget):
    def __init__(self, parent_or_title: Any = None, parent: Any = None) -> None:
        title = parent_or_title if isinstance(parent_or_title, str) else ""
        QWidget.__init__(self, parent if isinstance(parent_or_title, str) else parent_or_title)
        self._title = title
        self._actions: list[QAction] = []
        self.shown_at: list[Any] = []

    def title(self) -> str:
        return self._title

    def addAction(self, text: str, slot: Callable[[], Any] | None = None) -> QAction:  # noqa: N802
        action = QAction(text, self, slot)
        self._actions.append(action)
        return action

    def addMenu(self, title: str) -> QMenu:  # noqa: N802
        menu = QMenu(title, self)
        self._actions.append(QAction(title, self, menu=menu))
        return menu

    def addSeparator(self) -> QAction:  # noqa: N802
        action = QAction("", self)
        self._actions.append(action)
        return action

    def actions(self) -> list[QAction]:
        return list(self._actions)

    def exec(self, point: Any = None) -> Any:
        self.shown_at.append(point)
        return None


class QAbstractItemView(QWidget):
    NoEditTriggers = 0
    SingleSelection = 1
    SelectRows = 1


class QScrollBar(QWidget):
    def __init__(self, maximum: Callable[[], int]) -> None:
        QWidget.__init__(self)
        self._maximum = maximum
        self._value = 0

    def minimum(self) -> int:
        return 0

    def maximum(self) -> int:
        return self._maximum()

    def value(self) -> int:
        return self._value

    def setValue(self, value: int) -> None:  # noqa: N802
        self._value = max(0, min(int(value), self.maximum()))

    def clamp(self) -> None:
        self.setValue(self._value)


class QHeaderView(QWidget):
    def __init__(self) -> None:
        QWidget.__init__(self)
        self.sectionClicked = Signal()
        self._visible = True
        self._clickable = False
        self._indicator_shown = False
        self._indicator: tuple[int, int] = (-1, Qt.DescendingOrder)

    def setVisible(self, visible: bool) -> None:  # noqa: N802
        self._visible = bool(visible)

    def isVisible(self) -> bool:  # noqa: N802
        return self._visible

    def setSectionsClickable(self, clickable: bool) -> None:  # noqa: N802
        self._clickable = bool(clickable)

    def sectionsClickable(self) -> bool:  # noqa: N802
        return self._clickable

    def setSortIndicatorShown(self, shown: bool) -> None:  # noqa: N802
        self._indicator_shown = bool(shown)

    def isSortIndicatorShown(self) -> bool:  # noqa: N802
        return self._indicator_shown

    def setSortIndicator(self, section: int, order: int) -> None:  # noqa: N802
        self._indicator = (int(section), order)

    def sortIndicatorSection(self) -> int:  # noqa: N802
        return self._indicator[0]

    def sortIndicatorOrder(self) -> int:  # noqa: N802
        return self._indicator[1]


class QTableWidgetItem:
    def __init__(self, text: str = "") -> None:
        self._data: dict[int, Any] = {Qt.DisplayRole: str(text)}
        self._table: QTableWidget | None = None

    def text(self) -> str:
        return str(self._data.get(Qt.DisplayRole, ""))

    def setText(self, text: str) -> None:  # noqa: N802
        self._data[Qt.DisplayRole] = str(text)

    def data(self, role: int) -> Any:
        return self._data.get(role)

    def setData(self, role: int, value: Any) -> None:  # noqa: N802
        if isinstance(value, int) and not isinstance(value, bool) and not _INT64[0] <= value <= _INT64[1]:
            raise OverflowError(f"{value} does not fit in a QVariant")
        self._data[role] = value

    def tableWidget(self) -> Any:  # noqa: N802
        return self._table

    def row(self) -> int:
        return -1 if self._table is None else self._table._row_of(self)

    def column(self) -> int:
        return -1 if self._table is None else self._table._column_of(self)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        return self.text() < other.text()


class _Viewport(QWidget):
    def mapToGlobal(self, point: QPoint) -> QPoint:  # noqa: N802
        return QPoint(point.x(), point.y())


class QTableWidget(QAbstractItemView):
    def __init__(self, rows: int = 0, columns: int = 0, parent: Any = None) -> None:
        QAbstractItemView.__init__(self, parent)
        self.customContextMenuRequested = Signal()
        self.cellDoubleClicked = Signal()
        self._columns = int(columns)
        self._rows: list[list[QTableWidgetItem | None]] = []
        self._labels: list[str] = []
        self._selected: list[QTableWidgetItem] = []
        self._horizontal = QHeaderView()
        self._vertical = QHeaderView()
        self._scroll = QScrollBar(lambda: max(0, len(self._rows) - VISIBLE_ROWS))
        self._viewport = _Viewport(self)
        self._menu_policy = 0
        self.selection_behavior: Any = None
        self.selection_mode: Any = None
        self.edit_triggers: Any = None
        self.resized_to_contents = 0
        self.setRowCount(rows)

    # -- shape ------------------------------------------------------------------

    def rowCount(self) -> int:  # noqa: N802
        return len(self._rows)

    def columnCount(self) -> int:  # noqa: N802
        return self._columns

    def setRowCount(self, rows: int) -> None:  # noqa: N802
        rows = max(0, int(rows))
        for row in self._rows[rows:]:
            for item in row:
                if item is not None:
                    item._table = None
        del self._rows[rows:]
        while len(self._rows) < rows:
            self._rows.append([None] * self._columns)
        self._selected = [item for item in self._selected if item._table is self]
        self._scroll.clamp()

    def setHorizontalHeaderLabels(self, labels: list[str]) -> None:  # noqa: N802
        self._labels = [str(label) for label in labels]

    def horizontalHeader(self) -> QHeaderView:  # noqa: N802
        return self._horizontal

    def verticalHeader(self) -> QHeaderView:  # noqa: N802
        return self._vertical

    def verticalScrollBar(self) -> QScrollBar:  # noqa: N802
        return self._scroll

    def viewport(self) -> _Viewport:
        return self._viewport

    def setSelectionBehavior(self, behavior: Any) -> None:  # noqa: N802
        self.selection_behavior = behavior

    def setSelectionMode(self, mode: Any) -> None:  # noqa: N802
        self.selection_mode = mode

    def setEditTriggers(self, triggers: Any) -> None:  # noqa: N802
        self.edit_triggers = triggers

    def setContextMenuPolicy(self, policy: Any) -> None:  # noqa: N802
        self._menu_policy = policy

    def contextMenuPolicy(self) -> Any:  # noqa: N802
        return self._menu_policy

    def resizeColumnsToContents(self) -> None:  # noqa: N802
        self.resized_to_contents += 1

    # -- items ------------------------------------------------------------------

    def item(self, row: int, column: int) -> QTableWidgetItem | None:
        if 0 <= row < len(self._rows) and 0 <= column < self._columns:
            return self._rows[row][column]
        return None

    def setItem(self, row: int, column: int, item: QTableWidgetItem) -> None:  # noqa: N802
        if not (0 <= row < len(self._rows) and 0 <= column < self._columns):
            return  # Qt ignores items outside the table
        previous = self._rows[row][column]
        if previous is not None:
            previous._table = None
        item._table = self
        self._rows[row][column] = item

    def _row_of(self, item: QTableWidgetItem) -> int:
        for index, row in enumerate(self._rows):
            if any(cell is item for cell in row):
                return index
        return -1

    def _column_of(self, item: QTableWidgetItem) -> int:
        for row in self._rows:
            for index, cell in enumerate(row):
                if cell is item:
                    return index
        return -1

    # -- selection --------------------------------------------------------------

    def selectRow(self, row: int) -> None:  # noqa: N802
        if 0 <= row < len(self._rows):
            self._selected = [item for item in self._rows[row] if item is not None]

    def clearSelection(self) -> None:  # noqa: N802
        self._selected = []

    def selectedItems(self) -> list[QTableWidgetItem]:  # noqa: N802
        return [item for item in self._selected if item._table is self]

    # -- sorting ----------------------------------------------------------------

    def sortItems(self, column: int, order: int = Qt.AscendingOrder) -> None:  # noqa: N802
        """A stable sort by ``column`` with ``QTableWidgetItem.__lt__``, as Qt's; rows without an item go last."""

        def compare(left: list[QTableWidgetItem | None], right: list[QTableWidgetItem | None]) -> int:
            a, b = left[column], right[column]
            if a is None or b is None:
                return (a is None) - (b is None)
            if order == Qt.DescendingOrder:
                a, b = b, a
            if a < b:
                return -1
            if b < a:
                return 1
            return 0

        self._rows.sort(key=functools.cmp_to_key(compare))

    # -- geometry ---------------------------------------------------------------

    def visualItemRect(self, item: QTableWidgetItem) -> QRect:  # noqa: N802
        row = self._row_of(item)
        if row < 0:
            return QRect()
        column = self._column_of(item)
        return QRect(column * 100, (row - self._scroll.value()) * ROW_HEIGHT, 100, ROW_HEIGHT)

    def rowAt(self, y: int) -> int:  # noqa: N802
        if y < 0:
            return -1
        row = y // ROW_HEIGHT + self._scroll.value()
        return row if row < len(self._rows) else -1
