"""The Work List sidebar with the stand-ins for PySide6 and binaryninjaui in tests/fake_binaryninja.

The real Qt is never loaded here.  The stand-ins hold widget state and call signals
synchronously; painting, layout, the event loop and real scrolling are not modelled,
so how the sidebar looks and behaves inside Binary Ninja is not verified by these tests.
"""

from __future__ import annotations

import pytest

import binaryninja as bn
from _support import make_item
from PySide6 import QtWidgets
from work_list import bn_adapter as adapter
from work_list import plugin
from work_list.core.models import Status
from work_list.core.store import WorkListStore


@pytest.fixture
def ui():
    """The fake binaryninjaui, loadable as inside the Binary Ninja UI (the fake API's reset unloads it)."""
    assert QtWidgets.FAKE
    bn.set_ui_module_loadable(True)
    import binaryninjaui

    assert binaryninjaui.FAKE
    plugin._register_settings()
    return binaryninjaui


@pytest.fixture
def widget(ui, view):
    adapter.save_store(
        view,
        WorkListStore(
            [
                make_item("a1", "Open item", addr=0x400110, priority="high"),
                make_item("b2", "Done item", addr=0x400210, status="done"),
                make_item("c3", "General"),
            ]
        ),
    )
    assert plugin._register_sidebar() is True
    widget_type = ui.Sidebar.types[-1]
    assert widget_type.name == "Work List" and not widget_type.icon.isNull()
    assert widget_type.defaultLocation() == "right" and widget_type.contextSensitivity() == "self"
    created = widget_type.createWidget(None, view)
    yield created
    created.timer.stop()


def _titles(widget):
    return [widget.table.item(row, 2).text() for row in range(widget.table.rowCount())]


