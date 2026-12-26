"""Compatibility entry for book_quality.db."""
import sys
from book_quality import db as _runtime

if __name__ == "__main__":
    raise SystemExit(_runtime.main())

sys.modules[__name__] = _runtime
