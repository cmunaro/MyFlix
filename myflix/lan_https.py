"""Serve MyFlix over HTTPS with a persistent, installation-local CA."""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile

from cheroot.ssl.builtin import BuiltinSSLAdapter
from cheroot.wsgi import Server
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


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
        self.renew_at = 0

    def server(self, app, bind, adapter):
        server = Server((bind, self.port), app, numthreads=4, max=4, request_queue_size=64)
        server.max_request_body_size = app.config["MAX_CONTENT_LENGTH"]
        server.ssl_adapter = adapter
        return server

    def renew(self, server):
        if time.monotonic() >= self.renew_at:
            server.ssl_adapter = self.prepare_certificate()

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
        expires = min(now + timedelta(days=397), root.not_valid_after_utc)
        if expires <= now:
            raise RuntimeError(f"The MyFlix LAN CA at {self.ca_file} has expired")
        key = _key()
        cert = (_certificate(_name(str(self.san.value)), root.subject, key, now, expires)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.SubjectAlternativeName([self.san]), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(root_key, hashes.SHA256()))
        with NamedTemporaryFile(dir=self.directory) as pending:
            pending.write(cert.public_bytes(serialization.Encoding.PEM) + _pem(key))
            pending.flush()
            adapter = BuiltinSSLAdapter(pending.name, pending.name, str(self.ca_file))
        self.renew_at = time.monotonic() + min(timedelta(days=300), expires - now).total_seconds()
        logging.getLogger("myflix").info("HTTPS certificate authority: %s", self.ca_file)
        return adapter
