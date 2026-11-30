"""Binary Ninja entry point for Work List.

Binary Ninja imports this folder as a package under a name of its choosing, so
every import below is relative.  Without Binary Ninja (for example when the tests
import the core) the ImportError is swallowed.
"""

try:
    from .work_list.plugin import register as _r

    _r()
except ImportError:
    pass
