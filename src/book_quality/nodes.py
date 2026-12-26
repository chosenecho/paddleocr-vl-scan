"""User-owned node profiles and process-scoped OpenSSH forwarding."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
from urllib.parse import urlsplit

import requests

from book_quality.protocol import ScanClientError, cluster_identity


class NodeError(RuntimeError):
    pass


def profile_path(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name) or re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", name):
        raise NodeError("Use lowercase letters, digits, hyphens or underscores for node names")
    base = Path(os.environ.get("SCAN_CONFIG_DIR") or Path.home() / ".config" / "paddleocr-scan")
    return base / "servers" / (name + ".toml")


@dataclass(frozen=True)
class Node:
    name: str
    ssh: str = ""
    url: str = ""
    remote_port: int = 8080
    local_port: int = 0

    def __post_init__(self):
        profile_path(self.name)
        if not isinstance(self.ssh, str) or not isinstance(self.url, str) or bool(self.ssh) == bool(self.url):
            raise NodeError("Specify one SSH alias or HTTP(S) gateway")
        if self.ssh and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.ssh):
            raise NodeError("Use a system SSH config alias without credentials")
        if (type(self.remote_port) is not int or not 1 <= self.remote_port <= 65535
                or type(self.local_port) is not int or not 0 <= self.local_port <= 65535):
            raise NodeError("Invalid node port")
        if self.url:
            try:
                parts = urlsplit(self.url)
                valid = (parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
                         and parts.path in ("", "/") and not parts.username and not parts.password
                         and not re.search(r"[\x00-\x20\\@?#%,]", self.url))
            except ValueError:
                valid = False
            if not valid or self.local_port or self.remote_port != 8080:
                raise NodeError("Use a bare HTTP(S) origin with its port and no credentials")

    def save(self):
        path = profile_path(self.name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="utf8") as f:
                if self.ssh:
                    f.write(f'ssh = "{self.ssh}"\nremote_port = {self.remote_port}\nlocal_port = {self.local_port}\n')
                else:
                    f.write("url = " + json.dumps(self.url.rstrip("/"), ensure_ascii=False) + "\n")
        except FileExistsError:
            raise NodeError(f"Profile {self.name} already exists") from None

    @classmethod
    def load(cls, name):
        path = profile_path(name)
        try:
            return cls(name, **tomllib.loads(path.read_text(encoding="utf8")))
        except (OSError, ValueError, TypeError):
            raise NodeError(f"Missing or invalid profile: {name}") from None

    def command(self, *options):
        if not self.ssh:
            raise NodeError("This operation requires an SSH profile")
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10",
                "-o", "ServerAliveCountMax=3", "-o", "ControlMaster=no", "-S", "none",
                *options, "--", self.ssh]


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _forward(node, port, stop):
    forward = f"127.0.0.1:{port}:127.0.0.1:{node.remote_port}"
    args = node.command("-N", "-o", "ExitOnForwardFailure=yes", "-L", forward)
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 15
        while proc.poll() is None and time.monotonic() < deadline and not stop.is_set():
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.25):
                    if not stop.wait(.1) and proc.poll() is None:
                        return proc
            except OSError:
                stop.wait(.1)
        raise NodeError(f"{node.name}: SSH forwarding failed, check alias, trusted host key, key login and port")
    except BaseException:
        _stop(proc)
        raise


@contextmanager
def endpoint(node):
    if node.url:
        yield node.url.rstrip("/")
        return
    with socket.socket() as sock:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind(("127.0.0.1", node.local_port))
        except OSError:
            raise NodeError(f"{node.name}: local port {node.local_port} unavailable") from None
        port = sock.getsockname()[1]
    stop = threading.Event()
    proc = _forward(node, port, stop)

    def supervise():
        nonlocal proc
        delay = .5
        while not stop.wait(.25):
            if proc.poll() is None:
                continue
            print(f"{node.name}: reconnecting SSH tunnel", file=sys.stderr)
            if stop.wait(delay):
                break
            try:
                proc = _forward(node, port, stop)
                delay = .5
            except (NodeError, OSError):
                delay = min(10, delay * 2)

    thread = threading.Thread(target=supervise, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        stop.set()
        thread.join()
        _stop(proc)


def probe(url):
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.get(url + "/ready", timeout=(3, 8), allow_redirects=False)
            if response.status_code == 503:
                raise NodeError("gateway loading or workers unavailable")
            if response.status_code != 200:
                raise NodeError(f"gateway returned HTTP {response.status_code}")
            data = response.json()
        except (requests.RequestException, ValueError):
            raise NodeError("gateway unreachable or invalid JSON") from None
    if not isinstance(data, dict) or data.get("status") != "ok" or data.get("vlm_ok") is not True:
        raise NodeError("gateway is not ready")
    try:
        cluster_identity([data])
    except ScanClientError as exc:
        raise NodeError(str(exc)) from None
    return data


@contextmanager
def connected(names):
    with ExitStack() as stack:
        urls, checks = [], []
        for name in dict.fromkeys(names):
            try:
                url = stack.enter_context(endpoint(Node.load(name)))
                checks.append(probe(url))
            except (NodeError, OSError) as exc:
                raise NodeError(f"{name}: {exc}") from None
            urls.append(url)
        cluster_identity(checks)
        yield urls
