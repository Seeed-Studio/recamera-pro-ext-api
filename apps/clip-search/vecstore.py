"""Local vector store for CLIP capture embeddings (usearch + JSONL metadata).

Why usearch instead of sqlite-vec: the firmware Python 3.11 is buildroot-stripped
and ships NO sqlite3 module / libsqlite3, and pysqlite3-binary publishes x86_64
wheels only. usearch ships a manylinux_2_26 aarch64 cp311 wheel (glibc 2.38 on
board), zero external services, NEON-optimized. At the default 5000-vector cap
a flat index is exact and sub-10ms on Cortex-A53.

Layout under appdata:
  index.usearch   - flat IP index of L2-normalized 512d f32 vectors, key = id
  meta.jsonl      - append-only {id, ts, thumb, w, h}; compacted on load
Eviction: FIFO by id when count > capacity.
"""
import json
import os
import threading
import time

import numpy as np
from usearch.index import Index

DIM = 512


class VecStore:
    def __init__(self, directory, capacity=5000):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self.index_path = os.path.join(directory, "index.usearch")
        self.meta_path = os.path.join(directory, "meta.jsonl")
        self.capacity = int(capacity)
        self.lock = threading.RLock()
        self.meta = {}          # id -> record
        self.order = []         # ids in insertion order (FIFO eviction)
        self._next_id = 1
        self._dirty = 0
        self.index = Index(ndim=DIM, metric="ip", dtype="f32")
        self._load()

    # ---------- persistence ----------
    def _load(self):
        if os.path.exists(self.meta_path):
            with open(self.meta_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("op") == "del":
                        self.meta.pop(r["id"], None)
                        if r["id"] in self.order:
                            self.order.remove(r["id"])
                    else:
                        self.meta[r["id"]] = r
                        self.order.append(r["id"])
                        self._next_id = max(self._next_id, r["id"] + 1)
        if os.path.exists(self.index_path):
            try:
                # Index.restore is a factory: it RETURNS the loaded index.
                restored = Index.restore(self.index_path)
                if restored is not None:
                    self.index = restored
                else:
                    self.index.load(self.index_path)
            except Exception as e:
                print(f"[vecstore] index restore failed ({e}); rebuilding empty",
                      flush=True)
                self.index = Index(ndim=DIM, metric="ip", dtype="f32")
        # reconcile: drop meta rows without vectors and vice versa
        have = set(int(k) for k in self.index.keys) if len(self.index) else set()
        for i in list(self.order):
            if i not in have:
                self.meta.pop(i, None)
                self.order.remove(i)
        self._compact()

    def _compact(self):
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for i in self.order:
                f.write(json.dumps(self.meta[i]) + "\n")
        os.replace(tmp, self.meta_path)

    def save(self):
        with self.lock:
            tmp = self.index_path + ".tmp"
            self.index.save(tmp)
            os.replace(tmp, self.index_path)
            self._compact()
            self._dirty = 0

    # ---------- operations ----------
    def add(self, vec, ts, thumb, w, h):
        vec = np.asarray(vec, dtype=np.float32).reshape(DIM)
        with self.lock:
            i = self._next_id
            self._next_id += 1
            self.index.add(i, vec)
            rec = {"id": i, "ts": ts, "thumb": thumb, "w": w, "h": h}
            self.meta[i] = rec
            self.order.append(i)
            with open(self.meta_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            evicted = []
            while len(self.order) > self.capacity:
                old = self.order.pop(0)
                self.meta.pop(old, None)
                try:
                    self.index.remove(old)
                except Exception:
                    pass
                evicted.append(old)
                with open(self.meta_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"op": "del", "id": old}) + "\n")
            self._dirty += 1
            if self._dirty >= 50:
                self.save()
            return i, evicted

    def search(self, vec, k=5):
        vec = np.asarray(vec, dtype=np.float32).reshape(DIM)
        with self.lock:
            if len(self.index) == 0:
                return []
            k = min(int(k), len(self.index))
            m = self.index.search(vec, k)
            out = []
            for key, dist in zip(m.keys, m.distances):
                rec = self.meta.get(int(key))
                if rec is None:
                    continue
                out.append({**rec, "score": round(float(1.0 - dist), 4)})
            return out

    def get_vector(self, vid):
        """Stored L2-normalized embedding for a record id, or None."""
        with self.lock:
            if vid not in self.meta:
                return None
            try:
                v = self.index.get(int(vid))
            except Exception:
                return None
            if v is None:
                return None
            return np.asarray(v, dtype=np.float32).reshape(DIM)

    def id_by_thumb(self, name):
        """Newest record id whose thumbnail basename matches, or None."""
        with self.lock:
            for i in reversed(self.order):
                if self.meta[i].get("thumb") == name:
                    return i
        return None

    def count(self):
        with self.lock:
            return len(self.order)

    def set_capacity(self, capacity):
        with self.lock:
            self.capacity = int(capacity)
            while len(self.order) > self.capacity:
                old = self.order.pop(0)
                self.meta.pop(old, None)
                try:
                    self.index.remove(old)
                except Exception:
                    pass
            self.save()

    def clear(self):
        with self.lock:
            self.index = Index(ndim=DIM, metric="ip", dtype="f32")
            self.meta = {}
            self.order = []
            self.save()

    def thumb_path(self, name):
        # name is a basename only; no traversal
        if "/" in name or "\\" in name or ".." in name:
            return None
        p = os.path.join(self.dir, "thumbs", name)
        return p if os.path.isfile(p) else None
