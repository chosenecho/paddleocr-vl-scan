from contextlib import redirect_stdout, redirect_stderr
import io
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from hypothesis import given, strategies as st
from book_quality.nodes import Node, NodeError, endpoint, connected, profile_path, probe
from book_quality.servers import main, remote_script
from book_quality.protocol import ScanClientError
from book_quality.deploy import remote
from test_properties import identity


class Servers(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, SCAN_CONFIG_DIR=temp.name))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def test_profiles_and_no_implicit_deploy(self):
        with patch("subprocess.Popen") as process:
            self.assertEqual(main(["server", "add", "gpu1", "--ssh", "gpu", "--remote-port", "9999"]), 0)
            self.assertEqual(main(["server", "add", "gpu1", "--url", "http://localhost"]), 1)
            self.assertEqual(Node.load("gpu1"), Node("gpu1", ssh="gpu", remote_port=9999))
            self.assertEqual(main(["server", "list"]), 0)
            self.assertEqual(main(["server", "remove", "gpu1"]), 0)
            self.assertFalse(profile_path("gpu1").exists())
            process.assert_not_called()

    @given(st.sampled_from(["../a", "-oProxyCommand", "a b", "x@y", "x\na", "a:b", "a/b"]))
    def test_invalid_alias_and_names(self, value):
        with self.assertRaises(NodeError):
            Node("ok", ssh=value)
        with self.assertRaises(NodeError):
            Node(value, ssh="gpu")

    def test_urls(self):
        for url in ["http://key@host", "https://x:y@host", "http://x?secret", "http://x:70000",
                    "file:///folder", "http://x,y", "http://x/path", "http://x#token"]:
            with self.assertRaises(NodeError):
                Node("test", url=url)
        Node("existing", url="http://[::1]:8080/").save()
        with patch("subprocess.Popen") as process, endpoint(Node.load("existing")) as url:
            self.assertEqual(url, "http://[::1]:8080")
            process.assert_not_called()

    def test_port_conflict(self):
        with socket.socket() as sock, patch("subprocess.Popen") as process:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            node = Node("gpu", ssh="local", local_port=sock.getsockname()[1])
            with self.assertRaisesRegex(NodeError, "unavailable"), endpoint(node):
                self.fail()
            process.assert_not_called()

    def test_cold_start_and_identity(self):
        response = Mock(status_code=503)
        with patch("requests.Session.get", return_value=response):
            with self.assertRaisesRegex(NodeError, "loading"):
                probe("http://local")
            response.status_code = 200
            response.json.return_value = dict(status="ok", vlm_ok=True, modelIdentity=identity("v1.6"))
            with self.assertRaisesRegex(NodeError, "1.8"):
                probe("http://local")
            for name in ["a", "b"]:
                Node(name, url=f"http://{name}").save()
            response.json.side_effect = [dict(status="ok", vlm_ok=True,
                                             modelIdentity=dict(identity("v1.8"), policy=name)) for name in ["a", "b"]]
            with self.assertRaisesRegex(ScanClientError, "Inconsistent"), connected(["a", "b"]):
                self.fail()

    def test_remote_script_packaging(self):
        script = remote_script("deploy", 8080, 1800)
        compile(script, "remote", "exec")
        self.assertIn(b"ghcr.io/chosenecho/paddleocr-vl-deploy@sha256:", script)
        self.assertIn(b"gpu-memory-utilization", script)
        self.assertNotIn(b":latest", script)

    def test_host_no_docker(self):
        with patch.object(remote.platform, "system", return_value="Linux"), patch.object(remote.platform, "machine", return_value="x86_64"), patch.object(remote.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Docker unavailable"):
                remote.run("doctor", 8080, {}, 10)

    def test_managed_deploy_and_conflicts(self):
        commands = []
        owners = ""
        occupied = ""
        def check(args, failure):
            commands.append(args)
            if "context" in args:
                return "unix:///var/run/docker.sock"
            if "version" in args:
                return "v2.33.0"
            if args[0] == "nvidia-smi":
                return "GPU 0: fixture"
            if "info" in args:
                return str(self.root)
            if "ps" in args:
                return owners
            if "volume" in args and "--filter" not in args:
                return occupied
            return ""
        configs = {"compose.yml": "image: test", "vllm_config.yml": "fixture"}
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        folder = self.root / ".local" / "share" / "paddleocr-scan" / str(port)
        with patch.object(remote.platform, "system", return_value="Linux"), patch.object(remote.platform, "machine", return_value="x86_64"), \
                patch.object(remote.shutil, "which", return_value="docker"), patch.object(remote, "check", side_effect=check), \
                patch.object(remote.os, "chdir"), patch.object(Path, "home", return_value=self.root), \
                patch.dict(os.environ, DOCKER_HOST="unix:///var/run/docker.sock"):
            remote.run("doctor", port, configs, 1800)
            self.assertFalse(folder.exists())
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
                sock.listen()
                with self.assertRaisesRegex(RuntimeError, "port already"):
                    remote.run("deploy", port, configs, 1800)
            occupied = f"scan-ocr-{port}_vlm_cache"
            with self.assertRaisesRegex(RuntimeError, "volume"):
                remote.run("deploy", port, configs, 1800)
            occupied = ""
            owners = "/other|gateway|running"
            with self.assertRaisesRegex(RuntimeError, "Unmanaged"):
                remote.run("deploy", port, configs, 1800)
            owners = ""
            self.assertFalse(any("pull" in c for c in commands))
            remote.run("deploy", port, configs, 1800)
            owners = str(folder)+"|gateway|running"
            remote.run("deploy", port, configs, 1800)
            self.assertEqual(sum("--no-recreate" in c and "--wait" in c for c in commands), 2)
            self.assertFalse(any("down" in c for c in commands))
            (folder / "compose.yml").write_text("user edits")
            with self.assertRaisesRegex(RuntimeError, "Refusing"):
                remote.run("deploy", port, configs, 1800)
            self.assertEqual((folder / "compose.yml").read_text(), "user edits")
