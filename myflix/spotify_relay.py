"""One on-demand Spotify receiver and browser audio stream for the household TV."""

import hmac
import os
import select
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path


class RelayBusy(Exception):
    pass


@dataclass
class Playback:
    grant: str
    ticket: str
    receiver: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    commands: deque = field(default_factory=deque)
    status: dict = field(default_factory=dict)
    last_seen: float = field(default_factory=time.monotonic)
    stream: int | None = None
    blocked_stream: int = -1
    epoch: int = 0
    audio_env: dict | None = None
    stopped: threading.Event = field(default_factory=threading.Event)


class SpotifyRelay:
    def __init__(self, data, receiver_url, certificate, logger):
        self.home = Path(data) / "spotify-relay"
        self.receiver_url = receiver_url
        self.certificate = certificate
        self.logger = logger
        self.tools = {name: shutil.which(name) for name in ("chromium", "pulseaudio", "parec", "lame", "certutil")}
        self.lock = threading.Condition()
        self.stream_requests = threading.BoundedSemaphore(2)
        self.playback = None

    @property
    def available(self):
        return all(self.tools.values()) and bool(self.certificate and Path(self.certificate).is_file())

    def control(self, grant, ticket, action, value, epoch):
        with self.lock:
            playback = self.playback
            if playback and playback.ticket != ticket:
                raise RelayBusy()
            if not playback:
                if action not in ("play", "prepare"):
                    return
                playback = self.playback = Playback(grant, ticket)
                threading.Thread(target=self._run, args=(playback,), daemon=True).start()
            if playback.grant != grant or playback.stopped.is_set():
                raise RelayBusy()
            if action == "close":
                playback.stopped.set()
            elif action == "prepare":
                playback.last_seen = time.monotonic()
            else:
                if epoch < playback.epoch:
                    return
                if len(playback.commands) >= 24:
                    raise RelayBusy()
                if action in ("play", "resume", "pause", "seek", "skip"):
                    playback.epoch = epoch
                if action == "pause":
                    playback.blocked_stream = epoch
                playback.commands.append({"action": action, "value": value, "epoch": epoch})
                playback.last_seen = time.monotonic()
            self.lock.notify_all()

    def status(self, grant, ticket):
        with self.lock:
            playback = self.playback
            if not playback or playback.grant != grant or playback.ticket != ticket:
                return None
            playback.last_seen = time.monotonic()
            return dict(playback.status)

    def receiver_grant(self, secret):
        with self.lock:
            playback = self.playback
            if playback and not playback.stopped.is_set() and hmac.compare_digest(playback.receiver, secret):
                return playback.grant
            return None

    def exchange(self, secret, updates):
        with self.lock:
            playback = self.playback
            if not playback or playback.stopped.is_set() or not hmac.compare_digest(playback.receiver, secret):
                return None
            if not playback.status:
                self.logger.info("Spotify Pi receiver connected to MyFlix")
            playback.status.update(updates)
            commands = list(playback.commands)
            playback.commands.clear()
            return commands

    def stop(self, grant=None):
        with self.lock:
            playback = self.playback
            if playback and (grant is None or playback.grant == grant):
                playback.stopped.set()
                self.lock.notify_all()

    def _trust_certificate(self, env):
        nss = self.home / ".pki" / "nssdb"
        nss.mkdir(parents=True, exist_ok=True)
        database = f"sql:{nss}"
        certutil = self.tools["certutil"]
        if not (nss / "cert9.db").exists():
            subprocess.run([certutil, "-N", "--empty-password", "-d", database], env=env, check=True, timeout=5)
        if subprocess.run([certutil, "-L", "-d", database, "-n", "MyFlix LAN"], env=env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
            subprocess.run([certutil, "-D", "-d", database, "-n", "MyFlix LAN"], env=env, check=True, timeout=5)
        subprocess.run([certutil, "-A", "-d", database, "-n", "MyFlix LAN", "-t", "C,,",
                        "-i", self.certificate], env=env, check=True, timeout=5)

    def _run(self, playback):
        pulse = browser = runtime = None
        try:
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            runtime = tempfile.TemporaryDirectory(prefix="myflix-spotify-")
            pulse_runtime = Path(runtime.name) / "pulse"
            pulse_runtime.mkdir(mode=0o700)
            socket = pulse_runtime / "native"
            env = {**os.environ, "HOME": str(self.home), "XDG_RUNTIME_DIR": runtime.name,
                   "PULSE_RUNTIME_PATH": str(pulse_runtime), "PULSE_SERVER": f"unix:{socket}",
                   "PULSE_SINK": "myflix_spotify"}
            self._trust_certificate(env)
            pulse = subprocess.Popen([self.tools["pulseaudio"], "-n", "--daemonize=no", "--exit-idle-time=-1",
                                      f"--load=module-native-protocol-unix socket={socket}",
                                      "--load=module-null-sink sink_name=myflix_spotify"], env=env)
            for _ in range(60):
                if playback.stopped.is_set():
                    return
                if socket.is_socket():
                    break
                if pulse.poll() is not None:
                    raise RuntimeError("The Spotify audio sink exited")
                time.sleep(.1)
            else:
                raise RuntimeError("The Spotify audio sink did not start")
            with self.lock:
                playback.audio_env = env
                self.lock.notify_all()
            browser = subprocess.Popen([
                self.tools["chromium"], "--headless=new", "--disable-gpu", "--disable-setuid-sandbox",
                "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
                "--disable-background-networking",
                "--autoplay-policy=no-user-gesture-required", f"--user-data-dir={self.home / 'browser'}",
                self.receiver_url + "#" + playback.receiver,
            ], env=env, start_new_session=True)
            self.logger.info("Started the Spotify Pi receiver")
            while not playback.stopped.wait(1):
                with self.lock:
                    idle = time.monotonic() - playback.last_seen > 90
                if idle:
                    break
                if browser.poll() is not None or pulse.poll() is not None:
                    raise RuntimeError("The Pi Spotify player exited")
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self.logger.exception("Spotify relay failed to start or stopped unexpectedly")
        finally:
            playback.stopped.set()
            for process in (browser, pulse):
                self._terminate(process)
            if runtime:
                runtime.cleanup()
            with self.lock:
                self.playback = None
                self.lock.notify_all()

    @staticmethod
    def _terminate(process):
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def audio(self, ticket, epoch):
        if not self.stream_requests.acquire(blocking=False):
            return
        try:
            yield from self._audio(ticket, epoch)
        finally:
            self.stream_requests.release()

    def _audio(self, ticket, epoch):
        with self.lock:
            def available():
                playback = self.playback
                return (playback and playback.ticket == ticket and playback.epoch == epoch and
                        not playback.stopped.is_set() and playback.audio_env and
                        playback.stream is None and playback.blocked_stream != epoch)

            if not self.lock.wait_for(available, timeout=15):
                return
            playback = self.playback
            playback.stream = epoch
        source = encoder = None
        try:
            capture = [self.tools["parec"], "--device=myflix_spotify.monitor", "--raw", "--format=s16le", "--latency-msec=100"]
            meter = subprocess.Popen(capture + ["--rate=8000", "--channels=1"], env=playback.audio_env,
                                     stdout=subprocess.PIPE, bufsize=0)
            try:
                deadline = time.monotonic() + 70
                audible = 0
                while not playback.stopped.is_set() and playback.epoch == epoch and time.monotonic() < deadline:
                    if not select.select([meter.stdout], [], [], .25)[0]:
                        continue
                    chunk = meter.stdout.read(1600)
                    if not chunk:
                        return
                    samples = array("h", chunk[:len(chunk) // 2 * 2])
                    audible = audible + len(chunk) if sum(s * s for s in samples) >= len(samples) * 70 ** 2 else 0
                    if audible >= 6400:
                        break
                else:
                    if not playback.stopped.is_set() and playback.epoch == epoch:
                        self.logger.info("Spotify Pi receiver produced no audio before the stream deadline")
                    return
            finally:
                self._terminate(meter)
            source = subprocess.Popen(capture + ["--rate=44100", "--channels=2"], env=playback.audio_env,
                                      stdout=subprocess.PIPE)
            encoder = subprocess.Popen([self.tools["lame"], "--silent", "-r", "-s", "44.1", "--bitwidth", "16",
                                        "--signed", "--little-endian", "-m", "j", "-b", "96", "--flush", "-", "-"],
                                       stdin=source.stdout, stdout=subprocess.PIPE)
            source.stdout.close()
            self.logger.info("Started the Spotify Pi audio stream")
            while not playback.stopped.is_set() and playback.epoch == epoch:
                chunk = encoder.stdout.read1(4096)
                if not chunk:
                    break
                yield chunk
        finally:
            self._terminate(encoder)
            self._terminate(source)
            with self.lock:
                playback.stream = None
                self.lock.notify_all()
