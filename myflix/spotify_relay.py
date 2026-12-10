"""One warm Spotify receiver and one audio stream for the household TV."""

import hmac
import json
import os
import re
import select
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def register_widevine(profile, package=Path("/opt/WidevineCdm")):
    """Point Chromium's profile at the distro Widevine package when needed."""
    manifest = package / "manifest.json"
    platform_files = package / "_platform_specific"
    if not manifest.is_file() or not platform_files.is_dir():
        return
    components = profile.resolve() / "WidevineCdm"
    hint = components / "latest-component-updated-widevine-cdm"
    if hint.exists():
        return
    version = json.loads(manifest.read_text())["version"]
    if not re.fullmatch(r"\d+(?:\.\d+)+", version):
        raise ValueError("Invalid Widevine package version")
    installed = components / version
    installed.mkdir(mode=0o700, parents=True, exist_ok=True)
    for source in (manifest, platform_files):
        target = installed / source.name
        if not target.exists():
            target.symlink_to(source.resolve())
    with hint.open("x", encoding="utf-8") as output:
        json.dump({"Path": str(installed)}, output)


class RelayBusy(Exception):
    pass


@dataclass
class Playback:
    grant: str
    ticket: str | None = None
    receiver: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    commands: deque = field(default_factory=deque)
    status: dict = field(default_factory=dict)
    last_seen: float = field(default_factory=time.monotonic)
    stream: tuple[str, int] | None = None
    capture: tuple[str, int] | None = None
    blocked_stream: int = -1
    epoch: int = 0
    generation: int = 0
    audio_env: dict | None = None
    stopped: threading.Event = field(default_factory=threading.Event)
    last_receiver_report: float = field(default_factory=time.monotonic)
    not_ready_since: float | None = None
    was_ready: bool = False


