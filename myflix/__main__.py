import logging
import os
import signal
import threading
import time

from waitress import create_server

from .app import create_app
from .engine import ManagedEngine
from .lan_https import LanHTTPS


def main():
    logging.basicConfig(level=logging.INFO)
    bind = os.environ.get("MYFLIX_HOST", "0.0.0.0")
    https_host = os.environ.get("MYFLIX_HTTPS_HOST")
    public_url = os.environ.get("MYFLIX_PUBLIC_URL")
    https = None
    config = {}
    if https_host:
        https = LanHTTPS(os.environ.get("MYFLIX_DATA", "data"), https_host,
                         int(os.environ.get("MYFLIX_HTTPS_PORT", "8443")))
        public_url = (public_url or https.origin).rstrip("/").removesuffix(":443")
        callback = public_url + "/spotify/callback"
        redirect_uri = os.environ.get("SPOTIFY_REDIRECT_URI") or callback
        config["SPOTIFY_REDIRECT_URI"] = redirect_uri
        if redirect_uri == callback:
            config["SPOTIFY_LAN_CA_FILE"] = str(https.ca_file)
            config["SPOTIFY_RELAY_LOOPBACK_PORT"] = https.port if bind in ("0.0.0.0", "127.0.0.1") else ""
        # Generate the public CA before registering Spotify's receiver.
        adapter = https.prepare_certificate()
    app = create_app(config)
    stop = threading.Event()
    ready = app.extensions["startup_ready"] = threading.Event()
    scan_ready = threading.Event()
    engine = ManagedEngine(app)
    engine_worker = None
    credits_worker = None
    https_server = None
    https_worker = None
    service_failure = None

    def terminate(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)

    def index():
        while not stop.is_set():
            try:
                app.extensions["scan"]()
                scan_ready.set()
            except Exception:
                logging.exception("Library scan failed; will retry in 60 seconds")
            stop.wait(60)

    def start_services():
        nonlocal service_failure
        try:
            engine.start(stop)
            if stop.is_set():
                return
            start_workers()
            ready.set()
            updates = engine.updates
            if os.environ.get("MYFLIX_VIBRAVID_AUTO_UPDATE", "1") != "0":
                threading.Thread(target=updates.check, args=(stop,), name="engine-updates", daemon=True).start()
            candidate = None
            next_attempt = 0
            while not stop.wait(1):
                if https_server:
                    if not https_worker.is_alive():
                        raise RuntimeError("The MyFlix HTTPS listener exited")
                    https.renew(https_server)
                if engine.process.poll() is not None:
                    raise RuntimeError("VibraVid download engine exited")
                if candidate is None and not updates.pending.empty():
                    candidate = updates.pending.get_nowait()
                if candidate is not None and time.monotonic() >= next_attempt:
                    if engine.apply_update(candidate, stop):
                        candidate = None
                    next_attempt = time.monotonic() + 60
        except Exception as error:
            service_failure = error
            if not stop.is_set():
                os.kill(os.getpid(), signal.SIGTERM)

    def start_workers():
        nonlocal credits_worker
        threading.Thread(target=index, name="library-index", daemon=True).start()
        credits_worker = threading.Thread(target=app.extensions["credits"].run, args=(stop,),
                                          name="credits-analysis", daemon=True)
        credits_worker.start()
        threading.Thread(target=app.extensions["artwork"].run, args=(stop,), name="artwork-cache", daemon=True).start()
        threading.Thread(target=app.extensions["metadata"].run, args=(stop,), name="title-metadata", daemon=True).start()
        threading.Thread(target=app.extensions["discovery"].run, args=(stop,), name="discovery-cache", daemon=True).start()
        threading.Thread(target=app.extensions["monitor"].run, args=(stop, scan_ready), name="series-monitor", daemon=True).start()

    try:
        if https:
            https_server = https.server(app, bind, adapter)
            https_server.prepare()
            https_worker = threading.Thread(target=https_server.serve, name="https-listener")
            https_worker.start()
        server = create_server(app, host=bind,
                               port=int(os.environ.get("MYFLIX_PORT", "8090")), threads=4,
                               trusted_proxy="127.0.0.1", trusted_proxy_headers={"forwarded"})
        if relay := app.extensions.get("spotify_relay"):
            if grant := app.extensions["spotify_relay_grant"]():
                relay.warm(grant)
        engine_worker = threading.Thread(target=start_services, name="engine-monitor", daemon=True)
        engine_worker.start()
        if public_url:
            logging.getLogger("myflix").info("Open MyFlix at %s", public_url)
        else:
            server.print_listen("Serving on http://{}:{}")
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if relay := app.extensions.get("spotify_relay"):
            relay.stop()
        if engine_worker is not None and engine_worker.ident is not None:
            engine_worker.join()
        if https_server is not None:
            https_server.stop()
        if https_worker is not None and https_worker.ident is not None:
            https_worker.join()
        if credits_worker is not None:
            credits_worker.join(timeout=5)
        engine.close()
    if service_failure is not None:
        raise service_failure


if __name__ == "__main__":
    main()
