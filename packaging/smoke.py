"""Check the frozen workbench launcher and offline preflight."""

import argparse
import os
import subprocess
import tempfile
from pathlib import Path
import pymupdf


def smoke(command, root):
    env = {
        k: os.environ[k]
        for k in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "HOME", "USERPROFILE")
        if k in os.environ
    }
    env.update(
        TMP=str(root),
        TEMP=str(root),
        TMPDIR=str(root),
        SCAN_CONFIG_DIR=str(root / "state"),
        PYTHONUTF8="1",
        NO_PROXY="*",
    )

    def call(*args):
        result = subprocess.run(
            [*command, *args], cwd=root, env=env, capture_output=True, timeout=120
        )
        if result.returncode:
            raise RuntimeError(
                (args, result.returncode, result.stdout[-800:], result.stderr[-1000:])
            )
        return result.stdout

    sample = "扫描样本.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((70, 70), "Test CLI packaging")
        pdf.save(root / sample)
    call("web", "--help")
    output = call("precheck", "run", sample, "--workers", "1").decode("utf-8")
    if sample not in output:
        raise RuntimeError("Preflight did not preserve the UTF-8 PDF name")
    assert (root / "scan_state.db").is_file()
    print("PASS: workbench launcher and offline preflight")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target")
    parser.add_argument("--engine", choices=["docker", "podman"])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        if args.engine:
            cmd = [
                args.engine,
                "run",
                "--rm",
                "--network=none",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{root}:/work",
                "-e",
                "SCAN_CONFIG_DIR=/work/state",
                args.target,
            ]
            if args.engine == "podman":
                cmd.insert(2, "--userns=keep-id")
        else:
            cmd = [str(Path(args.target).resolve())]
        smoke(cmd, root)
