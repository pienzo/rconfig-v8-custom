"""Real loopback FTP/explicit FTPS, disposable synthetic mounted directories."""
import ftplib
import io
import logging
import os
from pathlib import Path
import secrets
import stat
import ssl
import subprocess
import sys
import tempfile
import threading

from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler, TLS_FTPHandler
from OpenSSL import SSL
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


class VerifiedFTP_TLS(ftplib.FTP_TLS):
    def ntransfercmd(self, cmd, rest=None):
        connection, size = super().ntransfercmd(cmd, rest)
        try:
            require(isinstance(connection, ssl.SSLSocket))
            require(connection.version() in ("TLSv1.2", "TLSv1.3"))
            require(connection.getpeercert())
        except Exception:
            connection.close()
            raise
        return connection, size


stage = "preflight"
server = None
certificate_dir = None
worker = None
stop = threading.Event()
thread_errors = []
try:
    require(os.environ.get("F02_PRESENCE_DISPOSABLE") == "1")
    mode = os.environ.get("F02_FTP_MODE", "ftp")
    require(mode in ("ftp", "ftps"))
    secure = mode == "ftps"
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
    handler = TLS_FTPHandler if secure else FTPHandler
    client_context = None
    if secure:
        stage = "certificate"
        certificate_dir = tempfile.TemporaryDirectory(prefix="f02-ftps-")
        cert = str(Path(certificate_dir.name) / "cert.pem")
        key = str(Path(certificate_dir.name) / "key.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-days", "1", "-subj", "/CN=synthetic-ftps",
             "-addext", "subjectAltName=IP:127.0.0.1",
             "-keyout", key, "-out", cert],
            check=True, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        context = SSL.Context(SSL.TLS_SERVER_METHOD)
        context.set_min_proto_version(SSL.TLS1_2_VERSION)
        context.use_certificate_file(cert)
        context.use_privatekey_file(key)
        context.check_privatekey()
        handler.ssl_context = context
        handler.tls_control_required = True
        handler.tls_data_required = True
        client_context = ssl.create_default_context(cafile=cert)
        client_context.minimum_version = ssl.TLSVersion.TLSv1_2
        require(client_context.check_hostname and client_context.verify_mode == ssl.CERT_REQUIRED)
    stage = "server"
    handler.authorizer = authorizer
    handler.auth_failed_timeout = 0.1
    handler.permit_foreign_addresses = False
    handler.permit_privileged_ports = False
    handler.banner = "Synthetic FTP fixture"
    server = FTPServer(("127.0.0.1", 0), handler)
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
        client = VerifiedFTP_TLS(timeout=5, context=client_context) if secure else ftplib.FTP(timeout=5)
        client.connect("127.0.0.1", port)
        if secure:
            require(client.auth().startswith("234 "))
            require(isinstance(client.sock, ssl.SSLSocket))
            require(client.sock.version() in ("TLSv1.2", "TLSv1.3") and client.sock.getpeercert())
        client.set_pasv(True)
        return client

    if secure:
        stage = "plaintext_refusal"
        with ftplib.FTP(timeout=5) as plain:
            plain.connect("127.0.0.1", port)
            denied(lambda: plain.sendcmd("USER " + accounts[0]), "550")

        stage = "certificate_refusal"
        untrusted = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        untrusted.minimum_version = ssl.TLSVersion.TLSv1_2
        for verify_context, identity in ((untrusted, "127.0.0.1"), (client_context, "wrong.invalid")):
            with ftplib.FTP_TLS(timeout=5, context=verify_context) as rejected:
                rejected.connect("127.0.0.1", port)
                # Change verification identity only; the socket remains on loopback.
                rejected.host = identity
                try:
                    rejected.auth()
                except ssl.SSLCertVerificationError:
                    pass
                else:
                    raise RuntimeError("unexpected certificate acceptance")

        stage = "data_protection"
        with connect() as client:
            require(client.login(accounts[0], passwords[0]).startswith("230 "))
            denied(lambda: client.sendcmd("PASV"), "550")
            require(client.prot_p().startswith("200 "))
            require(client.prot_c().startswith("200 "))
            denied(lambda: client.sendcmd("PASV"), "550")
            require(client.quit().startswith("221 "))
        print("F02_LOCAL_PRESENCE_FTPS_TLS_POLICY_OK (SYNTHETIC_ONLY)")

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
            if secure:
                require(client.prot_p().startswith("200 "))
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
    if secure:
        print("F02_LOCAL_PRESENCE_REAL_FTPS_UPLOAD_OK (SYNTHETIC_ONLY)")
    else:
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
    if certificate_dir is not None:
        certificate_dir.cleanup()
