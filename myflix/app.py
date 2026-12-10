import base64
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import threading
from contextlib import closing
from pathlib import Path
from datetime import datetime, timezone

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_file, session, url_for
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .artwork import ArtworkCache
from .catalog import library_revision, media_path, remove_files, scan_safely, watched_cleanup
from .db import connect, initialize, settings
from .credits import CreditsCache
from .discovery import DiscoveryCache
from .engine_jobs import validate_limits
from .monitoring import SeriesMonitor, episode_status, follow, library_episodes, lookup_status
from .matroska import HeaderOverlay, seekable_header
from .metadata import MetadataCache
from .notifications import clear_notices, download_notices, mark_seen
from .spotify import (
    BROWSE_SHELVES, PODCAST_PAGE_SIZE, RELEASE_PAGE_SIZE, SEARCH_TYPES, SPOTIFY_SESSION_LIFETIME, TRACK_PAGE_SIZE,
    SpotifyAccounts, SpotifyAuthError,
    SpotifyOAuth, SpotifyShelf, home_quick_picks, public_playlist_header,
)
from .spotify_relay import RelayBusy, SpotifyRelay
from .vibravid import VibraVid, VibraVidError


class MyFlixSessionInterface(SecureCookieSessionInterface):
    def get_cookie_name(self, app):
        name = super().get_cookie_name(app)
        return f"{name}_https" if request.is_secure else name

    def get_cookie_secure(self, app):
        return request.is_secure or super().get_cookie_secure(app)


