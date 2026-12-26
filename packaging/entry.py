"""Start the workbench or offline preflight in a frozen application."""
from multiprocessing import freeze_support

if __name__ == "__main__":
    freeze_support()
    from book_quality.command import main
    raise SystemExit(main())
