"""Local read/unread tracking."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class ReadState:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._read: set[str] = set()
        self._load()

    def _load(self) -> None:
        if self._path.is_file():
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._read = set(data.get("read", []))

    def _save(self) -> None:
        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        payload = json.dumps({"read": sorted(self._read)}, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=".read.", suffix=".tmp")
        try:
            os.chmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def is_read(self, message_id: str) -> bool:
        return message_id in self._read

    def mark_read(self, message_id: str) -> None:
        if message_id not in self._read:
            self._read.add(message_id)
            self._save()

    def unread_only(self, message_id: str) -> bool:
        return not self.is_read(message_id)