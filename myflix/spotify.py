"""Spotify browse selections and authorization with PKCE."""

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from http.client import HTTPSConnection, HTTPException
from urllib.parse import SplitResult, urlencode, urlsplit

from .db import connect


class SpotifyAuthError(Exception):
    pass


@dataclass(frozen=True)
class SpotifyOAuth:
    client_id: str
    callback: SplitResult

    @classmethod
    def configure(cls, client_id, redirect_uri):
        if not client_id or not redirect_uri:
            return None
        callback = urlsplit(redirect_uri)
        if (callback.path != "/spotify/callback" or callback.query or callback.fragment
                or not callback.hostname or callback.username is not None or callback.scheme != "https"):
            raise ValueError("Spotify TV sign-in requires an HTTPS callback")
        # Reject malformed or out-of-range ports during config validation.
        if callback.port == 0:
            raise ValueError("Invalid Spotify callback port")
        return cls(client_id, callback)

    @property
    def origin(self):
        return f"{self.callback.scheme}://{self.callback.netloc}"

    def authorization_url(self, state, verifier):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = urlencode({
            "response_type": "code", "client_id": self.client_id, "scope": "user-read-private",
            "redirect_uri": self.callback.geturl(), "state": state,
            "code_challenge_method": "S256", "code_challenge": challenge,
        })
        return f"https://accounts.spotify.com/authorize?{params}"

    def profile(self, code, verifier):
        token = _spotify_json(
            "accounts.spotify.com", "/api/token",
            form={
                "grant_type": "authorization_code", "code": code, "client_id": self.client_id,
                "redirect_uri": self.callback.geturl(), "code_verifier": verifier,
            },
        ).get("access_token")
        if not isinstance(token, str) or not token.isascii() or not token or len(token) > 4096:
            raise SpotifyAuthError()
        profile = _spotify_json("api.spotify.com", "/v1/me", token=token)
        for field in ("display_name", "account_id", "id"):
            name = profile.get(field)
            if isinstance(name, str) and name.strip():
                return name.strip()[:100]
        raise SpotifyAuthError()


def _spotify_json(host, path, *, form=None, token=None):
    # Fixed hosts, TLS verification, and no redirect following for OAuth credentials.
    connection = HTTPSConnection(host, timeout=7)
    headers = {"Accept": "application/json"}
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        connection.request("POST" if form is not None else "GET", path,
                           urlencode(form) if form is not None else None, headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise SpotifyAuthError()
            raw = response.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            raise SpotifyAuthError()
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise SpotifyAuthError()
        return result
    except (OSError, ValueError, HTTPException) as error:
        raise SpotifyAuthError() from error
    finally:
        connection.close()


class SpotifyPairings:
    """Keep Spotify's public OAuth state separate from the TV's private claim."""

    def __init__(self, database):
        self.database = database

    def create(self, browser):
        now = int(time.time())
        with connect(self.database) as db:
            db.execute("DELETE FROM spotify_pairings WHERE expires <= ?", (now,))
            db.execute(
                "INSERT OR IGNORE INTO spotify_pairings(state,browser,verifier,expires) VALUES (?,?,?,?)",
                (secrets.token_urlsafe(32), browser, secrets.token_urlsafe(48), now + 600),
            )

    def for_browser(self, browser):
        with connect(self.database) as db:
            return db.execute(
                "SELECT state,verifier,status,profile FROM spotify_pairings WHERE browser=? AND expires>?",
                (browser, int(time.time())),
            ).fetchone()

    def begin(self, state):
        with connect(self.database) as db:
            db.execute("BEGIN IMMEDIATE")
            pair = db.execute(
                "SELECT verifier FROM spotify_pairings WHERE state=? AND status='waiting' AND expires>?",
                (state, int(time.time())),
            ).fetchone()
            if pair:
                db.execute("UPDATE spotify_pairings SET status='checking',verifier='' WHERE state=?", (state,))
                return pair["verifier"]
        return None

    def finish(self, state, status, profile=""):
        with connect(self.database) as db:
            return bool(db.execute(
                "UPDATE spotify_pairings SET status=?,profile=? WHERE state=? AND status='checking' AND expires>?",
                (status, profile, state, int(time.time())),
            ).rowcount)

    def remove(self, browser):
        with connect(self.database) as db:
            db.execute("DELETE FROM spotify_pairings WHERE browser=?", (browser,))


BROWSE_SHELVES = (
    ("Playlists", "playlist", (
        ("Today’s Top Hits", "37i9dQZF1DXcBWIGoYBM5M", "ab67706f00000002ae9e9a623f64b07a8e706e68"),
        ("New Music Friday", "37i9dQZF1DX4JAvHpjipBk", "ab67706f000000026d171c79d904afa44b46a94b"),
        ("Chill Hits", "37i9dQZF1DX4WYpdgoIcn6", "ab67706f000000020408713c731caaf1f800615a"),
        ("Rock Classics", "37i9dQZF1DWXRqgorJj26U", "ab67706f00000002694bf33281695f3b7542a09a"),
        ("RapCaviar", "37i9dQZF1DX0XUsuxWHRQd", "ab67706f000000028895166680c92c7c6b049bde"),
        ("Peaceful Piano", "37i9dQZF1DX4sWSpwq3LiO", "ab67706f0000000270e1fb7db7b45809d6a80377"),
        ("Deep Focus", "37i9dQZF1DWZeKCadgRdKQ", "ab67706f000000026020f2f6476db518ef747da4"),
    )),
    ("Albums", "album", (
        ("Discovery", "2noRn2Aes5aoNVsU6iWThc", "ab67616d00001e021e81bff9807a9e629fce5ade"),
        ("OK Computer", "6dVIqQ8qmQ5GBnJ9shOYGE", "ab67616d00001e02c8b444df094279e70d0ed856"),
        ("Emotion (Deluxe)", "1DFixLWuPkv3KT3TnV35m3", "ab67616d00001e025618ee6467c0becf0dd23d68"),
        ("Kind Of Blue", "1weenld61qoidwYuZ1GESA", "ab67616d00001e02387a29c90de3b2398c29c34f"),
        ("The Dark Side of the Moon", "4LH4d3cOWNNsVw41Gqt2kv", "ab67616d00001e02db216ca805faf5fe35df4ee6"),
        ("After Hours", "4yP0hdKOZPNshxUOjY0cZj", "ab67616d00001e028863bc11d2aa12b54f5aeb36"),
    )),
    ("Songs", "track", (
        ("Never Gonna Give You Up", "4cOdK2wGLETKBW3PvgPWqT", "ab67616d00001e02baf89eb11ec7c657805d2da0"),
        ("Blinding Lights", "0VjIjW4GlUZAMYd2vXMi3b", "ab67616d00001e028863bc11d2aa12b54f5aeb36"),
        ("Cut To The Feeling", "11dFghVXANMlKmJXsNCbNl", "ab67616d00001e027359994525d219f64872d3b1"),
        ("Despacito", "6habFhsOp2NvshLv26DqMb", "ab67616d00001e02ef0d4234e1a645740f77d59c"),
        ("Time is Running Out", "2takcwOaAZWiXQijPHIx7B", "ab67616d00001e028cb690f962092fd44bbe2bf4"),
    )),
)

QUICK_PICKS = tuple(
    (kind, *items[index])
    for index in range(3)
    for _, kind, items in BROWSE_SHELVES
    if index < len(items)
)[:8]
