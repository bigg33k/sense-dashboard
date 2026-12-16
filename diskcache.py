"""A tiny JSON file cache for data that never changes (past days and months)."""

import json
import threading
from pathlib import Path

CACHE_DIR = Path(__file__).resolve().parent / ".cache"


class DiskCache:
    def __init__(self, name: str):
        self.path = CACHE_DIR / f"{name}.json"
        self.lock = threading.Lock()
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str):
        with self.lock:
            return self.data.get(key)

    def put(self, key: str, value) -> None:
        with self.lock:
            self.data[key] = value
            CACHE_DIR.mkdir(exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(self.path)
