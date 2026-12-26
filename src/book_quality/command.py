"""Public scan entry point."""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import sys
import tomllib

from book_quality import cli, jobs, preupload, scan_runtime, servers
from book_quality.nodes import Node, profile_path
from book_quality.protocol import _identity, ScanClientError
from book_quality.routing import MODES
from book_quality.store import DEFAULT_DB_PATH, connect

TEMPLATE = """[scan]
mode = "quality"
# servers = ["gpu1"]
# hourly_yuan = 1.58
# output = "books"
# db = "scan_state.db"
# stage_dir = "staged"
# book_workers = 2
# chunk_workers = 4
# pipeline_pages = 64
# inflight_mib = 128
"""


def settings():
    path = jobs.home() / "config.toml"
    if not path.exists():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    return validate_config(data, path)


def validate_config(data, path):
    config = data.get("scan")
    if set(data) != {"scan"} or not isinstance(config, dict):
        raise ValueError(f"Expected [scan] in {path}")
    for key, value in config.items():
        if key in ("db", "stage_dir", "output"):
            if isinstance(value, str) and value.strip():
                config[key] = str((path.parent / Path(value).expanduser()).resolve())
                continue
        elif key == "servers":
            if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
                for name in value:
                    profile_path(name)
                continue
        elif key == "hourly_yuan":
            if type(value) in (float, int) and math.isfinite(value) and value >= 0:
                continue
        elif key == "mode":
            if isinstance(value, str) and value in MODES:
                continue
        elif key in ("book_workers", "chunk_workers", "pipeline_pages", "inflight_mib"):
            if type(value) is int and value > 0:
                continue
        raise ValueError(f"Unknown or invalid setting {key} in {path}")
    return config


def library(db, book=None):
    if not db.is_file():
        raise ValueError(f"Missing library {db}. Run scan precheck first")
    with closing(connect(db)) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, file_path, status, output_dir FROM books WHERE file_ext = '.pdf' "
            "AND (? IS NULL OR id = ?) ORDER BY id", (book, book))]


def legacy(row):
    if not row["output_dir"]:
        return False
    folder = Path(row["output_dir"])
    if not (folder / "document.md").is_file():
        return False
    try:
        _identity(json.loads((folder / "report.json").read_text(encoding="utf8")).get("modelIdentity"))
    except (FileNotFoundError, ValueError, ScanClientError, AttributeError):
        return True
    return False


def scan(argv, config):
    parser = scan_runtime.scan_parser()
    parser.prog = "scan run"
    defaults = {k: v for k, v in config.items() if k not in ("servers", "mode", "output")}
    parser.set_defaults(**defaults, base_url=None)
    args = parser.parse_args(argv)
    if not args.mode and not args.routing:
        args.mode = config.get("mode", "quality")
    if args.base_url is None:
        args.server = args.server or config.get("servers")
        args.base_url = "http://127.0.0.1:8080"
    else:
        for url in args.base_url.split(","):
            Node("direct", url=url.strip())
    if args.book_ids and not args.db:
        parser.error("--book-ids requires --db")
    if args.server:
        for server in args.server:
            profile_path(server)
    if args.extra_payload is not None:
        parser.error("Use --profile for resumable scans. Inline payloads cannot be saved")
    if not args.output and not args.upgrade_dir and "output" in config:
        output = Path(config["output"])
        if Path(args.target).is_file():
            output /= scan_runtime._safe_short_stem(Path(args.target).stem, max_len=48)
        args.output = str(output)
    scan_runtime.validate_args(parser, args)
    try:
        scan_runtime._parse_page_range(args.pages)
    except (ValueError, argparse.ArgumentTypeError):
        parser.error("Expected --pages N or N-M")
    return jobs.run(args)


def dispatch(command, argv):
    if command == "web":
        from book_quality.web import serve
        return serve(argv)
    if command in ("server", "review", "export"):
        return servers.main([command, *argv])
    parser = argparse.ArgumentParser(prog="scan " + command, add_help=command != "precheck", allow_abbrev=False)
    if command in ("status", "resume"):
        parser.parse_args(argv)
        return jobs.status() if command == "status" else jobs.run()
    if command == "config":
        parser.add_argument("action", choices=("init", "show"))
        if parser.parse_args(argv).action == "init":
            path = jobs.home() / "config.toml"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf8") as f:
                f.write(TEMPLATE)
            print(path)
        else:
            print(json.dumps(settings(), ensure_ascii=False, indent=2))
        return 0
    config = settings()
    if command == "run":
        return scan(argv, config)
    if command in ("list", "upgrade"):
        parser.add_argument("--db", type=Path, default=config.get("db", DEFAULT_DB_PATH))
        if command == "list":
            parser.add_argument("--legacy", action="store_true")
            args = parser.parse_args(argv)
            for row in library(args.db):
                row["legacy"] = legacy(row)
                if not args.legacy or row["legacy"]:
                    print(json.dumps(row, ensure_ascii=False))
            return 0
        parser.add_argument("--book", type=int, required=True)
        parser.add_argument("--upgrade-dir", type=Path)
        args, rest = parser.parse_known_args(argv)
        rows = library(args.db, args.book)
        if not rows:
            parser.error("Unknown book ID")
        row = rows[0]
        if not Path(row["file_path"]).is_file():
            raise ValueError("The original PDF is missing")
        dest = args.upgrade_dir or args.db.resolve().parent / "upgrades" / "v1.8"
        return scan([row["file_path"], "--db", str(args.db), "--upgrade-dir", str(dest), *rest], config)
    db = ["--db", config["db"]] if "db" in config else []
    if command == "precheck":
        parser.add_argument("--db")
        args, rest = parser.parse_known_args(argv)
        return cli.main([*(["--db", args.db] if args.db else db), "run", *rest])
    if command == "quality":
        return cli.main([*db, *argv])
    if command == "preupload":
        extra = ["--stage-dir", config["stage_dir"]] if "stage_dir" in config else []
        return preupload.main([*db, *extra, *argv], default_mode=config.get("mode"), require_nodes=True)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="scan", description="PaddleOCR-VL 1.8 PDF scans")
    parser.add_argument("command", choices=("web", "config", "server", "precheck", "quality", "preupload",
                                            "run", "status", "resume", "review", "export", "list", "upgrade"))
    command = parser.parse_args(argv[:1]).command
    try:
        return dispatch(command, argv[1:])
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"scan: {exc}", file=sys.stderr)
        return 1



if __name__ == "__main__":
    raise SystemExit(main())
