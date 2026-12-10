import http.client
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from itsdangerous import URLSafeTimedSerializer

from myflix.app import create_app
from myflix.lan_https import LanHTTPS


class LanHTTPSTest(unittest.TestCase):
    def test_https_serves_myflix_with_a_persistent_ca_and_secure_cookies(self):
        with tempfile.TemporaryDirectory() as data:
            https = LanHTTPS(data, "127.0.0.1", 8443)
            adapter = https.prepare_certificate()
            ca = https.ca_file.read_bytes()
            context = ssl.create_default_context(cafile=https.ca_file)
            authority = "myflix.home.arpa:9443"
            with patch("myflix.spotify_relay.shutil.which", return_value="/usr/bin/tool"):
                app = create_app({"DATABASE": str(Path(data) / "myflix.sqlite3"),
                                  "SPOTIFY_CLIENT_ID": "test-client",
                                  "SPOTIFY_REDIRECT_URI": f"https://{authority}/spotify/callback",
                                  "SPOTIFY_PI_RELAY": True,
                                  "SPOTIFY_LAN_CA_FILE": str(https.ca_file)})
            server = https.server(app, "127.0.0.1", adapter)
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

                    # Check that existing trust still works with a fresh server certificate.
                    https.renew_at = 0
                    https.renew(server)
                    self.assertIsNot(server.ssl_adapter, adapter)
                    self.assertEqual(https.ca_file.read_bytes(), ca)
                    conn.close()
                    conn.request("GET", "/spotify/pair/certificate")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), ssl.PEM_cert_to_DER_cert(ca.decode("ascii")))
                finally:
                    conn.close()
            finally:
                server.stop()
                worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertEqual((https.directory / "ca-private.pem").stat().st_mode & 0o777, 0o600)
