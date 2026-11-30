"""Real loopback FTP only, disposable synthetic mounted directories."""
import ftplib
import io
import logging
import os
from pathlib import Path
import secrets
import stat
import sys
import threading

from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer


def require(condition):
    if not condition:
        raise RuntimeError("fixture assertion")


def denied(operation, code):
    try:
        operation()
    except ftplib.error_perm as exc:
        require(str(exc).startswith(code + " "))
    else:
        raise RuntimeError("unexpected FTP permission")


stage = "preflight"
server = None
worker = None
stop = threading.Event()
thread_errors = []
try:
    require(os.environ.get("F02_PRESENCE_DISPOSABLE") == "1")
    require(os.getuid() >= 1000 and os.getgid() >= 1000)
    root = Path("/incoming")
    folders = [root / "device-1", root / "device-2"]
    for folder in [root, *folders]:
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700)
        require(info.st_uid == os.getuid() and info.st_gid == os.getgid())
    require(set(root.iterdir()) == set(folders))
    require(all(not list(folder.iterdir()) for folder in folders))

    stage = "server"
    logging.disable(logging.CRITICAL)
    accounts = ("devicea", "deviceb")
    passwords = [secrets.token_urlsafe(24) for _ in accounts]
    authorizer = DummyAuthorizer()
    for account, password, folder in zip(accounts, passwords, folders):
        # Virtual homes, not separate OS identities; no delete permission needed.
        authorizer.add_user(account, password, str(folder), perm="elrwf")
    FTPHandler.authorizer = authorizer
    FTPHandler.auth_failed_timeout = 0.1
    FTPHandler.permit_foreign_addresses = False
    FTPHandler.permit_privileged_ports = False
    FTPHandler.banner = "Synthetic FTP fixture"
    server = FTPServer(("127.0.0.1", 0), FTPHandler)
    port = server.socket.getsockname()[1]

    def serve():
        try:
            while not stop.is_set():
                server.serve_forever(timeout=0.1, blocking=False, handle_exit=False)
        except Exception as exc:
            thread_errors.append(type(exc).__name__)
        finally:
            server.close_all()

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()

    def connect():
        client = ftplib.FTP(timeout=5)
        client.connect("127.0.0.1", port)
        client.set_pasv(True)
        return client

    stage = "authentication"
    for account, password in (("anonymous", "synthetic"), (accounts[0], passwords[1]), (accounts[1], passwords[0])):
        with connect() as client:
            denied(lambda: client.login(account, password), "530")

    stage = "transfers"
    payload = b"synthetic presence fixture\n"
    final_names = ("backup_final.cfg", "backup_upload.part")
    for index, (account, password, folder) in enumerate(zip(accounts, passwords, folders)):
        with connect() as client:
            require(client.login(account, password).startswith("230 "))
            require(client.pwd() == "/")
            require(client.storbinary("STOR backup_upload.part", io.BytesIO(payload)).startswith("226 "))
            if index == 0:
                require(client.rename("backup_upload.part", final_names[index]).startswith("250 "))
            received = io.BytesIO()
            require(client.retrbinary("RETR " + final_names[index], received.write).startswith("226 "))
            require(received.getvalue() == payload)
            other = folders[1 - index].name
            denied(lambda: client.cwd("/../" + other), "550")
            denied(lambda: client.retrbinary("RETR /../" + other + "/" + final_names[1 - index], lambda _: None), "550")
            denied(lambda: client.storbinary("STOR /../" + other + "/backup_cross.cfg", io.BytesIO(payload)), "550")
            require(client.quit().startswith("221 "))
        require((folder / final_names[index]).read_bytes() == payload)

    stage = "integrity"
    for folder, name in zip(folders, final_names):
        require(list(folder.iterdir()) == [folder / name])
        info = (folder / name).lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_gid == os.getgid())
        require((folder / name).read_bytes() == payload)
    stage = "shutdown"
    stop.set()
    worker.join(timeout=5)
    require(not worker.is_alive() and not thread_errors)
    print("F02_LOCAL_PRESENCE_REAL_FTP_UPLOAD_OK (SYNTHETIC_ONLY)")
except Exception as exc:
    print(f"F02_FTP_FAILURE stage={stage} type={type(exc).__name__}", file=sys.stderr)
    sys.exit(1)
finally:
    stop.set()
    if worker is not None:
        worker.join(timeout=5)
    elif server is not None:
        server.close_all()
