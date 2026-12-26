"""Frozen CLI entry. Dispatch multiprocessing workers before importing the CLI."""
from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    from book_quality.command import main
    import sys
    raise SystemExit(main(["web"] if sys.platform == "win32" and len(sys.argv) == 1 else None))
