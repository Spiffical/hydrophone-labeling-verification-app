"""Rendered spectrogram images kept on disk between restarts.

Every clip anyone has opened then opens again at once, after a restart or for
the next reviewer. Entries are named by a hash of everything that decides
their content (source file, its size and time, display settings, renderer), so
a changed file or setting simply makes new entries, and several dashboards can
share the folder. The oldest-used entries go first when it is full.
"""

import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_RENDER_CACHE_DIR = os.path.join(
    os.path.expanduser("~"), ".cache", "hydrophone-labeling-verification", "renders"
)
DEFAULT_RENDER_CACHE_MB = 1024
_MB = 1024 * 1024
# Never fill a disk: below this much free space nothing more is written.
MIN_FREE_BYTES = 2048 * _MB
# An entry's time of use is refreshed at most this often.
TOUCH_INTERVAL_S = 3600.0
_SUFFIX = ".render"


def render_key_digest(*parts: Any) -> str:
    return hashlib.sha256(repr(parts).encode("utf-8", "surrogatepass")).hexdigest()


class RenderDiskCache:
    def __init__(self, directory: Optional[str], max_bytes: int):
        self.directory = Path(directory).expanduser() if directory else None
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self._written_since_prune = 0
        self._pruning = False
        # The first write looks at what earlier runs left.
        self._prune_due = True

    @property
    def enabled(self) -> bool:
        return self.directory is not None and self.max_bytes > 0

    def _path(self, digest: str) -> Path:
        return self.directory / digest[:2] / f"{digest}{_SUFFIX}"

    def get(self, digest: str) -> Optional[bytes]:
        if not self.enabled:
            return None
        path = self._path(digest)
        try:
            data = path.read_bytes()
            if time.time() - path.stat().st_mtime > TOUCH_INTERVAL_S:
                os.utime(path)
        except OSError:
            return None
        return data or None

    def put(self, digest: str, data: bytes) -> None:
        if not self.enabled or not data or len(data) > self.max_bytes // 4:
            return
        path = self._path(digest)
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(path.parent).free < MIN_FREE_BYTES + len(data):
                return
            # Written beside its final name and moved there, so a reader never
            # sees half an entry.
            handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
            os.replace(temporary, path)
        except OSError as exc:
            logger.warning("Render cache write failed in %s: %s", self.directory, exc)
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            return
        self._note_written(len(data))

    def _note_written(self, size: int) -> None:
        with self._lock:
            self._written_since_prune += size
            due = self._prune_due or self._written_since_prune > max(_MB, self.max_bytes // 16)
            if not due or self._pruning:
                return
            self._pruning = True
            self._prune_due = False
            self._written_since_prune = 0
        threading.Thread(target=self._prune_in_background, name="render-cache-prune", daemon=True).start()

    def _prune_in_background(self) -> None:
        try:
            self.prune()
        except Exception:
            logger.exception("Render cache clean-up failed")
        finally:
            with self._lock:
                self._pruning = False

    def prune(self) -> int:
        """Delete the longest-unused entries until 90% of the limit is left;
        returns the bytes kept."""
        if not self.enabled or not self.directory.is_dir():
            return 0
        entries = []
        total = 0
        now = time.time()
        # Only this cache's own files, two levels down, are ever touched.
        for path in self.directory.glob("[0-9a-f][0-9a-f]/*"):
            try:
                stat = path.stat()
                if path.name.startswith(".tmp-"):
                    if now - stat.st_mtime > 3600:
                        path.unlink()
                    continue
            except OSError:
                continue
            if path.suffix != _SUFFIX:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size
        if total <= self.max_bytes:
            return total
        for _mtime, size, path in sorted(entries, key=lambda entry: entry[0]):
            if total <= self.max_bytes * 0.9:
                break
            try:
                path.unlink()
            except OSError:
                continue
            total -= size
        return total
