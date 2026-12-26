"""Launch the local workbench or run the optional PDF preflight."""

import argparse
import sys


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "precheck":
        from .cli import main as preflight

        return preflight(args[1:])
    parser = argparse.ArgumentParser(prog="scan")
    parser.add_argument("action", choices=["web", "precheck"], nargs="?", default="web")
    if args and args[0] == "web":
        args = args[1:]
    else:
        parser.parse_args(args)
    from .web import serve

    return serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
