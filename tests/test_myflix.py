import errno
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from itsdangerous import URLSafeTimedSerializer

from deploy.vibravid_publish import main as publish_hook, publish
from myflix.app import create_app
from myflix.catalog import identify, scan
from myflix.db import connect, settings
from myflix.spotify import SpotifyAuthError, _personal_shelves


class MyFlixTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name).resolve()
        self.library = self.base / "library"
        self.library.mkdir()
        self.database = str(self.base / "myflix.sqlite3")
        self.app = create_app({"TESTING": True, "DATABASE": self.database})
        self.client = self.app.test_client()
        self.client.get("/")
        self.csrf = self.token()

    def tearDown(self):
        self.temp.cleanup()

    def token(self):
        with self.client.session_transaction() as session:
            return session["csrf"]

    def test_database_open_failure_reports_the_path_and_service_user(self):
        database = self.base / "not-a-database"
        database.mkdir()
        with self.assertLogs("myflix.app", level="ERROR") as logs:
            with self.assertRaises(sqlite3.OperationalError):
                create_app({"TESTING": True, "DATABASE": str(database)})
        self.assertIn(str(database), logs.output[0])
        self.assertIn(f"UID {os.geteuid()} and GID {os.getegid()}", logs.output[0])

    def test_thumbnail_serves_project_image(self):
        response = self.client.get("/thumbnail")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/png")
        self.assertEqual(response.data, (Path(__file__).resolve().parent.parent / "res" / "myflix-thumbnail.png").read_bytes())
        response.close()

    def test_spotify_home_suggests_catalog_radio_and_handles_missing_follow_permission(self):
        artist = {"id": "1Xyo4u8uXC1ZmMpatF05PJ", "name": "Example artist"}
        history = {"items": [{"context": {"uri": "spotify:album:4yP0hdKOZPNshxUOjY0cZj"},
                              "track": {"name": "A song", "artists": [artist]}}]}
        radio = {"playlists": {"items": [
            {"id": "37i9dQZF1E000000000003", "name": "Example artist Radio", "owner": {"id": "spotify"}},
            {"id": "37i9dQZF1E000000000004", "name": "Example artist fan Radio", "owner": {"id": "fan"}},
            {"id": "37i9dQZF1E000000000005", "name": "Other artist Radio", "owner": {"id": "spotify"}},
        ]}}
        with patch("myflix.spotify._spotify_json", side_effect=[
                history, {"items": []}, SpotifyAuthError(403), radio]) as upstream:
            shelves, _, _, unavailable = _personal_shelves("test-token")
        self.assertFalse(unavailable)
        by_title = {shelf.title: shelf for shelf in shelves}
        self.assertEqual(by_title["Recently played"].cards, (("artist", artist["name"], artist["id"], ""),))
        stations = by_title["Suggested stations"].cards
        self.assertEqual([station[1] for station in stations], ["Example artist Radio"])
        self.assertTrue(by_title["Following artists"].reconnect)
        params = parse_qs(urlsplit(upstream.call_args.args[1]).query)
        self.assertEqual(params["q"], ["Example artist Radio"])

    def test_spotify_home_shows_browse_shelves_and_hides_library_actions(self):
        response = self.client.get("/spotify")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'aria-label="Spotify" aria-current="page"', response.data)
        self.assertIn(b'aria-label="MyFlix home"', response.data)
        self.assertNotIn(b'aria-label="Browse Spotify"', response.data)
        self.assertNotIn(b'id="notification-toggle"', response.data)
        self.assertNotIn(b'aria-label="Search library"', response.data)
        self.assertNotIn(b'aria-label="Manage library"', response.data)
        self.assertIn(b'class="spotify-account-link" href="/spotify/account"', response.data)
        header = response.data.split(b'</header>', 1)[0]
        self.assertIn(b'<form class="spotify-search-form" method="get" action="/spotify" role="search">', header)
        self.assertIn(b'id="spotify-search" type="search" name="q"', header)
        self.assertIn(b'id="spotify-player-screen" role="dialog" aria-modal="true" aria-label="Spotify playback" data-playback-screen hidden', response.data)
        for label in (b"Quick picks", b"Playlists", b"Albums", b"Songs"):
            self.assertIn(b'data-rail aria-label="' + label + b'"', response.data)
        self.assertIn(b'data-rail aria-label="Quick picks continued"', response.data)
        self.assertIn(b'id="spotify-feature-title"', response.data)
        picks = response.data.split(b'aria-label="Quick picks"', 1)[1].split(b'aria-label="Playlists"', 1)[0]
        self.assertEqual(picks.count(b'data-spotify-kind="playlist"'), 7)
        self.assertNotIn(b'data-spotify-kind="track"', picks)
        self.assertNotIn(b'data-spotify-kind="album"', picks)
        self.assertIn(b'data-card data-media-id="4cOdK2wGLETKBW3PvgPWqT"', response.data)
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("frame-src https://open.spotify.com", csp)
        self.assertIn("script-src 'self';", csp)
        self.assertIn("img-src 'self' https://*.scdn.co https://*.spotifycdn.com;", csp)
        home = self.client.get("/")
        self.assertIn(b'href="/spotify"', home.data)
        self.assertNotIn(b'class="spotify-account-link"', home.data)
        self.assertIn(b'id="notification-toggle"', home.data)
        self.assertIn(b'aria-label="Search library"', home.data)
        self.assertNotIn("open.spotify.com", home.headers["Content-Security-Policy"])

        with patch("myflix.spotify._spotify_json") as upstream:
            search = self.client.get("/spotify?q=Example")
        upstream.assert_not_called()
        self.assertIn(b"Sign in to search Spotify.", search.data)
        self.assertNotIn(b'aria-label="Quick picks"', search.data)

    def test_spotify_account_setup_requires_a_registered_https_url(self):
        response = self.client.get("/spotify/account")
        self.assertIn(b"registered HTTPS callback", response.data)
        self.assertEqual(self.client.get("/spotify/callback?code=unused").status_code, 400)
        invalid_origins = ("http://myflix.home.arpa:8443", "https://127.0.0.1:8443",
                           "https://localhost.:8443", "https://[::1]:8443", "https://[::ffff:127.0.0.1]:8443",
                           "https://0.0.0.0:8443")
        for origin in invalid_origins:
            with self.subTest(origin=origin):
                app = create_app({
                    "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                    "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback",
                })
                client = app.test_client()
                response = client.get("/spotify/account")
                self.assertEqual(response.status_code, 200)
                self.assertIn(b"registered HTTPS callback your phone can reach", response.data)
                self.assertEqual(client.get("/spotify/pair/qr").status_code, 404)

    def test_spotify_qr_pairs_the_tv_with_a_separate_phone_session(self):
        origin = "https://192.168.1.38:8443"
        with patch("myflix.app.shutil.which", return_value="/usr/bin/qrencode"):
            app = create_app({
                "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback",
            })
        tv = app.test_client()
        phone = app.test_client()
        self.assertIn(b'id="spotify-pair-qr"', tv.get("/spotify/account").data)
        with tv.session_transaction() as browser:
            csrf = {"X-CSRF-Token": browser["csrf"]}
        with patch("myflix.app.subprocess.run") as encode:
            encode.return_value.stdout = b"test QR image"
            self.assertEqual(tv.get("/spotify/pair/qr").mimetype, "image/png")
        target = urlsplit(encode.call_args.kwargs["input"].decode())
        authorize = parse_qs(target.query)
        self.assertEqual((target.scheme, target.hostname, target.path), ("https", "accounts.spotify.com", "/authorize"))
        self.assertEqual(authorize["redirect_uri"], [origin + "/spotify/callback"])
        self.assertEqual(set(authorize["scope"][0].split()), {
            "user-read-private", "playlist-read-private", "playlist-read-collaborative", "user-read-recently-played",
            "user-library-read", "user-library-modify", "user-follow-read",
        })
        self.assertEqual(authorize["show_dialog"], ["true"])
        self.assertEqual(authorize["code_challenge_method"], ["S256"])
        state = authorize["state"][0]
        self.assertEqual(phone.get("/spotify/pair/qr").status_code, 404)
        self.assertEqual(tv.post("/spotify/pair/status").status_code, 403)
        self.assertEqual(tv.post("/spotify/pair/status", headers=csrf).json["status"], "waiting")

        with patch("myflix.spotify._spotify_json") as upstream:
            response = phone.get("/spotify/callback", base_url=origin.replace("https:", "http:"),
                                 query_string={"state": state, "code": "none"})
            self.assertEqual(response.status_code, 400)
            response = phone.get("/spotify/callback", base_url=origin, query_string={"state": "x" * 43, "code": "none"})
            self.assertEqual(response.status_code, 400)
            upstream.assert_not_called()
        with patch("myflix.spotify._spotify_json", side_effect=[
                {"access_token": "private-token", "refresh_token": "private-refresh", "expires_in": 3600},
                {"display_name": "Example listener"}]) as upstream:
            response = phone.get("/spotify/callback", base_url=origin,
                                 query_string={"code": "my-code", "state": state})
            self.assertEqual(phone.get("/spotify/callback", base_url=origin,
                                       query_string={"code": "my-code", "state": state}).status_code, 400)
            self.assertEqual(upstream.call_count, 2)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertNotIn("myflix_spotify_profile", str(response.headers))
        verifier = upstream.call_args_list[0].kwargs["form"]["code_verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(challenge, authorize["code_challenge"][0])
        self.assertEqual(upstream.call_args_list[1].args, ("api.spotify.com", "/v1/me"))

        phone.get("/spotify")
        with phone.session_transaction() as browser:
            phone_csrf = {"X-CSRF-Token": browser["csrf"]}
        self.assertEqual(phone.post("/spotify/pair/status", headers=phone_csrf).json["status"], "expired")
        claim = tv.post("/spotify/pair/status", headers=csrf)
        self.assertEqual(claim.json["status"], "ready")
        self.assertNotIn("private-token", str(claim.headers))
        self.assertNotIn("private-refresh", str(claim.headers))
        with connect(self.database) as db:
            db.execute("UPDATE spotify_grants SET token_expires=0")
        recently_played = {"items": [{"added_at": "2026-03-10T00:00:00Z",
                                     "context": {"uri": "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"}, "track": {
            "id": "0VjIjW4GlUZAMYd2vXMi3b", "name": "Recently listened song",
            "duration_ms": 203000,
            "album": {"id": "4yP0hdKOZPNshxUOjY0cZj", "name": "Recently played album",
                      "images": [{"url": "https://i.scdn.co/image/recent-cover"}]},
            "artists": [{"id": "1Xyo4u8uXC1ZmMpatF05PJ", "name": "Recently played artist"}],
        }}] * 2}
        playlists = {"items": [
            {"id": "37i9dQZF1DXcBWIGoYBM5M", "name": "A personal playlist",
             "images": [{"url": "https://mosaic.scdn.co/image/private-cover"}]},
            {"id": "37i9dQZF1E000000000001", "name": "Discover Weekly", "owner": {"id": "another-user"}},
            {"id": "37i9dQZF1E000000000002", "name": "Discover Weekly", "owner": {"id": "spotify"},
             "images": [{"url": "https://i.scdn.co/image/weekly-cover"}]},
            {"id": "37i9dQZF1E000000000003", "name": "Daily Mix 1", "owner": {"id": "spotify"}},
            {"id": "37i9dQZF1E000000000004", "name": "Example Radio", "owner": {"id": "spotify"}},
            None,
        ]}
        followed = {"artists": {"items": [{"id": "2VLfBEZfL67RklNmIv4kKu", "name": "A followed artist"}]}}
        with patch("myflix.spotify._spotify_json", side_effect=[
                {"access_token": "renewed-token", "expires_in": 3600}, recently_played, playlists, followed]) as upstream:
            home = tv.get("/spotify")
            self.assertIn(b'aria-label="Spotify account for Example listener"', home.data)
            self.assertIn(b'data-rail aria-label="Recently played"', home.data)
            self.assertIn(b'data-rail aria-label="Your playlists"', home.data)
            self.assertLess(home.data.index(b'data-rail aria-label="Your playlists"'),
                            home.data.index(b'data-rail aria-label="Playlists"'))
            self.assertIn(b'id="spotify-feature-title">Discover Weekly', home.data)
            picks = home.data[home.data.index(b'data-rail aria-label="Quick picks"'):
                              home.data.index(b'data-rail aria-label="Recently played"')]
            self.assertLess(picks.index(b'data-media-id="liked"'), picks.index(b'data-media-id="37i9dQZF1E000000000002"'))
            self.assertNotIn(b'data-media-id="37i9dQZF1E000000000001"', picks)
            self.assertNotIn(b"Recently played album", picks)
            self.assertNotIn(b"Recently listened song", picks)
            self.assertIn(b"Recently played artist", picks)
            self.assertIn(b'href="/spotify?artist=1Xyo4u8uXC1ZmMpatF05PJ"', picks)
            self.assertIn(b"collection=liked", picks)
            for heading, names in (
                (b"Recently played", (b"A personal playlist", b"Recently played artist")),
                (b"Made for you", (b"Discover Weekly",)),
                (b"Your favourite mixes", (b"Daily Mix 1",)),
                (b"Suggested stations", (b"Example Radio",)),
                (b"Following artists", (b"A followed artist",)),
            ):
                cards = home.data.split(b'data-rail aria-label="' + heading + b'"', 1)[1].split(b"</section>", 1)[0]
                for name in names:
                    self.assertIn(name, cards)
                self.assertNotIn(b"Recently listened song", cards)
                if heading in (b"Made for you", b"Your favourite mixes", b"Suggested stations"):
                    self.assertIn(b'data-spotify-embed="https://open.spotify.com/embed/playlist/', cards)
                    self.assertIn(b'play=1&amp;link=https://open.spotify.com/playlist/', cards)
                else:
                    self.assertNotIn(b'data-spotify-embed=', cards)
            player = tv.get("/spotify", query_string={
                "play": 1, "link": "https://open.spotify.com/playlist/37i9dQZF1E000000000002",
            })
            self.assertIn(b'data-start-embed="https://open.spotify.com/embed/playlist/37i9dQZF1E000000000002?', player.data)
            self.assertIn(b'https://mosaic.scdn.co/image/private-cover', home.data)
            self.assertNotIn(b"renewed-token", home.data)
            self.assertEqual(tv.get("/spotify?category=playlist").data.count(b"Recently listened song"), 0)
            self.assertNotIn(b"A personal playlist", phone.get("/spotify").data)
            with patch("myflix.spotify._spotify_json", side_effect=[
                    {"items": []}, {"items": []}, {"artists": {"items": []}}]):
                empty_home = _personal_shelves("test-token")
            with patch("myflix.spotify.SpotifyAccounts.home", return_value=empty_home):
                empty_page = tv.get("/spotify").data
            self.assertNotIn(b"Your favourite mixes", empty_page)
            self.assertNotIn(b"Suggested stations", empty_page)
            snapshot_path = Path(self.database).with_name("spotify-home.json")
            snapshot_path.write_text(json.dumps({
                "quick_picks": [{"title": "Captured album", "link": "https://open.spotify.com/album/" + "A" * 22}],
                "made_for_you": [{"title": "Captured mix", "link": "https://open.spotify.com/playlist/" + "M" * 22}],
                "recent": [
                    {"title": "Captured artist", "link": "https://open.spotify.com/artist/" + "R" * 22},
                    {"title": "Excluded song", "link": "https://open.spotify.com/track/" + "S" * 22},
                ],
            }))
            imported = tv.get("/spotify").data
            for title in (b"Captured album", b"Captured mix", b"Captured artist", b"A followed artist"):
                self.assertIn(title, imported)
            self.assertIn(b'data-spotify-embed="https://open.spotify.com/embed/playlist/' + b"M" * 22, imported)
            self.assertNotIn(b"Excluded song", imported)
            self.assertNotIn(b"Recently played artist", imported)
            self.assertNotIn(b"Captured mix", phone.get("/spotify").data)
            snapshot_path.unlink()
        self.assertEqual(upstream.call_count, 4)
        self.assertEqual(upstream.call_args_list[0].kwargs["form"]["refresh_token"], "private-refresh")
        self.assertEqual(upstream.call_args_list[1].kwargs["token"], "renewed-token")

        query = "Artist & song"
        track = recently_played["items"][0]["track"]
        search_album = {**track["album"], "id": "U" * 22}
        with patch("myflix.spotify._spotify_json", return_value={
                "tracks": {"items": [track]},
                "artists": {"items": [{**track["artists"][0], "name": "Artist & Song Radio"}]},
                "albums": {"items": [{**search_album, "name": "Ártist & Song"}]},
                "playlists": {"items": [None, playlists["items"][0]]},
                "shows": {"items": [{"id": "P" * 22, "name": "Example podcast"}]},
        }) as upstream:
            results = tv.get("/spotify", query_string={"q": "  " + query + "  "})
        upstream.assert_called_once()
        url = urlsplit(upstream.call_args.args[1])
        self.assertEqual(url.path, "/v1/search")
        self.assertEqual(parse_qs(url.query), {"q": [query], "type": ["track,artist,album,playlist,show"], "limit": ["10"]})
        self.assertEqual(upstream.call_args.kwargs["token"], "renewed-token")
        self.assertEqual(results.data.count(b'data-rail data-vertical-rail'), 1)
        self.assertIn(b'data-rail data-vertical-rail aria-labelledby="spotify-search-results"', results.data)
        for label in (b"Song", b"Artist", b"Album", b"Playlist", b"Podcast"):
            self.assertIn(b'class="spotify-result-type">' + label + b'</span>', results.data)
        album_row = results.data.index(b'data-media-id="album:' + search_album["id"].encode() + b'"')
        artist_row = results.data.index(b'data-media-id="artist:1Xyo4u8uXC1ZmMpatF05PJ"')
        track_row = results.data.index(b'data-media-id="track:0VjIjW4GlUZAMYd2vXMi3b"')
        self.assertLess(album_row, artist_row)
        self.assertLess(artist_row, track_row)
        self.assertIn(b"Recently listened song", results.data)
        self.assertIn(b'data-spotify-embed="https://open.spotify.com/embed/track/0VjIjW4GlUZAMYd2vXMi3b?', results.data)
        self.assertIn(b'/spotify?artist=1Xyo4u8uXC1ZmMpatF05PJ&amp;q=Artist+%26+song', results.data)
        self.assertIn(b'data-return-url="/spotify?q=Artist+%26+song"', results.data)
        self.assertIn(b'href="/spotify/podcast/' + b"P" * 22 + b'?q=Artist+%26+song"', results.data)
        self.assertNotIn(b'target="_blank"', results.data)
        self.assertNotIn(b'aria-label="Quick picks"', results.data)
        with patch("myflix.spotify._spotify_json", return_value={"albums": {"items": [search_album]}}) as upstream:
            albums = tv.get("/spotify?q=Example&kind=album")
        self.assertEqual(parse_qs(urlsplit(upstream.call_args.args[1]).query)["type"], ["album"])
        self.assertIn(b'<option value="album" selected>Albums</option>', albums.data)
        self.assertIn(b'class="spotify-result-type">Album</span>', albums.data)
        self.assertNotIn(b'class="spotify-result-type">Song</span>', albums.data)
        self.assertIn(b'data-return-url="/spotify?q=Example&amp;kind=album"', albums.data)
        album_id = search_album["id"]
        album_url = f"/spotify?album={album_id}&q=Example&kind=album"
        self.assertIn(album_url.replace("&", "&amp;").encode(), albums.data)
        self.assertNotIn(b'data-spotify-embed="https://open.spotify.com/embed/album/', albums.data)
        with patch("myflix.spotify._spotify_json", side_effect=[
                {**search_album, "tracks": {"items": [track], "next": "next-page", "total": 2}},
                {"items": [{**track, "id": "T" * 22, "name": "Second album song"}]},
        ]) as upstream:
            album_page = tv.get(album_url)
        self.assertEqual(upstream.call_args.args[1], f"/v1/albums/{album_id}/tracks?limit=50&offset=1")
        self.assertIn(b'data-rail data-vertical-rail aria-label="Recently played album"', album_page.data)
        self.assertIn(b"Second album song", album_page.data)
        self.assertIn(b"Play album", album_page.data)
        self.assertIn(b'/spotify?q=Example&amp;kind=album" data-tv-back>Back to results', album_page.data)
        self.assertIn(b'data-return-url="' + album_url.replace("&", "&amp;").encode() + b'"', album_page.data)
        self.assertIn(b'data-start-embed=""', album_page.data)
        self.assertNotIn(b"Date added", album_page.data)
        with patch("myflix.spotify._spotify_json", return_value={}):
            self.assertIn(b"No Spotify results found.", tv.get("/spotify?q=missing").data)
        with patch("myflix.spotify._spotify_json", side_effect=SpotifyAuthError(429)):
            self.assertIn(b"Spotify search is busy.", tv.get("/spotify?q=Example").data)

        podcast = "/spotify/podcast/1FaCiqGahURjjO42JOMiyd"
        episode = "E" * 22
        payload = {"items": [None, {"id": episode, "name": "A Stories episode", "release_date": "2026-12-09"}],
                   "next": "next-page", "total": 1110}
        with patch("myflix.spotify._spotify_json", side_effect=[{"name": "Stories"}, payload,
                {"name": "Stories"}, {**payload, "next": None}]) as upstream:
            episodes = tv.get(podcast + "?q=Stories&kind=show")
            last_page = tv.get(podcast + "/episodes?q=Stories&kind=show&offset=1100")
        self.assertIn(b"1110 episodes", episodes.data)
        self.assertIn(b'data-rail data-vertical-rail aria-labelledby="spotify-podcast-episodes"', episodes.data)
        self.assertIn(b"A Stories episode", episodes.data)
        embed = b"https://open.spotify.com/embed/episode/" + episode.encode() + b"?utm_source=iframe-api"
        self.assertIn(b'data-spotify-embed="' + embed + b'"', episodes.data)
        self.assertIn(b'data-spotify-page="' + podcast.encode() + b'/episodes?q=Stories&amp;kind=show&amp;offset=25"', episodes.data)
        self.assertNotIn(b"Oldest episodes", episodes.data)
        self.assertNotIn(b"Older episodes", episodes.data)
        self.assertEqual(last_page.status_code, 200)
        self.assertIn(b'id="spotify-episode-' + episode.encode() + b'"', last_page.data)
        self.assertIn(b'data-spotify-embed="' + embed + b'"', last_page.data)
        self.assertNotIn(b'data-next-spotify-page', last_page.data)
        self.assertEqual(phone.get(podcast + "/episodes").status_code, 401)
        self.assertEqual(upstream.call_args.args[1], "/v1/shows/1FaCiqGahURjjO42JOMiyd/episodes?limit=25&offset=1100")
        player = tv.get(podcast, query_string={"q": "Stories", "kind": "show", "offset": 1100, "episode": episode})
        self.assertIn(b'data-start-embed="' + embed + b'"', player.data)
        self.assertIn(b'data-start-card="spotify-episode-' + episode.encode() + b'"', player.data)
        self.assertIn(b'data-return-url="' + podcast.encode() +
                      b'?q=Stories&amp;kind=show&amp;offset=1100#spotify-episode-' + episode.encode() + b'"', player.data)
        self.assertNotIn(b'class="spotify-podcast-player"', player.data)

        with patch("myflix.spotify._spotify_json", side_effect=SpotifyAuthError(403)):
            self.assertIn(b"Allow Liked Songs", tv.get("/spotify?collection=liked").data)
        with patch("myflix.spotify._spotify_json", return_value={**recently_played, "next": "next-page"}) as upstream:
            liked = tv.get("/spotify?collection=liked")
            self.assertIn(b'data-rail data-vertical-rail aria-label="Liked Songs"', liked.data)
            self.assertIn(b"Recently listened song", liked.data)
            self.assertIn(b"Recently played artist", liked.data)
            self.assertIn(b"Recently played album", liked.data)
            self.assertIn(b"Mar 10, 2026", liked.data)
            self.assertIn(b">3:23<", liked.data)
            self.assertIn(b"More songs", liked.data)
            tv.get("/spotify?collection=liked&offset=50")
            self.assertEqual(upstream.call_args.args[1], "/v1/me/tracks?limit=25&offset=50")
        player = tv.get("/spotify", query_string={"collection": "liked", "offset": 50,
                                                 "link": "https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b"})
        self.assertIn(b'data-return-url="/spotify?collection=liked&amp;offset=50"', player.data)
        with patch("myflix.spotify._spotify_json", return_value=recently_played["items"][0]["track"]) as upstream:
            details = tv.get("/spotify/player/track/0VjIjW4GlUZAMYd2vXMi3b")
        self.assertEqual(details.json, {
            "title": "Recently listened song", "artists": "Recently played artist",
            "artwork": "https://i.scdn.co/image/recent-cover",
        })
        self.assertEqual(upstream.call_args.args, ("api.spotify.com", "/v1/tracks/0VjIjW4GlUZAMYd2vXMi3b"))
        with patch("myflix.spotify._spotify_json", side_effect=[
                {"items": playlists["items"][:2], "next": "next-page"}, playlists]):
            weekly = tv.get("/spotify?collection=discover-weekly")
        self.assertEqual(weekly.status_code, 302)
        self.assertEqual(weekly.location, "/spotify?playlist=37i9dQZF1E000000000002")
        playlist_items = {"items": [None, {"item": recently_played["items"][0]["track"]}]}
        with patch("myflix.spotify._spotify_json", side_effect=[{"name": "A personal playlist"}, playlist_items]) as upstream:
            page = tv.get("/spotify?playlist=37i9dQZF1DXcBWIGoYBM5M&offset=25")
        self.assertIn(b'data-rail data-vertical-rail aria-label="A personal playlist"', page.data)
        self.assertIn(b'data-media-id="27:0VjIjW4GlUZAMYd2vXMi3b"', page.data)
        self.assertIn(b"Play playlist", page.data)
        self.assertEqual(upstream.call_args.args[1], "/v1/playlists/37i9dQZF1DXcBWIGoYBM5M/items?limit=25&offset=25")
        with patch("myflix.spotify._spotify_json", side_effect=[{"name": "Discover Weekly"}, SpotifyAuthError(403)]), \
                patch("myflix.spotify.SpotifyAccounts.search", return_value=()):
            page = tv.get(weekly.location + "&q=Weekly&kind=playlist", follow_redirects=True)
        self.assertEqual(len(page.history), 1)
        self.assertNotIn(b"Play playlist", page.data)
        self.assertIn(b'data-start-embed="https://open.spotify.com/embed/playlist/37i9dQZF1E000000000002?', page.data)
        self.assertIn(b'data-return-url="/spotify?q=Weekly&amp;kind=playlist"', page.data)
        ben_harper = "45lorWzrKLxfKlWpV7r9CN"
        artist_link = f"https://open.spotify.com/artist/{ben_harper}"
        old_artist_link = tv.get("/spotify", query_string={"link": artist_link})
        self.assertEqual(old_artist_link.location, f"/spotify?artist={ben_harper}")
        album_id = "4yP0hdKOZPNshxUOjY0cZj"
        album = {"id": album_id, "name": "Wide Open Light",
                 "images": [{"url": "https://i.scdn.co/image/release-cover"}]}
        releases = {"items": [album], "next": "next-page"}
        first_tracks = {"items": [
            {"id": "0VjIjW4GlUZAMYd2vXMi3b", "name": "Other artist",
             "artists": [{"id": "1Xyo4u8uXC1ZmMpatF05PJ", "name": "Other artist"}]},
            {"id": "11dFghVXANMlKmJXsNCbNl", "name": "Artist song",
             "artists": [{"id": ben_harper, "name": "Ben Harper"}]},
        ], "next": "next-page"}
        final_tracks = {"items": [
            {"id": "6habFhsOp2NvshLv26DqMb", "name": "Another artist song",
             "artists": [{"id": ben_harper, "name": "Ben Harper"}]},
        ]}
        with patch("myflix.spotify._spotify_json", side_effect=[
                {"name": "Ben Harper"}, releases, {"tracks": first_tracks}]) as upstream:
            page = tv.get(old_artist_link.location)
        self.assertIn(b'id="spotify-tracklist-title">Ben Harper', page.data)
        self.assertIn(b'data-vertical-rail aria-label="Popular songs"', page.data)
        self.assertIn(b'data-rail aria-label="Discography"', page.data)
        self.assertIn(b">Artist song<", page.data)
        self.assertIn(b'https://i.scdn.co/image/release-cover', page.data)
        self.assertNotIn(b"Other artist", page.data)
        self.assertNotIn(b"Date added", page.data)
        self.assertNotIn(b"Next release", page.data)
        self.assertIn(f'href="/spotify?artist={ben_harper}&amp;offset=10">More releases'.encode(), page.data)
        self.assertIn(f'href="/spotify?artist={ben_harper}&amp;release={album_id}"'.encode(), page.data)
        song_feed = f"/spotify/artist/{ben_harper}/songs"
        self.assertIn(f'data-spotify-page="{song_feed}"'.encode(), page.data)
        self.assertLess(page.data.index(b'aria-label="Discography"'), page.data.index(b'id="spotify-artist-songs"'))
        release_path, release_query = upstream.call_args_list[1].args[1].split("?", 1)
        self.assertEqual(release_path, f"/v1/artists/{ben_harper}/albums")
        self.assertEqual(parse_qs(release_query)["limit"], ["10"])
        self.assertFalse(any(call.args[1].startswith("/v1/albums/") for call in upstream.call_args_list))
        with patch("myflix.spotify._spotify_json", side_effect=[
                {"name": "Ben Harper"}, {"items": [album]}]) as upstream:
            page = tv.get(f"/spotify?artist={ben_harper}&offset=10")
        self.assertIn("offset=10", upstream.call_args.args[1])
        self.assertIn(b">Earlier releases<", page.data)
        self.assertNotIn(b">More releases<", page.data)
        with patch("myflix.spotify._spotify_json", side_effect=[
                {**album, "tracks": {**first_tracks, "total": 3}}, final_tracks]) as upstream:
            page = tv.get(f"/spotify?artist={ben_harper}&release={album_id}&offset=10")
        self.assertIn(b'data-vertical-rail aria-label="Wide Open Light"', page.data)
        self.assertIn(b">Another artist song<", page.data)
        self.assertIn(f'href="/spotify?artist={ben_harper}&amp;offset=10" data-tv-back>Back to artist'.encode(), page.data)
        self.assertEqual(upstream.call_args.args[1], f"/v1/albums/{album_id}/tracks?limit=50&offset=2")
        player = tv.get("/spotify", query_string={
            "artist": ben_harper, "release": album_id, "offset": 10,
            "link": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        })
        self.assertIn(f'data-return-url="/spotify?artist={ben_harper}&amp;release={album_id}&amp;offset=10"'.encode(), player.data)
        with patch("myflix.spotify._spotify_json", side_effect=[
                releases, {**album, "tracks": {**first_tracks, "total": 3}}, final_tracks]) as upstream:
            page = tv.get(song_feed)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'data-next-spotify-page="{song_feed}?song_offset=1"'.encode(), page.data)
        self.assertIn(b'id="spotify-song-11dFghVXANMlKmJXsNCbNl"', page.data)
        self.assertIn(b">Another artist song<", page.data)
        self.assertNotIn(b"Other artist", page.data)
        self.assertIn("limit=1&offset=0", upstream.call_args_list[0].args[1])
        self.assertEqual(phone.get(song_feed).status_code, 401)
        player = tv.get("/spotify", query_string={
            "artist": ben_harper, "song_offset": 1, "link": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        })
        self.assertIn(
            f'data-return-url="/spotify?artist={ben_harper}&amp;song_offset=1#spotify-song-11dFghVXANMlKmJXsNCbNl"'.encode(),
            player.data,
        )
        player = tv.get("/spotify", query_string={"artist": ben_harper, "play": 1, "link": artist_link})
        self.assertIn(f'data-start-embed="https://open.spotify.com/embed/artist/{ben_harper}?'.encode(), player.data)
        self.assertEqual(tv.post("/spotify/sign-out", headers=csrf).status_code, 303)
        self.assertNotIn(b"Example listener", tv.get("/spotify").data)
        self.assertEqual(tv.post("/spotify/pair/status", headers=csrf).json["status"], "expired")
        with connect(self.database) as db:
            self.assertIsNone(db.execute("SELECT browser FROM spotify_grants").fetchone())

    def test_spotify_secure_pairing_grants_browser_playback_token(self):
        origin = "https://192.168.1.38:8443"
        with patch("myflix.app.shutil.which", return_value="/usr/bin/qrencode"), \
                patch("myflix.app.SpotifyRelay.available", True):
            app = create_app({
                "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback", "SPOTIFY_PI_RELAY": True,
            })
        tv, phone = app.test_client(), app.test_client()
        start = tv.get("/spotify/account?reconnect=1", base_url=origin)
        self.assertIn(b'id="spotify-pair-qr"', start.data)
        ssl_cookie = start.headers["Set-Cookie"]
        self.assertIn("session_https=", ssl_cookie)
        self.assertIn("Secure", ssl_cookie)
        with tv.session_transaction(base_url=origin) as browser:
            csrf = {"X-CSRF-Token": browser["csrf"]}
        self.assertEqual(tv.post("/spotify/player/token", base_url=origin, headers=csrf).status_code, 401)
        with patch("myflix.app.subprocess.run") as encode:
            encode.return_value.stdout = b"test QR"
            tv.get("/spotify/pair/qr", base_url=origin)
        authorize = parse_qs(urlsplit(encode.call_args.kwargs["input"].decode()).query)
        self.assertTrue({"streaming", "user-read-email", "user-modify-playback-state"}
                        .issubset(authorize["scope"][0].split()))
        with patch("myflix.spotify._spotify_json", side_effect=[
                {"access_token": "sdk-token", "refresh_token": "server-refresh", "expires_in": 3600,
                 "scope": authorize["scope"][0]}, {"display_name": "Premium listener"}]):
            self.assertEqual(phone.get("/spotify/callback", base_url=origin,
                                       query_string={"code": "my-code", "state": authorize["state"][0]}).status_code, 200)
        claim = tv.post("/spotify/pair/status", base_url=origin, headers=csrf)
        self.assertEqual(claim.json["status"], "ready")
        self.assertIn("myflix_spotify_profile_https=", claim.headers["Set-Cookie"])
        self.assertIn("Secure", claim.headers["Set-Cookie"])
        token = tv.post("/spotify/player/token", base_url=origin, headers=csrf)
        self.assertEqual(token.json, {"access_token": "sdk-token"})
        self.assertEqual(token.headers["Cache-Control"], "no-store")
        self.assertEqual(tv.post("/spotify/player/token", base_url=origin).status_code, 403)
        self.assertEqual(tv.post("/spotify/player/token", headers=csrf).status_code, 403)
        diagnostics = "/spotify/player/diagnostics"
        self.assertEqual(tv.post(diagnostics, base_url=origin, json=["0 select-ready"]).status_code, 403)
        self.assertEqual(tv.post(diagnostics, base_url=origin, headers=csrf, json=["Bearer secret"]).status_code, 400)
        with self.assertLogs("myflix.app", level="INFO") as logs:
            response = tv.post(diagnostics, base_url=origin, headers=csrf,
                               json=["0 select-ready", "2030 poll playing,1500,180000,ready,track"])
        self.assertEqual(response.status_code, 204)
        self.assertIn("2030 poll playing,1500,180000,ready,track", logs.output[0])
        sdk_error = {"sdk_event": "playback_error", "error": {"message": "Playback error",
                     "stack": "Error\n    at player", "cause": {"code": 17}}}
        self.assertEqual(tv.post(diagnostics, base_url=origin, json=sdk_error).status_code, 403)
        with self.assertLogs("myflix.app", level="INFO") as logs:
            response = tv.post(diagnostics, base_url=origin, headers=csrf, json=sdk_error)
        self.assertEqual(response.status_code, 204)
        self.assertIn('Spotify SDK playback_error:', logs.output[0])
        self.assertIn('"stack": "Error\\n    at player"', logs.output[0])
        self.assertIn('"cause": {"code": 17}', logs.output[0])
        favourite = "/spotify/track/0VjIjW4GlUZAMYd2vXMi3b/saved"
        self.assertEqual(phone.get(favourite, base_url=origin).status_code, 401)
        self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": True}).status_code, 403)
        self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": "yes"}, headers=csrf).status_code, 400)
        self.assertEqual(tv.get("/spotify/track/bad/saved", base_url=origin).status_code, 404)
        with patch("myflix.spotify._spotify_json", side_effect=[[False], None, None]) as upstream:
            self.assertEqual(tv.get(favourite, base_url=origin).json, {"saved": False})
            self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": True}, headers=csrf).json, {"saved": True})
            self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": False}, headers=csrf).json, {"saved": False})
        path, query = upstream.call_args_list[0].args[1].split("?", 1)
        self.assertEqual(path, "/v1/me/library/contains")
        self.assertEqual(parse_qs(query), {"uris": ["spotify:track:0VjIjW4GlUZAMYd2vXMi3b"]})
        self.assertEqual([call.kwargs["method"] for call in upstream.call_args_list[1:]], ["PUT", "DELETE"])
        with patch("myflix.spotify.SpotifyAccounts.home", return_value=((), None, (), False)):
            player = tv.get("/spotify", base_url=origin)
            trace_player = tv.get("/spotify?diagnose=1", base_url=origin)
            relay_player = tv.get("/spotify", base_url=origin, headers={"User-Agent": "VIDAA/4.0"})
        self.assertIn(b'data-streaming-token="/spotify/player/token"', player.data)
        self.assertNotIn(b'data-diagnostics-url=', player.data)
        self.assertIn(b'data-diagnostics-url="/spotify/player/diagnostics"', trace_player.data)
        self.assertIn("script-src 'self' https://sdk.scdn.co;", player.headers["Content-Security-Policy"])
        self.assertNotIn(b'data-streaming-token=', relay_player.data)
        self.assertNotIn(b'id="spotify-playback-mode"', relay_player.data)
        self.assertNotIn(b'Open in Spotify', relay_player.data)
        control = relay_player.data.split(b'data-relay-control="', 1)[1].split(b'"', 1)[0].decode()
        audio = relay_player.data.split(b'data-relay-audio="', 1)[1].split(b'"', 1)[0].decode()
        relay = app.extensions["spotify_relay"]
        command = {"action": "play", "value": "spotify:track:0VjIjW4GlUZAMYd2vXMi3b", "epoch": 0}
        play = {**command, "audio": True}
        self.assertEqual(tv.post(control, base_url=origin, json=play).status_code, 403)
        self.assertEqual(phone.get(control, base_url=origin).status_code, 401)
        with patch.object(relay, "_run"):
            self.assertEqual(tv.post(control, base_url=origin, headers=csrf, json=play).status_code, 204)
        receiver = app.test_client()
        ready = app.extensions["startup_ready"] = Event()
        self.assertEqual(tv.get("/health", base_url=origin).status_code, 503)
        self.assertEqual(receiver.get("/spotify/player/receiver", base_url=origin).status_code, 200)
        with receiver.session_transaction(base_url=origin) as browser:
            headers = {"X-CSRF-Token": browser["csrf"]}
        self.assertEqual(receiver.post("/spotify/player/receiver", base_url=origin, headers=headers,
                                       json={}).status_code, 403)
        self.assertEqual(receiver.post("/spotify/player/token", base_url=origin,
                                       headers={**headers, "X-Spotify-Receiver": relay.playback.receiver}).json,
                         {"access_token": "sdk-token"})
        ready.set()
        self.assertEqual(tv.get("/health", base_url=origin).status_code, 200)
        timing = ["10 start-request", "120 start-http-204"]
        self.assertEqual(receiver.post(diagnostics, base_url=origin, headers=headers,
                                       json=timing).status_code, 403)
        headers["X-Spotify-Receiver"] = relay.playback.receiver
        with self.assertLogs("myflix.app", level="INFO") as logs:
            response = receiver.post(diagnostics, base_url=origin, headers=headers, json=timing)
        self.assertEqual(response.status_code, 204)
        self.assertIn("10 start-request | 120 start-http-204", logs.output[0])
        self.assertEqual(receiver.post("/spotify/player/receiver", base_url=origin, headers=headers,
                                       json={"epoch": 0}).json, {"commands": []})
        relay.playback.capture = (relay.playback.ticket, 0)
        self.assertEqual(receiver.post("/spotify/player/receiver", base_url=origin, headers=headers,
                                       json={"epoch": 0}).json,
                         {"commands": [{**command, "generation": relay.playback.generation}]})
        media_client = app.test_client()
        with patch.object(relay, "audio", side_effect=lambda *args: (chunk for chunk in (b"test audio",))):
            response = media_client.get(audio, base_url=origin)
            self.assertEqual(response.data, b"test audio")
            self.assertNotIn("Set-Cookie", response.headers)
            response = media_client.get(audio.replace(".mp3", ".events"), base_url=origin)
            self.assertEqual(response.mimetype, "text/event-stream")
            self.assertEqual(response.data, b": audio\n\ndata: dGVzdCBhdWRpbw==\n\n")
            self.assertNotIn("Set-Cookie", response.headers)
        self.assertEqual(phone.get(audio.replace("0.mp3", "bad.mp3"), base_url=origin).status_code, 404)
        first_receiver = relay.playback.receiver
        self.assertEqual(tv.post(control, base_url=origin, headers=csrf,
                                 json={"action": "close", "epoch": 1}).status_code, 204)
        self.assertIsNone(relay.playback.ticket)
        self.assertEqual(relay.playback.receiver, first_receiver)
        self.assertFalse(relay.playback.stopped.is_set())
        resume = {"action": "resume", "value": 5000, "epoch": 2, "resume_uri": command["value"]}
        self.assertEqual(tv.post(control, base_url=origin, headers=csrf, json=resume).status_code, 204)
        queued = receiver.post("/spotify/player/receiver", base_url=origin, headers=headers,
                               json={"epoch": 0}).json["commands"]
        self.assertEqual(queued[-1], {"action": "play", "value": command["value"], "epoch": 2,
                                     "generation": relay.playback.generation, "position": 5000})
        self.assertEqual(relay.playback.receiver, first_receiver)
        self.assertEqual(app.extensions["spotify_relay_grant"](), relay.playback.grant)
        self.assertEqual(tv.post("/spotify/sign-out", base_url=origin, headers=csrf).status_code, 303)
        self.assertIsNone(relay.receiver_grant(relay.playback.receiver))
        self.assertIsNone(app.extensions["spotify_relay_grant"]())

    def test_widevine_test_can_run_independently_of_spotify(self):
        origin = "https://192.168.1.38:8443"
        app = create_app({"TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": ""})
        tv = app.test_client()
        account = tv.get("/spotify/account", base_url=origin)
        self.assertIn(b'href="/widevine-test"', account.data)
        page = tv.get("/widevine-test", base_url=origin)
        self.assertIn(b'id="widevine-video"', page.data)
        self.assertIn("https://cwip-shaka-proxy.appspot.com", page.headers["Content-Security-Policy"])
        with tv.session_transaction(base_url=origin) as browser:
            csrf = {"X-CSRF-Token": browser["csrf"]}
        self.assertEqual(tv.post("/widevine-test", base_url=origin, json="passed at 20s").status_code, 403)
        with self.assertLogs("myflix.app", level="INFO") as logs:
            response = tv.post("/widevine-test", base_url=origin, json="passed at 20s",
                               headers={**csrf, "User-Agent": "VIDAA/4.0"})
        self.assertEqual(response.status_code, 204)
        self.assertIn("Widevine test (VIDAA): passed at 20s", logs.output[0])
        self.assertEqual(tv.post("/widevine-test", base_url=origin, headers=csrf,
                                 json="unrecognized result").status_code, 400)

    def test_spotify_profile_only_sign_in_offers_a_new_qr_code(self):
        origin = "https://192.168.1.38:8443"
        with patch("myflix.app.shutil.which", return_value="/usr/bin/qrencode"):
            app = create_app({
                "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback",
            })
        tv = app.test_client()
        legacy = URLSafeTimedSerializer(app.secret_key, salt="spotify-tv/test-client/" + origin)
        tv.set_cookie("myflix_spotify_profile", legacy.dumps("Example listener"), path="/spotify")
        with patch("myflix.spotify._spotify_json") as upstream:
            home = tv.get("/spotify").data
            self.assertIn(b"Connect library", home)
            self.assertIn(b'data-media-id="liked"', home)
            self.assertNotIn(b'data-media-id="discover-weekly"', home)
            self.assertIn(b'id="spotify-pair-qr"', tv.get("/spotify/account?reconnect=1").data)
            upstream.assert_not_called()

    def test_spotify_podcast_embeds_player_and_returns_to_search(self):
        identity = "P" * 22
        response = self.client.get(f"/spotify/podcast/{identity}?q=example&kind=show")
        self.assertEqual(response.status_code, 200)
        self.assertIn("frame-src https://open.spotify.com;", response.headers["Content-Security-Policy"])
        self.assertIn(b'src="https://open.spotify.com/embed/show/' + identity.encode() + b'"', response.data)
        self.assertIn(b'href="/spotify?q=example&amp;kind=show" data-tv-back data-initial-focus>Back to results', response.data)
        self.assertIn(b'data-playback-screen hidden', response.data)
        self.assertEqual(self.client.get("/spotify/podcast/not-a-spotify-id").status_code, 404)
        self.assertEqual(self.client.get(f"/spotify/podcast/{identity}?episode=invalid").status_code, 404)
        episode = "E" * 22
        with patch("myflix.spotify._spotify_json", return_value={"title": "Stories episode"}) as upstream:
            details = self.client.get(f"/spotify/player/episode/{episode}")
        self.assertEqual(details.json["title"], "Stories episode")
        self.assertEqual(upstream.call_args.args[0], "open.spotify.com")

    def test_spotify_category_filters_shelves_and_returns_from_player(self):
        response = self.client.get("/spotify?category=album")
        self.assertIn(b'aria-label="Spotify" aria-current="page" data-tv-back', response.data)
        self.assertIn(b'data-rail aria-label="Albums"', response.data)
        self.assertNotIn(b'data-rail aria-label="Playlists"', response.data)
        self.assertNotIn(b'data-rail aria-label="Quick picks"', response.data)
        self.assertNotIn(b'id="spotify-feature-title"', response.data)
        response = self.client.get("/spotify", query_string={
            "category": "album", "link": "https://open.spotify.com/album/2noRn2Aes5aoNVsU6iWThc",
        })
        self.assertIn(b'data-return-url="/spotify?category=album"', response.data)

    def test_spotify_view_accepts_share_links_and_rejects_other_hosts(self):
        identity = "37i9dQZF1DXcBWIGoYBM5M"
        response = self.client.get("/spotify", query_string={
            "link": f"https://open.spotify.com/intl-it/playlist/{identity}?si=example",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, f"/spotify?playlist={identity}")
        listing = self.client.get(response.location)
        self.assertIn(b"Play playlist", listing.data)
        response = self.client.get("/spotify", query_string={
            "playlist": identity, "play": 1, "link": f"https://open.spotify.com/playlist/{identity}",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(f'data-start-embed="https://open.spotify.com/embed/playlist/{identity}?'.encode(), response.data)
        self.assertIn(f'data-return-url="/spotify?playlist={identity}"'.encode(), response.data)
        direct = self.client.get(f"/spotify?play=1&link=https://open.spotify.com/playlist/{identity}")
        self.assertIn(b'data-start-autoplay="1"', direct.data)
        self.assertIn(f'data-start-embed="https://open.spotify.com/embed/playlist/{identity}?'.encode(), direct.data)
        self.assertIn(b'data-return-url="/spotify"', direct.data)
        response = self.client.get("/spotify", query_string={
            "link": f"https://open.spotify.com.example.com/playlist/{identity}",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'id="spotify-error"', response.data)
        self.assertIn(b'id="spotify-player-screen" role="dialog" aria-modal="true" aria-label="Spotify playback" data-playback-screen hidden', response.data)

    def test_spotify_track_player_uses_validated_public_metadata_and_has_seek_control(self):
        track = "0VjIjW4GlUZAMYd2vXMi3b"
        with patch("myflix.spotify._spotify_json") as upstream:
            page = self.client.get("/spotify", query_string={"link": f"https://open.spotify.com/track/{track}"})
            upstream.assert_not_called()
        self.assertIn(f'data-start-details="/spotify/player/track/{track}"'.encode(), page.data)
        self.assertIn(b'id="spotify-progress" type="range"', page.data)
        self.assertIn(b'id="spotify-playback" class="spotify-play-toggle" type="button" aria-label="Play"', page.data)
        self.assertIn(b'<section id="spotify-player-screen" role="dialog" aria-modal="true"', page.data)
        for control in (b"spotify-previous", b"spotify-next", b"spotify-repeat", b"spotify-favourite"):
            self.assertIn(b'id="' + control + b'"', page.data)
        with patch("myflix.spotify._spotify_json", return_value={
            "title": "Blinding Lights", "thumbnail_url": "https://example.com/image.jpg",
        }) as upstream:
            self.assertEqual(self.client.get(f"/spotify/player/track/{track}").json, {
                "title": "Blinding Lights", "artists": "", "artwork": "",
            })
            self.assertEqual(self.client.get(f"/spotify/player/show/{track}").status_code, 404)
            self.assertEqual(self.client.get("/spotify/player/track/invalid").status_code, 404)
            upstream.assert_called_once()
            self.assertEqual(upstream.call_args.args[0], "open.spotify.com")
            query = urlsplit(upstream.call_args.args[1])
            self.assertEqual(query.path, "/oembed")
            self.assertEqual(parse_qs(query.query), {"url": [f"https://open.spotify.com/track/{track}"]})

    def post(self, path, data=None, body=None):
        if body is not None:
            return self.client.post(path, json=body, headers={"X-CSRF-Token": self.token()})
        return self.client.post(path, data={"csrf": self.token(), **(data or {})})

    def configure(self):
        self.assertEqual(self.post("/admin/settings", {"videos_path": str(self.library)}).status_code, 302)

    def video(self, name="Example.mp4", content=b"0123456789"):
        file = self.library / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content)
        os.utime(file, (time.time() - 120, time.time() - 120))
        return file

    def item(self):
        with connect(self.database) as db:
            return dict(db.execute("SELECT * FROM media ORDER BY id LIMIT 1").fetchone())

    def test_library_storage_and_sizes_include_whole_season_when_filtered(self):
        from collections import namedtuple
        usage = namedtuple("usage", "total used free")(350 * 10**9, 227 * 10**9, 123 * 10**9)
        self.configure()
        self.video("Show.S01E01.First.mp4", b"a" * 1000)
        self.video("Show.S01E02.Second.mp4", b"b" * 2000)
        self.video("Film.mp4", b"c" * 4000)
        scan(self.database)
        with patch("myflix.app.shutil.disk_usage", return_value=usage) as disk:
            page = self.client.get("/admin?section=library").data.decode()
            disk.assert_called_once_with(str(self.library))
        self.assertIn("Total space: 350.0 GB · Free 123.0 GB (35.1%)", page)
        self.assertIn('class="catalog-size">4.0 KB', page)
        self.assertIn('class="catalog-size">1.0 KB', page)
        self.assertIn('1 seasons · 3.0 KB', page)
        self.assertIn('2 episodes · 3.0 KB', page)
        self.assertIn('>Delete</button>', page)
        self.assertNotIn('Remove video from disk', page)
        filtered = self.client.get("/admin?section=library&q=First").data.decode()
        self.assertIn('1 seasons · 3.0 KB', filtered)
        self.assertIn('1 episode · 3.0 KB', filtered)
        with patch("myflix.app.shutil.disk_usage", side_effect=FileNotFoundError):
            self.assertIn(b"Storage unavailable", self.client.get("/admin?section=library").data)

    def test_season_removal_validates_scope_preserves_history_and_sidecars(self):
        self.configure()
        first = self.video("Show.S01E01.First.mp4")
        second = self.video("Show.S01E02.Second.mp4")
        other = self.video("Show.S02E01.Other.mp4")
        film = self.video("Film.mp4")
        sidecar = self.library / "poster.jpg"
        sidecar.write_bytes(b"artwork")
        scan(self.database)
        self.post("/admin/season", {"series": "Show", "season": "1", "action": "watched"})
        url = "/admin/season/remove"
        data = {"series": "Show", "season": "1", "confirm": "remove"}
        self.assertEqual(self.client.post(url, data=data).status_code, 403)
        self.assertEqual(self.post(url, {"series": "Show", "season": "1"}).status_code, 400)
        self.assertEqual(self.post(url, {**data, "season": "-1"}).status_code, 400)
        self.assertEqual(self.post(url, {**data, "series": "Unknown"}).status_code, 404)
        self.assertTrue(first.exists())
        self.assertEqual(self.post(url, data).status_code, 302)
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertTrue(other.exists() and film.exists() and sidecar.exists())
        with connect(self.database) as db:
            rows = db.execute("SELECT available,watched FROM media JOIN progress ON media_id=id WHERE season=1").fetchall()
            self.assertEqual([tuple(row) for row in rows], [(0, 1), (0, 1)])
        page = self.client.get("/admin?section=library").data.decode()
        self.assertIn('2 episodes · 0 downloaded', page)
        self.assertNotRegex(page, r'(?<!\d)0 B')
        self.assertIn('>Download</a>', page)

    def test_season_removal_partial_failure_keeps_catalog_consistent(self):
        self.configure()
        first = self.video("Show.S01E01.First.mp4")
        escaped = self.video("Show.S01E02.Second.mp4")
        scan(self.database)
        escaped.unlink()
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"private")
        escaped.symlink_to(outside)
        result = self.post("/admin/season/remove", {"series": "Show", "season": "1", "confirm": "remove"})
        self.assertEqual(result.status_code, 400)
        self.assertFalse(first.exists())
        self.assertEqual(outside.read_bytes(), b"private")
        with connect(self.database) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT episode,available FROM media ORDER BY episode")], [(1, 0), (2, 1)])

    def cleanup_library(self):
        self.configure()
        self.video("Show.S01E01.Watched.mp4", b"e" * 1000)
        self.video("Show.S01E02.Unwatched.mp4", b"u" * 2000)
        self.video("Watched film.mp4", b"m" * 3000)
        self.video("Unwatched film.mp4", b"u" * 4000)
        scan(self.database)
        with connect(self.database) as db:
            db.execute("INSERT INTO progress(media_id,watched) SELECT id,1 FROM media WHERE path IN (?,?)",
                       ("Show.S01E01.Watched.mp4", "Watched film.mp4"))
            db.execute("UPDATE media SET hidden=1 WHERE path='Watched film.mp4'")

    def test_cleanup_preview_totals_and_selected_categories_preserve_history(self):
        self.cleanup_library()
        preview = self.client.get("/admin/cleanup").json
        self.assertEqual(preview["episodes"], {"count": 1, "size": "1.0 KB"})
        self.assertEqual(preview["movies"], {"count": 1, "size": "3.0 KB"})
        page = self.client.get("/admin?section=library&q=Unwatched").data.decode()
        self.assertIn('id="cleanup-open"', page)
        self.assertIn('aria-modal="true"', page)
        self.assertIn('>Cancel</button>', page)
        self.assertIn('>Confirm</button>', page)
        result = self.post("/admin/cleanup", body={"token": preview["token"], "categories": ["episodes"], "confirm": True})
        self.assertEqual(result.json, {"removed": 1})
        self.assertFalse((self.library / "Show.S01E01.Watched.mp4").exists())
        self.assertTrue((self.library / "Watched film.mp4").exists())
        preview = self.client.get("/admin/cleanup").json
        self.assertEqual(preview["episodes"]["count"], 0)
        self.assertEqual(self.post("/admin/cleanup", body={"token": preview["token"], "categories": ["movies"], "confirm": True}).json,
                         {"removed": 1})
        self.assertTrue((self.library / "Show.S01E02.Unwatched.mp4").exists())
        self.assertTrue((self.library / "Unwatched film.mp4").exists())
        with connect(self.database) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM progress WHERE watched=1").fetchone()[0], 2)

    def test_cleanup_rejects_invalid_requests_and_stale_preview(self):
        self.cleanup_library()
        preview = self.client.get("/admin/cleanup").json
        body = {"token": preview["token"], "categories": ["episodes", "movies"], "confirm": True}
        self.assertEqual(self.client.post("/admin/cleanup", json=body).status_code, 403)
        for update in ({"categories": []}, {"categories": ["all"]}, {"categories": ["movies", "movies"]},
                       {"confirm": False}, {"token": None}):
            self.assertEqual(self.post("/admin/cleanup", body={**body, **update}).status_code, 400)
        self.assertEqual(self.post("/admin/cleanup", body={**body, "token": "forged"}).status_code, 409)
        with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=time.time() + 601):
            self.assertEqual(self.post("/admin/cleanup", body=body).status_code, 409)
        with connect(self.database) as db:
            db.execute("UPDATE progress SET watched=0")
        self.assertEqual(self.post("/admin/cleanup", body=body).status_code, 409)
        self.assertEqual(len(list(self.library.glob("*.mp4"))), 4)

    def test_cleanup_rejects_replaced_files_and_root_changes(self):
        self.cleanup_library()
        preview = self.client.get("/admin/cleanup").json
        body = {"token": preview["token"], "categories": ["episodes", "movies"], "confirm": True}
        film = self.library / "Watched film.mp4"
        film.write_bytes(b"replacement")
        self.assertEqual(self.post("/admin/cleanup", body=body).status_code, 409)
        preview = self.client.get("/admin/cleanup").json
        body["token"] = preview["token"]
        other = self.base / "other-library"
        other.mkdir()
        self.post("/admin/settings", {"videos_path": str(other)})
        self.assertEqual(self.post("/admin/cleanup", body=body).status_code, 409)
        self.assertEqual(film.read_bytes(), b"replacement")

    def test_cleanup_excludes_escaped_files_and_reports_partial_failures(self):
        self.cleanup_library()
        episode = self.library / "Show.S01E01.Watched.mp4"
        episode.unlink()
        outside = self.base / "outside.mp4"
        outside.write_bytes(b"private")
        episode.symlink_to(outside)
        preview = self.client.get("/admin/cleanup").json
        self.assertEqual(preview["episodes"]["count"], 0)
        with patch("pathlib.Path.unlink", side_effect=PermissionError):
            result = self.post("/admin/cleanup", body={"token": preview["token"], "categories": ["movies"], "confirm": True})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(outside.read_bytes(), b"private")
        self.assertTrue((self.library / "Watched film.mp4").exists())

    def test_catalog_updates_track_imported_episodes_and_confine_the_current_root(self):
        self.configure()
        self.video("Show.S01E01.Start.mp4")
        scan(self.database)
        media_id = self.item()["id"]
        url = f"/api/catalog/ids?series_id={media_id}"
        self.assertEqual(self.client.get(url).json, {"ids": [media_id]})
        for route in ("/admin?section=library", f"/series/{media_id}"):
            page = self.client.get(route).data
            self.assertIn(b'id="catalog-live"', page)
            self.assertIn(b'catalog.js', page)
        self.video("Show.S01E02.Next.mp4")
        self.video("Other.S01E01.Start.mp4")
        scan(self.database)
        response = self.client.get(url)
        self.assertEqual(len(response.json["ids"]), 2)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(len(self.client.get("/api/catalog/ids").json["ids"]), 3)
        for invalid in ("bad", "9" * 40, "9223372036854775808"):
            self.assertEqual(self.client.get("/api/catalog/ids?series_id=" + invalid).status_code, 400)
        with connect(self.database) as db:
            db.execute("UPDATE media SET hidden=1 WHERE episode=2")
        self.assertEqual(self.client.get(url).json, {"ids": [media_id]})
        other = self.base / "other"
        other.mkdir()
        self.post("/admin/settings", {"videos_path": str(other)})
        self.assertEqual(self.client.get("/api/catalog/ids").json["ids"], [])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_media_advertises_ranges_and_serves_later_bytes(self):
        self.configure()
        self.video()
        self.post("/admin/scan")
        url = f'/media/{self.item()["id"]}'
        with self.client.get(url) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Accept-Ranges"], "bytes")
        with self.client.get(url, headers={"Range": "bytes=7-"}) as response:
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers["Accept-Ranges"], "bytes")
            self.assertEqual(response.headers["Content-Range"], "bytes 7-9/10")
            self.assertEqual(response.data, b"789")

    def test_import_browse_range_resume_and_watch(self):
        self.configure()
        self.video("The.Show.S01E02.Arrival.mp4")
        self.assertEqual(self.post("/admin/scan").status_code, 302)
        item = self.item()
        self.assertEqual((item["series"], item["season"], item["episode"]), ("The Show", 1, 2))
        self.assertIn(b"The Show", self.client.get("/").data)
        self.assertIn(b"Arrival", self.client.get(f'/watch/{item["id"]}').data)
        response = self.client.get(f'/media/{item["id"]}', headers={"Range": "bytes=2-5"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.headers["Content-Range"], "bytes 2-5/10")
        self.assertEqual(response.data, b"2345")
        response.close()
        self.assertEqual(self.client.get(f'/media/{item["id"]}', headers={"Range": "bytes=90-100"}).status_code, 416)
        path = f'/api/progress/{item["id"]}'
        self.assertEqual(self.post(path, body={"position": 40, "duration": 100}).status_code, 200)
        self.assertIn(b'data-position="40.0"', self.client.get(f'/watch/{item["id"]}').data)
        self.assertIn(b"Arrival", self.client.get("/?view=continue").data)
        self.post(path, body={"position": 96, "duration": 100})
        self.assertNotIn(b"Arrival", self.client.get("/?view=continue").data)
        self.post(path, body={"position": 2, "duration": 100})
        self.assertIn(b"Watched", self.client.get("/").data)
        self.post(path, body={"position": 0, "duration": 100, "watched": False})
        self.assertNotIn(b"Watched", self.client.get("/").data)
        # Navigation beacon uses form encoding rather than JSON.
        self.assertEqual(self.post(path, {"position": "30", "duration": "100"}).status_code, 200)

    def test_library_seasons_and_collapsed_episode_watch_action(self):
        self.configure()
        for name in ("Show.S01E01.Start.mp4", "Show.S01E02.Next.mp4", "Show.S02E01.Return.mp4"):
            self.video(name)
        scan(self.database)
        media_id = self.item()["id"]
        url = f"/admin/media/{media_id}/watched"
        page = self.client.get("/admin?section=library").data.decode()
        self.assertEqual(page.count('<details class="catalog-season"'), 2)
        self.assertIn('<span>Season 1</span><span>2 episodes · 20 B · 2 downloaded</span>', page)
        self.assertIn('<span>Season 2</span><span>1 episode · 10 B · 1 downloaded</span>', page)
        summaries = re.findall(r'<details class="catalog-item"[^>]*>\s*<summary>(.*?)</summary>', page, re.S)
        self.assertEqual(len(summaries), 3)
        for summary in summaries:
            self.assertLess(summary.index('data-watch-url='), summary.index('data-watch-state'))
            self.assertIn('Mark as watched</button>', summary)
        for tv_url in ("/", f"/series/{media_id}", f"/watch/{media_id}"):
            self.assertNotIn('Episode options', self.client.get(tv_url).data.decode())
        self.assertEqual(self.post(url, body={"watched": True}).json,
                         {"position": 0, "duration": 0, "watched": 1})
        self.post(f"/api/progress/{media_id}", body={"position": 30, "duration": 100})
        self.assertEqual(self.post(url, body={"watched": True}).json,
                         {"position": 30, "duration": 100, "watched": 1})
        page = self.client.get(f"/series/{media_id}").data.decode()
        self.assertIn('value="100" max="100"', page)
        self.assertNotIn('class="tile-badge"', page)
        self.assertIn('Mark as unwatched</button>', self.client.get("/admin?section=library").data.decode())
        self.assertEqual(self.post(url, body={"watched": False}).json,
                         {"position": 0, "duration": 100, "watched": 0})
        self.assertNotIn('<progress ', self.client.get(f"/series/{media_id}").data.decode())
        for body in ({}, {"watched": 1}, {"watched": "false"}, [], {"watched": None}):
            self.assertEqual(self.post(url, body=body).status_code, 400)
        self.assertEqual(self.client.post(url, json={"watched": True}).status_code, 403)
        # Library management also covers hidden and missing episodes.
        with connect(self.database) as db:
            db.execute("UPDATE media SET hidden=1,available=0 WHERE id=?", (media_id,))
        self.assertEqual(self.post(url, body={"watched": True}).status_code, 200)
        self.assertIn('Mark as unwatched</button>', self.client.get("/admin?section=library").data.decode())
        self.assertEqual(self.post("/admin/media/99999/watched", body={"watched": True}).status_code, 404)
        (self.base / "other-library").mkdir()
        self.assertEqual(self.post("/admin/settings", {"videos_path": str(self.base / "other-library")}).status_code, 302)
        self.assertEqual(self.post(url, body={"watched": True}).status_code, 404)

    def test_edit_and_progress_survive_missing_and_rescan(self):
        self.configure()
        file = self.video()
        scan(self.database)
        item = self.item()
        self.post(f'/api/progress/{item["id"]}', body={"position": 30, "duration": 100})
        self.post(f'/admin/media/{item["id"]}', {"title": "Corrected", "series": "", "hidden": "on"})
        scan(self.database)
        self.assertEqual(self.item()["title"], "Corrected")
        self.assertEqual(self.client.get(f'/media/{item["id"]}').status_code, 404)
        file.unlink()
        scan(self.database)
        self.assertEqual(self.item()["available"], 0)
        self.video()
        scan(self.database)
        self.assertEqual(self.item()["id"], item["id"])
        with connect(self.database) as db:
            self.assertEqual(db.execute("SELECT position FROM progress").fetchone()[0], 30)

    def test_admin_password_free_csrf_validation_and_root_switch(self):
        page = self.client.get("/admin")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"Sign out", page.data)
        self.assertNotIn("ADMIN_PASSWORD", self.app.config)
        self.assertEqual(self.client.post("/admin/scan").status_code, 403)
        self.assertEqual(self.client.post("/admin/scan", data={"csrf": "☃"}).status_code, 403)
        other_client = self.app.test_client()
        self.assertEqual(other_client.get("/admin").status_code, 200)
        self.assertEqual(other_client.post("/admin/scan", data={"csrf": self.token()}).status_code, 403)
        self.configure()
        self.assertEqual(self.post("/admin/settings", {"videos_path": "/does-not-exist"}).status_code, 400)
        # Old external-link settings are ignored and removed on save.
        self.assertEqual(self.post("/admin/settings", {"videos_path": str(self.library), "vibravid_url": "javascript:alert(1)"}).status_code, 302)
        self.assertNotIn(b"VibraVid Web URL", self.client.get("/admin").data)
        self.video()
        scan(self.database)
        media_id = self.item()["id"]
        for body in ({"position": -1, "duration": 100}, {"position": 101, "duration": 100},
                     {"position": True, "duration": 100}, {"position": 0, "duration": 100, "watched": "false"},
                     {"position": float("nan"), "duration": 100}):
            self.assertEqual(self.post(f"/api/progress/{media_id}", body=body).status_code, 400)
        other = self.base / "other"
        other.mkdir()
        self.post("/admin/settings", {"videos_path": str(other)})
        self.assertEqual(self.client.get(f"/media/{media_id}").status_code, 404)

    def test_symlink_escape_fresh_files_and_failed_scan(self):
        self.configure()
        self.video()
        self.video("fresh.mp4").touch()
        self.video("hidden.part")
        outside = self.base / "private.mp4"
        outside.write_bytes(b"secret")
        (self.library / "escape.mp4").symlink_to(outside)
        self.assertEqual(scan(self.database), 1)
        item = self.item()
        (self.library / "Example.mp4").unlink()
        (self.library / "Example.mp4").symlink_to(outside)
        self.assertEqual(self.client.get(f'/media/{item["id"]}').status_code, 404)
        self.library.rename(self.base / "offline")
        self.assertEqual(self.post("/admin/scan").status_code, 400)
        self.assertEqual(self.item()["available"], 1)
        with connect(self.database) as db:
            self.assertIn("unavailable", settings(db)["scan_error"])

    def test_filters_and_next_episode(self):
        self.configure()
        for name in ("Show.S01E01.mp4", "Show.S01E02.mp4", "Film.mp4"):
            self.video(name)
        scan(self.database)
        with connect(self.database) as db:
            first = db.execute("SELECT id FROM media WHERE episode=1").fetchone()[0]
        self.assertIn(b"Next episode", self.client.get(f"/watch/{first}").data)
        self.assertNotIn(b"EPISODES", self.client.get("/?view=movies").data)
        self.assertNotIn(b"Ready to play", self.client.get("/?q=no-match").data)
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.assertEqual(self.client.get("/health").json, {"status": "ok"})

    def test_home_has_continue_not_watched_series_and_film_shelves(self):
        self.configure()
        for name in ("Show.S01E01.mp4", "Show.S01E02.mp4", "Film.mp4"):
            self.video(name)
        scan(self.database)
        with connect(self.database) as db:
            first = db.execute("SELECT id FROM media WHERE episode=1").fetchone()[0]
        self.post(f"/api/progress/{first}", body={"position": 30, "duration": 100})
        home = self.client.get("/").data.decode()
        self.assertEqual(re.findall(r'<section class="tv-shelf" data-shelf>\s*<h2>(.*?)</h2>', home), ["Continue watching", "Not watched", "Series", "Film"])
        self.assertNotIn('aria-label="Browse"', home)
        self.assertNotIn("Recently added", home)
        self.assertEqual(home.count(f'href="/series/{first}" data-card'), 1)
        self.assertIn(f'class="button play" data-initial-focus href="/watch/{first}">▶ &nbsp;Resume', home)
        self.assertIn(f'class="button secondary" href="/series/{first}">ⓘ &nbsp; Episodes', home)
        self.assertIn(f'href="/watch/{first}" data-card', home)
        self.assertIn('aria-label="Season 1"', self.client.get(f"/series/{first}").data.decode())
        search = self.client.get("/?q=Show").data.decode()
        self.assertEqual(re.findall(r'<section class="tv-shelf" data-shelf>\s*<h2>(.*?)</h2>', search), ["Continue watching", "Series"])

    def test_continuing_series_is_excluded_from_not_watched(self):
        self.configure()
        for name in ("Show.S01E01.mp4", "Show.S01E02.mp4", "Other.S01E01.mp4"):
            self.video(name)
        scan(self.database)
        with connect(self.database) as db:
            ids = {row["path"]: row["id"] for row in db.execute("SELECT id,path FROM media")}
        first, second = ids["Show.S01E01.mp4"], ids["Show.S01E02.mp4"]
        other = ids["Other.S01E01.mp4"]
        # The continuing episode differs from the series card's representative.
        self.post(f"/api/progress/{second}", body={"position": 30, "duration": 100})
        for url in ("/", "/?q=Show", "/?view=series"):
            with self.subTest(url=url):
                home = self.client.get(url).data.decode()
                continuing = re.search(r'<h2>Continue watching</h2>(.*?)</section>', home, re.S)
                self.assertIn(f'data-media-id="{second}"', continuing[1])
                unwatched = re.search(r'<h2>Not watched</h2>(.*?)</section>', home, re.S)
                if url == "/?q=Show":
                    self.assertIsNone(unwatched)
                else:
                    self.assertEqual(re.findall(r'data-media-id="(\d+)"', unwatched[1]), [str(other)])

        self.post(f"/api/progress/{second}", body={"position": 100, "duration": 100})
        home = self.client.get("/?q=Show").data.decode()
        self.assertNotIn("<h2>Continue watching</h2>", home)
        unwatched = re.search(r'<h2>Not watched</h2>(.*?)</section>', home, re.S)
        self.assertEqual(re.findall(r'data-media-id="(\d+)"', unwatched[1]), [str(first)])

    def test_all_watched_thumbnails_show_progress_and_continue_keeps_details(self):
        self.configure()
        for name in ("Show.S01E01.Start.mp4", "Show.S01E02.Next.mp4", "Film.mp4", "New.Film.mp4"):
            self.video(name)
        (self.library / "poster.jpg").write_bytes(b"local-jpeg-fixture")
        scan(self.database)
        with connect(self.database) as db:
            episode = db.execute("SELECT id FROM media WHERE episode=1").fetchone()[0]
            film = db.execute("SELECT id FROM media WHERE title='Film'").fetchone()[0]
        self.post(f"/api/progress/{episode}", body={"position": 30, "duration": 100})
        self.post(f"/api/progress/{film}", body={"position": 100, "duration": 100})

        for url in ("/", f"/series/{episode}"):
            home = self.client.get(url).data.decode()
            shelves = re.findall(r'<section class="tv-shelf" data-shelf>\s*<h2>(.*?)</h2>(.*?)</section>', home, re.S)
            self.assertTrue(shelves)
            for label, shelf in shelves:
                with self.subTest(url=url, shelf=label):
                    self.assertIn('<img src="/art/', shelf)
                    self.assertIn('<div class="tile-caption"><strong>', shelf)
                    cards = re.findall(r'<a class="tile\b(.*?)</a>', shelf, re.S)
                    self.assertTrue(cards)
                    for card in cards:
                        media_id = int(re.search(r'data-media-id="(\d+)"', card)[1])
                        if media_id in (episode, film):
                            picture = card.split('<div class="tile-caption">')[0]
                            self.assertIn('<progress ', picture)
                            self.assertIn('value="100" max="100"' if media_id == film
                                          else 'value="30.0" max="100.0"', picture)
                        else:
                            self.assertNotIn('<progress ', card)
                    if label == "Continue watching":
                        self.assertIn('class="tile-badge">Resume', shelf)
                        self.assertIn('<progress ', shelf)
                        self.assertIn('<span>Episode</span>', shelf)
                    else:
                        for decoration in ('class="tile-badge"', 'class="tile-logo"',
                                           'class="tile-play"', '</strong><span>'):
                            self.assertNotIn(decoration, shelf)
        detail = self.client.get(f"/series/{episode}").data.decode()
        self.assertIn('S1:E1 · Start</strong>', detail)
        self.assertIn('S1:E2 · Next</strong>', detail)

        # Marking watched without a known duration still renders a full line.
        self.post(f"/api/progress/{film}", body={"position": 0, "duration": 0, "watched": True})
        home = self.client.get("/?view=movies").data.decode()
        self.assertIn('<progress value="100" max="100"', home)

    def test_not_watched_shelf_tracks_completion_and_available_series(self):
        self.configure()
        for name in ("Show.S01E01.mp4", "Show.S01E02.mp4", "Film.mp4",
                     "Hidden.mp4", "Missing.mp4"):
            self.video(name)
        scan(self.database)
        with connect(self.database) as db:
            first = db.execute("SELECT id FROM media WHERE episode=1").fetchone()[0]
            second = db.execute("SELECT id FROM media WHERE episode=2").fetchone()[0]
            film = db.execute("SELECT id FROM media WHERE title='Film'").fetchone()[0]
            db.execute("UPDATE media SET hidden=1 WHERE title='Hidden'")
            db.execute("UPDATE media SET available=0 WHERE title='Missing'")

        def unwatched_ids(url="/"):
            home = self.client.get(url).data.decode()
            shelf = re.search(r'<h2>Not watched</h2>(.*?)</section>', home, re.S)
            return re.findall(r'data-media-id="(\d+)"', shelf[1]) if shelf else []

        self.assertCountEqual(unwatched_ids(), [str(film), str(first)])
        self.post(f"/api/progress/{first}", body={"position": 96, "duration": 100})
        self.post(f"/api/progress/{film}", body={"position": 30, "duration": 100})
        self.assertCountEqual(unwatched_ids(), [str(film), str(second)])
        self.assertEqual(unwatched_ids("/?q=Show"), [str(second)])
        self.assertEqual(unwatched_ids("/?view=movies"), [str(film)])
        self.assertEqual(unwatched_ids("/?view=series"), [str(second)])
        self.assertEqual(unwatched_ids("/?view=continue"), [])
        for media_id in (film, second):
            self.post(f"/api/progress/{media_id}", body={"position": 100, "duration": 100})
        self.assertNotIn(b"<h2>Not watched</h2>", self.client.get("/").data)
        self.post(f"/api/progress/{film}", body={"position": 0, "duration": 100, "watched": False})
        self.assertEqual(unwatched_ids(), [str(film)])
        other = self.base / "other"
        other.mkdir()
        self.post("/admin/settings", {"videos_path": str(other)})
        self.assertEqual(unwatched_ids(), [])

    def test_continue_watching_shows_last_played_episode_per_series(self):
        self.configure()
        for name in ("Show.S01E01.mp4", "Show.S01E02.mp4", "Other.S01E01.mp4", "Film.mp4", "Another.Film.mp4"):
            self.video(name)
        scan(self.database)
        with connect(self.database) as db:
            ids = {row["path"]: row["id"] for row in db.execute("SELECT id,path FROM media")}
        first, second = ids["Show.S01E01.mp4"], ids["Show.S01E02.mp4"]
        other, film, another = ids["Other.S01E01.mp4"], ids["Film.mp4"], ids["Another.Film.mp4"]
        # Watch the lower-numbered episode last within the same second.
        with patch("myflix.app.datetime") as clock:
            for index, media_id in enumerate((second, other, film, another, first)):
                clock.now.return_value = datetime(2026, 11, 1, 12, 0, 0, index + 1, tzinfo=timezone.utc)
                self.post(f"/api/progress/{media_id}", body={"position": 30, "duration": 100})

        def continuing(url):
            home = self.client.get(url).data.decode()
            shelf = re.search(r'<h2>Continue watching</h2>(.*?)</section>', home, re.S)
            return re.findall(r'data-media-id="(\d+)"', shelf[1]) if shelf else []

        self.assertEqual(continuing("/"), list(map(str, (first, another, film, other))))
        self.assertEqual(continuing("/?view=continue"), list(map(str, (first, another, film, other))))
        self.assertEqual(continuing("/?q=Show"), [str(first)])
        self.assertEqual(continuing("/?view=series"), list(map(str, (first, other))))
        self.assertEqual(continuing("/?view=movies"), list(map(str, (another, film))))
        with connect(self.database) as db:
            self.assertEqual(db.execute("SELECT position FROM progress WHERE media_id=?", (second,)).fetchone()[0], 30)
            db.execute("UPDATE media SET hidden=1 WHERE id=?", (first,))
        self.assertEqual(continuing("/?q=Show"), [str(second)], "hidden episodes stay out of Continue watching")
        with connect(self.database) as db:
            db.execute("UPDATE media SET available=0 WHERE id=?", (second,))
        self.assertEqual(continuing("/?q=Show"), [])

    def test_admin_sections_search_and_action_destinations(self):
        self.configure()
        self.video("Show.S01E01.Start.mp4")
        self.video("Film.mp4")
        scan(self.database)
        downloads = self.client.get("/admin").data
        self.assertIn(b'class="tv-admin"', downloads)
        self.assertIn(b"Current downloads", downloads)
        self.assertNotIn(b'Recent history', downloads)
        self.assertNotIn(b'id="videos-path"', downloads)
        self.assertNotIn(b'class="catalog-item"', downloads)
        self.assertEqual(self.client.get("/admin?section=unknown").data, downloads)
        settings_page = self.client.get("/admin?section=settings").data
        self.assertIn(b'id="videos-path"', settings_page)
        self.assertNotIn(b'downloads.js', settings_page)
        library = self.client.get("/admin?section=library&q=Show").data
        self.assertIn(b"Start", library)
        self.assertNotIn(b'value="Film"', library)
        self.assertIn(b'value="Show"', library)
        self.assertNotIn(b'id="download-search"', library)
        self.assertIn("section=settings", self.post("/admin/settings", {"videos_path": str(self.library)}).location)
        self.assertIn("section=library", self.post("/admin/scan").location)
        item = self.item()
        response = self.post(f'/admin/media/{item["id"]}', {"title": "Updated"})
        self.assertIn("section=library", response.location)

    def test_episode_playback_contract_orders_seasons_and_excludes_hidden_items(self):
        self.configure()
        for name in ("Show.S01E01.Start.mp4", "Show.S01E02.Hidden.mp4", "Show.S02E01.Return.mp4", "Film.mp4"):
            self.video(name)
        scan(self.database)
        with connect(self.database) as db:
            first = db.execute("SELECT id FROM media WHERE season=1 AND episode=1").fetchone()[0]
            hidden = db.execute("SELECT id FROM media WHERE episode=2").fetchone()[0]
            last = db.execute("SELECT id FROM media WHERE season=2").fetchone()[0]
            film = db.execute("SELECT id FROM media WHERE series=''").fetchone()[0]
            db.execute("UPDATE media SET hidden=1 WHERE id=?", (hidden,))
        page = self.client.get(f"/watch/{first}").data
        self.assertIn(b'id="track-settings"', page)
        self.assertIn(b'aria-controls="track-panel"', page)
        self.assertIn(b'id="track-panel"', page)
        self.assertIn(b'aria-labelledby="track-heading" hidden', page)
        self.assertNotIn(b'id="watched"', page)
        self.assertNotIn(b'Mark watched', page)
        self.assertIn(f'data-next-id="{last}"'.encode(), page)
        details = self.client.get(f"/api/playback/{first}").json
        self.assertEqual(details["next"]["id"], last)
        self.assertEqual(details["next"]["season"], 2)
        self.assertEqual(details["next"]["watch_url"], f"/watch/{last}")
        self.assertNotIn("root", details)
        self.assertNotIn("path", details)
        self.assertEqual(details["stream_url"], f"/media/{first}")
        self.assertIsNone(self.client.get(f"/api/playback/{last}").json["next"])
        self.assertIsNone(self.client.get(f"/api/playback/{film}").json["next"])
        self.assertEqual(self.client.get(f"/api/playback/{hidden}").status_code, 404)
        self.post(f"/api/progress/{last}", body={"position": 50, "duration": 100})
        self.assertEqual(self.client.get(f"/api/playback/{last}").json["position"], 50)
        self.post(f"/api/progress/{last}", body={"position": 100, "duration": 100})
        self.assertEqual(self.client.get(f"/api/playback/{last}").json["position"], 0)

    def test_episode_inference(self):
        self.assertEqual(identify(Path("Show/Season 2/S02E03.mp4")), ("Episode 3", "Show", 2, 3))
        self.assertEqual(identify(Path("Show.2x03.Title.mp4")), ("Title", "Show", 2, 3))

    def test_tv_series_shelves_artwork_and_hidden_access(self):
        self.configure()
        self.video("Show/Season 1/Show.S01E01.Start.mp4")
        self.video("Show/Season 1/Show.S01E02.Next.mp4")
        poster = self.library / "Show" / "poster.jpg"
        poster.write_bytes(b"local-jpeg-fixture")
        scan(self.database)
        with connect(self.database) as db:
            item = dict(db.execute("SELECT * FROM media WHERE episode=1").fetchone())
        home = self.client.get("/").data
        self.assertIn(b'data-rail', home)
        self.assertNotIn(b'<footer>', home)
        self.assertIn(f'/series/{item["id"]}'.encode(), home)
        detail = self.client.get(f'/series/{item["id"]}').data
        self.assertIn(b"Season 1", detail)
        self.assertIn(b"Start", detail)
        self.assertIn(b"Next", detail)
        response = self.client.get(f'/art/{item["id"]}/poster')
        self.assertEqual(response.data, b"local-jpeg-fixture")
        response.close()
        poster.unlink()
        outside = self.base / "secret.jpg"
        outside.write_bytes(b"private")
        poster.symlink_to(outside)
        self.assertEqual(self.client.get(f'/art/{item["id"]}/poster').status_code, 404)
        self.post(f'/admin/media/{item["id"]}', {"title": "Start", "series": "Show", "season": "1", "episode": "1", "hidden": "on"})
        self.assertEqual(self.client.get(f'/series/{item["id"]}').status_code, 404)
        self.assertEqual(self.client.get(f'/art/{item["id"]}/poster').status_code, 404)

    def test_completion_hook_is_atomic_confined_and_non_destructive(self):
        downloads = self.base / "downloads"
        downloads.mkdir()
        source = downloads / "Show" / "Show.S01E01.mp4"
        source.parent.mkdir()
        source.write_bytes(b"completed")
        target = publish(source, downloads, self.library)
        self.assertEqual(target.read_bytes(), b"completed")

        self.assertTrue(source.exists())
        self.assertFalse(os.path.samefile(source, target))
        source.write_bytes(b"staging changed")
        self.assertEqual(target.read_bytes(), b"completed")
        with self.assertRaises(FileExistsError):
            publish(source, downloads, self.library)
        source2 = downloads / "Movie.mp4"
        source2.write_bytes(b"second")
        self.assertEqual(publish(source2, downloads, self.library).read_bytes(), b"second")
        with self.assertRaises(ValueError):
            publish(target, downloads, self.library)
        with self.assertRaises(ValueError):
            publish(source, downloads, downloads)
        source.unlink()
        source.write_bytes(b"replacement")
        with self.assertRaises(FileExistsError):
            publish(source, downloads, self.library)
        self.assertEqual(target.read_bytes(), b"completed")

    def test_hook_rejects_symlinked_destination_before_creating_directories(self):
        downloads = self.base / "downloads"
        source = downloads / "Show" / "Season 1" / "episode.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"complete")
        outside = self.base / "outside"
        outside.mkdir()
        (self.library / "Show").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            publish(source, downloads, self.library)
        self.assertFalse((outside / "Season 1").exists())

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "Native no-replace rename")
    def test_completion_hook_without_hard_links_never_overwrites(self):
        downloads = self.base / "downloads"
        downloads.mkdir()
        source = downloads / "episode.mp4"
        source.write_bytes(b"complete")
        for code in (errno.EPERM, errno.EOPNOTSUPP):
            with self.subTest(errno=code):
                target = self.library / source.name
                with patch("deploy.vibravid_publish.os.link", side_effect=AssertionError("Must not create hard links")) as link:
                    self.assertEqual(publish(source, downloads, self.library), target)
                    self.assertEqual(target.read_bytes(), b"complete")
                    self.assertEqual(source.read_bytes(), b"complete")
                    with self.assertRaises(FileExistsError):
                        publish(source, downloads, self.library)
                    link.assert_not_called()
                self.assertEqual(target.read_bytes(), b"complete")
                self.assertEqual(list(self.library.glob(".myflix-*")), [])
                target.unlink()

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "Native no-replace rename")
    def test_completion_hook_rename_race_preserves_existing_video(self):
        from deploy.vibravid_publish import _rename_no_replace
        downloads = self.base / "downloads"
        downloads.mkdir()
        source = downloads / "episode.mp4"
        source.write_bytes(b"new")
        target = self.library / source.name

        def competing_publish(temporary, destination):
            self.assertEqual(Path(temporary).read_bytes(), b"new")
            target.write_bytes(b"existing")
            _rename_no_replace(temporary, destination)

        with patch("deploy.vibravid_publish._rename_no_replace", side_effect=competing_publish):
            with self.assertRaises(FileExistsError):
                publish(source, downloads, self.library)
        self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(source.read_bytes(), b"new")
        self.assertEqual(list(self.library.glob(".myflix-*")), [])

    def test_hook_publishes_local_artwork_after_success_only(self):
        downloads = self.base / "downloads"
        source = downloads / "Show" / "Season 1" / "Show.S01E01.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"video")
        (downloads / "Show" / "poster.jpg").write_bytes(b"show-poster")
        (source.parent / "Show.S01E01-thumb.jpg").write_bytes(b"episode-art")
        args = ["hook", "--downloads", str(downloads), "--library", str(self.library)]
        with patch("sys.argv", args), patch.dict(os.environ, {"SC_DOWNLOAD_SUCCESS": "0", "SC_DOWNLOAD_PATH": str(source)}):
            publish_hook()
        self.assertFalse((self.library / "Show").exists())
        with patch("sys.argv", args), patch.dict(os.environ, {"SC_DOWNLOAD_SUCCESS": "1", "SC_DOWNLOAD_PATH": str(source)}), patch("builtins.print"):
            publish_hook()
        self.assertEqual((self.library / "Show" / "poster.jpg").read_bytes(), b"show-poster")
        self.assertEqual((self.library / "Show" / "Season 1" / "Show.S01E01-thumb.jpg").read_bytes(), b"episode-art")


if __name__ == "__main__":
    unittest.main()
