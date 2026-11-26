"""The prompt documents in context/: read from disk, re-read when a file changes, so edits need no restart."""
from __future__ import annotations

from pathlib import Path


class ContextFiles:
    BOT = "bgtime.md"      # what BGTime is, policies, how the bot behaves
    STATUS = "status.md"   # the current service notice

    def __init__(self, directory: Path):
        self.directory = directory
        self._cache: dict[str, tuple[int, str]] = {}

    def check(self) -> None:
        """Raise if a required document is missing (called at startup and by the readiness probe)."""
        for name in (self.BOT, self.STATUS):
            if not (self.directory / name).is_file():
                raise FileNotFoundError(f"context document missing: {self.directory / name}")

    def read(self, name: str) -> str:
        path = self.directory / name
        mtime = path.stat().st_mtime_ns
        cached = self._cache.get(name)
        if cached and cached[0] == mtime:
            return cached[1]
        text = path.read_text(encoding="utf-8")
        self._cache[name] = (mtime, text)
        return text
