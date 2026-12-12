from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from pathlib import Path

logger = logging.getLogger(__name__)


class LLMCache:
    """Thread-safe JSON-backed cache for LLM calls, keyed by prompt inputs."""

    def __init__(self, path: Path, max_entries: int = 5000):
        self.path = path
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._data: OrderedDict[str, str] = OrderedDict()
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k, v in list(loaded.items())[-max_entries:]:
                        self._data[str(k)] = str(v)
            except (json.JSONDecodeError, OSError):
                logger.warning("LLM cache at %s is corrupt; starting fresh", path)
                self._data = OrderedDict()

    @staticmethod
    def make_key(model: str, system_prompt: str, user_prompt: str, json_mode: bool) -> str:
        payload = f"{model}|{json_mode}|{system_prompt}|{user_prompt}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                logger.debug("Failed to persist LLM cache to %s", self.path, exc_info=True)
