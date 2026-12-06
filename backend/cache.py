"""SQLite lyrics cache. Parameterised SQL only; one connection used from a single worker thread.

Key = normalized artist|title|duration bucket. TTL: 30 days for found results, 1 day for not_found.
`error` is never cached. Bounded to MAX_ROWS (least recently used rows evicted). A corrupt database file
is deleted and recreated.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Callable

from .normalize import fix_surrogates
from .models import FOUND_STATUSES, LINE_SYNCED, NOT_FOUND, UNSYNCED, WORD_SYNCED

log = logging.getLogger("atlasmusic.backend.cache")

DB_NAME = "cache.sqlite3"
# Bump whenever cached payloads may be wrong: v2 = lyricsfile parsed with yaml.BaseLoader (v1 rows may
# contain YAML 1.1 coercions such as "False" for the word "no"). Older databases are emptied on open.
SCHEMA_VERSION = 4  # v4 (1.0.5 lookup): generated-timing LRCs rejected; drop rows chosen by older lookups.
# v3 (A6): candidate choice is timing-safe; drop rows/offsets chosen by word-sync preference.
# RULE: bump this whenever lookup/matching logic changes, or old cached choices keep being served.
TTL_FOUND_S = 30 * 86400
TTL_NOT_FOUND_S = 1 * 86400
MAX_ROWS = 2000
MAX_PAYLOAD = 512 * 1024  # one song's lines (real word-synced songs are ~60-150 KB)
MAX_TOTAL_BYTES = 64 * 1024 * 1024  # SEC-12: whole-cache payload budget (rows x MAX_PAYLOAD was ~4 GiB)
CACHEABLE = FOUND_STATUSES | {NOT_FOUND}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lyrics (
    key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL,
    accessed_at REAL NOT NULL
)
"""
# A5 auto-sync: final per-track offset + per-line deltas (numbers only), keyed by LRCLIB id + duration bucket
_SYNC_SCHEMA = """
CREATE TABLE IF NOT EXISTS autosync (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at REAL NOT NULL
)
"""
MAX_SYNC_ROWS = 2000
MAX_SYNC_PAYLOAD = 64 * 1024


