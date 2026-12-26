"""Manage saved gateways. Remote changes only occur in the deploy command."""
import argparse
from importlib.resources import files
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

from book_quality.exporter import DEFAULT_CHARS, export_book, verify_export
from book_quality.jobs import home, read_job
from book_quality.nodes import Node, NodeError, endpoint, probe, profile_path
from book_quality.protocol import ScanClientError, cluster_identity


def remote_script(action, port, timeout):
    bundle = files("book_quality").joinpath("deploy")
    configs = {name: bundle.joinpath(name).read_text(encoding="utf8")
               for name in ("compose.yml", "vllm_config.yml")}
    code = bundle.joinpath("remote.py").read_text(encoding="utf8")
    return (code + """
try:
    run(*%r)
except (RuntimeError, OSError) as exc:
    emit("error", message=str(exc) if isinstance(exc, RuntimeError) else "Host filesystem error")
    raise SystemExit(1)
""" % ((action, port, configs, timeout),)).encode()


def remote(node, action, timeout):
    script = remote_script(action, node.remote_port, timeout)
    with subprocess.Popen(node.command() + ["python3 -"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(timeout + 900 if action == "deploy" else 45, proc.kill)
        timer.start()
        complete = False
        try:
            proc.stdin.write(script)
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or "stage" not in event:
                    continue
                print(json.dumps(event, ensure_ascii=False), flush=True)
                if event["stage"] == "error":
                    raise NodeError(event.get("message", "Remote check failed"))
                complete = event["stage"] == ("host-ready" if action == "doctor" else "containers-healthy")
            if proc.wait() != 0 or not complete:
                raise NodeError("SSH failed or timed out. Check trusted alias, key login and remote python3")
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()


def status(nodes):
    checks = []
    for node in nodes:
        try:
            with endpoint(node) as url:
                data = probe(url)
            checks.append(data)
            print(json.dumps(dict(name=node.name, ready=True, gpuWorkers=data.get("gpu_workers"),
                                  modelIdentity=data["modelIdentity"]), ensure_ascii=False))
        except (NodeError, OSError) as exc:
            print(json.dumps(dict(name=node.name, ready=False, error=str(exc)), ensure_ascii=False))
    if checks:
        cluster_identity(checks)
    return int(len(checks) != len(nodes))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="scan")
    commands = parser.add_subparsers(required=True)
    export = commands.add_parser("export", help="Export a verified scan or library without OCR")
    export.add_argument("source", nargs="?", type=Path)
    export.add_argument("-o", "--output", type=Path)
    export.add_argument("--format", choices=("all", "markdown", "jsonl"), default="all")
    export.add_argument("--chunk-chars", type=int, default=DEFAULT_CHARS)
    export.set_defaults(action="export")
    review = commands.add_parser("review", help="Verify a portable export and list flagged pages")
    review.add_argument("source", nargs="?", type=Path)
    review.set_defaults(action="review")
    server = commands.add_parser("server", help="Manage 1.8 gateways")
    sub = server.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add")
    add.add_argument("name")
    target = add.add_mutually_exclusive_group(required=True)
    target.add_argument("--ssh")
    target.add_argument("--url")
    add.add_argument("--remote-port", type=int, default=8080)
    add.add_argument("--local-port", type=int, default=0)
    sub.add_parser("list")
    sub.add_parser("status").add_argument("name", nargs="?")
    for action in ("doctor", "deploy", "tunnel", "remove"):
        cmd = sub.add_parser(action)
        cmd.add_argument("name")
        if action == "deploy":
            cmd.add_argument("--timeout", type=int, default=2400)
    args = parser.parse_args(argv)
    try:
        if args.action in ("export", "review"):
            if args.source is None:
                roots = [Path(b["output"]) for b in read_job(home())["books"].values() if b.get("output")]
                single = len(roots) == 1
            elif args.action == "review" or (args.source / "report.json").is_file():
                roots, single = [args.source], True
            else:
                single = False
                roots = sorted(p.parent for p in args.source.glob("*/report.json")
                               if (p.parent/"document.md").is_file() and not p.parent.is_symlink())
            if not roots:
                raise NodeError("No scanned books found")
            errors = 0
            for root in roots:
                try:
                    if args.action == "review":
                        folder = root if (root/"quality"/"summary.md").is_file() else root/"export"
                        verify_export(folder)
                        print((folder/"quality"/"summary.md").read_text(encoding="utf8"))
                    else:
                        target = args.output if single or args.output is None else args.output/root.name
                        result = export_book(root, target, args.format, args.chunk_chars)
                        print(json.dumps(dict(book=root.name, **result), ensure_ascii=False))
                except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
                    errors += 1
                    print(f"{root.name}: {exc}", file=sys.stderr)
            return int(errors > 0)
        if args.action == "add":
            Node(args.name, args.ssh or "", args.url or "", args.remote_port, args.local_port).save()
            print(f"Saved {args.name}")
        elif args.action == "remove":
            profile_path(args.name).unlink()
            print(f"Removed local profile {args.name}")
        elif args.action in ("status", "list"):
            names = sorted(p.stem for p in profile_path("all").parent.glob("*.toml"))
            if getattr(args, "name", None):
                names = [args.name]
            nodes = [Node.load(name) for name in names]
            if args.action == "list":
                for node in nodes:
                    print(node.name, node.url or f"ssh {node.ssh} port {node.remote_port}")
            elif not nodes:
                raise NodeError("No saved gateways")
            else:
                return status(nodes)
        else:
            node = Node.load(args.name)
            if args.action == "tunnel":
                if not node.ssh:
                    raise NodeError("A tunnel needs an SSH alias")
                with endpoint(node) as url:
                    print(url, flush=True)
                    while True:
                        time.sleep(3600)
            else:
                timeout = getattr(args, "timeout", 45)
                if not 1 <= timeout <= 86400:
                    raise NodeError("Timeout must be between 1 and 86400 seconds")
                remote(node, args.action, timeout)
                if args.action == "deploy":
                    return status([node])
        return 0
    except KeyboardInterrupt:
        return 130
    except (NodeError, ScanClientError, OSError, ValueError) as exc:
        print(f"scan: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
