"""Binary Ninja entry point for Work List.

Binary Ninja imports this folder as a package under a name of its choosing, so
every import below is relative.  Without Binary Ninja (for example when the tests
import the core) the ImportError of ``binaryninja`` is ignored; any other
ImportError is a real bug in the plugin and is raised.
"""

try:
    from .work_list.plugin import register as _r

    _r()
except ImportError as _exc:
    if __package__ and (_exc.name or "").partition(".")[0] != "binaryninja":
        raise
