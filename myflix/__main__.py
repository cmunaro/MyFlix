import logging
import os
import signal
import threading
import time

from waitress import create_server

from .app import create_app
from .engine import ManagedEngine


def main():
    logging.basicConfig(level=logging.INFO)
    app = create_app()
    stop = threading.Event()
    ready = app.extensions["startup_ready"] = threading.Event()
    scan_ready = threading.Event()
    engine = ManagedEngine(app)
    engine_worker = None
    credits_worker = None
    engine_failure = None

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
        nonlocal engine_failure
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
                if engine.process.poll() is not None:
                    raise RuntimeError("VibraVid download engine exited")
                if candidate is None and not updates.pending.empty():
                    candidate = updates.pending.get_nowait()
                if candidate is not None and time.monotonic() >= next_attempt:
                    if engine.apply_update(candidate, stop):
                        candidate = None
                    next_attempt = time.monotonic() + 60
        except Exception as error:
            engine_failure = error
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
        server = create_server(app, host=os.environ.get("MYFLIX_HOST", "0.0.0.0"),
                               port=int(os.environ.get("MYFLIX_PORT", "8090")), threads=4,
                               trusted_proxy="127.0.0.1", trusted_proxy_headers={"forwarded"})
        if relay := app.extensions.get("spotify_relay"):
            if grant := app.extensions["spotify_relay_grant"]():
                relay.warm(grant)
        engine_worker = threading.Thread(target=start_services, name="engine-monitor", daemon=True)
        engine_worker.start()
        if public_url := os.environ.get("MYFLIX_PUBLIC_URL"):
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
        if credits_worker is not None:
            credits_worker.join(timeout=5)
        engine.close()
    if engine_failure is not None:
        raise engine_failure


if __name__ == "__main__":
    main()
