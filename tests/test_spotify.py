import base64
import hashlib
import json
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from flask import render_template, session
from itsdangerous import URLSafeTimedSerializer

from myflix.app import create_app
from myflix.db import connect
from myflix.spotify import SpotifyAuthError, _personal_shelves
from myflix.spotify_relay import SpotifyRelay, register_widevine


class SpotifyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = str(Path(temporary.name) / "myflix.sqlite3")
        app = create_app({"TESTING": True, "DATABASE": self.database})
        self.client = app.test_client()
        self.client.get("/")

    def test_receiver_registers_packaged_widevine_without_replacing_chromium_hint(self):
        root = Path(self.database).parent
        package = root / "packaged-widevine"
        (package / "_platform_specific").mkdir(parents=True)
        (package / "manifest.json").write_text('{"version":"4.10.2662.3"}')
        profile = root / "browser"
        register_widevine(profile, package)
        hint = profile / "WidevineCdm" / "latest-component-updated-widevine-cdm"
        installed = profile.resolve() / "WidevineCdm" / "4.10.2662.3"
        self.assertEqual(json.loads(hint.read_text()), {"Path": str(installed)})
        self.assertEqual((installed / "_platform_specific").resolve(), (package / "_platform_specific").resolve())
        hint.write_text('{"Path":"existing-chromium-component"}')
        register_widevine(profile, package)
        self.assertEqual(json.loads(hint.read_text()), {"Path": "existing-chromium-component"})

    def test_docker_receiver_waits_for_the_public_ca_before_connecting(self):
        root = Path(self.database).parent
        ca = root / "root.crt"
        with patch("myflix.spotify_relay.shutil.which", return_value="/usr/bin/tool"):
            relay = SpotifyRelay(root, "https://myflix.home.arpa/spotify/player/receiver", str(ca),
                                 None, None, loopback_port=8443)
        self.assertTrue(relay.available)
        stopped = Event()

        def connect_https(address, *, timeout):
            self.assertTrue(ca.is_file())
            self.assertEqual(address, ("127.0.0.1", 8443))
            return nullcontext()

        with patch.object(stopped, "wait", side_effect=lambda _: ca.touch()) as wait, \
                patch("myflix.spotify_relay.socket.create_connection", side_effect=connect_https) as connect:
            self.assertTrue(relay._wait_for_https(stopped))
        wait.assert_called_once()
        connect.assert_called_once()

    def test_spotify_home_suggests_catalog_radio_and_handles_missing_follow_permission(self):
        artist = {"id": "1Xyo4u8uXC1ZmMpatF05PJ", "name": "Example artist"}
        history = {"items": [{"context": {"uri": "spotify:album:4yP0hdKOZPNshxUOjY0cZj"},
                              "track": {"name": "A song", "artists": [artist]}}]}
        radio = {"playlists": {"items": [
            {"id": "37i9dQZF1E000000000003", "name": "Example artist Radio", "owner": {"id": "spotify"}},
            {"id": "37i9dQZF1E000000000004", "name": "Example artist fan Radio", "owner": {"id": "fan"}},
            {"id": "37i9dQZF1E000000000005", "name": "Other artist Radio", "owner": {"id": "spotify"}},
        ]}}
        photo = {"images": [{"url": "https://i.scdn.co/image/artist-photo"}]}
        with patch.dict("myflix.spotify._ARTIST_ARTWORK", clear=True), patch("myflix.spotify._spotify_json", side_effect=[
                history, {"items": []}, SpotifyAuthError(403), photo, radio]) as upstream:
            shelves, _, picks, unavailable = _personal_shelves("test-token")
            self.assertEqual(upstream.call_args_list[3].args[1], f"/v1/artists/{artist['id']}")
            with patch("myflix.spotify._spotify_json", side_effect=[
                    history, {"items": []}, SpotifyAuthError(403), radio]):
                self.assertEqual(_personal_shelves("test-token")[0], shelves)
        self.assertFalse(unavailable)
        by_title = {shelf.title: shelf for shelf in shelves}
        recent = (("artist", artist["name"], artist["id"], "https://i.scdn.co/image/artist-photo"),)
        self.assertEqual(by_title["Recently played"].cards, recent)
        self.assertEqual(picks, recent)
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
        self.assertNotIn(b"Open a Spotify link", response.data)
        self.assertNotIn(b'id="notification-toggle"', response.data)
        self.assertNotIn(b'aria-label="Search library"', response.data)
        self.assertNotIn(b'aria-label="Manage library"', response.data)
        self.assertIn(b'class="spotify-account-link" href="/spotify/account"', response.data)
        header = response.data.split(b'</header>', 1)[0]
        self.assertIn(b'<form class="spotify-search-form" method="get" action="/spotify" role="search">', header)
        self.assertIn(b'id="spotify-search" type="search" name="q"', header)
        self.assertIn(b'title="Search Spotify" data-above-rails', header)
        self.assertIn(b'id="spotify-player-screen" role="dialog" aria-modal="true" aria-label="Spotify playback" data-playback-screen hidden', response.data)
        for label in (b"Quick picks", b"Playlists", b"Albums", b"Songs"):
            self.assertIn(b'data-rail aria-label="' + label + b'"', response.data)
        self.assertIn(b'data-rail aria-label="Quick picks continued"', response.data)
        self.assertIn(b'id="spotify-feature-title"', response.data)
        picks = response.data.split(b'aria-label="Quick picks"', 1)[1].split(b'aria-label="Playlists"', 1)[0]
        self.assertIn(b"data-initial-focus", picks.split(b"</a>", 1)[0])
        self.assertEqual(picks.count(b"data-initial-focus"), 1)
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

    def test_spotify_account_focuses_the_next_useful_action(self):
        app = create_app({"TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": ""})
        for status, focused in (("waiting", b'data-tv-back'), ("", b'data-tv-back'),
                                ("expired", b'New code'), ("failed", b'New code')):
            with self.subTest(status=status), app.test_request_context("/spotify/account"):
                session["csrf"] = "token"
                page = render_template("spotify_account.html", spotify_profile="", notice="",
                                       pair_status=status).encode()
                self.assertEqual(page.count(b"data-initial-focus"), 1)
                marker = page.index(b"data-initial-focus")
                element = page[page.rindex(b"<", 0, marker):page.index(b"</", marker)]
                self.assertIn(focused, element)
                self.assertNotIn(b"widevine", page.lower())

    def test_spotify_qr_signs_in_all_devices_after_the_requesting_browser_claims(self):
        origin = "https://192.168.1.38:8443"
        with patch("myflix.spotify_routes.shutil.which", return_value="/usr/bin/qrencode"):
            app = create_app({
                "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback",
            })
        tv = app.test_client()
        phone = app.test_client()
        self.assertIn(b'id="spotify-pair-qr"', tv.get("/spotify/account").data)
        with tv.session_transaction() as browser:
            csrf = {"X-CSRF-Token": browser["csrf"]}
        with patch("myflix.spotify_routes.subprocess.run") as encode:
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
        self.assertNotIn(b"Example listener", phone.get("/spotify/account", base_url=origin).data)
        claim = tv.post("/spotify/pair/status", headers=csrf)
        self.assertEqual(claim.json["status"], "ready")
        self.assertEqual(tv.post("/spotify/pair/status", headers=csrf).json["status"], "ready")
        self.assertIn(b"Example listener", phone.get("/spotify/account", base_url=origin).data)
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
        with patch.dict("myflix.spotify._ARTIST_ARTWORK", clear=True), patch("myflix.spotify._spotify_json", side_effect=[
                {"access_token": "renewed-token", "expires_in": 3600}, recently_played, playlists, followed,
                {"images": [{"url": "https://i.scdn.co/image/recent-artist"}]}]) as upstream:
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
            self.assertIn(b'https://i.scdn.co/image/recent-artist', picks)
            self.assertNotIn(b"renewed-token", home.data)
            self.assertEqual(tv.get("/spotify?category=playlist").data.count(b"Recently listened song"), 0)
            self.assertIn(b"A personal playlist", phone.get("/spotify").data)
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
            self.assertIn(b"Captured mix", phone.get("/spotify").data)
            snapshot_path.unlink()
        self.assertEqual(upstream.call_count, 5)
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
        player = tv.get("/spotify", query_string={
            "artist": ben_harper, "song_offset": 1, "link": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        })
        self.assertIn(
            f'data-return-url="/spotify?artist={ben_harper}&amp;song_offset=1#spotify-song-11dFghVXANMlKmJXsNCbNl"'.encode(),
            player.data,
        )
        player = tv.get("/spotify", query_string={"artist": ben_harper, "play": 1, "link": artist_link})
        self.assertIn(f'data-start-embed="https://open.spotify.com/embed/artist/{ben_harper}?'.encode(), player.data)
        pending = phone.get("/spotify/account?reconnect=1")
        self.assertIn(b'id="spotify-pair-qr"', pending.data)
        with connect(self.database) as db:
            pending_state = db.execute("SELECT state FROM spotify_pairings").fetchone()["state"]
        self.assertEqual(phone.post("/spotify/sign-out", headers=phone_csrf).status_code, 303)
        self.assertNotIn(b"Example listener", tv.get("/spotify").data)
        self.assertNotIn(b"Example listener", phone.get("/spotify/account", base_url=origin).data)
        self.assertEqual(phone.get(song_feed).status_code, 401)
        self.assertEqual(phone.get(podcast + "/episodes").status_code, 401)
        self.assertEqual(tv.post("/spotify/pair/status", headers=csrf).json["status"], "expired")
        self.assertEqual(phone.get("/spotify/callback", base_url=origin,
                                   query_string={"state": pending_state, "code": "late"}).status_code, 400)
        with connect(self.database) as db:
            self.assertIsNone(db.execute("SELECT browser FROM spotify_grants").fetchone())

    def test_spotify_secure_pairing_grants_browser_playback_token(self):
        origin = "https://192.168.1.38:8443"
        with patch("myflix.spotify_routes.shutil.which", return_value="/usr/bin/qrencode"), \
                patch("myflix.spotify_routes.SpotifyRelay.available", True):
            app = create_app({
                "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback", "SPOTIFY_PI_RELAY": True,
            })
        tv, phone = app.test_client(), app.test_client()
        http_origin = "http://192.168.1.38:8090"
        tv_headers = {"User-Agent": "Mozilla/5.0 (Linux) Hisense"}
        selection = "/spotify?play=1&link=https://open.spotify.com/playlist/" + "P" * 22
        for path in (selection, "/spotify/account?reconnect=1"):
            with self.subTest(path=path):
                upgrade = tv.get(path, base_url=http_origin, headers=tv_headers)
                self.assertEqual(upgrade.status_code, 302)
                self.assertEqual(upgrade.location, origin + path)
        desktop = phone.get(selection, base_url=http_origin)
        self.assertIn(b'href="' + origin.encode() + b'/spotify?link=https://open.spotify.com/playlist/'
                      + b"P" * 22 + b'&amp;play=1">Full playback', desktop.data)
        start = tv.get("/spotify/account?reconnect=1", base_url=origin)
        self.assertIn(b'id="spotify-pair-qr"', start.data)
        ssl_cookie = start.headers["Set-Cookie"]
        self.assertIn("session_https=", ssl_cookie)
        self.assertIn("Secure", ssl_cookie)
        with tv.session_transaction(base_url=origin) as browser:
            csrf = {"X-CSRF-Token": browser["csrf"]}
        self.assertEqual(tv.post("/spotify/player/token", base_url=origin, headers=csrf).status_code, 401)
        with patch("myflix.spotify_routes.subprocess.run") as encode:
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
        self.assertNotIn("myflix_spotify_profile", str(claim.headers))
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
        self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": True}).status_code, 403)
        self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": "yes"}, headers=csrf).status_code, 400)
        self.assertEqual(tv.get("/spotify/track/bad/saved", base_url=origin).status_code, 404)
        with patch("myflix.spotify._spotify_json", side_effect=[[False], None, None]) as upstream:
            self.assertEqual(phone.get(favourite, base_url=origin).json, {"saved": False})
            self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": True}, headers=csrf).json, {"saved": True})
            self.assertEqual(tv.post(favourite, base_url=origin, json={"saved": False}, headers=csrf).json, {"saved": False})
        path, query = upstream.call_args_list[0].args[1].split("?", 1)
        self.assertEqual(path, "/v1/me/library/contains")
        self.assertEqual(parse_qs(query), {"uris": ["spotify:track:0VjIjW4GlUZAMYd2vXMi3b"]})
        self.assertEqual([call.kwargs["method"] for call in upstream.call_args_list[1:]], ["PUT", "DELETE"])
        with patch("myflix.spotify.SpotifyAccounts.home", return_value=((), None, (), False)):
            player = tv.get("/spotify", base_url=origin)
            trace_player = tv.get("/spotify?diagnose=1", base_url=origin)
            relay_player = tv.get("/spotify", base_url=origin, headers=tv_headers)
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
        self.assertEqual(phone.get(control, base_url=origin).status_code, 403)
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
        self.assertEqual(receiver.post(diagnostics, base_url=origin,
                                       headers={**headers, "X-Spotify-Receiver": "x" * 43},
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
        self.assertEqual(phone.get(favourite, base_url=origin).status_code, 401)

    def test_spotify_ignores_legacy_profile_only_cookie(self):
        origin = "https://192.168.1.38:8443"
        with patch("myflix.spotify_routes.shutil.which", return_value="/usr/bin/qrencode"):
            app = create_app({
                "TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                "SPOTIFY_REDIRECT_URI": origin + "/spotify/callback",
            })
        tv = app.test_client()
        legacy = URLSafeTimedSerializer(app.secret_key, salt="spotify-tv/test-client/" + origin)
        tv.set_cookie("myflix_spotify_profile", legacy.dumps("Example listener"), path="/spotify")
        with patch("myflix.spotify._spotify_json") as upstream:
            home = tv.get("/spotify").data
            self.assertIn(b"Sign in", home)
            self.assertNotIn(b"Example listener", home)
            self.assertNotIn(b'data-media-id="discover-weekly"', home)
            self.assertIn(b'id="spotify-pair-qr"', tv.get("/spotify/account?reconnect=1").data)
            upstream.assert_not_called()

    def test_spotify_upgrade_keeps_a_confirmed_premium_grant_for_the_household(self):
        now = int(time.time())
        with connect(self.database) as db:
            db.execute("DROP INDEX spotify_one_active_grant")
            db.execute("ALTER TABLE spotify_grants DROP COLUMN active")
            db.executemany("""INSERT INTO spotify_grants
                (browser,profile,access_token,refresh_token,token_expires,expires,full_playback)
                VALUES (?,?,'access','refresh',?,?,?)""", (
                ("tv", "Premium listener", now + 3600, now + 86000, 1),
                ("desktop", "Desktop listener", now + 3600, now + 90000, 0),
                ("pending", "Unconfirmed listener", now + 3600, now + 600, 1),
            ))
        config = {"TESTING": True, "DATABASE": self.database, "SPOTIFY_CLIENT_ID": "test-client",
                  "SPOTIFY_REDIRECT_URI": "https://192.168.1.38:8443/spotify/callback"}
        client = create_app(config).test_client()
        account = client.get("/spotify/account")
        self.assertIn(b"Premium listener", account.data)
        self.assertNotIn(b"Desktop listener", account.data)
        with client.session_transaction() as browser:
            csrf = {"X-CSRF-Token": browser["csrf"]}
        self.assertEqual(client.post("/spotify/sign-out", headers=csrf).status_code, 303)
        self.assertNotIn(b"listener", create_app(config).test_client().get("/spotify/account").data)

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
