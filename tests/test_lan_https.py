import http.client
import ssl
import tempfile
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import h2.connection
import h2.events
from itsdangerous import URLSafeTimedSerializer

from myflix.app import create_app
from myflix.lan_https import LanHTTPS


class LanHTTPSTest(unittest.TestCase):
    def h2_get(self, ca_file, port, path, requests=1):
        """Send the requests one after another on one connection; return the last response."""
        context = ssl.create_default_context(cafile=ca_file)
        context.set_alpn_protocols(["h2", "http/1.1"])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
                self.assertEqual(tls.selected_alpn_protocol(), "h2")
                conn = h2.connection.H2Connection()
                conn.initiate_connection()
                for stream in range(1, 2 * requests, 2):
                    conn.send_headers(stream, [(":method", "GET"), (":path", path), (":scheme", "https"),
                                               (":authority", f"127.0.0.1:{port}")], end_stream=True)
                    tls.sendall(conn.data_to_send())
                    status, body, ended = None, b"", False
                    while not ended:
                        data = tls.recv(65535)
                        self.assertTrue(data, f"connection closed before response {stream // 2 + 1}")
                        for event in conn.receive_data(data):
                            if isinstance(event, h2.events.ResponseReceived):
                                status = int(dict(event.headers)[b":status"])
                            elif isinstance(event, h2.events.DataReceived):
                                body += event.data
                                conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                            elif isinstance(event, h2.events.StreamEnded) and event.stream_id == stream:
                                ended = True
                            elif isinstance(event, (h2.events.ConnectionTerminated, h2.events.StreamReset)):
                                self.fail(f"server ended the connection at request {stream // 2 + 1}")
                        tls.sendall(conn.data_to_send())
                return status, body

    def test_https_serves_myflix_with_a_persistent_ca_and_secure_cookies(self):
        with tempfile.TemporaryDirectory() as data:
            https = LanHTTPS(data, "127.0.0.1", 8443)
            https.prepare_certificate()
            ca = https.ca_file.read_bytes()
            context = ssl.create_default_context(cafile=https.ca_file)
            authority = "myflix.home.arpa:9443"
            with patch("myflix.spotify_relay.shutil.which", return_value="/usr/bin/tool"):
                app = create_app({"DATABASE": str(Path(data) / "myflix.sqlite3"),
                                  "SPOTIFY_CLIENT_ID": "test-client",
                                  "SPOTIFY_REDIRECT_URI": f"https://{authority}/spotify/callback",
                                  "SPOTIFY_PI_RELAY": True,
                                  "SPOTIFY_LAN_CA_FILE": str(https.ca_file)})
            server = https.server(app, "127.0.0.1")
            server.bind_addr = ("127.0.0.1", 0)
            server.prepare()
            worker = threading.Thread(target=server.serve)
            worker.start()
            try:
                port = server.bind_addr[1]
                conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=5)
                try:
                    conn.request("GET", "/health")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertIn(b'"status":"ok"', response.read())
                    cookie = response.getheader("Set-Cookie")
                    self.assertTrue(cookie.startswith("session_https="))
                    self.assertIn("; Secure;", cookie)

                    conn.request("GET", "/spotify/player/receiver", headers={"Host": authority})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()

                    relay = app.extensions["spotify_relay"]
                    ticket = URLSafeTimedSerializer(app.secret_key, salt="spotify-relay").dumps({"browser": "tv"})
                    with patch.object(relay, "audio", return_value=iter((b"mp3", b" bytes"))):
                        conn.request("GET", f"/spotify/player/relay-audio/{ticket}/1.mp3",
                                     headers={"Host": authority})
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
                        self.assertEqual(response.read(), b"mp3 bytes")

                    # A restart presents the same server certificate, so remembered trust survives.
                    served = (https.directory / "server.pem").read_bytes()
                    LanHTTPS(data, "127.0.0.1", 8443).prepare_certificate()
                    self.assertEqual((https.directory / "server.pem").read_bytes(), served)
                    self.assertEqual((https.directory / "server.pem").stat().st_mode & 0o777, 0o600)

                    # Check that existing trust still works with a fresh server certificate.
                    https.renew_at = 0
                    with tempfile.TemporaryDirectory() as other:
                        foreign = LanHTTPS(other, "127.0.0.1", 8443)
                        foreign.prepare_certificate()
                        (https.directory / "server.pem").write_bytes((foreign.directory / "server.pem").read_bytes())
                    https.renew(server)
                    renewed = (https.directory / "server.pem").read_bytes()
                    self.assertNotEqual(renewed, served)
                    self.assertEqual(https.ca_file.read_bytes(), ca)
                    conn.close()
                    conn.request("GET", "/spotify/pair/certificate")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), ssl.PEM_cert_to_DER_cert(ca.decode("ascii")))
                    self.assertEqual(conn.sock.getpeercert(binary_form=True),
                                     ssl.PEM_cert_to_DER_cert(renewed.decode("ascii").split("-----BEGIN PRIVATE")[0]))
                finally:
                    conn.close()

                # A TV fetches the page and its scripts over one HTTP/2 connection.
                self.assertEqual(self.h2_get(https.ca_file, port, "/health"), (200, b'{"status":"ok"}\n'))
                # TV playback polls must outlast Hypercorn's default 1000-request recycling.
                self.assertEqual(self.h2_get(https.ca_file, port, "/health", requests=1010),
                                 (200, b'{"status":"ok"}\n'))

                # Leaving an endless relay stream stops its generator.
                closed = threading.Event()

                def endless():
                    try:
                        while True:
                            yield b"mp3"
                            time.sleep(.01)
                    finally:
                        closed.set()

                ticket = URLSafeTimedSerializer(app.secret_key, salt="spotify-relay").dumps({"browser": "tv"})
                with patch.object(relay, "audio", return_value=endless()):
                    conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=5)
                    conn.request("GET", f"/spotify/player/relay-audio/{ticket}/2.mp3", headers={"Host": authority})
                    response = conn.getresponse()
                    self.assertEqual(response.read(3), b"mp3")
                    conn.sock.close()
                    conn.close()
                    self.assertTrue(closed.wait(5))
            finally:
                server.stop()
                worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertEqual((https.directory / "ca-private.pem").stat().st_mode & 0o777, 0o600)