class LyricsCache:
    def __init__(self, cache_dir: Path | str, *, max_rows: int = MAX_ROWS, now: Callable[[], float] = time.time,
                 max_total_bytes: int = MAX_TOTAL_BYTES):
        self._max_total = max_total_bytes
        self._dir = Path(cache_dir)
        self._path = self._dir / DB_NAME
        self._max_rows = max_rows
        self._now = now
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------ lifecycle

    def open(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        try:
            self._connect()
        except sqlite3.DatabaseError as e:
            log.warning("cache unusable (%s); recreating", type(e).__name__)
            self._recreate()

    def _connect(self) -> None:
        conn = sqlite3.connect(str(self._path), timeout=2.0)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            if not row or row[0] != "ok":
                raise sqlite3.DatabaseError("quick_check failed")
            ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if ver != SCHEMA_VERSION:
                conn.execute("DROP TABLE IF EXISTS lyrics")
                conn.execute("DROP TABLE IF EXISTS autosync")
                conn.execute(_SCHEMA)
                conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")  # int constant, not input
                conn.commit()
                conn.execute("VACUUM")
            conn.execute(_SCHEMA)
            conn.execute(_SYNC_SCHEMA)
            conn.commit()
        except Exception:
            conn.close()
            raise
        self._conn = conn

    def _recreate(self) -> None:
        self.close()
        for suffix in ("", "-journal", "-wal", "-shm"):
            p = self._path.with_name(self._path.name + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            self._connect()
        except sqlite3.DatabaseError as e:
            log.error("cache disabled (%s)", type(e).__name__)
            self._conn = None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    # ------------------------------------------------------------ operations

    def get(self, key: str) -> dict | None:
        """Return cached {status, source, match, lines} or None (miss / expired / invalid)."""
        if self._conn is None:
            return None
        key = fix_surrogates(key)
        try:
            row = self._conn.execute(
                "SELECT status, payload, created_at FROM lyrics WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            status, payload, created = row
            ttl = TTL_NOT_FOUND_S if status == NOT_FOUND else TTL_FOUND_S
            data = _validate(status, payload)
            if data is None or self._now() - float(created) > ttl:
                self._conn.execute("DELETE FROM lyrics WHERE key = ?", (key,))
                self._conn.commit()
                return None
            self._conn.execute("UPDATE lyrics SET accessed_at = ? WHERE key = ?", (self._now(), key))
            self._conn.commit()
            return data
        except sqlite3.OperationalError as e:  # locked / I/O: transient, keep the file
            log.warning("cache read failed (%s)", type(e).__name__)
            return None
        except sqlite3.DatabaseError as e:  # corrupt
            log.warning("cache read failed (%s); recreating", type(e).__name__)
            self._recreate()
            return None

    def put(self, key: str, payload: dict) -> bool:
        if self._conn is None:
            return False
        status = payload.get("status")
        if status not in CACHEABLE:
            return False
        key = fix_surrogates(key)
        body = json.dumps(
            {"status": status, "source": payload.get("source"), "match": payload.get("match"),
             "lines": payload.get("lines") or [], "hints": payload.get("hints") or {}},
            ensure_ascii=True, separators=(",", ":"),  # ASCII: lone surrogates can never break the bind
        )
        if len(body) > MAX_PAYLOAD:
            return False
        now = self._now()
        try:
            self._conn.execute(
                "INSERT OR REPLACE INTO lyrics (key, status, payload, created_at, accessed_at) VALUES (?, ?, ?, ?, ?)",
                (key, status, body, now, now),
            )
            # SEC-05: page-controlled junk titles only ever produce not_found rows; cap them at 10 % so
            # they can never evict found lyrics
            self._conn.execute(
                "DELETE FROM lyrics WHERE key IN (SELECT key FROM lyrics WHERE status = ? "
                "ORDER BY accessed_at DESC LIMIT -1 OFFSET ?)",
                (NOT_FOUND, max(1, self._max_rows // 10)),
            )
            self._conn.execute(
                "DELETE FROM lyrics WHERE key IN (SELECT key FROM lyrics ORDER BY accessed_at DESC LIMIT -1 OFFSET ?)",
                (self._max_rows,),
            )
            self._enforce_total_bytes()
            self._conn.commit()
            return True
        except sqlite3.OperationalError as e:
            log.warning("cache write failed (%s)", type(e).__name__)
            return False
        except sqlite3.DatabaseError as e:
            log.warning("cache write failed (%s); recreating", type(e).__name__)
            self._recreate()
            return False

    def _enforce_total_bytes(self) -> None:
        total = int(self._conn.execute("SELECT COALESCE(SUM(LENGTH(payload)), 0) FROM lyrics").fetchone()[0])
        if total <= self._max_total:
            return
        rows = self._conn.execute("SELECT key, LENGTH(payload) FROM lyrics ORDER BY accessed_at ASC").fetchall()
        victims = []
        for key, size in rows:
            if total <= self._max_total * 0.9:  # evict to 90 % to avoid churning on every write
                break
            victims.append((key,))
            total -= int(size or 0)
        self._conn.executemany("DELETE FROM lyrics WHERE key = ?", victims)

    def total_bytes(self) -> int:
        if self._conn is None:
            return 0
        return int(self._conn.execute("SELECT COALESCE(SUM(LENGTH(payload)), 0) FROM lyrics").fetchone()[0])

    def clear(self) -> bool:
        """Delete every cached row and compact the file (SEC-12: user-controlled clearing)."""
        if self._conn is None:
            return False
        try:
            self._conn.execute("DELETE FROM lyrics")
            self._conn.execute("DELETE FROM autosync")
            self._conn.commit()
            self._conn.execute("VACUUM")
            return True
        except sqlite3.OperationalError as e:
            log.warning("cache clear failed (%s)", type(e).__name__)
            return False
        except sqlite3.DatabaseError:
            self._recreate()
            return self._conn is not None

    # ------------------------------------------------------------ auto-sync offsets (A5)

    def get_sync(self, key: str) -> dict | None:
        if self._conn is None or not isinstance(key, str):
            return None
        try:
            row = self._conn.execute("SELECT payload FROM autosync WHERE key = ?", (fix_surrogates(key),)).fetchone()
        except sqlite3.DatabaseError as e:
            log.warning("sync read failed (%s)", type(e).__name__)
            return None
        if row is None:
            return None
        try:
            d = json.loads(row[0])
        except ValueError:
            return None
        if (not isinstance(d, dict) or isinstance(d.get("offset_ms"), bool) or not isinstance(d.get("offset_ms"), int)
                or not isinstance(d.get("deltas"), dict) or abs(d["offset_ms"]) > 1500):
            return None
        return d

    def get_align(self, key: str) -> dict | None:
        """A8 alignment cache (global aligner): {"v", "offset_ms", "confidence", "segments": [...]}. Same
        table as the legacy sync cache, keys start with 'align|'. Strictly validated (numbers only)."""
        if self._conn is None or not isinstance(key, str) or not key.startswith("align|"):
            return None
        try:
            row = self._conn.execute("SELECT payload FROM autosync WHERE key = ?", (fix_surrogates(key),)).fetchone()
        except sqlite3.DatabaseError as e:
            log.warning("align cache read failed (%s)", type(e).__name__)
            return None
        if row is None:
            return None
        try:
            d = json.loads(row[0])
        except ValueError:
            return None
        num = (int, float)
        if (not isinstance(d, dict) or isinstance(d.get("offset_ms"), bool) or not isinstance(d.get("offset_ms"), int)
                or abs(d["offset_ms"]) > 150_000 or not isinstance(d.get("confidence"), num)
                or not isinstance(d.get("segments"), list) or len(d["segments"]) > 16):
            return None
        for sg in d["segments"]:
            if (not isinstance(sg, dict) or any(not isinstance(sg.get(k), num) or isinstance(sg.get(k), bool)
                                                for k in ("t0", "t1", "a", "b", "tm"))
                    or abs(sg["a"]) > 150 or abs(sg["b"]) > 0.2):
                return None
        return d

    def put_align(self, key: str, record: dict) -> bool:
        if not isinstance(key, str) or not key.startswith("align|"):
            return False
        return self.put_sync(key, record)

    def put_sync(self, key: str, record: dict) -> bool:
        if self._conn is None or not isinstance(key, str) or not isinstance(record, dict):
            return False
        body = json.dumps(record, ensure_ascii=True, separators=(",", ":"))
        if len(body) > MAX_SYNC_PAYLOAD:
            return False
        try:
            self._conn.execute("INSERT OR REPLACE INTO autosync (key, payload, updated_at) VALUES (?, ?, ?)",
                               (fix_surrogates(key), body, self._now()))
            self._conn.execute("DELETE FROM autosync WHERE key IN (SELECT key FROM autosync ORDER BY updated_at DESC "
                               "LIMIT -1 OFFSET ?)", (MAX_SYNC_ROWS,))
            self._conn.commit()
            return True
        except sqlite3.DatabaseError as e:
            log.warning("sync write failed (%s)", type(e).__name__)
            return False

    def count(self) -> int:
        if self._conn is None:
            return 0
        return int(self._conn.execute("SELECT COUNT(*) FROM lyrics").fetchone()[0])

    def delete(self, key: str) -> None:
        if self._conn is None:
            return
        try:
            self._conn.execute("DELETE FROM lyrics WHERE key = ?", (key,))
            self._conn.commit()
        except sqlite3.DatabaseError:
            self._recreate()


def _validate(status, payload) -> dict | None:
    if status not in CACHEABLE or not isinstance(payload, str):
        return None
    try:
        d = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(d, dict) or d.get("status") != status or not isinstance(d.get("lines"), list):
        return None
    m = d.get("match")
    if m is not None and not isinstance(m, dict):
        return None
    if status in (WORD_SYNCED, LINE_SYNCED, UNSYNCED):
        for ln in d["lines"]:
            if not isinstance(ln, dict) or not isinstance(ln.get("text"), str) or not isinstance(ln.get("words"), list):
                return None
        if not d["lines"]:
            return None
    return d
