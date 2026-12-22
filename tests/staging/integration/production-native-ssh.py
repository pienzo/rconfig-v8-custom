"""One-command SSH fixture for disposable hosted production CI only."""
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time

import paramiko


class Fixture(paramiko.ServerInterface):
    def __init__(self, password):
        self.password = password
        self.request = threading.Event()

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        if username == "native-ci" and hmac.compare_digest(password, self.password):
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        if command != b"show run\r":
            return False
        self.request.set()
        return True


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("Disposable hosted fixture only")
    host, source, directory = sys.argv[1:]
    directory = Path(directory)
    os.umask(0o077)
    password = secrets.token_hex(32)
    key = paramiko.RSAKey.generate(2048)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((host, 0))
        listener.listen(1)
        listener.settimeout(150)
        info = {"host": host, "port": listener.getsockname()[1], "password": password}
        ready = directory / "connection.tmp"
        ready.write_text(json.dumps(info))
        ready.rename(directory / "connection.json")
        conn, peer = listener.accept()
        with conn:
            if peer[0] != source:
                raise RuntimeError("Unexpected peer")
            transport = paramiko.Transport(conn)
            try:
                transport.add_server_key(key)
                server = Fixture(password)
                transport.start_server(server=server)
                channel = transport.accept(30)
                if channel is None or not server.request.wait(30):
                    raise RuntimeError("Expected authenticated command not received")
                channel.sendall(b"hostname native-ci\n! synthetic-core-backup\n")
                channel.send_exit_status(0)
                channel.shutdown_write()
                channel.close()
                deadline = time.monotonic() + 15
                while transport.is_active() and time.monotonic() < deadline:
                    time.sleep(0.1)
            finally:
                transport.close()
    print("PRODUCTION_NATIVE_SSH_COMMAND=PASS", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never output authentication or SSH packet contents.
        print("PRODUCTION_NATIVE_SSH_FIXTURE_FAILED " + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
