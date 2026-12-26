"""Start the workbench or offline preflight in a frozen application."""
import sys
from multiprocessing import freeze_support

if __name__ == "__main__":
    # Frozen Python can ignore PYTHONUTF8. The workbench reads child pipes as UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    freeze_support()
    from book_quality.command import main
    raise SystemExit(main())