class TestSidebar:
    def test_rows_filter_and_status(self, widget):
        assert _titles(widget) == ["Open item", "General"]
        assert widget.status.text() == "2 of 3 work items shown"
        assert widget.table.item(0, 4).text() == "main"
        widget.open_only.setChecked(False)
        assert _titles(widget) == ["Open item", "General", "Done item"]
        widget.search.setText("fn:helper")
        assert widget._debounce.isActive()  # typing does not reload the list on every key
        widget._debounce.timeout.emit()
        assert _titles(widget) == ["Done item"]
        widget.search.setText("status:bogus")
        widget.refresh()
        assert _titles(widget) == [] and widget.status.text().startswith("Search: unknown status")

    def test_sorting_uses_the_item_order(self, widget):
        widget.open_only.setChecked(False)
        assert _titles(widget) == ["Open item", "General", "Done item"]  # report order until a header is clicked
        widget.sort_by(0)
        assert _titles(widget)[-1] == "Done item"
        widget.sort_by(0)  # the same column again: reversed
        assert _titles(widget)[0] == "Done item"
        widget.sort_by(3)  # by address: items without one first
        assert _titles(widget)[0] == "General"
        widget.refresh()  # the chosen order survives a refresh
        assert _titles(widget)[0] == "General"
        plain = QtWidgets.QTableWidgetItem("x")
        assert (widget.table.item(0, 0) < plain) in (True, False)  # falls back to text order

    def test_double_click_navigates_or_edits(self, widget, view):
        widget.activate(0)
        assert view.navigations[-1][1] == 0x400110
        bn.queue_answers("get_form_input", {"Title (required)": "General, edited"})
        widget.activate(1)  # the general item has no address: it is opened for editing
        assert len(view.navigations) == 1 and "General, edited" in _titles(widget)
        widget.activate(99)
        widget._navigate(1)
        assert widget._row_item(99) == (None, None) and len(view.navigations) == 1

    def test_polling_picks_up_changes(self, widget, view):
        widget._poll()
        assert _titles(widget) == ["Open item", "General"]
        store, _ = adapter.load_store(view)
        store.create("Added elsewhere", addr=0x400120)
        adapter.save_store(view, store)
        widget._poll()
        assert "Added elsewhere" in _titles(widget)

    def test_view_changes(self, widget):
        widget.notifyViewChanged(None)
        assert widget.bv is None and widget.status.text() == "Open a binary to see its work list."
        widget._poll()  # nothing to poll without a view

        class Frame:
            def getCurrentViewInterface(self):  # noqa: N802
                raise RuntimeError("closing")

        widget.notifyViewChanged(Frame())
        assert widget.bv is None

    def test_go_to_address_keeps_the_address_of_the_row_clicked(self, widget, view):
        menu = widget.build_menu(0)  # "Open item" at 0x400110
        widget.sort_by(3)  # the table is rebuilt while the menu is open: row 0 now holds another item
        assert _titles(widget)[0] == "General"
        {action.text(): action for action in menu.actions()}["Go to Address"].trigger()
        assert view.navigations and view.navigations[-1][1] == 0x400110

    def test_context_menu_actions(self, widget, view):
        actions = {action.text(): action for action in widget.build_menu(0).actions()}
        assert list(actions) == ["Go to Address", "Edit...", "Set Status", "Delete...", "", "Add General Item...", "Refresh"]
        actions["Go to Address"].trigger()
        assert view.navigations[-1][1] == 0x400110
        statuses = {action.text(): action for action in actions["Set Status"].menu().actions()}
        assert list(statuses) == ["To do", "In progress", "Done", "Won't fix"]
        statuses["Done"].trigger()
        assert adapter.load_store(view)[0].get("a1").status is Status.DONE
        assert _titles(widget) == ["General"]
        bn.queue_answers("get_form_input", {"Title (required)": "Renamed general"})
        actions = {action.text(): action for action in widget.build_menu(0).actions()}
        assert "Go to Address" not in actions  # the general item has no address
        actions["Edit..."].trigger()
        assert _titles(widget) == ["Renamed general"]
        bn.queue_answers("show_message_box", bn.MessageBoxButtonResult.YesButton)
        {action.text(): action for action in widget.build_menu(0).actions()}["Delete..."].trigger()
        assert _titles(widget) == []
        empty_area = widget.build_menu(-1).actions()
        assert [action.text() for action in empty_area] == ["Add General Item...", "Refresh"]
        bn.queue_answers("get_form_input", {"Title (required)": "From the sidebar"})
        empty_area[0].trigger()
        assert _titles(widget) == ["From the sidebar"]
        empty_area[1].trigger()

    def test_menu_opens_at_the_cursor(self, widget, monkeypatch):
        shown = []

        class Menu:
            def exec(self, point):
                shown.append(point)

        rows = []
        monkeypatch.setattr(widget, "build_menu", lambda row: rows.append(row) or Menu())
        widget._menu(widget.table.visualItemRect(widget.table.item(1, 0)).center())
        assert rows == [1] and len(shown) == 1

    def test_errors_in_actions_are_reported(self, widget, view, monkeypatch):
        monkeypatch.setattr(plugin, "set_status_by_id", lambda bv, item_id, status: (_ for _ in ()).throw(OSError("closed")))
        widget._run("Set Status", lambda: plugin.set_status_by_id(view, "a1", Status.DONE))
        assert "Set Status: closed" in bn.message_boxes[-1]["text"]

    def test_typing_and_toggling_do_not_read_the_list_again(self, widget, view, monkeypatch):
        reads = []
        real = adapter.load_store
        monkeypatch.setattr(adapter, "load_store", lambda bv, **kwargs: reads.append(bv) or real(bv, **kwargs))
        widget.search.setText("open")
        widget._debounce.timeout.emit()
        widget.open_only.setChecked(False)
        widget.search.setText("")
        widget.refresh()
        widget._poll()  # the revision token did not change
        assert reads == [] and _titles(widget) == ["Open item", "General", "Done item"]
        store, _ = real(view)
        store.create("Added elsewhere")
        adapter.save_store(view, store)
        widget._poll()  # a save changed the token: the list is read again
        assert len(reads) == 1 and "Added elsewhere" in _titles(widget)
        {action.text(): action for action in widget.build_menu(-1).actions()}["Refresh"].trigger()
        assert len(reads) == 2  # Refresh always reads the list

    def test_the_status_line_is_plain_text(self, widget, view):
        from PySide6.QtCore import Qt

        assert widget.status.textFormat() == Qt.PlainText
        view.store_metadata(adapter.METADATA_KEY, '{"format": "<b>x</b>", "schema": 2, "items": []}')
        for key in [key for key in view.metadata_store if key.startswith(adapter.ITEM_METADATA_PREFIX)]:
            view.remove_metadata(key)
        view.remove_metadata(adapter.INDEX_METADATA_KEY)
        widget.refresh(force=True)
        assert "<b>" in widget.status.text() and "cannot be read" in widget.status.text()

    def test_registration_failure_is_logged(self, ui, monkeypatch):
        monkeypatch.setattr(ui.Sidebar, "addSidebarWidgetType", classmethod(lambda cls, t: (_ for _ in ()).throw(RuntimeError("no"))))
        assert plugin._register_sidebar() is False
        assert bn.log.find("warn", "could not add the Work List sidebar: no")

    def test_signals_are_connected(self, widget, view):
        """The table's signals reach the sidebar's slots (the stand-ins call them synchronously)."""
        widget.open_only.setChecked(False)
        widget.table.horizontalHeader().sectionClicked.emit(3)  # a header click sorts
        assert _titles(widget)[0] == "General"
        header = widget.table.horizontalHeader()
        assert header.isSortIndicatorShown() and header.sortIndicatorSection() == 3
        widget.table.horizontalHeader().sectionClicked.emit(3)
        assert _titles(widget)[-1] == "General" and header.sortIndicatorOrder() == 1  # descending
        row = _titles(widget).index("Open item")
        widget.table.cellDoubleClicked.emit(row, 2)  # a double click goes to the item
        assert view.navigations[-1][1] == 0x400110
        point = widget.table.visualItemRect(widget.table.item(row, 0)).center()
        widget.table.customContextMenuRequested.emit(point)  # a right click builds and shows the menu
        widget.search.setText("zzz")
        widget._debounce.timeout.emit()
        assert _titles(widget) == [] and widget.status.text() == "0 of 3 work items shown"

    def test_the_sidebar_needs_the_ui_module(self, view):
        with pytest.raises(ImportError):
            import binaryninjaui  # noqa: F401  (outside the UI it does not load)
        assert plugin._register_sidebar() is False
        bn.set_ui_module_loadable(True)
        bn.set_ui_enabled(False)  # headless: no sidebar, whatever binaryninjaui does
        assert plugin._register_sidebar() is False
        bn.set_ui_enabled(True)
        assert plugin._register_sidebar() is True


