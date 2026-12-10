"""Serve MyFlix over HTTPS with a persistent, installation-local CA."""

import asyncio
import concurrent.futures
import logging
import os
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from hypercorn.app_wrappers import InvalidPathError, WSGIWrapper, _build_environ
from hypercorn.asyncio.run import worker_serve
from hypercorn.config import Config, Sockets


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _name(value):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])


def _pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _certificate(subject, issuer, key, now, expires):
    return (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(expires)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))


def _root(directory, now):
    bundle = directory / "ca-private.pem"
    try:
        return bundle.read_bytes()
    except FileNotFoundError:
        pass

    key = _key()
    name = _name("MyFlix LAN CA")
    cert = (_certificate(name, name, key, now, now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    with NamedTemporaryFile(dir=directory) as pending:
        pending.write(cert.public_bytes(serialization.Encoding.PEM) + _pem(key))
        pending.flush()
        os.fsync(pending.fileno())
        try:
            os.link(pending.name, bundle)
        except FileExistsError:
            # Another process initialized the CA for this data directory.
            pass
    return bundle.read_bytes()


# Reissue early enough that a running server never presents an expired certificate.
RENEW_BEFORE = timedelta(days=30)


class LanHTTPS:
    def __init__(self, data, host, port):
        if not 1 <= port <= 65535:
            raise ValueError("Invalid MyFlix HTTPS port")
        self.directory = Path(data).resolve() / "https"
        self.ca_file = self.directory / "root.crt"
        host = host.strip("[]")
        try:
            address = ip_address(host)
        except ValueError:
            self.san = x509.DNSName(host.encode("idna").decode("ascii").lower())
            authority = self.san.value
        else:
            self.san = x509.IPAddress(address)
            authority = f"[{address}]" if address.version == 6 else str(address)
        self.port = port
        self.origin = f"https://{authority}" + (f":{port}" if port != 443 else "")
        self.server_file = self.directory / "server.pem"
        self.renew_at = 0

    def server(self, app, bind):
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        # HTTP/2 carries a page and its assets over one connection. Some TV browsers
        # accept a private certificate for the page but refuse extra connections.
        context.set_alpn_protocols(["h2", "http/1.1"])
        context.load_cert_chain(self.server_file)
        return HTTPSServer(app, (bind, self.port), context)

    def renew(self, server):
        if time.monotonic() >= self.renew_at:
            self.prepare_certificate()
            # New handshakes use the reloaded chain; open connections keep theirs.
            server.context.load_cert_chain(self.server_file)

    def prepare_certificate(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        bundle = _root(self.directory, now)
        root = x509.load_pem_x509_certificate(bundle)
        root_key = serialization.load_pem_private_key(bundle, password=None)
        ca = root.public_bytes(serialization.Encoding.PEM)
        with NamedTemporaryFile(dir=self.directory, delete_on_close=False) as pending:
            pending.write(ca)
            pending.close()
            os.replace(pending.name, self.ca_file)
        bundle = self._server_bundle(root, root_key, now)
        cert = x509.load_pem_x509_certificate(bundle)
        self.renew_at = time.monotonic() + (cert.not_valid_after_utc - RENEW_BEFORE - now).total_seconds()
        logging.getLogger("myflix").info("HTTPS certificate authority: %s", self.ca_file)

    def _server_bundle(self, root, root_key, now):
        # Reuse the server certificate across restarts, as clients may remember it.
        path = self.server_file
        try:
            bundle = path.read_bytes()
            cert = x509.load_pem_x509_certificate(bundle)
            cert.verify_directly_issued_by(root)
            names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            if self.san in names and cert.not_valid_after_utc - RENEW_BEFORE > now:
                return bundle
        except (FileNotFoundError, ValueError, TypeError, x509.ExtensionNotFound,
                InvalidSignature):
            pass
        expires = min(now + timedelta(days=397), root.not_valid_after_utc)
        if expires - RENEW_BEFORE <= now:
            raise RuntimeError(f"The MyFlix LAN CA at {self.ca_file} expires too soon")
        key = _key()
        cert = (_certificate(_name(str(self.san.value)), root.subject, key, now, expires)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.SubjectAlternativeName([self.san]), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(root_key, hashes.SHA256()))
        bundle = cert.public_bytes(serialization.Encoding.PEM) + _pem(key)
        with NamedTemporaryFile(dir=self.directory, delete_on_close=False) as pending:
            pending.write(bundle)
            pending.flush()
            os.fsync(pending.fileno())
            pending.close()
            os.replace(pending.name, path)
        return bundle


class _ClientLeft(Exception):
    pass


class _StreamingWSGI(WSGIWrapper):
    """Run Flask under Hypercorn, ending streamed responses once the client leaves."""

    async def handle_http(self, scope, receive, send, sync_spawn, call_soon):
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.max_body_size:
                await send({"type": "http.response.start", "status": 413, "headers": []})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            if not message.get("more_body"):
                break
        try:
            environ = _build_environ(scope, body)
        except InvalidPathError:
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        loop = asyncio.get_running_loop()
        left = threading.Event()

        async def watch():
            while (await receive())["type"] != "http.disconnect":
                pass
            left.set()

        def deliver(message):
            # Wait for each chunk to be sent so a slow client throttles the app.
            future = asyncio.run_coroutine_threadsafe(send(message), loop)
            while True:
                if left.is_set():
                    future.cancel()
                    raise _ClientLeft
                try:
                    return future.result(timeout=1)
                except concurrent.futures.TimeoutError:
                    pass

        watcher = loop.create_task(watch())
        try:
            await sync_spawn(self.run_app, environ, deliver)
        except _ClientLeft:
            return
        finally:
            # Also stops the app's thread when shutdown cancels this request.
            left.set()
            watcher.cancel()
        await send({"type": "http.response.body", "body": b"", "more_body": False})


class _Config(Config):
    def __init__(self, context):
        super().__init__()
        self.context = context

    def create_ssl_context(self):
        return self.context


class HTTPSServer:
    """Hypercorn on one TLS socket, served from a thread beside Waitress."""

    def __init__(self, app, bind_addr, context):
        self.app = app
        self.bind_addr = bind_addr
        self.context = context
        self.socket = None
        self.stopping = threading.Event()

    def prepare(self):
        host, port = self.bind_addr
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.socket = socket.socket(family, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind((host, port))
        self.socket.listen(64)
        self.socket.setblocking(False)
        self.bind_addr = self.socket.getsockname()[:2]

    def serve(self):
        config = _Config(self.context)
        # Hypercorn enables TLS when these are set; the context above supplies the chain.
        config.certfile = config.keyfile = "configured"
        config.accesslog = None
        config.wsgi_max_body_size = self.app.config["MAX_CONTENT_LENGTH"]
        # The TV polls Spotify playback over one long HTTP/2 connection. Hypercorn's
        # recycling after 1000 requests breaks that connection mid-song.
        config.keep_alive_max_requests = sys.maxsize

        async def stopped():
            while not self.stopping.is_set():
                await asyncio.sleep(.25)

        asyncio.run(worker_serve(_StreamingWSGI(self.app, config.wsgi_max_body_size), config,
                                 sockets=Sockets([self.socket], [], []), shutdown_trigger=stopped))

    def stop(self):
        self.stopping.set()
