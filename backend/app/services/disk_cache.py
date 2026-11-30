"""Small SQLite cache for the Taste map: embedding vectors and TMDb title cards.

Vectors never change for a given (model, text), so they are kept forever. Title cards
(keywords, genres, plot, votes) are refreshed after a few days. A memory LRU sits in front
of the file so repeated requests don't touch the disk.
"""

import json
import sqlite3
import threading
import time
from functools import lru_cache

import numpy as np
from cachetools import LRUCache

from ..config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, vec BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS docs (key TEXT PRIMARY KEY, data TEXT NOT NULL, saved_at REAL NOT NULL);
"""


class DiskCache:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        try:
            self._conn = sqlite3.connect(path, check_same_thread=False)
            self._conn.executescript(SCHEMA)
        except sqlite3.Error:  # read-only disk: keep working, just without persistence
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._conn.executescript(SCHEMA)
        self._vecs: LRUCache = LRUCache(maxsize=20000)
        self._docs: LRUCache = LRUCache(maxsize=4000)

    def get_vectors(self, keys: list[str]) -> dict[str, np.ndarray]:
        found = {k: self._vecs[k] for k in keys if k in self._vecs}
        missing = [k for k in dict.fromkeys(keys) if k not in found]
        with self._lock:
            for i in range(0, len(missing), 500):
                chunk = missing[i:i + 500]
                rows = self._conn.execute(
                    f"SELECT key, vec FROM vectors WHERE key IN ({','.join('?' * len(chunk))})", chunk
                ).fetchall()
                for key, blob in rows:
                    vec = np.frombuffer(blob, dtype=np.float32)
                    self._vecs[key] = vec
                    found[key] = vec
        return found

    def put_vectors(self, vectors: dict[str, np.ndarray]) -> None:
        rows = []
        for key, vec in vectors.items():
            vec = np.asarray(vec, dtype=np.float32)
            self._vecs[key] = vec
            rows.append((key, vec.tobytes()))
        with self._lock:
            self._conn.executemany("INSERT OR REPLACE INTO vectors (key, vec) VALUES (?, ?)", rows)
            self._conn.commit()

    def get_doc(self, key: str, max_age: float) -> dict | None:
        hit = self._docs.get(key)
        if hit is None:
            with self._lock:
                row = self._conn.execute("SELECT data, saved_at FROM docs WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            hit = (json.loads(row[0]), row[1])
            self._docs[key] = hit
        data, saved_at = hit
        return data if time.time() - saved_at <= max_age else None

    def put_doc(self, key: str, data: dict) -> None:
        now = time.time()
        self._docs[key] = (data, now)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO docs (key, data, saved_at) VALUES (?, ?, ?)", (key, json.dumps(data), now)
            )
            self._conn.commit()


@lru_cache
def get_disk_cache() -> DiskCache:
    return DiskCache(settings.taste_cache_path)
