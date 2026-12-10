"""Spotify browse selections and authorization with PKCE."""

import base64
import hashlib
import json
import logging
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from http.client import HTTPSConnection, HTTPException
from ipaddress import IPv6Address, ip_address
from itertools import zip_longest
from pathlib import Path
from threading import Lock
from urllib.parse import SplitResult, urlencode, urlsplit

from .db import connect


class SpotifyAuthError(Exception):
    def __init__(self, status=None):
        self.status = status


SPOTIFY_SCOPES = ("user-read-private", "playlist-read-private", "playlist-read-collaborative",
                  "user-read-recently-played", "user-library-read", "user-library-modify", "user-follow-read")
SPOTIFY_PLAYBACK_SCOPES = ("streaming", "user-read-email", "user-modify-playback-state")
SPOTIFY_SESSION_LIFETIME = 30 * 24 * 60 * 60
TRACK_PAGE_SIZE = 25
PODCAST_PAGE_SIZE = 25
# Spotify Development Mode limits artist release requests to ten items.
RELEASE_PAGE_SIZE = 10
SEARCH_TYPES = (("track", "Songs"), ("artist", "Artists"), ("album", "Albums"),
                ("playlist", "Playlists"), ("show", "Podcasts"))


@dataclass(frozen=True)
class SpotifyTokens:
    access: str
    refresh: str
    expires: int

    @classmethod
    def from_response(cls, response, previous_refresh=""):
        access = response.get("access_token")
        refresh = response.get("refresh_token") or previous_refresh
        expires_in = response.get("expires_in")
        if (not all(isinstance(value, str) and re.fullmatch(r"[!-~]{1,4096}", value)
                    for value in (access, refresh))
                or not isinstance(expires_in, int) or expires_in <= 0):
            raise SpotifyAuthError()
        return cls(access, refresh, int(time.time()) + expires_in)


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
        host = callback.hostname.rstrip(".")
        try:
            address = ip_address(host)
        except ValueError:
            address = None
        if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if host.rsplit(".", 1)[-1] == "localhost" or (address and (address.is_loopback or address.is_unspecified)):
            raise ValueError("Spotify TV sign-in requires a callback reachable from the phone on the LAN")
        # Reject malformed or out-of-range ports during config validation.
        if callback.port == 0:
            raise ValueError("Invalid Spotify callback port")
        return cls(client_id, callback)

    @property
    def origin(self):
        return f"{self.callback.scheme}://{self.callback.netloc}"

    def authorization_url(self, state, verifier, full_playback=False):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        scopes = SPOTIFY_SCOPES + SPOTIFY_PLAYBACK_SCOPES if full_playback else SPOTIFY_SCOPES
        params = urlencode({
            "response_type": "code", "client_id": self.client_id, "scope": " ".join(scopes),
            "show_dialog": "true",
            "redirect_uri": self.callback.geturl(), "state": state,
            "code_challenge_method": "S256", "code_challenge": challenge,
        })
        return f"https://accounts.spotify.com/authorize?{params}"

    def authorize(self, code, verifier, full_playback=False):
        response = _spotify_json(
            "accounts.spotify.com", "/api/token",
            form={
                "grant_type": "authorization_code", "code": code, "client_id": self.client_id,
                "redirect_uri": self.callback.geturl(), "code_verifier": verifier,
            },
        )
        scopes = response.get("scope")
        requested = SPOTIFY_SCOPES + SPOTIFY_PLAYBACK_SCOPES if full_playback else SPOTIFY_SCOPES
        if scopes is not None and (not isinstance(scopes, str) or not set(requested).issubset(scopes.split())):
            raise SpotifyAuthError(403)
        tokens = SpotifyTokens.from_response(response)
        profile = _spotify_json("api.spotify.com", "/v1/me", token=tokens.access)
        for field in ("display_name", "account_id", "id"):
            name = profile.get(field)
            if isinstance(name, str) and name.strip():
                return name.strip()[:100], tokens
        raise SpotifyAuthError()

    def refresh(self, refresh_token):
        response = _spotify_json("accounts.spotify.com", "/api/token", form={
            "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": self.client_id,
        })
        return SpotifyTokens.from_response(response, refresh_token)


