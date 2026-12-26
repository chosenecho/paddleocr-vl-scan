"""Compatibility entry for book_quality.splitter."""
import sys
from book_quality import splitter as _runtime

sys.modules[__name__] = _runtime
