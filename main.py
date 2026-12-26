"""Compatibility entry for book_quality.scan_runtime."""
import sys
from book_quality import scan_runtime as _runtime

if __name__ == "__main__":
    raise SystemExit(_runtime.main())

sys.modules[__name__] = _runtime