class SpotifyRelay:
    def __init__(self, data, receiver_url, certificate, logger, valid_grant, *, loopback_port=""):
        self.home = Path(data) / "spotify-relay"
        self.receiver_url = receiver_url
        self.loopback_port = int(loopback_port) if loopback_port else None
        if self.loopback_port is not None and not 1 <= self.loopback_port <= 65535:
            raise ValueError("Invalid Spotify receiver loopback port")
        self.certificate = certificate
        self.logger = logger
        self.valid_grant = valid_grant
        self.tools = {name: shutil.which(name) for name in ("chromium", "pulseaudio", "parec", "lame", "certutil")}
        self.lock = threading.Condition()
        self.stream_requests = threading.BoundedSemaphore(2)
        self.playback = None
        self.preferred_grant = None

    @property
    def available(self):
        return all(self.tools.values()) and bool(
            self.certificate and (self.loopback_port or Path(self.certificate).is_file()))

    def _wait_for_https(self, stopped):
        deadline = time.monotonic() + 150
        while not stopped.is_set() and time.monotonic() < deadline:
            if Path(self.certificate).is_file():
                try:
                    with socket.create_connection(("127.0.0.1", self.loopback_port), timeout=1):
                        return True
                except OSError:
                    pass
            stopped.wait(1)
        if stopped.is_set():
            return False
        raise TimeoutError("The local Spotify HTTPS listener did not become ready")

    def warm(self, grant):
        with self.lock:
            playback = self.playback
            if playback and playback.grant != grant:
                if playback.ticket is not None:
                    raise RelayBusy()
                playback.stopped.set()
            self.preferred_grant = grant
            if playback is None:
                playback = self.playback = Playback(grant)
                threading.Thread(target=self._run, args=(playback,), daemon=True).start()
            self.lock.notify_all()

    def _release(self, playback):
        playback.generation += 1
        playback.commands.clear()
        playback.commands.append({"action": "pause", "value": None, "epoch": 0, "generation": playback.generation})
        playback.ticket = None
        playback.epoch = 0
        playback.blocked_stream = -1
        playback.status = {key: value for key, value in playback.status.items() if key in ("ready", "fatal")}

    def control(self, grant, ticket, action, value, epoch, audio_required=False, resume_uri=None):
        with self.lock:
            if not self.valid_grant(grant):
                raise RelayBusy()
            position = None
            previous = self.playback
            if action == "resume" and resume_uri and (not previous or previous.ticket is None):
                # The TV may have lost its control lease while the browser and account stayed warm.
                action, value, position = "play", resume_uri, value
            if action in ("prepare", "play"):
                self.warm(grant)
            if action == "prepare":
                return
            playback = self.playback
            if not playback or playback.grant != grant or playback.stopped.is_set():
                if action == "close":
                    return
                raise RelayBusy()
            if playback.ticket is None and action == "play":
                playback.ticket = ticket
                playback.generation += 1
            if playback.ticket != ticket:
                if action == "close":
                    return
                raise RelayBusy()
            if action == "close":
                self._release(playback)
            else:
                if epoch < playback.epoch:
                    return
                if len(playback.commands) >= 24:
                    raise RelayBusy()
                if action in ("play", "resume", "pause", "seek", "skip"):
                    playback.epoch = epoch
                    playback.status.pop("stream_epoch", None)
                if action == "pause":
                    playback.blocked_stream = epoch
                command = {"action": action, "value": value, "epoch": epoch,
                           "generation": playback.generation, "audio_required": audio_required}
                if position is not None:
                    command["position"] = position
                playback.commands.append(command)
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
            playback.last_receiver_report = time.monotonic()
            if updates.get("ready") is True:
                if not playback.status.get("ready"):
                    self.logger.info("Spotify Pi receiver is ready to play")
                playback.was_ready = True
                playback.not_ready_since = None
            elif playback.was_ready and playback.not_ready_since is None:
                playback.not_ready_since = playback.last_receiver_report
            if updates.get("generation") == playback.generation:
                playback.status.update(updates)
            else:
                for key in ("ready", "fatal"):
                    if key in updates:
                        playback.status[key] = updates[key]
            commands = []
            while playback.commands:
                command = playback.commands[0]
                if command.get("audio_required"):
                    if command["epoch"] != playback.epoch:
                        playback.commands.popleft()
                        continue
                    if playback.capture != (playback.ticket, command["epoch"]):
                        break
                commands.append({key: value for key, value in playback.commands.popleft().items()
                                 if key != "audio_required"})
            return commands

    def stop(self, grant=None):
        with self.lock:
            if grant is None or self.preferred_grant == grant:
                self.preferred_grant = None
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
            if self.loopback_port and not self._wait_for_https(playback.stopped):
                return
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
            # The server owns the Spotify grant. A fresh profile avoids
            # Chromium singleton locks surviving a container replacement.
            profile = Path(runtime.name) / "browser"
            register_widevine(profile)
            routing = []
            if self.loopback_port:
                # Connect locally while retaining the public HTTPS origin and certificate.
                origin = urlsplit(self.receiver_url).netloc
                routing.append(f"--host-resolver-rules=MAP {origin} 127.0.0.1:{self.loopback_port}")
            browser = subprocess.Popen([
                self.tools["chromium"], "--headless=new", "--disable-gpu", "--disable-setuid-sandbox",
                "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
                "--disable-background-networking",
                "--autoplay-policy=no-user-gesture-required", f"--user-data-dir={profile}",
                *routing,
                self.receiver_url + "#" + playback.receiver,
            ], env=env, start_new_session=True)
            self.logger.info("Started the Spotify Pi receiver")
            last_grant_check = time.monotonic()
            while not playback.stopped.wait(1):
                now = time.monotonic()
                with self.lock:
                    if playback.ticket and now - playback.last_seen > 45:
                        self._release(playback)
                        self.lock.notify_all()
                    fatal = playback.status.get("fatal") is True
                    stalled = now - playback.last_receiver_report > 95
                    disconnected = playback.not_ready_since and now - playback.not_ready_since > 20
                if now - last_grant_check > 60:
                    last_grant_check = now
                    if not self.valid_grant(playback.grant):
                        self.stop(playback.grant)
                        break
                if fatal:
                    raise RuntimeError("The Spotify receiver reported a fatal error")
                if stalled or disconnected:
                    raise RuntimeError("The Spotify receiver stopped reporting a ready device")
                if browser.poll() is not None or pulse.poll() is not None:
                    raise RuntimeError("The Pi Spotify player exited")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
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
                if self.preferred_grant:
                    retry = threading.Timer(10, self._restart)
                    retry.daemon = True
                    retry.start()

    def _restart(self):
        with self.lock:
            if self.playback is None and self.preferred_grant and self.valid_grant(self.preferred_grant):
                self.warm(self.preferred_grant)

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
        started = time.monotonic()
        with self.lock:
            def available():
                playback = self.playback
                return (playback and playback.ticket == ticket and playback.epoch == epoch and
                        not playback.stopped.is_set() and playback.audio_env and
                        playback.stream is None and playback.blocked_stream != epoch)

            if not self.lock.wait_for(available, timeout=15):
                return
            playback = self.playback
            playback.stream = (ticket, epoch)
        source = encoder = None
        feeder = None
        try:
            def current():
                return playback.ticket == ticket and playback.epoch == epoch and not playback.stopped.is_set()

            source = subprocess.Popen([self.tools["parec"], "--device=myflix_spotify.monitor", "--raw",
                                       "--format=s16le", "--latency-msec=40", "--rate=44100", "--channels=2"],
                                      env=playback.audio_env, stdout=subprocess.PIPE, bufsize=0)
            # Detect the opening sound in the same capture that feeds the MP3 encoder.
            # Keep its initial samples instead of opening a second capture after the song starts.
            opening = deque(maxlen=6)
            deadline = time.monotonic() + 70
            while current() and time.monotonic() < deadline:
                if not select.select([source.stdout], [], [], .25)[0]:
                    continue
                chunk = source.stdout.read(7056)
                if not chunk:
                    return
                if playback.capture != (ticket, epoch):
                    with self.lock:
                        if current():
                            playback.capture = (ticket, epoch)
                opening.append(chunk)
                samples = array("h", chunk[:len(chunk) // 2 * 2])
                if samples and sum(s * s for s in samples) >= len(samples) * 70 ** 2:
                    break
            else:
                if current():
                    self.logger.info("Spotify Pi receiver produced no audio before the stream deadline")
                return
            encoder = subprocess.Popen([self.tools["lame"], "--silent", "-r", "-s", "44.1", "--bitwidth", "16",
                                        "--signed", "--little-endian", "-m", "j", "-b", "96", "--flush", "-", "-"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE)

            def feed():
                try:
                    for chunk in opening:
                        encoder.stdin.write(chunk)
                    while current():
                        chunk = source.stdout.read(7056)
                        if not chunk:
                            break
                        encoder.stdin.write(chunk)
                except (BrokenPipeError, OSError):
                    pass
                finally:
                    try:
                        encoder.stdin.close()
                    except BrokenPipeError:
                        pass

            feeder = threading.Thread(target=feed, daemon=True)
            feeder.start()
            chunk = encoder.stdout.read1(4096)
            if not chunk or not current():
                return
            with self.lock:
                if current():
                    playback.status["stream_epoch"] = epoch
            self.logger.info("Started the Spotify Pi audio stream (%.2fs from request)",
                             time.monotonic() - started)
            while chunk and current():
                yield chunk
                chunk = encoder.stdout.read1(4096)
        finally:
            self._terminate(encoder)
            self._terminate(source)
            if feeder:
                feeder.join(timeout=1)
            with self.lock:
                if playback.stream == (ticket, epoch):
                    playback.stream = None
                if playback.capture == (ticket, epoch):
                    playback.capture = None
                self.lock.notify_all()
