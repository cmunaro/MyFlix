"""Install-state preparation and supervision for the managed VibraVid engine."""
import fcntl
import logging
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from pathlib import Path

from .engine_jobs import install_stages, install_tools, read_limits
from .engine_updates import EngineUpdates, snapshot
from .vibravid import VibraVid, VibraVidError

ROOT = Path(__file__).resolve().parent.parent
QUEUE_KEYS = ("active", "scheduled", "pending_tracks")


def prepare(database, release=None):
    import tomlkit

    pin = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["myflix"]["vibravid"]
    source = release / "source" if release else ROOT / ".vibravid"
    if not (source / "GUI" / "webgui" / "wsgi.py").is_file():
        raise RuntimeError("Bundled engine is missing. Run mise run setup first.")
    shared = Path(database).resolve().parent / "vibravid"
    state = release / "state" if release else shared
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = source if release else state / pin["revision"]
    if not runtime.exists():
        with tempfile.TemporaryDirectory(prefix=".prepare-", dir=state) as temporary:
            staged = Path(temporary) / "runtime"
            shutil.copytree(source / "GUI", staged / "GUI", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.sqlite3"))
            staged.rename(runtime)
    conf = state / "Conf"
    conf.mkdir(mode=0o700, exist_ok=True)
    for name in ("config.toml", "login.toml", "domains.json"):
        if not (conf / name).exists() and (source / "Conf" / name).is_file():
            shutil.copyfile(source / "Conf" / name, conf / name)
            (conf / name).chmod(0o600)
    config_path = conf / "config.toml"
    config = tomlkit.parse(config_path.read_text())
    # These settings belong to MyFlix's lifecycle, not a second manual setup.
    config["DEFAULT"]["auto_check_update"] = False
    config["DEFAULT"]["auto_update_binaries"] = False
    config["DOWNLOAD"]["auto_select"] = True
    config["DOWNLOAD"]["thread_count"] = 2
    config["DOWNLOAD"]["write_sidecars"] = True
    config["DOWNLOAD"]["select_video"] = "1080"
    download_limit, processing_limit = read_limits(database)
    config["ARR"]["max_concurrent_downloads"] = download_limit
    config["PROCESS"]["use_live_mux"] = False
    config["DOWNLOAD"]["use_live_decrypt"] = False
    downloads = shared / "downloads"
    downloads.mkdir(exist_ok=True)
    config["OUTPUT"]["root_path"] = str(downloads)
    config["OUTPUT"]["episode_format"] = "%(series_name)/Season %(season:02d)/%(series_name) S%(season:02d)E%(episode:02d) %(episode_name)"
    # The completion adapter publishes before the tracker reports success.
    # Remove the legacy hook so the same video cannot be published twice.
    config["HOOKS"]["post_download"] = [dict(item) for item in config["HOOKS"].get("post_download", [])
                                         if item.get("name") != "myflix-publish"]
    # Atomic writes retain the prior working config if serialization is interrupted.
    temporary = conf / ".config.tmp"
    with temporary.open("w", encoding="utf-8") as output:
        output.write(tomlkit.dumps(config))
        output.flush()
        os.fsync(output.fileno())
    temporary.chmod(0o600)
    temporary.replace(config_path)
    return state, runtime


class ManagedEngine:
    def __init__(self, app):
        self.app = app
        self.process = None
        self.lock = None
        self.updates = None
        self.release = None

    def start(self, stop=None):
        data = Path(self.app.config["DATABASE"]).resolve().parent
        self.lock = (data / "engine.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.lock.close()
            self.lock = None
            raise RuntimeError("Another MyFlix instance is already using this data directory") from error
        try:
            self.updates = EngineUpdates(data / "vibravid", ROOT / ".vibravid")
            self.release = self.updates.active()
            self.app.extensions["vibravid"].on_failure = self.updates.request_check
            if self.launch(self.release, stop):
                return self
        except BaseException:
            self.close()
            raise

    def launch(self, release, stop, *, probe=False):
        database = self.app.config["DATABASE"]
        shared = self.updates.state
        state, runtime = prepare(database, release) if release else prepare(database)
        env = dict(os.environ)
        env.update(VIBRAVID_BASE_PATH=str(state), DJANGO_DB_DIR=str(state),
                   VIBRAVID_OUTPUT_ROOT=str(shared / "downloads"),
                   VIBRAVID_BINARY_DIR=str(shared / "binary"),
                   VIBRAVID_BOT_SECRET=self.app.config["VIBRAVID_SECRET"], MYFLIX_DATABASE=database,
                   VIBRAVID_SKIP_PRE_RUN_HOOKS="1", DJANGO_SETTINGS_MODULE="webgui.settings",
                   ALLOWED_HOSTS="127.0.0.1", PYTHONDONTWRITEBYTECODE="1")
        if release:
            env["PYTHONPATH"] = str(runtime)
        # A dedicated readiness pipe avoids fixed ports, stale ready files,
        # log parsing, and exposing credentials in process arguments.
        reader, writer = os.pipe()
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "myflix.engine", str(runtime), str(writer)],
                cwd=ROOT, env=env, pass_fds=(writer, self.lock.fileno()), start_new_session=True)
            os.close(writer)
            writer = None
            deadline = time.monotonic() + 120
            while not select.select([reader], [], [], 1)[0]:
                if stop is not None and stop.is_set():
                    return False
                if time.monotonic() >= deadline:
                    raise RuntimeError("VibraVid did not become ready; check the service logs")
            address = os.read(reader, 4096).decode().strip()
            if not address or self.process.poll() is not None:
                raise RuntimeError("VibraVid failed during startup; check the service logs")
            if probe:
                candidate = VibraVid(address, self.app.config["VIBRAVID_SECRET"])
                queue = candidate.call("queue")
                if (not candidate.call("sites").get("groups")
                        or not isinstance(candidate.call("status").get("slots"), dict)
                        or any(not isinstance(queue.get(key), list) for key in QUEUE_KEYS)):
                    raise RuntimeError("VibraVid update failed its API checks")
            client = self.app.extensions["vibravid"]
            client.address = address + "/"
            # The supervisor retains the exclusive lock across engine restarts.
            client.instance_id = uuid.uuid4().hex
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)
        installed = release.name if release else "v" + ".".join(map(str, self.updates.bundled_version))
        logging.info("VibraVid engine ready (%s)", installed)
        return True

    def apply_update(self, candidate, stop):
        if candidate == self.release or candidate.name == self.updates.marker("rejected-release"):
            return True
        monitor = self.app.extensions["monitor"]
        if not monitor.download_lock.acquire(blocking=False):
            return False
        try:
            client = self.app.extensions["vibravid"]
            try:
                queue = client.call("queue")
                if any(queue.get(key) != [] for key in QUEUE_KEYS):
                    return False
                if stop.is_set() or client.call("reserve_update", {}).get("reserved") is not True:
                    return False
            except VibraVidError:
                return False
            self.stop_process()
            try:
                previous_state = self.release / "state" if self.release else self.updates.state
                next_state = candidate / "state"
                if next_state.exists():
                    shutil.rmtree(next_state)  # Abandoned state from an uncommitted activation.
                snapshot(previous_state, next_state)
                if stop.is_set() or not self.launch(candidate, stop, probe=True):
                    return True
                self.updates.mark("active-release", candidate.name)
            except Exception:
                self.stop_process()
                logging.exception("VibraVid %s failed validation; restoring the previous release", candidate.name)
                try:
                    self.updates.mark("rejected-release", candidate.name)
                except OSError:
                    logging.exception("Could not record the rejected VibraVid release")
                if not stop.is_set():
                    self.launch(self.release, stop)
                return True
            self.release = candidate
            logging.info("VibraVid updated to %s", candidate.name)
            return True
        finally:
            monitor.download_lock.release()

    def stop_process(self):
        if self.process is not None:
            # Include ffmpeg/download subprocesses, even if the engine exited.
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait()
            self.process = None

    def close(self):
        self.stop_process()
        if self.lock is not None:
            self.lock.close()
            self.lock = None


def serve_engine(runtime, ready_fd):
    runtime = Path(runtime)
    os.chdir(runtime)
    sys.path.insert(0, str(runtime / "GUI"))
    # Migration mode suppresses upstream background workers until schema setup
    # finishes. Run it in a separate process so serving gets normal AppConfig.ready.
    subprocess.run([sys.executable, str(runtime / "GUI" / "manage.py"), "migrate", "--noinput"],
                   check=True, pass_fds=())
    from django.core.wsgi import get_wsgi_application
    from waitress.server import create_server

    download_limit, processing_limit = read_limits(os.environ["MYFLIX_DATABASE"])
    install_tools(Path(os.environ["VIBRAVID_OUTPUT_ROOT"]).parent, processing_limit)
    application = get_wsgi_application()
    scheduler = install_stages(download_limit, processing_limit, database=os.environ["MYFLIX_DATABASE"])
    from .engine_api import install
    install(scheduler)
    server = create_server(application, host="127.0.0.1", port=0, threads=2)
    os.write(ready_fd, f"http://127.0.0.1:{server.effective_port}\n".encode())
    os.close(ready_fd)
    server.run()


if __name__ == "__main__":
    serve_engine(sys.argv[1], int(sys.argv[2]))
