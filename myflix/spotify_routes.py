"""Spotify's HTTP routes and browser-facing security policy."""

import base64
import hmac
import json
import re
import secrets
import shutil
import ssl
import subprocess
from contextlib import closing
from pathlib import Path

from flask import Response, abort, jsonify, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .spotify import (
    BROWSE_SHELVES, PODCAST_PAGE_SIZE, RELEASE_PAGE_SIZE, SEARCH_TYPES, SPOTIFY_SESSION_LIFETIME, TRACK_PAGE_SIZE,
    SpotifyAccounts, SpotifyAuthError,
    SpotifyOAuth, SpotifyShelf, home_quick_picks, public_playlist_header,
)
from .spotify_relay import RelayBusy, SpotifyRelay


def register_spotify_routes(app):
    database = app.config["DATABASE"]
    try:
        spotify_oauth = SpotifyOAuth.configure(app.config["SPOTIFY_CLIENT_ID"], app.config["SPOTIFY_REDIRECT_URI"])
    except ValueError:
        app.logger.warning("Invalid SPOTIFY_REDIRECT_URI. Use a registered HTTPS callback reachable from the phone.")
        spotify_oauth = None
    spotify_pairs = SpotifyAccounts(database, spotify_oauth)
    relay = None
    if spotify_oauth and app.config["SPOTIFY_PI_RELAY"]:
        candidate = SpotifyRelay(Path(database).parent, spotify_oauth.origin + "/spotify/player/receiver",
                                 app.config["SPOTIFY_LAN_CA_FILE"], app.logger, spotify_pairs.full_playback,
                                 loopback_port=app.config["SPOTIFY_RELAY_LOOPBACK_PORT"])
        if candidate.available:
            relay = app.extensions["spotify_relay"] = candidate
            app.extensions["spotify_relay_grant"] = spotify_pairs.relay_grant
        else:
            app.logger.warning("Spotify Pi relay needs Chromium, PulseAudio, LAME, certutil and the LAN CA")
    spotify_qrencode = shutil.which("qrencode")
    if spotify_oauth:
        spotify_scope = spotify_oauth.client_id + "/" + spotify_oauth.origin
        spotify_profile_signer = URLSafeTimedSerializer(app.secret_key, salt="spotify-tv/" + spotify_scope)

    def spotify_profile_cookie():
        return "myflix_spotify_profile_https" if request.is_secure else "myflix_spotify_profile"

    def spotify_identity():
        cookie = request.cookies.get(spotify_profile_cookie())
        if spotify_oauth and cookie:
            try:
                profile = spotify_profile_signer.loads(cookie, max_age=SPOTIFY_SESSION_LIFETIME)
                if isinstance(profile, str):
                    return profile, None
                if isinstance(profile, dict) and isinstance(profile.get("grant"), str):
                    grant = profile["grant"]
                    name = spotify_pairs.profile_name(grant)
                    if name:
                        return name, grant
            except BadSignature:
                pass
        return None, None

    def spotify_playback_origin():
        return bool(spotify_oauth and request.is_secure and request.host_url.rstrip("/") == spotify_oauth.origin)

    def tv_uses_relay():
        return relay is not None and re.search(r"VIDAA|Hisense|HiSmartTV", request.user_agent.string, re.I) is not None

    def tv_playback_redirect():
        if tv_uses_relay() and not spotify_playback_origin():
            path = request.full_path if request.query_string else request.path
            return redirect(spotify_oauth.origin + path)
        return None

    def relay_secret():
        secret = request.headers.get("X-Spotify-Receiver", "")
        return secret if re.fullmatch(r"[a-zA-Z0-9_-]{43}", secret) else ""

    def relay_browser():
        return hmac.digest(app.secret_key.encode(), session["csrf"].encode(), "sha256").hex()

    def relay_owner(ticket):
        if not relay or not spotify_playback_origin():
            abort(404)
        _, grant = spotify_identity()
        if not grant or not spotify_pairs.full_playback(grant):
            abort(401)
        try:
            owner = relay_ticket_signer.loads(ticket, max_age=4 * 60 * 60)
        except BadSignature:
            abort(403)
        if not isinstance(owner, dict) or owner.get("browser") != relay_browser():
            abort(403)
        return grant

    if relay:
        relay_ticket_signer = URLSafeTimedSerializer(app.secret_key, salt="spotify-relay")

    @app.get("/spotify/player/receiver")
    def spotify_relay_receiver():
        if not relay or not spotify_playback_origin():
            abort(404)
        return render_template("spotify_receiver.html")

    @app.post("/spotify/player/receiver")
    def spotify_relay_exchange():
        if not relay or not spotify_playback_origin():
            abort(404)
        updates = request.get_json(silent=True)
        if not isinstance(updates, dict) or set(updates) - {
                "state", "message", "halted", "recovering", "epoch", "fatal", "ready", "generation"}:
            abort(400)
        commands = relay.exchange(relay_secret(), updates)
        if commands is None:
            abort(403)
        return jsonify(commands=commands)

    @app.route("/spotify/player/relay/<ticket>", methods=("GET", "POST"))
    def spotify_relay_control(ticket):
        grant = relay_owner(ticket)
        if request.method == "GET":
            return jsonify(relay.status(grant, ticket))
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or type(body.get("epoch")) is not int or not 0 <= body["epoch"] <= 2**31 - 1:
            abort(400)
        action, value = body.get("action"), body.get("value")
        audio_required = body.get("audio", False)
        resume_uri = body.get("resume_uri")
        valid = (action in ("prepare", "pause", "close") and value is None or
                 action == "resume" and (value is None or type(value) is int and 0 <= value <= 24 * 60 * 60 * 1000) or
                 action == "play" and isinstance(value, str) and
                 re.fullmatch(r"spotify:(?:track|album|playlist|artist):[a-zA-Z0-9]{22}", value) or
                 action == "seek" and type(value) is int and 0 <= value <= 24 * 60 * 60 * 1000 or
                 action == "skip" and type(value) is int and value in (-1, 1) or
                 action == "repeat" and type(value) is bool)
        if not valid or type(audio_required) is not bool or audio_required and action not in ("play", "resume", "seek", "skip"):
            abort(400)
        if resume_uri is not None and (action != "resume" or not isinstance(resume_uri, str) or not re.fullmatch(
                r"spotify:(?:track|album|playlist|artist):[a-zA-Z0-9]{22}", resume_uri)):
            abort(400)
        try:
            relay.control(grant, ticket, action, value, body["epoch"], audio_required, resume_uri)
        except RelayBusy:
            abort(409)
        if action in ("prepare", "play"):
            spotify_pairs.remember_relay(grant)
        return "", 204

    @app.get("/spotify/player/relay-audio/<ticket>/<int:epoch>.<any(mp3,events):audio_format>")
    def spotify_relay_audio(ticket, epoch, audio_format):
        if not relay or not spotify_playback_origin():
            abort(404)
        # The TV's native media request can omit the browser's session cookie.
        # Only the unguessable ticket of an active, authenticated relay can yield audio.
        try:
            relay_ticket_signer.loads(ticket, max_age=4 * 60 * 60)
        except BadSignature:
            abort(404)
        if audio_format == "mp3":
            return Response(relay.audio(ticket, epoch), mimetype="audio/mpeg")

        def audio_events():
            yield b": audio\n\n"
            with closing(relay.audio(ticket, epoch)) as audio:
                for chunk in audio:
                    yield b"data: " + base64.b64encode(chunk) + b"\n\n"

        return Response(audio_events(), mimetype="text/event-stream")

    @app.get("/widevine-test")
    def widevine_test():
        return render_template("widevine_test.html")

    @app.post("/widevine-test")
    def widevine_test_result():
        if not request.is_secure or not request.content_length or request.content_length > 512:
            abort(400)
        result = request.get_json(silent=True)
        if not isinstance(result, str) or not re.fullmatch(
            r"(?:passed|no-eme|shaka-unavailable|unsupported-browser|wrong-key-system|timeout|"
            r"(?:shaka|media)-error(?: [0-9]{1,4})?(?: http [0-9]{3})?) at [0-9]{1,3}s", result
        ):
            abort(400)
        browser = "VIDAA" if "vidaa" in request.user_agent.string.lower() else "browser"
        app.logger.info("Widevine test (%s): %s", browser, result)
        return "", 204

    @app.post("/spotify/player/token")
    def spotify_playback_token():
        if not spotify_playback_origin():
            abort(403)
        _, grant = spotify_identity()
        if not grant and relay and request.headers.get("X-Spotify-Receiver"):
            grant = relay.receiver_grant(relay_secret())
        if not grant:
            abort(401)
        try:
            return jsonify(access_token=spotify_pairs.playback_token(grant))
        except SpotifyAuthError as error:
            abort(error.status if error.status in (401, 403) else 502)

    @app.post("/spotify/player/diagnostics")
    def spotify_playback_diagnostics():
        if not spotify_playback_origin():
            abort(403)
        _, grant = spotify_identity()
        if not grant and relay and request.headers.get("X-Spotify-Receiver"):
            grant = relay.receiver_grant(relay_secret())
        if not grant or not spotify_pairs.full_playback(grant):
            abort(403)
        if not request.content_length or request.content_length > 16384:
            abort(400)
        try:
            events = request.get_json(silent=True)
        except RecursionError:
            abort(400)
        if isinstance(events, dict):
            sdk_event = events.get("sdk_event")
            if events.keys() != {"sdk_event", "error"} or sdk_event not in (
                "initialization_error", "authentication_error", "account_error", "playback_error", "autoplay_failed"
            ):
                abort(400)
            app.logger.info("Spotify SDK %s: %s", sdk_event, json.dumps(events["error"]))
            return "", 204
        if request.content_length > 4096:
            abort(400)
        if not isinstance(events, list) or not 1 <= len(events) <= 24 or not all(
            isinstance(event, str) and re.fullmatch(r"[a-z0-9 ,:-]{1,90}", event) for event in events
        ):
            abort(400)
        app.logger.info("Spotify playback diagnostics: %s", " | ".join(events))
        return "", 204

    @app.get("/spotify/account")
    def spotify_account():
        if upgrade := tv_playback_redirect():
            return upgrade
        name, grant = spotify_identity()
        reconnect = request.args.get("reconnect") == "1"
        notice = ""
        status = ""
        if not spotify_oauth:
            notice = "TV sign-in needs a Spotify Client ID and a registered HTTPS callback your phone can reach on the LAN."
        elif not spotify_qrencode:
            notice = "Install qrencode on the MyFlix server to enable TV sign-in."
        elif not grant or reconnect:
            full_playback = spotify_playback_origin()
            if grant and session.get("spotify_pair") == grant:
                clear_spotify_pair()
            if name:
                notice = ("Scan again to enable Spotify Premium playback on this browser." if full_playback else
                          "Scan again to share your Spotify playlists, Liked Songs, and recent listening with this TV.")
            browser = session.setdefault("spotify_pair", secrets.token_urlsafe(32))
            pair = spotify_pairs.for_browser(browser)
            if pair and bool(pair["full_playback"]) != full_playback:
                clear_spotify_pair()
                browser = session.setdefault("spotify_pair", secrets.token_urlsafe(32))
            spotify_pairs.create(browser, full_playback)
            pair = spotify_pairs.for_browser(browser)
            status = pair["status"] if pair else "expired"
        return render_template("spotify_account.html", spotify_profile=name, notice=notice,
                               pair_status=status)

    @app.get("/spotify/pair/qr")
    def spotify_pair_qr():
        if not spotify_oauth or not spotify_qrencode:
            abort(404)
        pair = spotify_pairs.for_browser(session.get("spotify_pair"))
        if not pair or pair["status"] != "waiting":
            abort(404)
        if pair["full_playback"] and not spotify_playback_origin():
            abort(403)
        target = spotify_oauth.authorization_url(pair["state"], pair["verifier"], pair["full_playback"])
        try:
            qr = subprocess.run([spotify_qrencode, "--level=M", "--size=6", "--output=-"],
                                input=target.encode(), capture_output=True, check=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            abort(503, "Could not generate the Spotify QR code.")
        return Response(qr, mimetype="image/png")

    @app.get("/spotify/pair/certificate")
    def spotify_lan_certificate():
        path = app.config["SPOTIFY_LAN_CA_FILE"]
        if not path:
            abort(404)
        try:
            certificate = ssl.PEM_cert_to_DER_cert(Path(path).read_text(encoding="ascii"))
        except (OSError, ValueError):
            abort(404, "The MyFlix LAN certificate is unavailable.")
        return Response(certificate, mimetype="application/x-x509-ca-cert",
                        headers={"Content-Disposition": 'attachment; filename="myflix-lan-ca.cer"'})

    @app.post("/spotify/pair/status")
    def spotify_pair_status():
        if not spotify_oauth:
            abort(404)
        browser = session.get("spotify_pair")
        pair = spotify_pairs.for_browser(browser)
        if pair and pair["full_playback"] and not spotify_playback_origin():
            abort(403)
        status = pair["status"] if pair else "expired"
        if status == "ready" and not spotify_pairs.claim(browser):
            status = "expired"
        response = jsonify(status=status)
        if status == "ready":
            _, previous_grant = spotify_identity()
            if previous_grant and previous_grant != browser:
                spotify_pairs.disconnect(previous_grant)
            response.set_cookie(spotify_profile_cookie(), spotify_profile_signer.dumps({"grant": browser}),
                                max_age=SPOTIFY_SESSION_LIFETIME, secure=request.is_secure,
                                httponly=True, samesite="Strict", path="/spotify")
        return response

    def clear_spotify_pair():
        browser = session.pop("spotify_pair", None)
        if browser:
            spotify_pairs.remove(browser)

    @app.post("/spotify/pair/restart")
    def spotify_pair_restart():
        clear_spotify_pair()
        return redirect(url_for("spotify_account", reconnect=1), code=303)

    @app.get("/spotify/callback")
    def spotify_callback():
        if (not spotify_oauth or not request.is_secure
                or request.host.lower() != spotify_oauth.callback.netloc.lower()):
            abort(400, "Spotify returned to the wrong MyFlix address.")
        state = request.args.get("state", "")
        code = request.args.get("code", "")
        pair = spotify_pairs.begin(state) if re.fullmatch(r"[a-zA-Z0-9_-]{43}", state) else None
        if not pair:
            return "This Spotify QR code has expired or was already used. Return to your TV.", 400
        profile = ""
        tokens = None
        status = "cancelled" if request.args.get("error") == "access_denied" else "failed"
        if code and not request.args.get("error"):
            try:
                profile, tokens = spotify_oauth.authorize(code, pair["verifier"], pair["full_playback"])
                status = "ready"
            except SpotifyAuthError:
                pass
        if not spotify_pairs.finish(state, status, profile, tokens):
            return "This Spotify QR code has expired. Get a new code on your TV.", 400
        if status == "ready":
            return "Spotify sign-in complete. Return to your TV."
        return "Spotify sign-in did not complete. Return to your TV to try again."

    @app.post("/spotify/sign-out")
    def spotify_sign_out():
        _, grant = spotify_identity()
        if grant:
            if relay:
                relay.stop(grant)
            spotify_pairs.disconnect(grant)
        clear_spotify_pair()
        response = redirect(url_for("spotify"), code=303)
        response.delete_cookie(spotify_profile_cookie(), secure=request.is_secure, httponly=True,
                               samesite="Strict", path="/spotify")
        return response

    @app.get("/spotify/artist/<artist>/songs")
    def spotify_artist_songs(artist):
        if not re.fullmatch(r"[a-zA-Z0-9]{22}", artist):
            abort(404)
        _, grant = spotify_identity()
        if not grant:
            abort(401)
        song_offset = max(0, request.args.get("song_offset", 0, type=int))
        category = request.args.get("category")
        search_query, search_kind = spotify_search_context()
        track_offset = request.args.get("offset", type=int)
        try:
            tracks, more = spotify_pairs.artist_songs(grant, artist, song_offset)
        except SpotifyAuthError as error:
            abort(401 if error.status == 401 else 502)
        return render_template(
            "spotify_artist_song_page.html", tracks=tracks, artist=artist, category=category,
            song_offset=song_offset, track_offset=track_offset, more=more, search_query=search_query,
            search_kind=search_kind,
        )

    @app.get("/spotify/player/<kind>/<identity>")
    def spotify_player_details(kind, identity):
        if kind not in ("track", "album", "artist", "playlist", "episode") or not re.fullmatch(r"[a-zA-Z0-9]{22}", identity):
            abort(404)
        _, grant = spotify_identity()
        try:
            return jsonify(spotify_pairs.player_details(grant, kind, identity))
        except SpotifyAuthError:
            return jsonify({}), 502

    @app.route("/spotify/track/<identity>/saved", methods=["GET", "POST"])
    def spotify_track_saved(identity):
        if not re.fullmatch(r"[a-zA-Z0-9]{22}", identity):
            abort(404)
        _, grant = spotify_identity()
        if not grant:
            return jsonify(error="Sign in to edit Liked Songs."), 401
        try:
            if request.method == "POST":
                data = request.get_json(silent=True)
                if not isinstance(data, dict) or type(data.get("saved")) is not bool:
                    abort(400)
                saved = data["saved"]
                spotify_pairs.set_track_saved(grant, identity, saved)
            else:
                saved = spotify_pairs.track_saved(grant, identity)
            return jsonify(saved=saved)
        except SpotifyAuthError as error:
            if error.status in (401, 403):
                return jsonify(error="Reconnect Spotify to manage Liked Songs."), 403
            return jsonify(error="Spotify couldn’t check or update Liked Songs."), 502

    def spotify_search_context():
        query = request.args.get("q", "").strip()[:200]
        kind = request.args.get("kind")
        return query, kind if any(name == kind for name, _ in SEARCH_TYPES) else None

    @app.get("/spotify/podcast/<identity>/episodes")
    def spotify_podcast_episodes(identity):
        if not re.fullmatch(r"[a-zA-Z0-9]{22}", identity):
            abort(404)
        _, grant = spotify_identity()
        if not grant:
            abort(401)
        search_query, search_kind = spotify_search_context()
        offset = max(0, request.args.get("offset", 0, type=int))
        try:
            _, _, episodes, more, _ = spotify_pairs.podcast_episodes(grant, identity, offset)
        except SpotifyAuthError as error:
            abort(401 if error.status == 401 else 502)
        return render_template("spotify_podcast_episode_rows.html", episodes=episodes, more=more,
                               identity=identity, offset=offset, page_size=PODCAST_PAGE_SIZE,
                               search_query=search_query, search_kind=search_kind)

    @app.get("/spotify/podcast/<identity>")
    def spotify_podcast(identity):
        if not re.fullmatch(r"[a-zA-Z0-9]{22}", identity):
            abort(404)
        name, grant = spotify_identity()
        search_query, search_kind = spotify_search_context()
        offset = max(0, request.args.get("offset", 0, type=int))
        episode = request.args.get("episode", "")
        if episode and not re.fullmatch(r"[a-zA-Z0-9]{22}", episode):
            abort(404)
        title, artwork, episodes, more, total = "", "", (), False, None
        notice = ""
        if not grant:
            notice = "Sign in to browse the episode list."
        else:
            try:
                title, artwork, episodes, more, total = spotify_pairs.podcast_episodes(grant, identity, offset)
            except SpotifyAuthError:
                notice = "Spotify couldn’t load the episode list. You can still use the embedded player."
        episode_anchor = "spotify-episode-" + episode if episode else ""
        return render_template("spotify_podcast.html", identity=identity, search_query=search_query,
                               search_kind=search_kind, spotify_profile=name, spotify_reconnect=bool(name and not grant),
                               title=title, artwork=artwork, episodes=episodes, episode=episode, notice=notice,
                               offset=offset, more=more, total=total, page_size=PODCAST_PAGE_SIZE,
                               podcast_playback=True, player_start_card=episode_anchor,
                               embed_url=f"https://open.spotify.com/embed/episode/{episode}?utm_source=iframe-api" if episode else "",
                               player_details_url=url_for("spotify_player_details", kind="episode", identity=episode) if episode else "",
                               player_return_url=url_for("spotify_podcast", identity=identity, q=search_query or None,
                                                         kind=search_kind, offset=offset or None, _anchor=episode_anchor or None))

    @app.get("/spotify")
    def spotify():
        if upgrade := tv_playback_redirect():
            return upgrade
        link = request.args.get("link", "").strip()
        search_query, search_kind = spotify_search_context()
        collection = request.args.get("collection")
        if collection not in ("liked", "discover-weekly"):
            collection = None
        category = request.args.get("category")
        if collection or not any(shelf[1] == category for shelf in BROWSE_SHELVES):
            category = None
        playlist = request.args.get("playlist", "")
        playlist = playlist if not collection and re.fullmatch(r"[a-zA-Z0-9]{22}", playlist) else None
        artist = request.args.get("artist", "")
        artist = artist if not (collection or playlist) and re.fullmatch(r"[a-zA-Z0-9]{22}", artist) else None
        release = request.args.get("release", "")
        release = release if artist and re.fullmatch(r"[a-zA-Z0-9]{22}", release) else None
        album = request.args.get("album", "")
        album = album if not (collection or playlist or artist) and re.fullmatch(r"[a-zA-Z0-9]{22}", album) else None
        searching = ("q" in request.args or "search" in request.args) and not (collection or playlist or artist or album)
        song_offset = request.args.get("song_offset", type=int) if artist and not release else None
        song_anchor = None
        offset = max(0, request.args.get("offset", 0, type=int)) if playlist or artist or collection == "liked" else 0
        embed_url = ""
        player_details_url = ""
        error = ""
        if link:
            match = re.fullmatch(
                r"https://open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?(track|album|artist|playlist)/([a-zA-Z0-9]{22})/?(?:[?#].*)?",
                link,
            )
            if match:
                kind, identity = match.groups()
                if kind in ("playlist", "artist") and request.args.get("play") != "1":
                    return redirect(url_for("spotify", category=category, q=search_query or None,
                                            kind=search_kind, **{kind: identity}))
                if kind == "track" and song_offset is not None:
                    song_anchor = f"spotify-song-{identity}"
                embed_url = f"https://open.spotify.com/embed/{kind}/{identity}?utm_source=iframe-api"
                player_details_url = url_for("spotify_player_details", kind=kind, identity=identity)
            else:
                error = "Enter a Spotify link to a song, album, artist, or playlist."
        name, grant = spotify_identity()
        full_playback = spotify_playback_origin() and grant and spotify_pairs.full_playback(grant)
        relay_ticket = (relay_ticket_signer.dumps({"browser": relay_browser(), "nonce": secrets.token_urlsafe(18)})
                        if full_playback and tv_uses_relay() else "")
        personal_shelves = ()
        discover, suggestions = None, ()
        browse_notice = ""
        reconnect = bool(name and not grant)
        tracks, more_tracks, collection_consent = (), False, False
        list_title, list_artwork = "", ""
        releases, more_releases = (), False
        search_results = ()
        if searching:
            if not grant:
                browse_notice = "Sign in to search Spotify."
            elif search_query:
                try:
                    search_results = spotify_pairs.search(grant, search_query, search_kind)
                    if not search_results:
                        browse_notice = "No Spotify results found."
                except SpotifyAuthError as auth_error:
                    reconnect = auth_error.status == 401
                    browse_notice = ("Reconnect Spotify to search." if reconnect else
                                     "Spotify search is busy. Try again shortly." if auth_error.status == 429 else
                                     "Spotify couldn’t load search results. Try again.")
        elif collection == "liked":
            list_title = "Liked Songs"
            if not grant:
                browse_notice = "Connect Spotify to see your Liked Songs."
                collection_consent = True
            else:
                try:
                    tracks, more_tracks = spotify_pairs.liked_tracks(grant, offset)
                    if not tracks and not more_tracks:
                        browse_notice = "Spotify returned no songs on this page."
                except SpotifyAuthError as auth_error:
                    collection_consent = auth_error.status in (400, 401, 403)
                    browse_notice = ("Approve library access to see your Liked Songs."
                                     if collection_consent else "Spotify couldn’t load your Liked Songs. Try again.")
        elif collection == "discover-weekly":
            list_title = "Discover Weekly"
            if not grant:
                browse_notice = "Connect your Spotify library to open your Discover Weekly."
                collection_consent = True
            else:
                try:
                    discover = spotify_pairs.discover_weekly(grant)
                except SpotifyAuthError:
                    browse_notice = "Spotify couldn’t check your playlists. Try again."
            if discover:
                return redirect(url_for("spotify", playlist=discover[1]))
            if not browse_notice:
                browse_notice = ("Save Spotify’s Discover Weekly playlist in the Spotify app, "
                                 "then open this shortcut again.")
        elif playlist:
            list_title, list_artwork = public_playlist_header(playlist)
            if not grant:
                browse_notice = "Sign in to browse this playlist’s songs."
                collection_consent = True
            else:
                try:
                    list_title, list_artwork, tracks, more_tracks, available = (
                        spotify_pairs.playlist_tracks(grant, playlist, offset)
                    )
                    if not available:
                        return redirect(url_for("spotify", category=category, q=search_query or None,
                                                kind=search_kind, play=1,
                                                link=f"https://open.spotify.com/playlist/{playlist}"))
                    elif not tracks:
                        browse_notice = "Spotify returned no songs on this page."
                except SpotifyAuthError:
                    browse_notice = "Spotify couldn’t load this playlist’s songs. Try again."
                if list_title == "Spotify playlist":
                    saved_picks, saved_shelves = spotify_pairs.home_snapshot()
                    saved_cards = saved_picks + tuple(card for shelf in saved_shelves for card in shelf.cards)
                    for kind, title, identity, artwork in saved_cards:
                        if kind == "playlist" and identity == playlist:
                            list_title, list_artwork = title, artwork
                            break
        elif artist or album:
            release_id = release or album
            list_title = "Spotify album" if album else "Spotify release" if release else "Spotify artist"
            if not grant:
                browse_notice = ("Sign in to browse this album’s songs." if album else
                                 "Sign in to browse this artist’s songs.")
                collection_consent = True
            else:
                try:
                    if release_id:
                        list_title, list_artwork, tracks = spotify_pairs.release_tracks(grant, release_id)
                    else:
                        list_title, list_artwork, tracks, releases, more_releases = (
                            spotify_pairs.artist_catalog(grant, artist, offset)
                        )
                    if not tracks and not releases:
                        browse_notice = "Spotify returned no songs or releases on this page."
                except SpotifyAuthError:
                    browse_notice = ("Spotify couldn’t load this release." if release_id else
                                     "Spotify couldn’t load this artist’s catalog.")
        elif grant and category in (None, "playlist"):
            try:
                personal_shelves, discover, suggestions, unavailable = spotify_pairs.home(grant)
                if unavailable:
                    browse_notice = "Some Spotify activity is temporarily unavailable."
            except SpotifyAuthError as auth_error:
                reconnect = auth_error.status in (400, 401, 403)
                if not reconnect:
                    browse_notice = "Spotify activity is temporarily unavailable."
        snapshot_picks = ()
        if grant and not category and not list_title and not searching:
            snapshot_picks, snapshot_shelves = spotify_pairs.home_snapshot()
            snapshot_titles = {shelf.title for shelf in snapshot_shelves}
            personal_shelves = snapshot_shelves + tuple(
                shelf for shelf in personal_shelves if shelf.title not in snapshot_titles)
        shelves = []
        for shelf in personal_shelves:
            if not category:
                shelves.append(shelf)
            else:
                cards = tuple(card for card in shelf.cards if card[0] == category)
                if cards:
                    shelves.append(SpotifyShelf(shelf.title, cards))
        if not searching:
            shelves.extend(SpotifyShelf(heading, tuple((kind, *item) for item in items))
                           for heading, kind, items in BROWSE_SHELVES if not category or kind == category)
        quick_picks = ((("collection", "Liked Songs", "liked", ""), *snapshot_picks) if snapshot_picks
                       else home_quick_picks(bool(name), discover, suggestions))
        featured = next((pick for pick in quick_picks if pick[3]), quick_picks[0])
        return render_template(
            "spotify.html", shelves=shelves, searching=searching, search_query=search_query, search_results=search_results,
            search_types=SEARCH_TYPES, search_kind=search_kind,
            quick_picks=quick_picks, featured=featured, category=category, embed_url=embed_url,
            player_details_url=player_details_url,
            full_playback=full_playback, relay_ticket=relay_ticket,
            spotify_https_origin=spotify_oauth.origin if spotify_oauth and not spotify_playback_origin() else "",
            link=link, error=error, spotify_profile=name, spotify_reconnect=reconnect,
            player_autoplay=bool(embed_url and request.args.get("play") == "1"),
            spotify_browse_notice=browse_notice, collection=collection, playlist=playlist, artist=artist, album=album,
            list_title=list_title, list_artwork=list_artwork, tracks=tracks, more_tracks=more_tracks,
            release=release, releases=releases, more_releases=more_releases, release_page_size=RELEASE_PAGE_SIZE,
            track_offset=offset or None, track_page_size=TRACK_PAGE_SIZE, song_offset=song_offset, song_anchor=song_anchor,
            collection_consent=collection_consent,
        ), 400 if error else 200

    @app.after_request
    def spotify_headers(response):
        if request.endpoint in ("spotify", "spotify_relay_receiver", "spotify_podcast"):
            if request.endpoint != "spotify_podcast" and spotify_playback_origin():
                response.headers["Content-Security-Policy"] = (
                    "default-src 'self'; style-src 'self'; script-src 'self' https://sdk.scdn.co; "
                    "img-src 'self' https://*.scdn.co https://*.spotifycdn.com; "
                    "frame-src https://open.spotify.com https://sdk.scdn.co; "
                    "connect-src 'self' https://*.spotify.com wss://*.spotify.com https://*.scdn.co https://*.spotifycdn.com; "
                    "media-src 'self' blob: https://*.scdn.co https://*.spotifycdn.com https://*.spotify.com; "
                    "frame-ancestors 'none'; form-action 'self'"
                )
            else:
                response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' https://*.scdn.co https://*.spotifycdn.com; frame-src https://open.spotify.com; frame-ancestors 'none'; form-action 'self'"
        elif request.endpoint == "widevine_test":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self'; script-src 'self' https://cdn.jsdelivr.net; "
                "connect-src 'self' https://storage.googleapis.com https://cwip-shaka-proxy.appspot.com; "
                "media-src blob:; frame-ancestors 'none'; form-action 'self'"
            )
        elif request.endpoint == "spotify_callback":
            response.headers["Referrer-Policy"] = "no-referrer"
        return response