def create_app(config=None):
    app = Flask(__name__)
    app.session_interface = MyFlixSessionInterface()
    data = Path(os.environ.get("MYFLIX_DATA", "data")).resolve()
    app.config.update(DATABASE=str(data / "myflix.sqlite3"),
                      VIBRAVID_ADDRESS="http://127.0.0.1:0",
                      SPOTIFY_CLIENT_ID=os.environ.get("SPOTIFY_CLIENT_ID", ""),
                      SPOTIFY_REDIRECT_URI=os.environ.get("SPOTIFY_REDIRECT_URI", ""),
                      SPOTIFY_LAN_CA_FILE=os.environ.get("SPOTIFY_LAN_CA_FILE", ""),
                      SPOTIFY_PI_RELAY=os.environ.get("SPOTIFY_PI_RELAY") == "1",
                      MAX_CONTENT_LENGTH=16 * 1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")
    if config:
        app.config.update(config)
    database = app.config["DATABASE"]
    try:
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        initialize(database)
        Path(database).chmod(0o600)
    except (PermissionError, sqlite3.OperationalError) as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if isinstance(error, PermissionError) or code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY):
            app.logger.error(
                "Cannot open the MyFlix database at %s as UID %d and GID %d. "
                "Check write access to the data directory and any existing database files.",
                database, os.geteuid(), os.getegid(),
            )
        raise
    with connect(database) as db:
        db.execute("INSERT OR IGNORE INTO settings VALUES('session_secret',?)", (secrets.token_hex(32),))
        db.execute("INSERT OR IGNORE INTO settings VALUES('vibravid_secret',?)", (secrets.token_hex(32),))
        stored = settings(db)
        app.secret_key = stored["session_secret"]
        app.config.setdefault("VIBRAVID_SECRET", stored["vibravid_secret"])
        if not stored.get("videos_path"):
            library = Path(database).parent / "library"
            library.mkdir(exist_ok=True)
            db.execute("INSERT OR REPLACE INTO settings VALUES('videos_path',?)", (str(library),))
    try:
        spotify_oauth = SpotifyOAuth.configure(app.config["SPOTIFY_CLIENT_ID"], app.config["SPOTIFY_REDIRECT_URI"])
    except ValueError:
        app.logger.warning("Invalid SPOTIFY_REDIRECT_URI. Use a registered HTTPS callback reachable from the phone.")
        spotify_oauth = None
    spotify_pairs = SpotifyAccounts(database, spotify_oauth)
    relay = None
    if spotify_oauth and app.config["SPOTIFY_PI_RELAY"]:
        candidate = SpotifyRelay(Path(database).parent, spotify_oauth.origin + "/spotify/player/receiver",
                                 app.config["SPOTIFY_LAN_CA_FILE"], app.logger, spotify_pairs.full_playback)
        if candidate.available:
            relay = app.extensions["spotify_relay"] = candidate
            app.extensions["spotify_relay_grant"] = spotify_pairs.relay_grant
        else:
            app.logger.warning("Spotify Pi relay needs Chromium, PulseAudio, LAME, certutil and the LAN CA")
    spotify_qrencode = shutil.which("qrencode")
    if spotify_oauth:
        spotify_scope = spotify_oauth.client_id + "/" + spotify_oauth.origin
        spotify_profile_signer = URLSafeTimedSerializer(app.secret_key, salt="spotify-tv/" + spotify_scope)
    scan_lock = threading.Lock()

    def run_scan():
        if not scan_lock.acquire(blocking=False):
            abort(409, "A library scan is already running")
        try:
            return scan_safely(database)
        finally:
            scan_lock.release()

    app.extensions["scan"] = run_scan
    credits_cache = CreditsCache(database)
    app.extensions["credits"] = credits_cache
    vibravid = VibraVid(app.config["VIBRAVID_ADDRESS"], app.config["VIBRAVID_SECRET"])
    app.extensions["vibravid"] = vibravid
    monitor = SeriesMonitor(database, vibravid)
    app.extensions["monitor"] = monitor
    artwork_cache = ArtworkCache(database, vibravid)
    app.extensions["artwork"] = artwork_cache
    metadata_cache = MetadataCache(database, vibravid)
    app.extensions["metadata"] = metadata_cache
    discovery_cache = DiscoveryCache(database, vibravid, artwork_cache)
    app.extensions["discovery"] = discovery_cache

    @app.template_filter("datetime")
    def format_datetime(value):
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    @app.template_filter("storage_size")
    def storage_size(value):
        for unit, divisor in (("GB", 10**9), ("MB", 10**6), ("KB", 1000)):
            if value >= divisor:
                return f"{value / divisor:.1f} {unit}"
        return f"{value} B"

    @app.before_request
    def protect():
        # Only the Spotify receiver needs HTTP before the bundled engine is ready.
        if ((ready := app.extensions.get("startup_ready")) is not None and not ready.is_set()
                and request.endpoint not in ("static", "spotify_relay_receiver", "spotify_relay_exchange",
                                             "spotify_playback_token")):
            abort(503, "MyFlix is starting. Reload in a moment.")
        # Native media requests may arrive without the TV page's cookie. The
        # audio URL already has its own capability and must not set a new session.
        if request.endpoint == "spotify_relay_audio":
            return
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(24)
        if request.method == "POST":
            token = request.headers.get("X-CSRF-Token", "") or request.form.get("csrf", "")
            if not hmac.compare_digest(token.encode(), session["csrf"].encode()):
                abort(403, "Session expired. Reload the page and try again.")

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self'; media-src 'self'; img-src 'self'; frame-ancestors 'none'; form-action 'self'"
        if request.endpoint in ("home", "discover"):
            response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self' https://www.youtube.com https://s.ytimg.com; media-src 'self'; img-src 'self' https://simkl.in; frame-src https://www.youtube-nocookie.com; frame-ancestors 'none'; form-action 'self'"
            # YouTube embeds require an origin referrer, including on a LAN origin.
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        elif request.endpoint in ("spotify", "spotify_relay_receiver", "spotify_podcast"):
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
        if not request.path.startswith(("/static/", "/media/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.is_json or request.path.startswith(("/api/", "/admin/vibravid/")):
            return jsonify(error=error.description), error.code
        return render_template("error.html", message=error.description), error.code

    @app.errorhandler(ValueError)
    def invalid(error):
        if request.is_json or request.path.startswith(("/api/", "/admin/vibravid/")):
            return jsonify(error=str(error)), 400
        return render_template("error.html", message=str(error)), 400

    def get_media(media_id):
        with connect(database) as db:
            item = db.execute("""SELECT m.*,COALESCE(p.position,0) position,
                COALESCE(p.duration,0) duration,COALESCE(p.watched,0) watched
                FROM media m LEFT JOIN progress p ON p.media_id=m.id
                WHERE m.id=? AND m.hidden=0 AND m.available=1 AND m.root=?""",
                (media_id, settings(db).get("videos_path", ""))).fetchone()
        if not item:
            abort(404)
        return metadata_cache.decorate([dict(item)])[0]

    def save_discovery_watch(db, media_id, watched):
        db.execute("""UPDATE discoveries SET watched=? WHERE EXISTS(
            SELECT 1 FROM subscriptions s JOIN media m ON m.root=s.root AND m.series=s.series
            WHERE s.id=discoveries.subscription_id AND m.id=?
                AND m.season=discoveries.season AND m.episode=discoveries.episode)""", (watched, media_id))

    def decorate(item):
        item["poster"] = url_for("art", media_id=item["id"], kind="poster") if artwork_cache.path(item, "poster") else None
        item["backdrop"] = url_for("art", media_id=item["id"], kind="backdrop") if artwork_cache.path(item, "backdrop") else None
        item["href"] = url_for("series", media_id=item["id"]) if item["series"] else url_for("title", media_id=item["id"])
        return item

    @app.get("/thumbnail")
    def thumbnail():
        return send_file(Path(app.root_path).parent / "res" / "myflix-thumbnail.png", mimetype="image/png")

    @app.get("/art/<int:media_id>/<any(poster,backdrop):kind>")
    def art(media_id, kind):
        path = artwork_cache.path(get_media(media_id), kind)
        if not path:
            abort(404)
        return send_file(path, conditional=True, mimetype="image/png" if path.suffix == ".png" else "image/jpeg")

    @app.get("/api/notifications")
    def notifications():
        with connect(database) as db:
            root = settings(db)["videos_path"]
            notices = download_notices(db, root)
        for notice in notices:
            notice["href"] = url_for("series" if notice.pop("series") else "title", media_id=notice.pop("media_id"))
        try:
            usage = shutil.disk_usage(root)
            with connect(database) as db:
                state = db.execute("SELECT seen,cleared FROM notification_state WHERE root=? AND notice_id='storage'",
                                   (root,)).fetchone()
                if usage.total and usage.free / usage.total > 0.1:
                    db.execute("DELETE FROM notification_state WHERE root=? AND notice_id='storage'", (root,))
            if usage.total and usage.free / usage.total <= 0.1 and not (state and state["cleared"]):
                notices.insert(0, {"id": "storage", "message": "Storage nearly full",
                                   "seen": state["seen"] if state else 0,
                                   "detail": f"{storage_size(usage.free)} free · {usage.free / usage.total:.1%} remaining",
                                   "href": url_for("admin", section="library")})
        except OSError:
            pass
        notices.sort(key=lambda notice: bool(notice["seen"]))
        return jsonify(notifications=notices)

    @app.post("/api/notifications/seen")
    def notifications_seen():
        body = request.get_json(silent=True)
        ids = body.get("ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(
                not (type(value) is int and 0 < value <= 2**63 - 1 or value == "storage") for value in ids):
            abort(400, "Choose up to 100 notification IDs")
        with connect(database) as db:
            mark_seen(db, settings(db)["videos_path"], ids)
        return jsonify(ok=True)

    @app.post("/api/notifications/clear")
    def notifications_clear():
        with connect(database) as db:
            clear_notices(db, settings(db)["videos_path"])
        return jsonify(ok=True)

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
                        if relay and full_playback and "vidaa" in request.user_agent.string.lower() else "")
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

    @app.get("/")
    def home():
        query = request.args.get("q", "").strip()[:200]
        view = request.args.get("view", "all")
        with connect(database) as db:
            rows = db.execute("""SELECT m.*,COALESCE(p.position,0) position,
                COALESCE(p.duration,0) duration,COALESCE(p.watched,0) watched,
                COALESCE(p.updated_at,'') progress_updated_at
                FROM media m LEFT JOIN progress p ON p.media_id=m.id
                WHERE m.hidden=0 AND m.available=1 AND m.root=?
                ORDER BY m.series COLLATE NOCASE,m.season,m.episode,m.title COLLATE NOCASE""",
                (settings(db).get("videos_path", ""),)).fetchall()
        rows = [dict(row) for row in rows if query.casefold() in (row["title"] + " " + row["series"]).casefold()]
        metadata_cache.decorate(rows)
        if view == "movies":
            rows = [r for r in rows if not r["series"]]
        elif view == "series":
            rows = [r for r in rows if r["series"]]
        elif view == "continue":
            rows = [r for r in rows if r["position"] > 0 and not r["watched"]]
        rows = [decorate(row) for row in rows]
        continuing = []
        continuing_series = set()
        for row in sorted(rows, key=lambda row: (row["progress_updated_at"], row["id"]), reverse=True):
            if row["position"] <= 0 or row["watched"] or (row["series"] and row["series"] in continuing_series):
                continue
            if row["series"]:
                continuing_series.add(row["series"])
            continuing.append(row)
        shows = {}
        for row in rows:
            if row["series"]:
                if row["series"] not in shows or (shows[row["series"]]["watched"] and not row["watched"]):
                    shows[row["series"]] = row
        films = [row for row in rows if not row["series"]]
        titles = films + list(shows.values())
        shelves = []
        if continuing:
            shelves.append(("Continue watching", [
                dict(item, href=url_for("watch", media_id=item["id"])) for item in continuing
            ]))
        not_watched = [title for title in titles
                       if not title["watched"] and title["series"] not in continuing_series]
        if not_watched and view != "continue":
            shelves.append(("Not watched", not_watched))
        if shows and view != "continue":
            shelves.append(("Series", list(shows.values())))
        if films and view != "continue":
            shelves.append(("Film", films))
        featured = continuing[0] if continuing else (max(titles, key=lambda r: (r["added_at"], r["id"])) if titles else None)
        discovery_shelves = []
        discovery_notice = ""
        if not query and not request.args.get("search") and view != "continue":
            feeds = discovery_cache.read()
            today = datetime.now(timezone.utc).date().isoformat()
            for name, label in (("sc_trending", "Titoli del momento · StreamingCommunity"),
                                ("sc_top_tv", "Top 10 serie TV · StreamingCommunity"),
                                ("sc_top_movie", "Top 10 film · StreamingCommunity"),
                                ("popular_tv", "Most watched series this week on SIMKL"),
                                ("popular_movie", "Most watched films this week on SIMKL"),
                                ("upcoming_tv", "Upcoming series & seasons · SIMKL")):
                items = [dict(item, href=url_for("discover", kind=item["kind"], identity=item["id"],
                                                source=item.get("source", "simkl")))
                         for item in feeds.get(name, {}).get("items", [])
                         if (not name.startswith("upcoming") or item["release"] >= today)
                         and (view != "movies" or item["kind"] == "movie")
                         and (view != "series" or item["kind"] == "tv")]
                if items:
                    discovery_shelves.append((label, items[:20]))
            if any(feed["error"] for feed in feeds.values()):
                discovery_notice = "Discovery updates unavailable. Showing saved results where available."
            elif not feeds:
                discovery_notice = "Discovery is loading. Refresh shortly for releases and rankings."
        preview_trailer = next((item["trailer"] for _, items in discovery_shelves
                                for item in items if item["trailer"]), "")
        return render_template("home.html", shelves=shelves, discovery_shelves=discovery_shelves, preview_trailer=preview_trailer,
                               discovery_notice=discovery_notice, featured=featured, query=query, view=view)

    @app.get("/discover/<any(tv,movie):kind>/<int:identity>", defaults={"source": "simkl"})
    @app.get("/discover/<any(streamingcommunity):source>/<any(tv,movie):kind>/<int:identity>")
    def discover(kind, identity, source):
        item = next((item for feed in discovery_cache.read().values() for item in feed["items"]
                     if item["kind"] == kind and item["id"] == identity
                     and item.get("source", "simkl") == source), None)
        if not item:
            abort(404)
        return render_template("discover.html", item=item)

    @app.get("/discovery-artwork/<key>.jpg")
    def discovery_artwork(key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            abort(404)
        path = artwork_cache.cached(key)
        if not path:
            abort(404)
        return send_file(path, mimetype="image/jpeg", conditional=True)

    @app.get("/api/catalog/ids")
    def catalog_ids():
        series_id = request.args.get("series_id")
        series_name = None
        if series_id is not None:
            if not re.fullmatch(r"[0-9]{1,19}", series_id) or int(series_id) > 2**63 - 1:
                abort(400)
            series_name = get_media(int(series_id))["series"]
        with connect(database) as db:
            db.execute("BEGIN")
            root = settings(db)["videos_path"]
            revision = library_revision(db, root) if series_name is None else None
            if series_name is None:
                rows = db.execute("SELECT id FROM media WHERE root=? ORDER BY id", (root,)).fetchall()
            else:
                rows = db.execute("SELECT id FROM media WHERE root=? AND series=? AND available=1 AND hidden=0 ORDER BY id",
                                  (root, series_name)).fetchall()
        data = {"ids": [row["id"] for row in rows]}
        if revision is not None:
            data["revision"] = revision
        return jsonify(data)

    @app.get("/series/<int:media_id>")
    def series(media_id):
        item = decorate(get_media(media_id))
        if not item["series"]:
            return redirect(url_for("watch", media_id=media_id))
        with connect(database) as db:
            episodes = db.execute("""SELECT m.*,COALESCE(p.position,0) position,
                COALESCE(p.duration,0) duration,COALESCE(p.watched,0) watched
                FROM media m LEFT JOIN progress p ON p.media_id=m.id
                WHERE m.root=? AND m.series=? AND available=1 AND hidden=0
                ORDER BY season,episode,title""", (item["root"], item["series"])).fetchall()
        seasons = {}
        for episode in metadata_cache.decorate([dict(row) for row in episodes]):
            episode = decorate(episode)
            episode["href"] = url_for("watch", media_id=episode["id"])
            seasons.setdefault(episode["season"], []).append(episode)
        return render_template("series.html", featured=item, seasons=seasons, catalog_ids=sorted(row["id"] for row in episodes))

    @app.get("/title/<int:media_id>")
    def title(media_id):
        item = decorate(get_media(media_id))
        if item["series"]:
            return redirect(url_for("series", media_id=media_id))
        return render_template("title.html", featured=item)

    def playback(media_id):
        item = get_media(media_id)
        item["credits_start"] = credits_cache.position(item)
        with connect(database) as db:
            next_item = db.execute("""SELECT id,title,season,episode FROM media WHERE series=? AND series!=''
                AND root=? AND available=1 AND hidden=0 AND (season>? OR (season=? AND episode>?))
                ORDER BY season,episode,id LIMIT 1""", (item["series"], item["root"], item["season"],
                    item["season"], item["episode"])).fetchone()
        return item, dict(next_item) if next_item else None

    @app.get("/watch/<int:media_id>")
    def watch(media_id):
        item, next_item = playback(media_id)
        return render_template("watch.html", item=item, next_item=next_item)

    @app.get("/api/playback/<int:media_id>")
    def playback_details(media_id):
        item, next_item = playback(media_id)
        if next_item:
            next_item["watch_url"] = url_for("watch", media_id=next_item["id"])
        return jsonify(id=item["id"], title=item["title"], series=item["series"],
                       season=item["season"], episode=item["episode"],
                       position=0 if item["watched"] else item["position"],
                       credits_start=item["credits_start"],
                       stream_url=url_for("stream", media_id=item["id"]),
                       watch_url=url_for("watch", media_id=item["id"]), next=next_item)

    @app.get("/media/<int:media_id>")
    def stream(media_id):
        item = get_media(media_id)
        try:
            path = media_path(item["root"], item["path"])
        except (OSError, ValueError):
            abort(404, "Video file is unavailable. Ask the administrator to scan the library.")
        header = seekable_header(path)
        etag = True
        if header:
            stat = path.stat()
            etag = f"{stat.st_mtime_ns}-{stat.st_size}-seek-index-1"
        response = send_file(path, conditional=True, etag=etag)
        if header and response.status_code in (200, 206):
            offset = response.content_range.start if response.status_code == 206 else 0
            response.response = HeaderOverlay(response.response, header, offset)
        response.headers["Accept-Ranges"] = "bytes"
        return response

    @app.post("/api/progress/<int:media_id>")
    def progress(media_id):
        get_media(media_id)
        if request.is_json:
            body = request.get_json()
        else:
            try:
                body = {key: float(request.form[key]) for key in ("position", "duration")}
            except (KeyError, ValueError):
                abort(400)
        if not isinstance(body, dict):
            abort(400)
        position, duration = body.get("position"), body.get("duration")
        if any(isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or n < 0
               for n in (position, duration)) or duration > 7 * 86400 or position > duration:
            abort(400, "Invalid playback position")
        watched = body.get("watched")
        if watched is not None and not isinstance(watched, bool):
            abort(400)
        with connect(database) as db:
            # Auto-completion is sticky; only an explicit Mark unwatched clears it.
            old = db.execute("SELECT watched FROM progress WHERE media_id=?", (media_id,)).fetchone()
            complete = watched if watched is not None else bool((old and old[0]) or (duration > 0 and position / duration >= .95))
            db.execute("""INSERT INTO progress(media_id,position,duration,watched,updated_at) VALUES(?,?,?,?,?)
                ON CONFLICT(media_id) DO UPDATE SET position=excluded.position,duration=excluded.duration,
                watched=excluded.watched,updated_at=excluded.updated_at""",
                (media_id, position, duration, complete, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")))
            save_discovery_watch(db, media_id, complete)
        return jsonify(ok=True)

    def set_media_watch(db, media_id, watched):
        # Marking watched preserves real playback time and duration; clearing
        # it starts the episode afresh.
        db.execute("""INSERT INTO progress(media_id,position,duration,watched,updated_at)
            VALUES(?,0,0,?,?) ON CONFLICT(media_id) DO UPDATE SET
            position=CASE WHEN excluded.watched THEN progress.position ELSE 0 END,
            watched=excluded.watched,updated_at=excluded.updated_at""",
            (media_id, watched, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")))
        save_discovery_watch(db, media_id, watched)

    @app.post("/admin/series/<int:series_id>/<int:season>/<int:episode>/watched")
    def mark_provider_episode_watched(series_id, season, episode):
        body = request.get_json(silent=True)
        if (not isinstance(body, dict) or type(body.get("watched")) is not bool
                or not 1 <= series_id <= 2**63 - 1 or not 0 <= season <= 999 or not 1 <= episode <= 9999):
            abort(400)
        watched = body["watched"]
        with connect(database) as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("""SELECT s.root,s.series FROM discoveries d JOIN subscriptions s ON s.id=d.subscription_id
                WHERE s.id=? AND s.root=? AND s.mode!='setup' AND d.season=? AND d.episode=?""",
                (series_id, settings(db)["videos_path"], season, episode)).fetchone()
            if not item:
                abort(404)
            rule = db.execute("SELECT watched FROM season_state WHERE root=? AND series=? AND season=?",
                              (item["root"], item["series"], season)).fetchone()
            if not watched and rule and rule["watched"]:
                # Convert an inherited legacy season rule into known-episode
                # history before clearing one episode, preserving its neighbours.
                db.execute("""UPDATE discoveries SET watched=1 WHERE season=? AND subscription_id IN
                    (SELECT id FROM subscriptions WHERE root=? AND series=?)""", (season, item["root"], item["series"]))
                for media in db.execute("SELECT id FROM media WHERE root=? AND series=? AND season=?",
                                        (item["root"], item["series"], season)).fetchall():
                    set_media_watch(db, media["id"], True)
                db.execute("UPDATE season_state SET watched=0 WHERE root=? AND series=? AND season=?",
                           (item["root"], item["series"], season))
            db.execute("UPDATE discoveries SET watched=? WHERE subscription_id=? AND season=? AND episode=?",
                       (watched, series_id, season, episode))
            for media in db.execute("SELECT id FROM media WHERE root=? AND series=? AND season=? AND episode=?",
                                    (item["root"], item["series"], season, episode)).fetchall():
                set_media_watch(db, media["id"], watched)
        return jsonify(watched=watched)

    @app.post("/admin/media/<int:media_id>/watched")
    def mark_watched(media_id):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("watched"), bool):
            abort(400)
        watched = body["watched"]
        with connect(database) as db:
            item = db.execute("SELECT id FROM media WHERE id=? AND root=?",
                              (media_id, settings(db)["videos_path"])).fetchone()
            if not item:
                abort(404)
            set_media_watch(db, media_id, watched)
            row = db.execute("SELECT position,duration,watched FROM progress WHERE media_id=?",
                             (media_id,)).fetchone()
        return jsonify(dict(row))

    @app.get("/admin")
    def admin():
        section = request.args.get("section", "downloads")
        if section == "removed":
            return redirect(url_for("admin", section="library"))
        if section not in ("downloads", "library", "settings"):
            section = "downloads"
        query = request.args.get("q", "").strip()[:200]
        with connect(database) as db:
            db.execute("BEGIN")
            config = settings(db)
            items = [dict(row) for row in db.execute("""SELECT m.*,COALESCE(p.watched,0) watched
                FROM media m LEFT JOIN progress p ON p.media_id=m.id
                WHERE root=? ORDER BY series,season,episode,title""", (config["videos_path"],))]
            all_catalog_ids = sorted(item["id"] for item in items)
            revision = library_revision(db, config["videos_path"])
            if section == "library":
                items = library_episodes(db, config["videos_path"], items)
            sources = {row["series"]: dict(row) for row in db.execute(
                "SELECT * FROM subscriptions WHERE root=? AND mode!='setup'", (config["videos_path"],))}
            rules = {(r["series"], r["season"]): dict(r) for r in db.execute(
                "SELECT * FROM season_state WHERE root=?", (config["videos_path"],))}
        storage = None
        if section == "library":
            try:
                usage = shutil.disk_usage(config["videos_path"])
                storage = {"total": usage.total, "free": usage.free,
                           "percent": round(usage.free / usage.total * 100, 1)}
            except OSError:
                pass
        season_sizes = {}
        series_sizes = {}
        for item in items:
            if item["series"] and item["available"]:
                key = item["series"], item["season"]
                season_sizes[key] = season_sizes.get(key, 0) + item["size"]
                series_sizes[item["series"]] = series_sizes.get(item["series"], 0) + item["size"]
        season_watched = {}
        latest_seasons = {}
        downloadable_seasons = {}
        for item in items:
            if item["series"]:
                latest_seasons[item["series"]] = max(latest_seasons.get(item["series"], 0), item["season"] or 0)
                identity = item["series"], item["season"]
                season_watched[identity] = season_watched.get(identity, True) and bool(item["watched"])
                downloadable_seasons[identity] = downloadable_seasons.get(identity, False) or bool(
                    not item["available"] and item.get("listed") and not item.get("download_pending"))
        if query:
            items = [item for item in items if query.casefold() in (item["title"] + " " + item["series"]).casefold()]
        groups = {}
        for item in items:
            if item["series"]:
                groups.setdefault(item["series"], {}).setdefault(item["season"], []).append(item)
        for name, seasons in groups.items():
            for season, episodes in seasons.items():
                rule = rules.setdefault((name, season), {"excluded": False})
                rule["watched"] = season_watched[name, season]
                source = sources.get(name)
                rule["subscription_id"] = source["id"] if source else None
                rule["latest"] = season == latest_seasons[name]
                rule["auto_new"] = bool(source and source["auto_new"] and not rule.get("excluded"))
                rule["can_download_all"] = downloadable_seasons[name, season]
        return render_template("admin.html", config=config, items=items, groups=groups, rules=rules,
                               section=section, query=query, catalog_ids=all_catalog_ids, catalog_revision=revision,
                               storage=storage, season_sizes=season_sizes, series_sizes=series_sizes,
                               notice=request.args.get("notice", ""))

    @app.get("/admin/following/status")
    def following_status():
        with connect(database) as db:
            config = settings(db)
            subscriptions = db.execute("SELECT * FROM subscriptions WHERE root=? ORDER BY series",
                                       (config["videos_path"],)).fetchall()
            result = [lookup_status(item, config) for item in subscriptions]
        response = jsonify(subscriptions=result)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/admin/follow")
    def follow_series():
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400)
        follow(database, body.get("site"), body.get("payload"), body.get("series"))
        return jsonify(ok=True)

    @app.post("/admin/following/<int:subscription_id>")
    def update_subscription(subscription_id):
        mode = request.form.get("mode")
        if mode not in ("notify", "auto", "paused"):
            raise ValueError("Choose notify, automatic downloads, or paused")
        with connect(database) as db:
            result = db.execute("UPDATE subscriptions SET mode=?,next_check=0,error='' WHERE id=? AND root=?",
                                (mode, subscription_id, settings(db)["videos_path"]))
            if not result.rowcount:
                abort(404)
        return redirect(url_for("admin", section="following", notice="Preferences saved. Checks run in the background."))

    @app.post("/admin/following/<int:subscription_id>/<int:season>/<int:episode>")
    def discovery_action(subscription_id, season, episode):
        action = request.form.get("action")
        if action == "download":
            try:
                monitor.download(subscription_id, season, episode, include_watched=request.form.get("include_watched") == "1")
            except VibraVidError as error:
                raise ValueError(str(error)) from error
        elif action in ("dismiss", "retry"):
            with monitor.download_lock, connect(database) as db:
                db.execute("BEGIN IMMEDIATE")
                subscription = db.execute("SELECT * FROM subscriptions WHERE id=? AND root=?",
                    (subscription_id, settings(db)["videos_path"])).fetchone()
                if not subscription:
                    abort(404)
                if action == "retry" and request.form.get("queue_checked") != "1":
                    raise ValueError("Check the engine queue before allowing another attempt")
                states = ("new", "manual", "dismissed", "downloaded", "failed") if action == "dismiss" else ("submitted", "uncertain", "submitting")
                placeholders = ",".join("?" for _ in states)
                result = db.execute(f"""UPDATE discoveries SET state=? WHERE subscription_id=? AND season=? AND episode=?
                    AND state IN ({placeholders})""",
                    ("manual" if action == "retry" else "dismissed", subscription_id, season, episode, *states))
                if not result.rowcount:
                    abort(404)
        else:
            raise ValueError("Unknown episode action")
        return redirect(url_for("admin", section="following", notice="Episode updated."))

    @app.post("/admin/season")
    def update_season():
        series = request.form.get("series", "").strip()
        season = request.form.get("season", "")
        action = request.form.get("action")
        if not series or len(series) > 300 or not re.fullmatch(r"\d{1,4}", season) or action not in ("watched", "unwatched", "exclude", "include", "download_all"):
            raise ValueError("Choose a series, season, and valid action")
        season = int(season)
        if action == "download_all":
            queued = monitor.queue_season(series, season)
            return redirect(url_for("admin", section="library", notice=f"Queued {queued} missing episodes."))
        with connect(database) as db:
            db.execute("BEGIN IMMEDIATE")
            root = settings(db)["videos_path"]
            known = db.execute("""SELECT 1 FROM media WHERE root=? AND series=? AND season=?
                UNION SELECT 1 FROM subscriptions s JOIN discoveries d ON d.subscription_id=s.id
                WHERE s.root=? AND s.series=? AND d.season=?""", (root, series, season, root, series, season)).fetchone()
            if not known:
                abort(404)
            db.execute("INSERT OR IGNORE INTO season_state(root,series,season) VALUES(?,?,?)", (root, series, season))
            if action in ("watched", "unwatched"):
                watched = action == "watched"
                # Bulk history applies to known episodes, not future releases.
                # Download exclusions are controlled independently.
                db.execute("UPDATE season_state SET watched=0 WHERE root=? AND series=? AND season=?", (root, series, season))
                db.execute("""UPDATE discoveries SET watched=? WHERE season=? AND subscription_id IN
                    (SELECT id FROM subscriptions WHERE root=? AND series=?)""", (watched, season, root, series))
                db.execute("""INSERT INTO progress(media_id,watched)
                    SELECT id,? FROM media WHERE root=? AND series=? AND season=?
                    ON CONFLICT(media_id) DO UPDATE SET watched=excluded.watched,updated_at=CURRENT_TIMESTAMP""",
                           (watched, root, series, season))
            else:
                db.execute("UPDATE season_state SET excluded=? WHERE root=? AND series=? AND season=?", (action == "exclude", root, series, season))
        return redirect(url_for("admin", section="following" if request.form.get("return") == "following" else "library",
                                notice="Season updated."))

    @app.post("/admin/media/<int:media_id>/remove")
    def remove_media(media_id):
        if request.form.get("confirm") != "remove":
            raise ValueError("Confirm removal of this video file")
        with scan_lock, connect(database) as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT * FROM media WHERE id=? AND root=?", (media_id, settings(db)["videos_path"])).fetchone()
            if not item:
                abort(404)
            failed = remove_files(db, [item])
        if failed:
            raise ValueError("Could not remove video safely. Catalog and history preserved.")
        return redirect(url_for("admin", section="library", notice="Video removed. Details and watch history retained."))

    @app.get("/admin/cleanup")
    def cleanup_preview():
        with scan_lock, connect(database) as db:
            db.execute("BEGIN")
            root = settings(db)["videos_path"]
            groups, fingerprint = watched_cleanup(db, root)
        token = URLSafeTimedSerializer(app.secret_key, salt="watched-cleanup").dumps([root, fingerprint])
        return jsonify(token=token, **{kind: {"count": len(items),
            "size": storage_size(sum(item["size"] for item in items))} for kind, items in groups.items()})

    @app.post("/admin/cleanup")
    def cleanup_watched():
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            raise ValueError("Choose watched episodes or movies to delete")
        selected = body.get("categories")
        if (body.get("confirm") is not True or not isinstance(selected, list) or not selected
                or any(kind not in ("episodes", "movies") for kind in selected)
                or len(set(selected)) != len(selected) or not isinstance(body.get("token"), str)):
            raise ValueError("Choose watched episodes or movies and confirm deletion")
        try:
            preview = URLSafeTimedSerializer(app.secret_key, salt="watched-cleanup").loads(body["token"], max_age=600)
        except BadSignature:
            abort(409, "Cleanup preview expired. Close and reopen Clean up to review current sizes.")
        with scan_lock, connect(database) as db:
            db.execute("BEGIN IMMEDIATE")
            root = settings(db)["videos_path"]
            groups, fingerprint = watched_cleanup(db, root)
            if preview != [root, fingerprint]:
                abort(409, "Library changed. Close and reopen Clean up to review current sizes.")
            items = [item for kind in selected for item in groups[kind]]
            failed = remove_files(db, items)
        if failed:
            raise ValueError(f"{failed} video(s) could not be removed safely. Reload Library to check remaining files. Details and history retained.")
        return jsonify(removed=len(items))

    @app.post("/admin/season/remove")
    def remove_season():
        series = request.form.get("series", "").strip()
        season = request.form.get("season", "")
        if (request.form.get("confirm") != "remove" or not series or len(series) > 300
                or not re.fullmatch(r"\d{1,4}", season)):
            raise ValueError("Confirm removal and choose a valid series and season")
        with scan_lock, connect(database) as db:
            db.execute("BEGIN IMMEDIATE")
            items = db.execute("""SELECT * FROM media
                WHERE root=? AND series=? AND season=? AND available=1""",
                (settings(db)["videos_path"], series, int(season))).fetchall()
            if not items:
                abort(404)
            failed = remove_files(db, items)
        if failed:
            raise ValueError(f"{failed} video(s) could not be removed safely. Other videos were removed; details and history retained.")
        return redirect(url_for("admin", section="library", notice="Season videos removed. Details and watch history retained."))

    @app.post("/admin/settings")
    def save_settings():
        value = request.form.get("videos_path", "").strip()
        if not value or not Path(value).is_absolute():
            raise ValueError("Choose an absolute video folder path")
        try:
            root = Path(value).resolve(strict=True)
        except OSError as error:
            raise ValueError("The video folder does not exist or is inaccessible") from error
        if not root.is_dir() or not os.access(root, os.R_OK | os.W_OK | os.X_OK):
            raise ValueError("The service must be able to read and publish videos in this folder")
        staging = Path(database).parent / "vibravid" / "downloads"
        if root == staging or root.is_relative_to(staging) or staging.is_relative_to(root):
            raise ValueError("Keep the library separate from the engine's active downloads")
        with connect(database) as db:
            db.execute("BEGIN IMMEDIATE")
            if settings(db).get("videos_path") != str(root):
                db.execute("UPDATE media SET available=0")
                db.execute("DELETE FROM settings WHERE key='last_scan'")
            db.execute("INSERT OR REPLACE INTO settings VALUES('videos_path',?)", (str(root),))
            db.execute("DELETE FROM settings WHERE key='vibravid_url'")
        return redirect(url_for("admin", section="settings", notice="Folder saved. Open Library to scan for files."))

    @app.post("/admin/settings/downloads")
    def save_download_limits():
        downloads, processing = validate_limits(request.form.get("download_limit"), request.form.get("processing_limit"))
        with connect(database) as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('download_limit',?)", (str(downloads),))
            db.execute("INSERT OR REPLACE INTO settings VALUES('processing_limit',?)", (str(processing),))
        return redirect(url_for("admin", section="settings", notice="Limits saved. Restart MyFlix to apply them; current jobs continue with their existing limits."))

    @app.post("/admin/series/<int:series_id>/new-episodes")
    def update_new_episodes(series_id):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400)
        return jsonify(monitor.set_new_episodes(series_id, body.get("enabled")))

    @app.post("/admin/downloads/series/<int:series_id>/<int:season>/<int:episode>")
    def download_library_episode(series_id, season, episode):
        return jsonify(monitor.queue_episode(series_id, season, episode))

    @app.post("/admin/downloads/series")
    def start_series_downloads():
        # Whole-series selections can exceed the default small form budget.
        request.max_content_length = 1024 * 1024
        body = request.get_json()
        if not isinstance(body, dict):
            abort(400)
        return jsonify(monitor.start(body.get("series_id"), body.get("selection"), body.get("only_new"), body.get("source")))

    @app.post("/admin/downloads/retry-failed")
    def retry_failed_downloads():
        try:
            return jsonify(monitor.retry_failed())
        except VibraVidError as error:
            return jsonify(error=str(error)), 502

    @app.route("/admin/vibravid/<action>", methods=["GET", "POST"])
    def downloads_api(action):
        if request.method == "GET":
            if action not in VibraVid.READ:
                abort(405)
            body = None
        else:
            if action not in VibraVid.WRITE and action != "episodes":
                abort(405)
            body = request.get_json()
            if not isinstance(body, dict):
                abort(400)
            if action == "search":
                query = body.get("query")
                site = body.get("site", "__all__")
                if not isinstance(query, str) or not query.strip() or len(query) > 200 or not isinstance(site, str) or len(site) > 100:
                    abort(400, "Enter a search title and provider")
                body = {"query": query.strip(), "site": site}
            elif action in ("seasons", "episodes", "download"):
                if not isinstance(body.get("site"), str) or not body["site"] or not isinstance(body.get("payload"), dict) or not body["payload"]:
                    abort(400, "Select a search result first")
                body = {key: body[key] for key in ("site", "payload", "season", "episodes") if key in body}
                if action == "download" and not body["payload"].get("is_movie"):
                    season = body.get("season", "")
                    episodes = body.get("episodes", "*")
                    if not isinstance(season, str) or not re.fullmatch(r"\d{1,3}", season) or not isinstance(episodes, str) or not re.fullmatch(r"\*|\d{1,4}(?:-\d{1,4})?(?:,\d{1,4}(?:-\d{1,4})?)*", episodes) or len(episodes) > 200:
                        abort(400, "Choose a season and episodes (*, 1-4, or 1,3)")
            else:
                download_id = body.get("download_id")
                if not isinstance(download_id, str) or not download_id or len(download_id) > 200:
                    abort(400, "Select a queued download")
                body = {"download_id": download_id}
        try:
            if action == "download":
                with monitor.download_lock:
                    result = monitor.retries.submit(vibravid, body)
            elif action == "cancel" and body["download_id"].startswith("selection:"):
                result = monitor.cancel_selection(body["download_id"])
            elif action == "cancel" and body["download_id"].startswith(("failed:", "retry:")):
                identity = body["download_id"]
                if not re.fullmatch(r"failed:[0-9a-f]{64}|retry:[0-9]{1,19}", identity):
                    abort(400, "Select a failed download or queued retry")
                with monitor.download_lock:
                    queue = vibravid.call("queue")
                    monitor.reconcile_queue(queue)
                    result = monitor.retries.cancel_local(queue, identity)
            elif action == "cancel":
                with monitor.download_lock:
                    monitor.retries.cancel_pending(vibravid.call("queue"), body["download_id"])
                    result = vibravid.call(action, body)
            elif action == "episodes":
                result = monitor.inspect(body["site"], body["payload"])
            else:
                result = vibravid.call(action, body)
            if action == "queue":
                monitor.reconcile_queue(result)
                result = monitor.retries.present(result)
            return jsonify(result)
        except VibraVidError as error:
            return jsonify(error=str(error)), 502

    @app.post("/admin/scan")
    def scan_library():
        try:
            count = run_scan()
        except OSError as error:
            raise ValueError(str(error)) from error
        return redirect(url_for("admin", section="library", notice=f"Scan complete: {count} videos found."))

    @app.post("/admin/media/<int:media_id>")
    def edit_media(media_id):
        title = request.form.get("title", "").strip()[:300]
        series = request.form.get("series", "").strip()[:300]
        if not title:
            raise ValueError("A title is required")
        def number(key):
            raw = request.form.get(key, "").strip()
            if not raw:
                return None
            if not raw.isdecimal() or len(raw) > 4:
                raise ValueError("Season and episode must be whole numbers from 0 to 9999")
            return int(raw)
        season, episode = number("season"), number("episode")
        if series and (season is None or episode is None):
            raise ValueError("Series need a season and episode number")
        with connect(database) as db:
            result = db.execute("UPDATE media SET title=?,series=?,season=?,episode=?,hidden=? WHERE id=? AND root=?",
                (title, series, season if series else None, episode if series else None,
                 "hidden" in request.form, media_id, settings(db).get("videos_path", "")))
            if not result.rowcount:
                abort(404)
        return redirect(url_for("admin", section="library", notice="Catalog updated."))

    @app.get("/health")
    def health():
        with connect(database) as db:
            db.execute("SELECT 1").fetchone()
        return jsonify(status="ok")

    return app
