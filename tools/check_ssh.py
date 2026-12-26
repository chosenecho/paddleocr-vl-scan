"""Optional local OpenSSH exercise using a throwaway loopback-only test server."""
import json
import logging
import os
from pathlib import Path
import socket
import sys
import subprocess
import tempfile
import threading
import time
from unittest.mock import patch

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"src"))
from book_quality.nodes import Node, endpoint, probe, NodeError


def main():
    logging.getLogger("paramiko.transport").setLevel(logging.CRITICAL)
    host = paramiko.RSAKey.generate(2048)
    client = paramiko.RSAKey.generate(2048)
    transports = []
    ready = json.dumps(dict(status="ok", vlm_ok=True, modelIdentity=dict(
        pipeline="v1.8", model="PaddleOCR-VL-1.8-0.9B", backend="vllm-server", policy="local"))).encode()

    class TestHost(paramiko.ServerInterface):
        def get_allowed_auths(self, username):
            return "publickey"

        def check_auth_publickey(self, username, key):
            return paramiko.AUTH_SUCCESSFUL if key == client else paramiko.AUTH_FAILED

        def check_channel_direct_tcpip_request(self, chanid, origin, destination):
            if destination == ("127.0.0.1", 8080):
                return paramiko.OPEN_SUCCEEDED
            return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def serve():
        for _ in range(2):
            conn, _ = listener.accept()
            transport = paramiko.Transport(conn)
            transport.add_server_key(host)
            transports.append(transport)
            transport.start_server(server=TestHost())
            while transport.is_active():
                channel = transport.accept(.1)
                if channel:
                    with channel:
                        if channel.recv(4096).startswith(b"GET /ready "):
                            channel.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(ready) + ready)

    with tempfile.TemporaryDirectory() as td, socket.socket() as listener:
        root = Path(td)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(15)
        port = listener.getsockname()[1]
        client.write_private_key_file(str(root/"key"))
        os.chmod(root/"key", 0o600)
        if os.name == "nt":
            user = subprocess.check_output(["whoami"], text=True).strip()
            subprocess.run(["icacls", str(root/"key"), "/inheritance:r", "/grant:r", user+":F"], check=True, stdout=subprocess.DEVNULL)
        (root/"hosts").write_text(f"[127.0.0.1]:{port} {host.get_name()} {host.get_base64()}\n")
        config = root/"config"
        config.write_text(f'Host fixture\n HostName 127.0.0.1\n Port {port}\n User test\n IdentitiesOnly yes\n IdentityFile "{root.as_posix()}/key"\n UserKnownHostsFile "{root.as_posix()}/hosts"\n')
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        old = Node.command
        def command(self, *args):
            return old(self, "-F", str(config), *args)
        try:
            with patch.object(Node, "command", command), endpoint(Node("test", ssh="fixture")) as url:
                assert probe(url)["modelIdentity"]["policy"] == "local"
                transports[0].close()
                deadline = time.monotonic()+12
                while time.monotonic()<deadline:
                    try:
                        if len(transports)==2 and probe(url)["status"]=="ok":
                            break
                    except NodeError:
                        pass
                    time.sleep(.15)
                else:
                    raise RuntimeError("SSH failed to reconnect")
            with socket.socket() as check:
                assert check.connect_ex(("127.0.0.1", int(url.rsplit(":", 1)[1]))) != 0
            print("OpenSSH forwarding, forced disconnect, same-port reconnect, teardown OK")
        finally:
            for transport in transports:
                transport.close()


if __name__ == "__main__":
    main()
