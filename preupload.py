"""Compatibility entry for book_quality.preupload."""
import sys
from book_quality import preupload as _runtime

if __name__ == "__main__":
    raise SystemExit(_runtime.main())

sys.modules[__name__] = _runtime
