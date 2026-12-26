"""Standalone Python 3 program sent via stdin to the configured Linux host."""
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess


def emit(stage, **info):
    print(json.dumps(dict(stage=stage, **info)), flush=True)


def check(command, failure):
    try:
        return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        raise RuntimeError(failure) from None


def run(action, port, files, timeout):
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        raise RuntimeError("Deployment requires Linux x86-64")
    if not shutil.which("docker"):
        raise RuntimeError("Docker unavailable. Connect to an existing 1.8 gateway instead")
    root = Path.home() / ".local" / "share" / "paddleocr-scan" / str(port)
    project = "scan-ocr-" + str(port)
    engine = check(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                   "Cannot inspect Docker context")
    if not engine.startswith("unix://") or not os.getenv("DOCKER_HOST", engine).startswith("unix://"):
        raise RuntimeError("A local Docker engine is required")
    storage = check(["docker", "info", "--format", "{{.DockerRootDir}}"], "Docker daemon unavailable")
    version = check(["docker", "compose", "version", "--short"], "Docker Compose unavailable")
    numbers = re.match(r"v?(\d+)\.(\d+)", version)
    if not numbers or tuple(map(int, numbers.groups())) < (2, 30):
        raise RuntimeError("Docker Compose 2.30+ required")
    if "GPU " not in check(["nvidia-smi", "-L"], "NVIDIA driver or GPU unavailable"):
        raise RuntimeError("NVIDIA GPU unavailable")
    try:
        free = shutil.disk_usage(storage).free
    except OSError:
        raise RuntimeError("Cannot inspect Docker storage capacity")
    emit("preflight", dockerFreeGiB=round(free / 2**30, 2), port=port, project=project)
    if free <= 0:
        raise RuntimeError("Docker storage is full")
    selector = "label=com.docker.compose.project=" + project
    owners = check(["docker", "ps", "-a", "--filter", selector, "--format",
                    '{{.Label "com.docker.compose.project.working_dir"}}|{{.Label "com.docker.compose.service"}}|{{.State}}'],
                   "Cannot inspect Compose ownership").splitlines()
    volumes = check(["docker", "volume", "ls", "--filter", selector, "-q"], "Cannot inspect volume ownership")
    volume_names = check(["docker", "volume", "ls", "-q"], "Cannot inspect volume names").splitlines()
    for name in (project + "_layout_cache", project + "_vlm_cache"):
        if name in volume_names and name not in volumes.splitlines():
            raise RuntimeError("An unrelated volume uses a managed cache name")
    network = project + "_default"
    networks = check(["docker", "network", "ls", "--format", "{{.Name}}"], "Cannot inspect networks").splitlines()
    if network in networks:
        managed = check(["docker", "network", "ls", "--filter", selector, "--format", "{{.Name}}"],
                        "Cannot inspect network ownership").splitlines()
        if network not in managed:
            raise RuntimeError("An unrelated network uses the managed project name")
    marker = root / ".scan-owner"
    if root.is_symlink() or (root.exists() or owners or volumes or network in networks) and (
        marker.is_symlink() or not marker.is_file() or marker.read_text() != project
    ):
        raise RuntimeError("Unmanaged deployment or directory exists")
    if any(not line.startswith((str(root) + "|gateway|", str(root) + "|vlm|")) for line in owners):
        raise RuntimeError("Another Compose project owns this name")
    for name, content in files.items():
        path = root / name
        if path.is_symlink() or path.exists() and (not path.is_file() or path.read_text() != content):
            raise RuntimeError("Managed configuration changed. Refusing to overwrite")
    if (root / "input").is_symlink() or (root / ".env").exists() or (root / ".env").is_symlink():
        raise RuntimeError("Unexpected input symlink or environment file")
    if not any(line == str(root) + "|gateway|running" for line in owners):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                raise RuntimeError("Remote gateway port already in use")
    if action == "doctor":
        emit("host-ready")
        return
    if action != "deploy":
        raise RuntimeError("Unknown deployment action")
    if not root.exists():
        root.mkdir(mode=0o700, parents=True)
        with marker.open("x") as f:
            f.write(project)
    for name, content in files.items():
        path = root / name
        if not path.exists():
            with path.open("x") as f:
                f.write(content)
    (root / "input").mkdir(exist_ok=True)
    os.chdir(root)
    for key in list(os.environ):
        if key.startswith(("OCR_", "COMPOSE_", "VL_REC_")):
            del os.environ[key]
    os.environ["OCR_API_PORT"] = str(port)
    compose = ["docker", "compose", "-p", project, "-f", "compose.yml"]
    check(compose + ["config", "--quiet"], "Invalid Compose configuration")
    emit("pulling", images=[line.strip()[7:] for line in files["compose.yml"].splitlines()
                            if line.strip().startswith("image: ")])
    check(compose + ["pull"], "Image download failed")
    emit("checking-runtime")
    check(compose + ["run", "--rm", "--no-deps", "-T", "--entrypoint", "sh", "gateway",
                     "-c", "test -r /data && test -x /data && nvidia-smi -L"],
          "Cannot read /data or access GPU inside gateway container")
    emit("starting", inputDir=str(root / "input"))
    check(compose + ["up", "-d", "--no-recreate", "--wait", "--wait-timeout", str(timeout)],
          "Compose startup failed or timed out. Check gateway and vlm logs")
    emit("containers-healthy")