KERNEL = 0xFFFFFFFF81000000


class _Frame:
    def __init__(self, data):
        self.data = data

    def getCurrentViewInterface(self):  # noqa: N802
        return self

    def getData(self):  # noqa: N802
        return self.data


class TestKernelAddresses:
    """A QVariant holds signed 64-bit integers; kernel addresses are 2**63 and above."""

    @pytest.fixture
    def kernel_view(self):
        bv = bn.FakeBinaryView(b"\x00" * 0x1000, start=KERNEL)
        bv.add_function(KERNEL + 0x100, 0x80, "start_kernel")
        adapter.save_store(
            bv,
            WorkListStore(
                [
                    make_item("k1", "Kernel item", addr=KERNEL + 0x110),
                    make_item("k2", "High half", addr=0x8000000000000000),
                    make_item("g", "General"),
                ]
            ),
        )
        return bv

    def test_the_sidebar_shows_sorts_and_navigates(self, ui, kernel_view):
        assert plugin._register_sidebar() is True
        widget = ui.Sidebar.types[-1].createWidget(None, kernel_view)
        try:
            assert widget.table.rowCount() == 3 and widget.status.text() == "3 of 3 work items shown"
            widget.sort_by(3)
            assert [widget._row_item(row)[1] for row in range(3)] == [None, 0x8000000000000000, KERNEL + 0x110]
            widget.sort_by(3)  # again: reversed
            assert [widget._row_item(row)[1] for row in range(3)] == [KERNEL + 0x110, 0x8000000000000000, None]
            row = next(row for row in range(3) if widget._row_item(row)[0] == "k1")
            widget.activate(row)
            assert kernel_view.navigations[-1][1] == KERNEL + 0x110
            assert "Go to Address" in [action.text() for action in widget.build_menu(row).actions()]
        finally:
            widget.timer.stop()

    def test_switching_to_a_kernel_view(self, widget, kernel_view):
        widget.notifyViewChanged(_Frame(kernel_view))
        assert widget.bv is kernel_view and widget.table.rowCount() == 3
        assert sorted(widget._row_item(row)[1] or 0 for row in range(3)) == [0, 0x8000000000000000, KERNEL + 0x110]

    def test_a_failing_refresh_is_shown_not_raised(self, ui, view, monkeypatch):
        real = plugin.sidebar_filter
        monkeypatch.setattr(plugin, "sidebar_filter", lambda *args: (_ for _ in ()).throw(RuntimeError("boom")))
        assert plugin._register_sidebar() is True
        widget = ui.Sidebar.types[-1].createWidget(None, view)  # does not raise
        try:
            assert widget.table.rowCount() == 0 and widget.status.text() == "The work list cannot be shown: boom"
            assert bn.log.find("error", "the Work List sidebar cannot be shown")
            monkeypatch.setattr(plugin, "sidebar_filter", real)
            widget.refresh(force=True)
            assert widget.status.text() == "0 of 0 work items shown"
        finally:
            widget.timer.stop()


