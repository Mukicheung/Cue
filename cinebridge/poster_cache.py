"""Bounded disk cache owned by one Cue instance. Only numeric JPGs are evictable."""
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from contextlib import suppress

LIMIT = 200 * 1024**2
RESERVE = 1024**3


class PosterCache:
    def __init__(self, directory, limit=LIMIT, reserve=RESERVE):
        self.directory = directory
        self.limit = limit
        self.reserve = reserve
        self.lock = threading.Lock()
        self.hits = {}
        self.used = None
        self.last_scan = 0

    @staticmethod
    def size(info):
        return max(info.st_size, getattr(info, "st_blocks", 0) * 512)

    def _scan(self):
        self.used = None
        items = []
        total = 0
        for path in self.directory.iterdir():
            if not re.fullmatch(r"[0-9]{1,20}\.jpg", path.name):
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                size = self.size(info)
                total += size
                items.append((max(info.st_mtime, self.hits.get(path, 0)), size, path))
        self.used = total
        self.last_scan = time.monotonic()
        return items

    def _trim(self, incoming):
        items = self._scan()
        if self.used + incoming <= self.limit:
            return
        # Make some headroom to avoid a full directory scan on every miss.
        target = self.limit - max(incoming, self.limit // 20) if incoming else self.limit
        for _, size, path in sorted(items):
            if self.used <= target:
                break
            path.unlink(missing_ok=True)
            self.hits.pop(path, None)
            self.used -= size

    def startup(self):
        with self.lock, suppress(OSError):
            if not self.directory.is_dir() or self.directory.is_symlink():
                return
            for p in self.directory.glob("cue-poster-*.part"):
                if p.is_file() and time.time() - p.lstat().st_mtime > 3600:
                    p.unlink(missing_ok=True)
            self._trim(0)

    def read(self, path):
        with self.lock, suppress(OSError):
            if self.directory.is_symlink():
                return None
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or not 16 < info.st_size <= 5 * 1024**2:
                return None
            data = path.read_bytes()
            now = time.time()
            self.hits[path] = now
            if now - info.st_mtime > 3600:
                with suppress(OSError):
                    os.utime(path, follow_symlinks=False)
            return data
        return None

    def put(self, path, data):
        with self.lock, suppress(OSError):
            if self.directory.is_symlink():
                return
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            block = getattr(self.directory.stat(), "st_blksize", 4096) or 4096
            incoming = ((len(data) + block - 1) // block) * block
            if incoming > self.limit or shutil.disk_usage(self.directory).free < self.reserve + incoming:
                return
            if self.used is None or self.used + incoming > self.limit or time.monotonic()-self.last_scan > 600:
                self._trim(incoming)
            if self.used + incoming > self.limit:
                return
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix="cue-poster-", suffix=".part",
                                             delete=False) as tmp:
                try:
                    tmp.write(data)
                    tmp.close()
                    size = self.size(os.stat(tmp.name))
                    if self.used + size > self.limit:
                        return
                    os.replace(tmp.name, path)
                    self.used += size
                    self.hits[path] = time.time()
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(tmp.name)
