"""Stage stable VibraVid releases without changing MyFlix's locked dependencies."""
import json
import logging
import re
import sqlite3
import tarfile
import tempfile
import time
import threading
import tomllib
from contextlib import closing
from pathlib import Path, PurePosixPath
from queue import Queue
from shutil import copy2, copytree
from urllib.request import Request, build_opener

from .vibravid import NoRedirect

CHECK_INTERVAL = 24 * 60 * 60
FAILURE_CHECK_INTERVAL = 60 * 60
MAX_ARCHIVE = 48 * 1024 * 1024
MAX_EXTRACTED = 96 * 1024 * 1024
TAG = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
RELEASE_FILES = ("VibraVid", "GUI", "Conf", "requirements.txt", "pyproject.toml")


def version(tag):
    return tuple(map(int, tag[1:].split("."))) if TAG.fullmatch(tag) else ()


def request(url):
    return build_opener(NoRedirect()).open(Request(url, headers={"User-Agent": "MyFlix"}), timeout=5)


def extract(archive, target):
    size = 0
    with tarfile.open(fileobj=archive, mode="r|gz") as source:
        for item in source:
            size += item.size
            if size > MAX_EXTRACTED:
                raise ValueError("VibraVid release archive is too large")
            parts = PurePosixPath(item.name).parts
            if len(parts) < 2 or parts[1] not in RELEASE_FILES:
                continue
            if not (item.isfile() or item.isdir()) or ".." in parts:
                raise ValueError("Unexpected entry in the VibraVid release archive")
            item = item.replace(name="/".join(parts[1:]))
            source.extract(item, target, filter="data")


def compatible(source, bundled, tag):
    if not (source / "GUI" / "webgui" / "wsgi.py").is_file() or not (source / "VibraVid" / "__init__.py").is_file():
        raise ValueError("VibraVid release is missing its engine source")
    current = tomllib.loads((bundled / "pyproject.toml").read_text())
    candidate = tomllib.loads((source / "pyproject.toml").read_text())
    if candidate["project"]["version"] != tag[1:]:
        raise ValueError("VibraVid release version does not match its tag")
    dependency_keys = ("requires-python", "dependencies", "optional-dependencies", "dynamic")
    current_hooks = current.get("tool", {}).get("hatch", {}).get("metadata", {}).get("hooks")
    candidate_hooks = candidate.get("tool", {}).get("hatch", {}).get("metadata", {}).get("hooks")
    if (any(candidate["project"].get(key) != current["project"].get(key) for key in dependency_keys)
            or candidate_hooks != current_hooks
            or any((source / file).read_bytes() != (bundled / file).read_bytes()
                   for file in ("requirements.txt", "GUI/requirements.txt"))):
        raise ValueError("VibraVid release changes the locked Python requirements")


def snapshot(current, target):
    """Copy durable engine state before letting the new release migrate it."""
    target.mkdir(mode=0o700)
    if (current / "Conf").is_dir():
        copytree(current / "Conf", target / "Conf")
    for relative in (".django_secret_key", ".cache/history_gui.json"):
        if (current / relative).is_file():
            path = target / relative
            path.parent.mkdir(mode=0o700, exist_ok=True)
            copy2(current / relative, path)
    if (current / "db.sqlite3").is_file():
        with closing(sqlite3.connect((current / "db.sqlite3").as_uri() + "?mode=ro", uri=True)) as original:
            with closing(sqlite3.connect(target / "db.sqlite3")) as backup:
                original.backup(backup)


class EngineUpdates:
    def __init__(self, state, bundled):
        self.state = state
        self.bundled = bundled
        self.releases = state / "releases"
        self.pending = Queue(maxsize=1)
        self.wake = threading.Event()
        self.last_check = 0.0
        self.bundled_version = version("v" + tomllib.loads((bundled / "pyproject.toml").read_text())["project"]["version"])

    def marker(self, name):
        path = self.state / name
        return path.read_text().strip() if path.is_file() else ""

    def mark(self, name, tag):
        temporary = self.state / (name + ".tmp")
        temporary.write_text(tag + "\n")
        temporary.replace(self.state / name)

    def active(self):
        tag = self.marker("active-release")
        if not tag:
            return None
        if not version(tag):
            raise RuntimeError("The active VibraVid release marker is invalid")
        if version(tag) <= self.bundled_version:
            return None  # A rebuilt image already ships this release or a newer one.
        release = self.releases / tag
        if not (release / "source" / "GUI" / "webgui" / "wsgi.py").is_file() or not (release / "state").is_dir():
            raise RuntimeError(f"Active VibraVid release {tag} is missing from the data directory")
        return release

    def stage(self, stop):
        with request("https://api.github.com/repos/AstraeLabs/VibraVid/releases/latest") as response:
            raw = response.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            raise ValueError("VibraVid release metadata is too large")
        release = json.loads(raw)
        tag = release["tag_name"]
        installed = max(self.bundled_version, version(self.marker("active-release")))
        if (stop.is_set() or release.get("draft") or release.get("prerelease") or version(tag) <= installed
                or tag == self.marker("rejected-release")):
            return None
        self.releases.mkdir(mode=0o700, exist_ok=True)
        destination = self.releases / tag
        if destination.is_dir():
            return destination
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=self.releases) as directory:
            source = Path(directory) / "release" / "source"
            # Download to disk to keep peak RAM bounded on the Pi.
            with tempfile.TemporaryFile(dir=self.releases) as archive:
                deadline = time.monotonic() + 60
                url = f"https://codeload.github.com/AstraeLabs/VibraVid/tar.gz/refs/tags/{tag}"
                with request(url) as response:
                    while chunk := response.read(64 * 1024):
                        if stop.is_set():
                            return None
                        if time.monotonic() >= deadline or archive.tell() + len(chunk) > MAX_ARCHIVE:
                            raise ValueError("VibraVid release download exceeded its time or size limit")
                        archive.write(chunk)
                archive.seek(0)
                source.mkdir(parents=True)
                extract(archive, source)
            try:
                compatible(source, self.bundled, tag)
            except ValueError:
                self.mark("rejected-release", tag)
                raise
            source.parent.rename(destination)
        logging.info("VibraVid %s staged for the next idle download queue", tag)
        return destination

    def request_check(self):
        """Look for a fixed release soon after the engine fails, at most hourly."""
        if time.monotonic() - self.last_check >= FAILURE_CHECK_INTERVAL:
            self.wake.set()

    def check(self, stop):
        while not stop.is_set():
            self.last_check = time.monotonic()
            self.wake.clear()
            try:
                if self.pending.empty() and (release := self.stage(stop)):
                    self.pending.put_nowait(release)
            except Exception:
                logging.warning("Could not stage a VibraVid update", exc_info=True)
            self.wake.wait(CHECK_INTERVAL)