class TestRefreshKeepsThePlace:
    """Working through a long list: a refresh must not jump back to the top."""

    @pytest.fixture
    def long_widget(self, ui, view):
        items = [make_item(f"i{number:02d}", f"Item {number:02d}", addr=0x400100 + number) for number in range(80)]
        adapter.save_store(view, WorkListStore(items))
        assert plugin._register_sidebar() is True
        created = ui.Sidebar.types[-1].createWidget(None, view)
        created.resize(400, 300)
        created.show()
        yield created
        created.timer.stop()
        created.close()

    def test_selection_and_scroll_position_survive_a_status_change(self, long_widget, view):
        widget = long_widget
        bar = widget.table.verticalScrollBar()
        assert bar.maximum() > 0
        assert widget.select_id("i60") and widget.selected_id() == "i60"
        bar.setValue(bar.maximum() // 2)
        position = bar.value()
        row = next(row for row in range(widget.table.rowCount()) if widget._row_item(row)[0] == "i59")
        menu = widget.build_menu(row)
        statuses = {action.text(): action for action in menu.actions() if action.menu() is not None}
        {action.text(): action for action in statuses["Set Status"].menu().actions()}["In progress"].trigger()
        assert adapter.load_store(view)[0].get("i59").status is Status.IN_PROGRESS
        changed = next(row for row in range(widget.table.rowCount()) if widget._row_item(row)[0] == "i59")
        assert widget.table.item(changed, 0).text() == "In progress"  # the table was rebuilt
        assert widget.selected_id() == "i60" and bar.value() == position

    def test_a_vanished_selection_is_dropped(self, long_widget, view):
        widget = long_widget
        widget.select_id("i05")
        plugin.set_status_by_id(view, "i05", Status.DONE)
        widget.refresh()  # done items are hidden ("Open items only")
        assert widget.selected_id() is None and widget.select_id("i05") is False
        assert widget.select_id(None) is False

    def test_unchanged_rows_are_not_rebuilt(self, long_widget, view):
        widget = long_widget
        first = widget.table.item(0, 2)
        view.store_metadata(adapter.REVISION_METADATA_KEY, "touched by another writer")
        widget._poll()  # the token changed, the rows did not
        assert widget.table.item(0, 2) is first
        store, _ = adapter.load_store(view)
        store.update("i00", title="Renamed")
        adapter.save_store(view, store)
        widget._poll()
        assert widget.table.item(0, 2).text() == "Renamed"

    def test_another_view_rebuilds(self, long_widget, view):
        widget = long_widget
        other = bn.FakeBinaryView(b"\x00" * 16, start=0x400000)
        adapter.save_store(other, WorkListStore([make_item(f"i{number:02d}", f"Item {number:02d}", addr=0x400100 + number) for number in range(80)]))

        class Interface:
            def getData(self):  # noqa: N802
                return other

        class Frame:
            def getCurrentViewInterface(self):  # noqa: N802
                return Interface()

        first = widget.table.item(0, 2)
        widget.notifyViewChanged(Frame())
        assert widget.bv is other and widget.table.item(0, 2) is not first
