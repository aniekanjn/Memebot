"""Self-updater: checks GitHub for a newer version, installs it and restarts the bot.

Your own files are never touched: .env (settings), memebot.db (trades) and
memebot_state.json (balances, open trades, watchlist).
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from net import get_bytes

log = logging.getLogger("update")

HERE = os.path.dirname(os.path.abspath(__file__))
PROTECTED = {".env", ".git", ".backup", "__pycache__"}
PROTECTED_SUFFIXES = (".db", "_state.json", ".tmp", ".log")


def read_version(folder: str = HERE) -> str:
    try:
        with open(os.path.join(folder, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return "0"


def version_tuple(v: str) -> tuple:
    out = []
    for part in v.strip().split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return tuple(out)


def is_newer(remote: str, local: str) -> bool:
    return version_tuple(remote) > version_tuple(local)


def _protected(rel: str) -> bool:
    first = rel.replace("\\", "/").split("/")[0]
    return first in PROTECTED or rel.endswith(PROTECTED_SUFFIXES)


def install_from_zip(data: bytes, target: str = HERE) -> str:
    """Unpack a GitHub zip over `target`, keeping the user's files. Returns the new version.
    Every Python file is compiled first; if anything is wrong, nothing is changed."""
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if name.startswith("/") or ".." in name.split("/"):
                    raise ValueError("unsafe path in update")
            z.extractall(tmp)
        entries = os.listdir(tmp)
        root = os.path.join(tmp, entries[0]) if len(entries) == 1 and os.path.isdir(os.path.join(tmp, entries[0])) else tmp
        if not os.path.exists(os.path.join(root, "bot.py")) or not os.path.exists(os.path.join(root, "VERSION")):
            raise ValueError("update is missing bot.py or VERSION")

        # Load the new version in a separate Python before touching anything: a version that
        # compiles but crashes on start is refused, so the bot never updates itself into a dead state.
        smoke = subprocess.run(
            [sys.executable, "-c", "import bot"],
            cwd=root, capture_output=True, text=True, timeout=60,
        )
        if smoke.returncode != 0:
            last = (smoke.stderr.strip().splitlines() or ["unknown error"])[-1]
            raise ValueError(f"new version does not start ({last})")

        new_files = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in PROTECTED]
            for fn in filenames:
                rel = os.path.relpath(os.path.join(dirpath, fn), root)
                if _protected(rel):
                    continue
                new_files.append(rel)
                if fn.endswith(".py"):
                    py_compile.compile(os.path.join(dirpath, fn), doraise=True, cfile=os.path.join(tmp, "check.pyc"))

        # back up the current version, then copy the new files over it
        backup = os.path.join(target, ".backup")
        shutil.rmtree(backup, ignore_errors=True)
        os.makedirs(backup, exist_ok=True)
        for rel in new_files:
            src, dst = os.path.join(root, rel), os.path.join(target, rel)
            if os.path.exists(dst):
                os.makedirs(os.path.dirname(os.path.join(backup, rel)), exist_ok=True)
                shutil.copy2(dst, os.path.join(backup, rel))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        for script in ("start.command", "android-install.sh"):
            p = os.path.join(target, script)
            if os.path.exists(p):
                os.chmod(p, 0o755)
        return read_version(root)


class Updater:
    def __init__(self, repo: str, branch: str = "main", auto: bool = True, check_min: float = 10):
        self.repo = repo
        self.branch = branch
        self.auto = auto
        self.check_min = check_min
        self.local = read_version()
        self.remote: str | None = None
        self.last_check: float | None = None
        self.status = "Not checked yet"
        self.installing = False
        self.on_before_restart = None  # set by the bot: saves state

    @property
    def available(self) -> bool:
        return bool(self.remote) and is_newer(self.remote, self.local)

    async def check(self) -> bool:
        if not self.repo:
            self.status = "Updates are switched off (no repository set)"
            return False
        url = f"https://raw.githubusercontent.com/{self.repo}/{self.branch}/VERSION?t={int(time.time())}"
        status, data = await get_bytes(url, timeout=15)
        self.last_check = time.time()
        if status != 200 or not data:
            self.status = f"Could not check for updates (status {status})"
            return False
        self.remote = data.decode(errors="replace").strip()
        self.status = f"Update available: version {self.remote}" if self.available else "Up to date"
        return self.available

    async def install(self) -> tuple[bool, str]:
        if self.installing:
            return False, "Already installing"
        self.installing = True
        try:
            url = f"https://codeload.github.com/{self.repo}/zip/refs/heads/{self.branch}"
            status, data = await get_bytes(url, timeout=60)
            if status != 200 or not data:
                self.status = f"Download failed (status {status})"
                return False, self.status
            new_version = await asyncio.to_thread(install_from_zip, data)
        except Exception as e:
            self.status = f"Update failed, nothing was changed: {e}"
            log.warning(self.status)
            return False, self.status
        finally:
            self.installing = False
        self.status = f"Installed version {new_version}. Restarting…"
        log.info("Updated from %s to %s. Restarting.", self.local, new_version)
        return True, self.status

    def restart(self):
        if self.on_before_restart:
            try:
                self.on_before_restart()
            except Exception as e:
                log.warning("Could not save before restart: %s", e)
        logging.shutdown()
        os.chdir(HERE)
        os.execv(sys.executable, [sys.executable, os.path.join(HERE, "bot.py")])

    async def loop(self):
        await asyncio.sleep(20)  # let the bot settle first
        while True:
            try:
                if await self.check() and self.auto:
                    ok, _ = await self.install()
                    if ok:
                        await asyncio.sleep(1)
                        self.restart()
            except Exception as e:
                log.warning("Update check failed: %s", e)
            await asyncio.sleep(self.check_min * 60)

    def info(self) -> dict:
        return {"local": self.local, "remote": self.remote, "available": self.available, "auto": self.auto,
                "status": self.status, "last_check": self.last_check, "repo": self.repo}