def _spotify_json(host, path, *, form=None, token=None, method=None, response_type=dict):
    # Fixed hosts, TLS verification, and no redirect following for OAuth credentials.
    connection = HTTPSConnection(host, timeout=5)
    headers = {"Accept": "application/json"}
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        connection.request(method or ("POST" if form is not None else "GET"), path,
                           urlencode(form) if form is not None else None, headers)
        with connection.getresponse() as response:
            if response_type is None and response.status in (200, 204):
                return None
            if response.status != 200:
                raise SpotifyAuthError(response.status)
            raw = response.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise SpotifyAuthError()
        result = json.loads(raw)
        if not isinstance(result, response_type):
            raise SpotifyAuthError()
        return result
    except (OSError, ValueError, HTTPException) as error:
        raise SpotifyAuthError() from error
    finally:
        connection.close()


class SpotifyAccounts:
    """Keep Spotify's public OAuth state separate from the TV's private claim."""

    def __init__(self, database, oauth):
        self.database = database
        self.oauth = oauth
        if oauth:
            scope = f"{oauth.client_id}/{oauth.origin}"
            with connect(database) as db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute("SELECT value FROM settings WHERE key='spotify_oauth_scope'").fetchone()
                if previous and previous["value"] != scope:
                    self._delete_grants(db)
                db.execute("""INSERT INTO settings (key, value) VALUES ('spotify_oauth_scope', ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE settings.value<>excluded.value""",
                           (scope,))
        self.token_lock = Lock()
        self.cached_home = lru_cache(maxsize=32)(self._home)
        self.cached_liked = lru_cache(maxsize=32)(self._liked)
        self.cached_playlist = lru_cache(maxsize=32)(self._playlist)
        self.cached_podcast = lru_cache(maxsize=32)(self._podcast)
        self.cached_artist = lru_cache(maxsize=32)(self._artist)
        self.cached_release = lru_cache(maxsize=32)(self._release)
        self.cached_artist_songs = lru_cache(maxsize=32)(self._artist_songs)
        self.cached_player_details = lru_cache(maxsize=96)(self._player_details)

    def create(self, browser, full_playback=False):
        now = int(time.time())
        with connect(self.database) as db:
            db.execute("DELETE FROM spotify_pairings WHERE expires <= ?", (now,))
            db.execute("DELETE FROM spotify_grants WHERE expires <= ?", (now,))
            db.execute(
                "INSERT OR IGNORE INTO spotify_pairings(state,browser,verifier,expires,full_playback) VALUES (?,?,?,?,?)",
                (secrets.token_urlsafe(32), browser, secrets.token_urlsafe(48), now + 600, full_playback),
            )

    def for_browser(self, browser):
        with connect(self.database) as db:
            return db.execute(
                "SELECT state,verifier,status,full_playback FROM spotify_pairings WHERE browser=? AND expires>?",
                (browser, int(time.time())),
            ).fetchone()

    def begin(self, state):
        with connect(self.database) as db:
            db.execute("BEGIN IMMEDIATE")
            pair = db.execute(
                "SELECT verifier,full_playback FROM spotify_pairings WHERE state=? AND status='waiting' AND expires>?",
                (state, int(time.time())),
            ).fetchone()
            if pair:
                db.execute("UPDATE spotify_pairings SET status='checking',verifier='' WHERE state=?", (state,))
                return pair
        return None

    def finish(self, state, status, profile="", tokens=None):
        with connect(self.database) as db:
            pair = db.execute(
                """UPDATE spotify_pairings SET status=?
                   WHERE state=? AND status='checking' AND expires>? RETURNING browser,expires,full_playback""",
                (status, state, int(time.time())),
            ).fetchone()
            if pair and tokens:
                db.execute(
                    """INSERT INTO spotify_grants(browser,profile,access_token,refresh_token,token_expires,expires,full_playback)
                       VALUES (?,?,?,?,?,?,?)""",
                    (pair["browser"], profile, tokens.access, tokens.refresh, tokens.expires, pair["expires"], pair["full_playback"]),
                )
            return bool(pair)

    def claim(self, browser):
        now = int(time.time())
        with connect(self.database) as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("SELECT browser FROM spotify_grants WHERE active=1").fetchone()
            if active and active["browser"] == browser:
                return True, None
            claimed = db.execute(
                """UPDATE spotify_grants SET expires=? WHERE browser=? AND expires>?
                   AND EXISTS (SELECT 1 FROM spotify_pairings WHERE browser=? AND status='ready' AND expires>?)""",
                (now + SPOTIFY_SESSION_LIFETIME, browser, now, browser, now),
            ).rowcount
            if not claimed:
                return False, None
            db.execute("DELETE FROM spotify_grants WHERE browser<>?", (browser,))
            db.execute("UPDATE spotify_grants SET active=1 WHERE browser=?", (browser,))
            db.execute("DELETE FROM spotify_pairings")
            db.execute("DELETE FROM settings WHERE key='spotify_relay_grant'")
        self._clear_caches()
        return True, active["browser"] if active else None

    def identity(self):
        with connect(self.database) as db:
            grant = db.execute("SELECT profile,browser FROM spotify_grants WHERE active=1 AND expires>?",
                               (int(time.time()),)).fetchone()
        return (grant["profile"], grant["browser"]) if grant else (None, None)

    def full_playback(self, browser):
        with connect(self.database) as db:
            return bool(db.execute(
                "SELECT 1 FROM spotify_grants WHERE browser=? AND active=1 AND full_playback=1 AND expires>?",
                (browser, int(time.time())),
            ).fetchone())

    def relay_grant(self):
        with connect(self.database) as db:
            grant = db.execute("""SELECT g.browser FROM settings s JOIN spotify_grants g ON g.browser=s.value
                WHERE s.key='spotify_relay_grant' AND g.active=1 AND g.full_playback=1 AND g.expires>?""",
                               (int(time.time()),)).fetchone()
        return grant["browser"] if grant else None

    def remember_relay(self, browser):
        with connect(self.database) as db:
            db.execute("""INSERT INTO settings (key, value)
                SELECT 'spotify_relay_grant', browser FROM spotify_grants
                WHERE browser=? AND active=1 AND full_playback=1 AND expires>?
                ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE settings.value<>excluded.value""",
                       (browser, int(time.time())))

    def playback_token(self, browser):
        if not self.full_playback(browser):
            raise SpotifyAuthError(403)
        return self._access_token(browser)

    def remove(self, browser):
        with connect(self.database) as db:
            db.execute("DELETE FROM spotify_pairings WHERE browser=?", (browser,))
            db.execute("DELETE FROM spotify_grants WHERE browser=? AND active=0", (browser,))

    def disconnect(self):
        with connect(self.database) as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("DELETE FROM spotify_grants WHERE active=1 RETURNING browser").fetchone()
            self._delete_grants(db)
        self._clear_caches()
        return active["browser"] if active else None

    @staticmethod
    def _delete_grants(db):
        db.execute("DELETE FROM spotify_grants")
        db.execute("DELETE FROM spotify_pairings")
        db.execute("DELETE FROM settings WHERE key='spotify_relay_grant'")

    def _clear_caches(self):
        self.cached_home.cache_clear()
        self.cached_liked.cache_clear()
        self.cached_playlist.cache_clear()
        self.cached_podcast.cache_clear()
        self.cached_artist.cache_clear()
        self.cached_release.cache_clear()
        self.cached_artist_songs.cache_clear()
        self.cached_player_details.cache_clear()

    def home(self, browser):
        return self.cached_home(browser, int(time.monotonic() // 90))

    def search(self, browser, query, kind):
        return self._authorized(browser, _search, query, kind)

    def home_snapshot(self):
        return _home_snapshot(Path(self.database).with_name("spotify-home.json"))

    def liked_tracks(self, browser, offset):
        return self.cached_liked(browser, offset, int(time.monotonic() // 90))

    def playlist_tracks(self, browser, identity, offset):
        return self.cached_playlist(browser, identity, offset, int(time.monotonic() // 90))

    def podcast_episodes(self, browser, identity, offset):
        return self.cached_podcast(browser, identity, offset, int(time.monotonic() // 90))

    def artist_catalog(self, browser, identity, offset):
        return self.cached_artist(browser, identity, offset, int(time.monotonic() // 90))

    def release_tracks(self, browser, identity):
        return self.cached_release(browser, identity, int(time.monotonic() // 90))

    def artist_songs(self, browser, identity, offset):
        return self.cached_artist_songs(browser, identity, offset, int(time.monotonic() // 90))

    def player_details(self, browser, kind, identity):
        return self.cached_player_details(browser, kind, identity, int(time.monotonic() // 90))

    def track_saved(self, browser, identity):
        return self._authorized(browser, _track_saved, identity)

    def set_track_saved(self, browser, identity, saved):
        self._authorized(browser, _set_track_saved, identity, saved)
        self.cached_liked.cache_clear()

    def discover_weekly(self, browser):
        return self._authorized(browser, _find_discover_weekly)

    def _access_token(self, browser, rejected=None):
        # Spotify can rotate refresh tokens. Serialize refresh and re-read the grant
        # so a concurrent browse request uses the replacement token.
        with self.token_lock:
            with connect(self.database) as db:
                grant = db.execute("SELECT * FROM spotify_grants WHERE browser=? AND active=1 AND expires>?",
                                   (browser, int(time.time()))).fetchone()
            if not grant:
                raise SpotifyAuthError(401)
            if grant["access_token"] != rejected and grant["token_expires"] > time.time() + 30:
                return grant["access_token"]
            tokens = self.oauth.refresh(grant["refresh_token"])
            with connect(self.database) as db:
                updated = db.execute(
                    """UPDATE spotify_grants SET access_token=?,refresh_token=?,token_expires=?
                       WHERE browser=? AND active=1 AND expires>?""",
                    (tokens.access, tokens.refresh, tokens.expires, browser, int(time.time())),
                ).rowcount
            if not updated:
                raise SpotifyAuthError(401)
            return tokens.access

    def _authorized(self, browser, read, *args):
        token = self._access_token(browser)
        try:
            return read(token, *args)
        except SpotifyAuthError as error:
            if error.status != 401:
                raise
        return read(self._access_token(browser, rejected=token), *args)

    def _home(self, browser, _cache_window):
        return self._authorized(browser, _personal_shelves)

    def _liked(self, browser, offset, _cache_window):
        return self._authorized(browser, _track_page, "/v1/me/tracks", offset)

    def _playlist(self, browser, identity, offset, _cache_window):
        return self._authorized(browser, _playlist_page, identity, offset)

    def _podcast(self, browser, identity, offset, _cache_window):
        return self._authorized(browser, _podcast_page, identity, offset)

    def _artist(self, browser, identity, offset, _cache_window):
        return self._authorized(browser, _artist_page, identity, offset)

    def _release(self, browser, identity, _cache_window):
        return self._authorized(browser, _release_page, identity)

    def _artist_songs(self, browser, identity, offset, _cache_window):
        return self._authorized(browser, _artist_songs_page, identity, offset)

    def _player_details(self, browser, kind, identity, _cache_window):
        if browser and kind == "track":
            try:
                details = self._authorized(browser, _track_details, identity)
            except SpotifyAuthError:
                pass
            else:
                if details["title"]:
                    return details
        url = f"https://open.spotify.com/{kind}/{identity}"
        result = _spotify_json("open.spotify.com", "/oembed?" + urlencode({"url": url}))
        return {"title": _name(result.get("title")), "artists": "",
                "artwork": _artwork_url([{"url": result.get("thumbnail_url")}])}


@dataclass(frozen=True)
class SpotifyTrack:
    number: int
    identity: str
    title: str
    artists: str
    album: str
    added: str
    duration: str
    artwork: str


def _track_page(token, path, offset):
    result = _spotify_json("api.spotify.com", path + "?" + urlencode({
        "limit": TRACK_PAGE_SIZE, "offset": offset,
    }), token=token)
    return _track_rows(result.get("items"), offset), bool(result.get("next"))


def _track_details(token, identity):
    track = _spotify_json("api.spotify.com", f"/v1/tracks/{identity}", token=token)
    album = track.get("album")
    return {"title": _name(track.get("name")), "artists": _artist_names(track.get("artists")),
            "artwork": _artwork_url(album.get("images")) if isinstance(album, dict) else ""}


def _track_saved(token, identity):
    query = urlencode({"uris": f"spotify:track:{identity}"})
    result = _spotify_json("api.spotify.com", "/v1/me/library/contains?" + query, token=token, response_type=list)
    if len(result) != 1 or not isinstance(result[0], bool):
        raise SpotifyAuthError()
    return result[0]


def _set_track_saved(token, identity, saved):
    query = urlencode({"uris": f"spotify:track:{identity}"})
    _spotify_json("api.spotify.com", "/v1/me/library?" + query, token=token,
                  method="PUT" if saved else "DELETE", response_type=None)


def _artist_names(artists):
    if not isinstance(artists, list):
        return ""
    names = (_name(artist.get("name")) for artist in artists if isinstance(artist, dict))
    return ", ".join(filter(None, names))[:150]


def _track_rows(items, offset):
    if not isinstance(items, list):
        raise SpotifyAuthError()
    tracks = []
    for number, wrapper in enumerate(items, offset + 1):
        if not isinstance(wrapper, dict):
            continue
        track = wrapper.get("item") or wrapper.get("track")
        if not isinstance(track, dict) or track.get("type", "track") != "track":
            continue
        identity = track.get("id")
        title = _name(track.get("name"))
        if not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9]{22}", identity) or not title:
            continue
        artists = _artist_names(track.get("artists"))
        album = track.get("album") if isinstance(track.get("album"), dict) else {}
        added = ""
        if isinstance(wrapper.get("added_at"), str):
            try:
                day = date.fromisoformat(wrapper["added_at"][:10])
                added = f"{day:%b} {day.day}, {day.year}"
            except ValueError:
                pass
        milliseconds = track.get("duration_ms")
        duration = ""
        if isinstance(milliseconds, int) and milliseconds >= 0:
            minutes, seconds = divmod(milliseconds // 1000, 60)
            duration = f"{minutes}:{seconds:02d}"
        tracks.append(SpotifyTrack(number, identity, title, artists, _name(album.get("name")),
                                   added, duration, _artwork_url(album.get("images"))))
    return tuple(tracks)


def _name(value):
    return value.strip()[:150] if isinstance(value, str) else ""


def _playlist_page(token, identity, offset):
    path = f"/v1/playlists/{identity}"
    title, artwork = public_playlist_header(identity)
    try:
        info = _spotify_json("api.spotify.com", path + "?" + urlencode({"fields": "name,images"}), token=token)
        title = _name(info.get("name")) or title
        artwork = _artwork_url(info.get("images")) or artwork
    except SpotifyAuthError as error:
        if error.status == 401:
            raise
    try:
        tracks, more = _track_page(token, path + "/items", offset)
    except SpotifyAuthError as error:
        if error.status not in (403, 404):
            raise
        return title, artwork, (), False, False
    return title, artwork, tracks, more, True


def _podcast_page(token, identity, offset):
    path = f"/v1/shows/{identity}"
    show = _spotify_json("api.spotify.com", path + "?fields=name,images", token=token)
    page = _spotify_json("api.spotify.com", path + "/episodes?" + urlencode({
        "limit": PODCAST_PAGE_SIZE, "offset": offset,
    }), token=token)
    items = page.get("items")
    if not isinstance(items, list):
        raise SpotifyAuthError()
    dates = {item["id"]: _name(item.get("release_date")) for item in items
             if isinstance(item, dict) and isinstance(item.get("id"), str)}
    episodes = tuple((name, episode, artwork, dates[episode])
                     for name, episode, artwork in _personal_cards(items))
    total = page.get("total")
    return (_name(show.get("name")), _artwork_url(show.get("images")), episodes, bool(page.get("next")),
            total if type(total) is int and total >= 0 else None)


def _artist_releases(token, identity, offset, limit):
    releases = _spotify_json("api.spotify.com", f"/v1/artists/{identity}/albums?" + urlencode({
        "limit": limit, "offset": offset, "include_groups": "album,single,compilation",
    }), token=token)
    albums = releases.get("items")
    if not isinstance(albums, list):
        raise SpotifyAuthError()
    return _personal_cards(albums), bool(albums and releases.get("next"))


def _artist_page(token, identity, offset):
    profile = _spotify_json("api.spotify.com", f"/v1/artists/{identity}", token=token)
    title = _name(profile.get("name"))
    if not title:
        raise SpotifyAuthError()
    albums, more = _artist_releases(token, identity, offset, RELEASE_PAGE_SIZE)
    tracks = ()
    if not offset:
        # Spotify's artist top-tracks endpoint is unavailable to Development Mode apps.
        artist_filter = title.replace('"', ' ')
        query = urlencode({"q": f'artist:"{artist_filter}"', "type": "track", "limit": 10})
        try:
            results = _spotify_json("api.spotify.com", "/v1/search?" + query, token=token).get("tracks")
        except SpotifyAuthError as error:
            if error.status == 401:
                raise
        else:
            items = results.get("items") if isinstance(results, dict) else None
            if isinstance(items, list):
                matches = (track for track in items if identity in _artist_ids(track))
                tracks = _track_rows([{"item": track} for track in matches], 0)
    return title, _artwork_url(profile.get("images")), tracks, albums, more


def _artist_ids(track):
    artists = track.get("artists") if isinstance(track, dict) else None
    return (artist.get("id") for artist in artists if isinstance(artist, dict)) if isinstance(artists, list) else ()


def _artist_songs_page(token, identity, offset):
    albums, more = _artist_releases(token, identity, offset, 1)
    if not albums:
        return (), more
    _, release, _ = albums[0]
    try:
        _, _, tracks = _release_page(token, release, artist=identity)
    except SpotifyAuthError as error:
        if error.status != 404:
            raise
        tracks = ()
    return tracks, more


def _release_page(token, identity, *, artist=None):
    path = f"/v1/albums/{identity}"
    album = _spotify_json("api.spotify.com", path, token=token)
    title = _name(album.get("name"))
    page = album.get("tracks")
    if not title or not isinstance(page, dict) or not isinstance(page.get("items"), list):
        raise SpotifyAuthError()
    tracks = list(page["items"])
    total = page.get("total")
    while page.get("next") and page["items"] and isinstance(total, int) and len(tracks) < total:
        page = _spotify_json("api.spotify.com", f"{path}/tracks?limit=50&offset={len(tracks)}", token=token)
        if not isinstance(page.get("items"), list):
            raise SpotifyAuthError()
        tracks.extend(page["items"])
    items = [{"item": {**track, "album": album}} for track in tracks
             if isinstance(track, dict) and (artist is None or artist in _artist_ids(track))]
    return title, _artwork_url(album.get("images")), _track_rows(items, 0)

@dataclass(frozen=True)
class SpotifyShelf:
    title: str
    cards: tuple
    notice: str = ""
    reconnect: bool = False


@dataclass(frozen=True)
class SpotifySearchResult:
    kind: str
    title: str
    identity: str
    artwork: str
    subtitle: str = ""


def _search_words(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    return re.findall(r"[^\W_]+", "".join(char for char in value if not unicodedata.combining(char)))


def _search_rank(result, query_words, position):
    title_words = _search_words(result.title)
    if title_words == query_words:
        return 0, 0, position
    if title_words[:len(query_words)] == query_words:
        return 1, 0, position
    title_matches = len(set(query_words).intersection(title_words))
    subtitle_matches = len(set(query_words).intersection(_search_words(result.subtitle)))
    return 2, -title_matches, -subtitle_matches, position


def _search(token, query, kind):
    kinds = tuple((name, title) for name, title in SEARCH_TYPES if not kind or name == kind)
    path = "/v1/search?" + urlencode({"q": query, "type": ",".join(name for name, _ in kinds), "limit": 10})
    result = _spotify_json("api.spotify.com", path, token=token)

    def items(name):
        page = result.get(name + "s")
        entries = page.get("items") if isinstance(page, dict) else None
        return entries[:10] if isinstance(entries, list) else ()

    query_words = _search_words(query)
    ranked = []
    for name, _ in kinds:
        entries = items(name)
        if name == "track":
            matches = [SpotifySearchResult(name, track.title, track.identity, track.artwork, track.artists)
                       for track in _track_rows([{"track": item} for item in entries], 0)]
        else:
            details = {item["id"]: item for item in entries
                       if isinstance(item, dict) and isinstance(item.get("id"), str)}
            matches = [SpotifySearchResult(name, title, identity, artwork,
                        _artist_names(details[identity].get("artists")) or _name(details[identity].get("publisher")))
                       for title, identity, artwork in _personal_cards(entries)]
        ranked.extend((_search_rank(match, query_words, position), match) for position, match in enumerate(matches))
    return tuple(match for _, match in sorted(ranked, key=lambda entry: entry[0]))


def _home_snapshot(path):
    try:
        with path.open(encoding="utf-8") as source:
            snapshot = json.loads(source.read(128 * 1024 + 1))
    except FileNotFoundError:
        return (), ()
    except (OSError, ValueError):
        logging.getLogger(__name__).warning("Could not read the Spotify Home snapshot")
        return (), ()
    if not isinstance(snapshot, dict):
        return (), ()

    def cards(key, kinds, limit):
        items = snapshot.get(key)
        if not isinstance(items, list):
            return ()
        selected = {}
        for item in items[:50]:
            if not isinstance(item, dict):
                continue
            link = item.get("link")
            title = _name(item.get("title"))
            match = re.fullmatch(r"https://open\.spotify\.com/(album|artist|playlist)/([a-zA-Z0-9]{22})",
                                 link) if isinstance(link, str) else None
            if title and match and match[1] in kinds:
                artwork = _artwork_url([{"url": item.get("artwork")}])
                selected.setdefault(link, (match[1], title, match[2], artwork))
        return tuple(selected.values())[:limit]

    picks = cards("quick_picks", ("album", "artist", "playlist"), 7)
    shelves = tuple(
        SpotifyShelf(title, saved)
        for key, title, kinds in (
            ("recent", "Recently played", ("artist", "playlist")),
            ("made_for_you", "Made for you", ("playlist",)),
            ("favourite_mixes", "Your favourite mixes", ("playlist",)),
            ("suggested_stations", "Suggested stations", ("playlist",)),
        )
        if (saved := cards(key, kinds, 20))
    )
    return picks, shelves


def _home_items(token, path, key=None):
    try:
        page = _spotify_json("api.spotify.com", path, token=token)
        if key:
            page = page.get(key)
        items = page.get("items") if isinstance(page, dict) else None
        if isinstance(items, list):
            return items, None
    except SpotifyAuthError as error:
        if error.status == 401:
            raise
        logging.getLogger(__name__).info("Spotify home request %s returned %s", path.split("?", 1)[0], error.status)
        return (), error
    return (), SpotifyAuthError()


def _playlist_context(item):
    context = item.get("context")
    uri = context.get("uri") if isinstance(context, dict) else None
    match = re.fullmatch(r"spotify:playlist:([a-zA-Z0-9]{22})", uri or "") if isinstance(uri, str) else None
    return match[1] if match else None


def _spotify_playlist(item):
    owner = item.get("owner") if isinstance(item, dict) else None
    return isinstance(owner, dict) and owner.get("id") == "spotify"


def _personal_shelves(token):
    history, recent_error = _home_items(token, "/v1/me/player/recently-played?limit=20")
    library, playlist_error = _home_items(token, "/v1/me/playlists?limit=50")
    followed, follow_error = _home_items(token, "/v1/me/following?type=artist&limit=50", "artists")
    playlists = {item["id"]: item for item in library
                 if isinstance(item, dict) and isinstance(item.get("id"), str)}
    playlist_cards = {card[1]: ("playlist", *card) for card in _personal_cards(library)}
    followed_cards = {card[1]: ("artist", *card) for card in _personal_cards(followed)}
    recent, extra_playlists = _recent_cards(token, history, playlist_cards, followed_cards)
    playlists.update(extra_playlists)

    discover = _discover_weekly_card(playlists.values())
    made_for_you, mixes, stations = [], [], []
    for title, identity, artwork in _personal_cards(
            (item for item in playlists.values() if _spotify_playlist(item))):
        card = ("playlist", title, identity, artwork)
        name = title.casefold()
        description = _name(playlists[identity].get("description")).casefold()
        if re.search(r"\b(radio|station)\b", name):
            stations.append(card)
        elif re.search(r"\bmix(?:es)?\b", name) and (
                "made for" in description or re.search(r"\bmix(?:es)?(?: [1-6])?$", name)):
            mixes.append(card)
        elif name in ("discover weekly", "release radar", "on repeat", "repeat rewind", "daylist", "time capsule") or (
                "made for you" in description or "made just for you" in description):
            made_for_you.append(card)

    recent_artists = tuple(card for card in recent if card[0] == "artist")
    if not stations and recent_artists:
        artist = recent_artists[0][1]
        query = urlencode({"q": artist + " Radio", "type": "playlist", "limit": 5})
        results, _ = _home_items(token, "/v1/search?" + query, "playlists")
        stations = [("playlist", *card) for card in _personal_cards(
            (item for item in results if _spotify_playlist(item)))
                    if artist.casefold() in card[0].casefold() and re.search(r"\bradio\b", card[0], re.I)]
    quick_playlists = tuple(card for card in recent if card[0] == "playlist") + tuple(playlist_cards.values())
    picks = tuple(card for group in zip_longest(recent_artists, quick_playlists) for card in group if card)
    follow_permission = follow_error is not None and follow_error.status == 403
    shelves = (
        SpotifyShelf("Recently played", recent, "Play a playlist or artist in Spotify to see it here."),
        SpotifyShelf("Made for you", tuple(made_for_you or mixes),
                     "Save a Spotify recommendation like Discover Weekly or Release Radar to see it here."),
        SpotifyShelf("Your favourite mixes", tuple(mixes)),
        SpotifyShelf("Suggested stations", tuple(stations)),
        SpotifyShelf("Following artists", tuple(followed_cards.values()),
                     "Reconnect to share the artists you follow." if follow_permission else
                     "Spotify couldn’t load followed artists." if follow_error else "Follow artists in Spotify to see them here.",
                     follow_permission),
        SpotifyShelf("Your playlists", tuple(playlist_cards.values())),
    )
    return shelves, discover, picks, bool(recent_error or playlist_error)


def _recent_cards(token, history, playlist_cards, followed_cards):
    recent = {}
    recent_playlists = set()
    extra_playlists = {}
    lookups = 0
    for item in history:
        if not isinstance(item, dict):
            continue
        identity = _playlist_context(item)
        if identity and identity not in recent_playlists:
            recent_playlists.add(identity)
            card = playlist_cards.get(identity)
            if not card:
                public = public_playlist_header(identity)
                if public[1]:
                    card = ("playlist", public[0], identity, public[1])
                elif lookups < 2:
                    lookups += 1
                    try:
                        fields = urlencode({"fields": "id,name,description,owner(id),images(url)"})
                        playlist = _spotify_json("api.spotify.com", f"/v1/playlists/{identity}?{fields}", token=token)
                    except SpotifyAuthError as error:
                        if error.status == 401:
                            raise
                    else:
                        cards = _personal_cards([playlist])
                        if cards and cards[0][1] == identity:
                            extra_playlists[identity] = playlist
                            card = ("playlist", *cards[0])
            if card:
                recent.setdefault(("playlist", identity), card)
        track = item.get("track")
        artists = track.get("artists") if isinstance(track, dict) else None
        if isinstance(artists, list):
            for artist in _personal_cards(artists):
                recent.setdefault(("artist", artist[1]), followed_cards.get(artist[1], ("artist", *artist)))
    artwork = _artist_artwork(token, [card[2] for card in recent.values() if card[0] == "artist" and not card[3]])
    return tuple((*card[:3], artwork[card[2]]) if card[2] in artwork else card
                 for card in recent.values()), extra_playlists


_ARTIST_ARTWORK = {}


def _artist_artwork(token, identities):
    # Recently played tracks name simplified artists, which carry no images.
    # Development Mode apps may only read artists one at a time, so remember them.
    found = {}
    for identity in identities[:20]:
        if identity not in _ARTIST_ARTWORK:
            try:
                profile = _spotify_json("api.spotify.com", f"/v1/artists/{identity}", token=token)
            except SpotifyAuthError as error:
                if error.status == 401:
                    raise
                logging.getLogger(__name__).info("Spotify artist artwork returned %s", error.status)
                break
            if len(_ARTIST_ARTWORK) >= 1000:
                _ARTIST_ARTWORK.clear()
            _ARTIST_ARTWORK[identity] = _artwork_url(profile.get("images"))
        found[identity] = _ARTIST_ARTWORK[identity]
    return found


def _discover_weekly_card(items):
    for item in items:
        if not isinstance(item, dict) or str(item.get("name", "")).strip().casefold() != "discover weekly":
            continue
        owner = item.get("owner")
        if isinstance(owner, dict) and owner.get("id") == "spotify":
            cards = _personal_cards([item])
            if cards:
                return cards[0]
    return None


def _find_discover_weekly(token):
    # Search through the listener's library without following a provider-supplied URL.
    for offset in range(0, 200, 50):
        path = "/v1/me/playlists?" + urlencode({"limit": 50, "offset": offset})
        result = _spotify_json("api.spotify.com", path, token=token)
        items = result.get("items")
        if not isinstance(items, list):
            raise SpotifyAuthError()
        card = _discover_weekly_card(items)
        if card or not items or not result.get("next"):
            return card
    return None


def _personal_cards(items):
    cards = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        identity = item.get("id")
        name = item.get("name")
        if (not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9]{22}", identity)
                or identity in seen or not isinstance(name, str) or not name.strip()):
            continue
        seen.add(identity)
        cards.append((name.strip()[:150], identity, _artwork_url(item.get("images"))))
    return tuple(cards)


def _artwork_url(images):
    if not isinstance(images, list):
        return ""
    for image in images:
        address = image.get("url") if isinstance(image, dict) else None
        if not isinstance(address, str) or len(address) > 2048:
            continue
        try:
            url = urlsplit(address)
        except ValueError:
            continue
        if (url.scheme == "https" and url.hostname and url.username is None
                and url.hostname.endswith((".scdn.co", ".spotifycdn.com"))):
            return address
    return ""


_PUBLIC_SELECTIONS = (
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

BROWSE_SHELVES = tuple(
    (heading, kind, tuple((name, identity, "https://i.scdn.co/image/" + artwork)
                          for name, identity, artwork in items))
    for heading, kind, items in _PUBLIC_SELECTIONS
)

QUICK_PICKS = tuple(
    (kind, *item)
    for _, kind, items in BROWSE_SHELVES
    if kind == "playlist"
    for item in items
)


def public_playlist_header(identity):
    for _, kind, items in BROWSE_SHELVES:
        if kind == "playlist":
            for name, playlist, artwork in items:
                if playlist == identity:
                    return name, artwork
    return "Spotify playlist", ""


def home_quick_picks(signed_in, discover=None, suggestions=()):
    picks = {}
    if signed_in:
        liked = ("collection", "Liked Songs", "liked", "")
        picks[liked[2]] = liked
        if discover:
            picks[discover[1]] = ("playlist", *discover)
    for pick in suggestions:
        if pick[0] == "artist" or (pick[0] == "playlist" and pick[1].casefold() != "discover weekly"):
            picks.setdefault(pick[2], pick)
    for pick in QUICK_PICKS:
        picks.setdefault(pick[2], pick)
    return tuple(picks.values())[:8]
