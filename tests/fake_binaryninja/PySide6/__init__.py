"""A small, inspectable stand-in for the parts of PySide6 the Work List sidebar uses.

Tests never load the real Qt: this package sits first on ``sys.path`` (see
``tests/conftest.py``), so ``import PySide6`` always finds it.  It models only
what the sidebar relies on (widgets holding state, signals called synchronously,
sorting with ``QTableWidgetItem.__lt__``, a fixed table geometry); painting,
layouts, event loops and real scrolling are not modelled and are not verified by
these tests.
"""

from __future__ import annotations

FAKE = True
