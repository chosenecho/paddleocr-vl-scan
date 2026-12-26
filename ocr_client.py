"""Compatibility entry for book_quality.ocr_client."""
import sys
from book_quality import ocr_client as _runtime

sys.modules[__name__] = _runtime
