#!/usr/bin/env python3
"""MoeKoe 智能推荐 — nativeHost (M1)

Two local transports to the same in-process RPC dispatcher:

1. Primary: stdin/stdout JSON Lines (the official MoeKoe nativeHost protocol)
   app -> host:  {"type": "message", "payload": {"id": "...", "method": "ping", "params": {...}}}
   host -> app:  {"id": "...", "ok": true, "result": {...}}
                 {"id": "...", "ok": false, "error": {"code": "...", "message": "..."}}
   app -> host:  {"type": "shutdown"}

2. Fallback: loopback HTTP RPC on 127.0.0.1:47610 (POST /rpc, JSON body with
   token). Needed because Electron 42.11.18 intermittently does not execute the
   window preload script on chrome-extension:// pages, which leaves bridge.js
   without window.electronAPI.nativeHost. The plugin background SW falls back to
   this endpoint only when the bridge path is unavailable. The host is still
   spawned/stopped/authorized exclusively by MoeKoeMusic's nativeHostManager.

stdout is reserved for protocol messages; all logs go to stderr.

M1 methods:
  ping
  status
  ingest_play
  sync_begin / sync_chunk / sync_commit / sync_abort   (chunked uploads <= 64 KB)
"""

import importlib.util
import json
import os
import platform
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST_VERSION = "0.4.0"
PROTOCOL_VERSION = 1
SCHEMA_VERSION = 3
SNAPSHOT_ALGORITHM = "m3-v2"
MAX_LINE_BYTES = 64 * 1024
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 47610
HTTP_TOKEN = "msr-local-http-v1"
MAX_UPLOAD_ITEMS = 20000
UPLOAD_TTL_SECONDS = 900
EMBED_BATCH_MAX_ITEMS = 16
EMBED_MAX_ATTEMPTS = 3

DATA_DIR = os.environ.get("MOEKOE_SMART_RECOMMEND_DATA_DIR") or os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "moekoe-smart-recommend",
)
DB_PATH = os.path.join(DATA_DIR, "recommend.db")
MODEL_DIR = os.environ.get("MOEKOE_SMART_RECOMMEND_MODEL_DIR") or os.path.join(
    DATA_DIR, "models", "clap-htsat-unfused"
)
DEVICE = os.environ.get("MOEKOE_SMART_RECOMMEND_DEVICE", "auto")


def log(message):
    try:
        print(f"[msr-host] {message}", file=sys.stderr, flush=True)
    except Exception:
        pass


def emit(obj):
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(data + "\n")
    sys.stdout.flush()


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
_DB_LOCK = threading.RLock()
_DB_CONN = None

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS songs (
  hash TEXT PRIMARY KEY,
  title TEXT,
  artist TEXT,
  album TEXT,
  album_id TEXT,
  mixsongid INTEGER,
  audio_id INTEGER,
  duration_ms INTEGER,
  bpm INTEGER,
  language TEXT,
  genre INTEGER,
  cover TEXT,
  privilege INTEGER,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS liked_songs (
  hash TEXT PRIMARY KEY REFERENCES songs(hash) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  collecttime INTEGER
);
CREATE INDEX IF NOT EXISTS idx_liked_position ON liked_songs(position);

CREATE TABLE IF NOT EXISTS playlists (
  global_collection_id TEXT PRIMARY KEY,
  listid INTEGER,
  name TEXT,
  type INTEGER,
  m_count INTEGER,
  is_mine INTEGER,
  list_create_userid INTEGER,
  pic TEXT,
  synced_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS history_entries (
  mxid INTEGER PRIMARY KEY,
  hash TEXT NOT NULL REFERENCES songs(hash) ON DELETE CASCADE,
  play_count INTEGER NOT NULL DEFAULT 1,
  last_played_at INTEGER,
  synced_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_hash ON history_entries(hash);

CREATE TABLE IF NOT EXISTS plays (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE,
  hash TEXT NOT NULL REFERENCES songs(hash) ON DELETE CASCADE,
  started_at INTEGER NOT NULL,
  ms_played INTEGER NOT NULL,
  duration_ms INTEGER,
  skipped INTEGER NOT NULL DEFAULT 0,
  completed INTEGER NOT NULL DEFAULT 0,
  repeat_index INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'unknown',
  reason_id TEXT,
  received_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plays_started ON plays(started_at);
CREATE INDEX IF NOT EXISTS idx_plays_hash_started ON plays(hash, started_at);

CREATE TABLE IF NOT EXISTS embeddings (
  hash TEXT PRIMARY KEY REFERENCES songs(hash) ON DELETE CASCADE,
  dim INTEGER NOT NULL,
  vec BLOB NOT NULL,
  source TEXT NOT NULL DEFAULT 'clap',
  model TEXT,
  model_version TEXT,
  metadata_hash TEXT,
  clip_start_ms INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_embeddings_source ON embeddings(source);

CREATE TABLE IF NOT EXISTS embedding_failures (
  hash TEXT PRIMARY KEY REFERENCES songs(hash) ON DELETE CASCADE,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS candidates (
  hash TEXT PRIMARY KEY REFERENCES songs(hash) ON DELETE CASCADE,
  sources TEXT NOT NULL,
  source_best_rank INTEGER,
  popularity REAL NOT NULL DEFAULT 0,
  synced_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_candidates_popularity ON candidates(popularity);

CREATE TABLE IF NOT EXISTS candidate_groups (
  group_key TEXT NOT NULL,
  hash TEXT NOT NULL REFERENCES songs(hash) ON DELETE CASCADE,
  position INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (group_key, hash)
);
CREATE INDEX IF NOT EXISTS idx_candidate_groups_hash ON candidate_groups(hash);

CREATE TABLE IF NOT EXISTS snapshots (
  date TEXT PRIMARY KEY,
  generated_at INTEGER NOT NULL,
  algorithm TEXT,
  seed INTEGER,
  payload TEXT NOT NULL
);
"""


def db():
    global _DB_CONN
    with _DB_LOCK:
        if _DB_CONN is None:
            os.makedirs(DATA_DIR, exist_ok=True)
            try:
                os.chmod(DATA_DIR, 0o700)
            except OSError:
                pass
            conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
            conn.commit()
            _DB_CONN = conn
        return _DB_CONN


def _clean_str(value):
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
    else:
        text = str(value).strip()
    return text if text else None


def _clean_hash(value):
    text = _clean_str(value)
    return text.upper() if text else None


def _to_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = _clean_str(value)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return None


SONG_FIELDS = (
    "title",
    "artist",
    "album",
    "album_id",
    "mixsongid",
    "audio_id",
    "duration_ms",
    "bpm",
    "language",
    "genre",
    "cover",
    "privilege",
)
SONG_TEXT_FIELDS = {"title", "artist", "album", "album_id", "language", "cover"}


def _song_value(field, value):
    if field in SONG_TEXT_FIELDS:
        return _clean_str(value)
    return _to_int(value)


def upsert_song(conn, item, now):
    hash_ = _clean_hash(item.get("hash"))
    if not hash_:
        return None
    values = [_song_value(field, item.get(field)) for field in SONG_FIELDS]
    conn.execute(
        """
        INSERT INTO songs (
          hash, title, artist, album, album_id, mixsongid, audio_id,
          duration_ms, bpm, language, genre, cover, privilege, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(hash) DO UPDATE SET
          title = COALESCE(excluded.title, songs.title),
          artist = COALESCE(excluded.artist, songs.artist),
          album = COALESCE(excluded.album, songs.album),
          album_id = COALESCE(excluded.album_id, songs.album_id),
          mixsongid = COALESCE(excluded.mixsongid, songs.mixsongid),
          audio_id = COALESCE(excluded.audio_id, songs.audio_id),
          duration_ms = COALESCE(excluded.duration_ms, songs.duration_ms),
          bpm = COALESCE(excluded.bpm, songs.bpm),
          language = COALESCE(excluded.language, songs.language),
          genre = COALESCE(excluded.genre, songs.genre),
          cover = COALESCE(excluded.cover, songs.cover),
          privilege = COALESCE(excluded.privilege, songs.privilege),
          updated_at = excluded.updated_at
        """,
        (hash_, *values, now),
    )
    return hash_


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def get_meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


# ---------------------------------------------------------------------------
# Chunked sync uploads
# ---------------------------------------------------------------------------
_UPLOADS = {}
_UPLOADS_LOCK = threading.RLock()
UPLOAD_KINDS = ("favorites", "history", "playlists", "candidates")


def _cleanup_uploads():
    now = time.time()
    for upload_id in list(_UPLOADS.keys()):
        if now - _UPLOADS[upload_id]["created_at"] > UPLOAD_TTL_SECONDS:
            _UPLOADS.pop(upload_id, None)


def handle_sync_begin(params):
    kind = _clean_str(params.get("kind"))
    if kind not in UPLOAD_KINDS:
        raise RpcError("bad_request", f"unsupported sync kind: {kind!r}")
    meta = params.get("meta") if isinstance(params.get("meta"), dict) else {}
    upload_id = uuid.uuid4().hex[:16]
    with _UPLOADS_LOCK:
        _cleanup_uploads()
        _UPLOADS[upload_id] = {
            "kind": kind,
            "meta": meta,
            "items": [],
            "created_at": time.time(),
        }
    return {"upload_id": upload_id, "kind": kind}


def handle_sync_chunk(params):
    upload_id = _clean_str(params.get("upload_id"))
    items = params.get("items")
    if not isinstance(items, list):
        raise RpcError("bad_request", "items must be a list")
    with _UPLOADS_LOCK:
        upload = _UPLOADS.get(upload_id)
        if not upload:
            raise RpcError("not_found", "upload not found or expired")
        if len(upload["items"]) + len(items) > MAX_UPLOAD_ITEMS:
            raise RpcError("bad_request", "upload exceeds max item count")
        upload["items"].extend(items)
        received = len(upload["items"])
    return {"upload_id": upload_id, "received": received}


def handle_sync_abort(params):
    upload_id = _clean_str(params.get("upload_id"))
    with _UPLOADS_LOCK:
        existed = _UPLOADS.pop(upload_id, None) is not None
    return {"upload_id": upload_id, "aborted": existed}


def handle_sync_commit(params):
    upload_id = _clean_str(params.get("upload_id"))
    with _UPLOADS_LOCK:
        upload = _UPLOADS.pop(upload_id, None)
    if not upload:
        raise RpcError("not_found", "upload not found or expired")

    kind = upload["kind"]
    items = upload["items"]
    meta = upload["meta"]
    now_ms = int(time.time() * 1000)
    now_s = int(time.time())

    with _DB_LOCK:
        conn = db()
        try:
            if kind == "playlists":
                conn.execute("DELETE FROM playlists")
                count = 0
                seen = set()
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    gid = _clean_str(item.get("global_collection_id"))
                    if not gid or gid in seen:
                        continue
                    seen.add(gid)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO playlists (
                          global_collection_id, listid, name, type, m_count,
                          is_mine, list_create_userid, pic, synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            gid,
                            _to_int(item.get("listid")),
                            _clean_str(item.get("name")),
                            _to_int(item.get("type")),
                            _to_int(item.get("m_count")),
                            _to_int(item.get("is_mine")),
                            _to_int(item.get("list_create_userid")),
                            _clean_str(item.get("pic")),
                            now_s,
                        ),
                    )
                    count += 1
            elif kind == "favorites":
                rows = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    hash_ = upsert_song(conn, item, now_ms)
                    if hash_:
                        rows.append((hash_, _to_int(item.get("collecttime"))))
                conn.execute("DELETE FROM liked_songs")
                for position, (hash_, collecttime) in enumerate(rows):
                    conn.execute(
                        "INSERT OR REPLACE INTO liked_songs(hash, position, collecttime) VALUES (?, ?, ?)",
                        (hash_, position, collecttime),
                    )
                count = len(rows)
                set_meta(conn, "favorites_meta", json.dumps(meta, ensure_ascii=False))
            elif kind == "history":
                conn.execute("DELETE FROM history_entries")
                count = 0
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    hash_ = upsert_song(conn, item, now_ms)
                    mxid = _to_int(item.get("mxid"))
                    if not hash_ or not mxid:
                        continue
                    play_count = _to_int(item.get("play_count"))
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO history_entries (
                          mxid, hash, play_count, last_played_at, synced_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            mxid,
                            hash_,
                            max(1, play_count or 1),
                            _to_int(item.get("last_played_at")),
                            now_s,
                        ),
                    )
                    count += 1
            elif kind == "candidates":
                conn.execute("DELETE FROM candidate_groups")
                conn.execute("DELETE FROM candidates")
                count = 0
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    hash_ = upsert_song(conn, item, now_ms)
                    if not hash_:
                        continue
                    sources = item.get("sources") if isinstance(item.get("sources"), list) else []
                    sources_json = json.dumps([str(x) for x in sources], ensure_ascii=False)
                    best_rank = _to_int(item.get("best_rank"))
                    popularity = item.get("popularity")
                    try:
                        popularity = float(popularity) if popularity is not None else 0.0
                    except (TypeError, ValueError):
                        popularity = 0.0
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO candidates(hash, sources, source_best_rank, popularity, synced_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (hash_, sources_json, best_rank, max(0.0, min(1.0, popularity)), now_s),
                    )
                    seen_groups = set()
                    groups = item.get("groups") if isinstance(item.get("groups"), list) else []
                    for g in groups:
                        if not isinstance(g, dict):
                            continue
                        gkey = _clean_str(g.get("key"))
                        if not gkey or gkey in seen_groups:
                            continue
                        seen_groups.add(gkey)
                        conn.execute(
                            "INSERT OR IGNORE INTO candidate_groups(group_key, hash, position) VALUES(?, ?, ?)",
                            (gkey, hash_, _to_int(g.get("pos")) or 0),
                        )
                    count += 1
            else:
                raise RpcError("bad_request", f"unsupported sync kind: {kind}")

            set_meta(conn, f"last_sync_{kind}_at", now_ms)
            set_meta(conn, f"last_sync_{kind}_count", count)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"kind": kind, "count": count}


# ---------------------------------------------------------------------------
# Playback log
# ---------------------------------------------------------------------------
def handle_ingest_play(params):
    if not isinstance(params, dict):
        raise RpcError("bad_request", "params must be an object")
    play = params.get("play")
    if not isinstance(play, dict):
        raise RpcError("bad_request", "play must be an object")

    hash_ = _clean_hash(play.get("hash"))
    if not hash_:
        raise RpcError("bad_request", "hash required")

    started_at = _to_int(play.get("started_at"))
    if not started_at or started_at <= 0:
        raise RpcError("bad_request", "started_at required")
    if started_at < 10_000_000_000:  # tolerate seconds
        started_at *= 1000

    ms_played = _to_int(play.get("ms_played"))
    if ms_played is None or ms_played < 0:
        raise RpcError("bad_request", "ms_played must be a non-negative integer")

    duration_ms = _to_int(play.get("duration_ms"))
    if duration_ms is not None and duration_ms <= 0:
        duration_ms = None

    event_id = _clean_str(play.get("event_id")) or f"auto-{uuid.uuid4().hex}"
    source = _clean_str(play.get("source")) or "unknown"
    reason_id = _clean_str(play.get("reason_id"))
    now_ms = int(time.time() * 1000)

    with _DB_LOCK:
        conn = db()
        try:
            existing = conn.execute(
                """
                SELECT id, hash, skipped, completed, repeat_index, ms_played, duration_ms
                FROM plays WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
            if existing:
                return {
                    "play_id": existing["id"],
                    "hash": existing["hash"],
                    "skipped": bool(existing["skipped"]),
                    "completed": bool(existing["completed"]),
                    "repeat_index": existing["repeat_index"],
                    "ms_played": existing["ms_played"],
                    "duration_ms": existing["duration_ms"],
                    "duplicate": True,
                }

            upsert_song(conn, {**play, "hash": hash_}, now_ms)
            if duration_ms is None:
                row = conn.execute(
                    "SELECT duration_ms FROM songs WHERE hash = ?", (hash_,)
                ).fetchone()
                if row and row["duration_ms"]:
                    duration_ms = row["duration_ms"]

            ratio = (ms_played / duration_ms) if duration_ms else None
            skipped = 1 if (ms_played < 30_000 or (ratio is not None and ratio < 0.3)) else 0
            completed = 1 if (ratio is not None and ratio >= 0.9) else 0

            window_start = started_at - 4 * 3600 * 1000
            repeat_index = conn.execute(
                "SELECT COUNT(*) FROM plays WHERE hash = ? AND started_at >= ? AND started_at <= ?",
                (hash_, window_start, started_at),
            ).fetchone()[0]

            cursor = conn.execute(
                """
                INSERT INTO plays (
                  event_id, hash, started_at, ms_played, duration_ms,
                  skipped, completed, repeat_index, source, reason_id, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    hash_,
                    started_at,
                    ms_played,
                    duration_ms,
                    skipped,
                    completed,
                    repeat_index,
                    source,
                    reason_id,
                    now_ms,
                ),
            )
            play_id = cursor.lastrowid
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "play_id": play_id,
        "hash": hash_,
        "skipped": bool(skipped),
        "completed": bool(completed),
        "repeat_index": repeat_index,
        "ms_played": ms_played,
        "duration_ms": duration_ms,
        "duplicate": False,
    }


# ---------------------------------------------------------------------------
# Simple methods
# ---------------------------------------------------------------------------
def handle_ping(params):
    result = {
        "pong": True,
        "host_version": HOST_VERSION,
        "protocol": PROTOCOL_VERSION,
        "pid": os.getpid(),
        "ts": int(time.time() * 1000),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
    }
    if isinstance(params, dict) and "echo" in params:
        result["echo"] = params["echo"]
    return result


def handle_status(_params):
    with _DB_LOCK:
        conn = db()
        counts = {
            "songs": conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0],
            "liked_songs": conn.execute("SELECT COUNT(*) FROM liked_songs").fetchone()[0],
            "playlists": conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0],
            "history_entries": conn.execute("SELECT COUNT(*) FROM history_entries").fetchone()[0],
            "plays": conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0],
        }
        last_sync = {}
        for kind in UPLOAD_KINDS:
            at_raw = get_meta(conn, f"last_sync_{kind}_at")
            if at_raw:
                last_sync[kind] = {
                    "at": _to_int(at_raw) or 0,
                    "count": _to_int(get_meta(conn, f"last_sync_{kind}_count")) or 0,
                }
        last_play_at = conn.execute("SELECT MAX(started_at) FROM plays").fetchone()[0]
        schema_version = _to_int(get_meta(conn, "schema_version")) or SCHEMA_VERSION

    return {
        "host_version": HOST_VERSION,
        "schema_version": schema_version,
        "db_path": DB_PATH,
        "counts": counts,
        "last_sync": last_sync,
        "last_play_at": last_play_at,
    }


# ---------------------------------------------------------------------------
# Embedding build (M2): CLAP ONNX + ffmpeg clips -> embeddings table
# ---------------------------------------------------------------------------
_EMBEDDER = None
_EMBEDDER_LOCK = threading.RLock()


def _load_embedder_module():
    try:
        import embedder as embedder_module
        return embedder_module
    except Exception as exc:
        raise RpcError("embedding_unavailable", f"embedding runtime unavailable: {exc}")


def _embedder_runtime_info():
    model_path = os.path.join(MODEL_DIR, "audio_model.onnx")
    deps_ok = (
        importlib.util.find_spec("numpy") is not None
        and importlib.util.find_spec("onnxruntime") is not None
    )
    from shutil import which

    info = {
        "available": False,
        "deps_ok": bool(deps_ok),
        "model_present": os.path.isfile(model_path) and os.path.getsize(model_path) > 1_000_000,
        "model_path": model_path,
        "model_id": "Xenova/clap-htsat-unfused",
        "model_version": "audio_model_fp32_v1",
        "dim": 512,
        "device": DEVICE,
        "ffmpeg": which("ffmpeg") is not None,
        "loaded": False,
        "provider": None,
        "active_providers": [],
    }
    info["available"] = bool(info["deps_ok"] and info["model_present"] and info["ffmpeg"])
    try:
        mod = _load_embedder_module()
        info.update(mod.check_runtime(MODEL_DIR, DEVICE))
        info["model_id"] = mod.MODEL_ID
        info["model_version"] = mod.MODEL_VERSION
        info["dim"] = mod.EMBED_DIM
    except Exception as exc:
        info["error"] = str(exc)
    if _EMBEDDER is not None:
        info.update(_EMBEDDER.info())
        info["available"] = True
    return info


def _get_embedder():
    global _EMBEDDER
    if _EMBEDDER is not None:
        return _EMBEDDER
    with _EMBEDDER_LOCK:
        if _EMBEDDER is not None:
            return _EMBEDDER
        mod = _load_embedder_module()
        rt = mod.check_runtime(MODEL_DIR, DEVICE)
        if not rt.get("available"):
            details = []
            if not rt.get("deps_ok"):
                details.append("missing python deps (numpy/onnxruntime); run scripts/setup_host_env.sh")
            if not rt.get("model_present"):
                details.append(f"model missing at {rt.get('model_path')}")
            if not rt.get("ffmpeg"):
                details.append("ffmpeg missing")
            raise RpcError("embedding_unavailable", "; ".join(details) or "embedding runtime unavailable")
        try:
            _EMBEDDER = mod.ClapEmbedder(rt["model_path"], DEVICE)
        except Exception as exc:
            raise RpcError("embedding_unavailable", str(exc))
        log(f"embedder loaded provider={_EMBEDDER.provider} model={_EMBEDDER.model_path}")
        return _EMBEDDER


def _embedding_counts(conn):
    total_songs = conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0]
    embedded_clap = conn.execute("SELECT COUNT(*) FROM embeddings WHERE source = 'clap'").fetchone()[0]
    embedded_total = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    pending = conn.execute(
        """
        SELECT COUNT(*) FROM songs s
        LEFT JOIN embeddings e ON e.hash = s.hash
        LEFT JOIN embedding_failures f ON f.hash = s.hash
        WHERE e.hash IS NULL AND COALESCE(f.attempts, 0) < ?
        """,
        (EMBED_MAX_ATTEMPTS,),
    ).fetchone()[0]
    failed_retryable = conn.execute(
        "SELECT COUNT(*) FROM embedding_failures WHERE attempts > 0 AND attempts < ?",
        (EMBED_MAX_ATTEMPTS,),
    ).fetchone()[0]
    no_audio = conn.execute(
        "SELECT COUNT(*) FROM embedding_failures WHERE attempts >= ?",
        (EMBED_MAX_ATTEMPTS,),
    ).fetchone()[0]
    return {
        "total_songs": total_songs,
        "embedded_clap": embedded_clap,
        "embedded_total": embedded_total,
        "pending": pending,
        "failed_retryable": failed_retryable,
        "no_audio": no_audio,
    }


def _record_embed_failure(conn, hash_, error, now_ms):
    conn.execute(
        """
        INSERT INTO embedding_failures(hash, attempts, last_error, updated_at)
        VALUES(?, 1, ?, ?)
        ON CONFLICT(hash) DO UPDATE SET
          attempts = embedding_failures.attempts + 1,
          last_error = excluded.last_error,
          updated_at = excluded.updated_at
        """,
        (hash_, str(error)[:300], now_ms),
    )
    row = conn.execute("SELECT attempts FROM embedding_failures WHERE hash = ?", (hash_,)).fetchone()
    return row[0] if row else 1


def handle_embed_status(_params):
    with _DB_LOCK:
        conn = db()
        counts = _embedding_counts(conn)
        last_embed_at = _to_int(get_meta(conn, "last_embed_at"))
        last_provider = _clean_str(get_meta(conn, "last_embed_provider"))
    return {
        "host_version": HOST_VERSION,
        "schema_version": SCHEMA_VERSION,
        "runtime": _embedder_runtime_info(),
        "counts": counts,
        "last_embed_at": last_embed_at,
        "last_embed_provider": last_provider,
    }


def handle_embed_pending(params):
    limit = _to_int(params.get("limit")) or 8
    limit = max(1, min(limit, 64))
    with _DB_LOCK:
        conn = db()
        counts = _embedding_counts(conn)
        rows = conn.execute(
            """
            SELECT s.hash, s.title, s.artist, s.album, s.duration_ms,
                   COALESCE(f.attempts, 0) AS attempts
            FROM songs s
            LEFT JOIN embeddings e ON e.hash = s.hash
            LEFT JOIN embedding_failures f ON f.hash = s.hash
            WHERE e.hash IS NULL AND COALESCE(f.attempts, 0) < ?
            ORDER BY COALESCE(f.attempts, 0) ASC,
                     CASE WHEN EXISTS (SELECT 1 FROM liked_songs l WHERE l.hash = s.hash) THEN 0 ELSE 1 END ASC,
                     (SELECT l.position FROM liked_songs l WHERE l.hash = s.hash) ASC,
                     s.hash ASC
            LIMIT ?
            """,
            (EMBED_MAX_ATTEMPTS, limit),
        ).fetchall()
    return {"items": [dict(r) for r in rows], "total_pending": counts["pending"], "counts": counts}


def handle_embed_batch(params):
    items = params.get("items")
    if not isinstance(items, list) or not items:
        raise RpcError("bad_request", "items must be a non-empty list")
    if len(items) > EMBED_BATCH_MAX_ITEMS:
        raise RpcError("bad_request", f"too many items (max {EMBED_BATCH_MAX_ITEMS})")

    started = time.time()
    now_ms = int(started * 1000)
    results = []
    with _DB_LOCK:
        conn = db()
        song_rows = {
            row["hash"]: dict(row)
            for row in conn.execute("SELECT hash, title, artist, album, duration_ms FROM songs")
        }

    valid = []
    for item in items:
        if not isinstance(item, dict):
            results.append({"hash": None, "ok": False, "error": "bad item"})
            continue
        hash_ = _clean_hash(item.get("hash"))
        if not hash_ or hash_ not in song_rows:
            results.append({"hash": hash_, "ok": False, "error": "unknown song"})
            continue
        url = _clean_str(item.get("url"))
        duration_ms = _to_int(item.get("duration_ms")) or song_rows[hash_].get("duration_ms")
        if not url or not url.startswith(("http://", "https://")):
            with _DB_LOCK:
                conn = db()
                try:
                    attempts = _record_embed_failure(conn, hash_, "no audio url", now_ms)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            results.append({"hash": hash_, "ok": False, "error": "no audio url", "attempts": attempts})
            continue
        valid.append({"hash": hash_, "url": url, "duration_ms": duration_ms})

    if valid:
        mod = _load_embedder_module()

        def download_one(entry):
            try:
                samples, start_ms = mod.fetch_clip(entry["url"], entry["duration_ms"])
                return entry, samples, start_ms, None
            except Exception as exc:
                return entry, None, None, str(exc)

        downloaded = {}
        failures = []
        with ThreadPoolExecutor(max_workers=min(12, len(valid))) as pool:
            for entry, samples, start_ms, err in pool.map(download_one, valid):
                if err is None:
                    downloaded[entry["hash"]] = (samples, start_ms)
                else:
                    failures.append((entry["hash"], err))

        if failures:
            with _DB_LOCK:
                conn = db()
                try:
                    for hash_, err in failures:
                        attempts = _record_embed_failure(conn, hash_, err, now_ms)
                        results.append({
                            "hash": hash_,
                            "ok": False,
                            "error": err[:200],
                            "attempts": attempts,
                        })
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

        if downloaded:
            embedder = _get_embedder()
            hashes = list(downloaded.keys())
            vectors = []
            bsize = 8
            for idx in range(0, len(hashes), bsize):
                chunk = hashes[idx : idx + bsize]
                waves = [downloaded[h][0] for h in chunk]
                vectors.extend(embedder.embed_waveforms(waves))
            rows_to_store = []
            for hash_, vec in zip(hashes, vectors):
                song = song_rows[hash_]
                rows_to_store.append((
                    hash_,
                    embedder.info()["dim"],
                    mod.embedding_blob(vec),
                    mod.metadata_hash(song),
                    downloaded[hash_][1],
                ))
            with _DB_LOCK:
                conn = db()
                try:
                    for hash_, dim, blob, mhash, start_ms in rows_to_store:
                        conn.execute(
                            """
                            INSERT INTO embeddings(
                              hash, dim, vec, source, model, model_version,
                              metadata_hash, clip_start_ms, created_at, updated_at
                            ) VALUES (?, ?, ?, 'clap', ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(hash) DO UPDATE SET
                              dim = excluded.dim,
                              vec = excluded.vec,
                              source = excluded.source,
                              model = excluded.model,
                              model_version = excluded.model_version,
                              metadata_hash = excluded.metadata_hash,
                              clip_start_ms = excluded.clip_start_ms,
                              updated_at = excluded.updated_at
                            """,
                            (
                                hash_, dim, blob, mod.MODEL_ID, mod.MODEL_VERSION,
                                mhash, start_ms, now_ms, now_ms,
                            ),
                        )
                        conn.execute("DELETE FROM embedding_failures WHERE hash = ?", (hash_,))
                        results.append({
                            "hash": hash_,
                            "ok": True,
                            "source": "clap",
                            "dim": dim,
                            "clip_start_ms": start_ms,
                        })
                    set_meta(conn, "last_embed_at", now_ms)
                    set_meta(conn, "last_embed_provider", embedder.provider)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

    with _DB_LOCK:
        counts = _embedding_counts(db())
    embedded = sum(1 for r in results if r.get("ok"))
    failed = sum(1 for r in results if not r.get("ok"))
    runtime_info = _EMBEDDER.info() if _EMBEDDER is not None else _embedder_runtime_info()
    return {
        "results": results,
        "embedded": embedded,
        "failed": failed,
        "counts": counts,
        "runtime": runtime_info,
        "elapsed_ms": int((time.time() - started) * 1000),
    }


# ---------------------------------------------------------------------------
# M3 recommender RPCs
# ---------------------------------------------------------------------------
def _load_recommender_module():
    try:
        import recommender
        return recommender
    except Exception as exc:
        raise RpcError("recommend_unavailable", f"recommender runtime unavailable: {exc}")


def handle_playlist_seeds(params):
    limit = _to_int(params.get("limit")) or 8
    limit = max(1, min(limit, 20))
    with _DB_LOCK:
        conn = db()
        fav_meta_raw = get_meta(conn, "favorites_meta")
        liked_gid = None
        if fav_meta_raw:
            try:
                liked_gid = ((json.loads(fav_meta_raw).get("playlist") or {}).get("global_collection_id"))
            except Exception:
                liked_gid = None
        if liked_gid:
            rows = conn.execute(
                "SELECT global_collection_id, listid, name, m_count FROM playlists "
                "WHERE m_count > 0 AND global_collection_id != ? ORDER BY m_count DESC LIMIT ?",
                (liked_gid, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT global_collection_id, listid, name, m_count FROM playlists "
                "WHERE m_count > 0 ORDER BY m_count DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return {"items": [dict(r) for r in rows]}


def handle_liked_seeds(params):
    limit = _to_int(params.get("limit")) or 8
    limit = max(1, min(limit, 20))
    with _DB_LOCK:
        rows = db().execute(
            "SELECT s.hash, s.mixsongid, s.title, s.artist FROM liked_songs l "
            "JOIN songs s ON s.hash = l.hash "
            "WHERE s.mixsongid IS NOT NULL AND s.mixsongid > 0 "
            "ORDER BY l.position ASC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


def handle_recommend_info(_params):
    with _DB_LOCK:
        conn = db()
        counts = {
            "candidates": conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0],
            "candidate_groups": conn.execute("SELECT COUNT(DISTINCT group_key) FROM candidate_groups").fetchone()[0],
            "songs": conn.execute("SELECT COUNT(*) FROM songs").fetchone()[0],
            "liked_songs": conn.execute("SELECT COUNT(*) FROM liked_songs").fetchone()[0],
            "embeddings_clap": conn.execute("SELECT COUNT(*) FROM embeddings WHERE source = 'clap'").fetchone()[0],
            "plays": conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0],
        }
        row = conn.execute(
            "SELECT date, generated_at, algorithm, seed, payload FROM snapshots "
            "WHERE algorithm = ? ORDER BY date DESC, generated_at DESC LIMIT 1",
            (SNAPSHOT_ALGORITHM,),
        ).fetchone()
        latest = None
        if row:
            try:
                payload = json.loads(row["payload"])
                latest = {
                    "date": row["date"],
                    "generated_at": row["generated_at"],
                    "algorithm": row["algorithm"],
                    "seed": row["seed"],
                    "items_count": len(payload.get("items") or []),
                    "stats": payload.get("stats"),
                    "profile": payload.get("profile"),
                }
            except Exception:
                latest = {"date": row["date"], "generated_at": row["generated_at"], "error": "bad_payload"}
        last_recommend_at = _to_int(get_meta(conn, "last_recommend_at"))
        last_embed_at = _to_int(get_meta(conn, "last_embed_at"))
    return {
        "host_version": HOST_VERSION,
        "schema_version": SCHEMA_VERSION,
        "counts": counts,
        "latest_snapshot": latest,
        "last_recommend_at": last_recommend_at,
        "last_embed_at": last_embed_at,
    }


def handle_get_snapshot(params):
    date = _clean_str(params.get("date"))
    with _DB_LOCK:
        conn = db()
        if date:
            row = conn.execute(
                "SELECT date, generated_at, algorithm, seed, payload FROM snapshots WHERE date = ? AND algorithm = ?",
                (date, SNAPSHOT_ALGORITHM),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT date, generated_at, algorithm, seed, payload FROM snapshots "
                "WHERE algorithm = ? ORDER BY date DESC, generated_at DESC LIMIT 1",
                (SNAPSHOT_ALGORITHM,),
            ).fetchone()
    if not row:
        return {"snapshot": None}
    try:
        payload = json.loads(row["payload"])
    except Exception as exc:
        raise RpcError("internal", f"invalid snapshot payload: {exc}")
    return {
        "snapshot": payload,
        "meta": {
            "date": row["date"],
            "generated_at": row["generated_at"],
            "algorithm": row["algorithm"],
            "seed": row["seed"],
        },
    }


def handle_recommend_build(params):
    mod = _load_recommender_module()
    force = bool(params.get("force"))
    seed = _to_int(params.get("seed"))
    now_ms = int(time.time() * 1000)
    with _DB_LOCK:
        conn = db()
        try:
            return mod.build_snapshot(conn, now_ms, seed=seed, force=force)
        except RpcError:
            raise
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            log(f"recommend_build failed: {exc}")
            raise RpcError("recommend_failed", str(exc))


METHODS = {
    "ping": handle_ping,
    "status": handle_status,
    "ingest_play": handle_ingest_play,
    "sync_begin": handle_sync_begin,
    "sync_chunk": handle_sync_chunk,
    "sync_commit": handle_sync_commit,
    "sync_abort": handle_sync_abort,
    "embed_status": handle_embed_status,
    "embed_pending": handle_embed_pending,
    "embed_batch": handle_embed_batch,
    "playlist_seeds": handle_playlist_seeds,
    "liked_seeds": handle_liked_seeds,
    "recommend_info": handle_recommend_info,
    "get_snapshot": handle_get_snapshot,
    "recommend_build": handle_recommend_build,
}


def handle_message(payload):
    if not isinstance(payload, dict):
        return {
            "id": None,
            "ok": False,
            "error": {"code": "bad_request", "message": "payload must be an object"},
        }

    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return {
            "id": req_id,
            "ok": False,
            "error": {"code": "bad_request", "message": "params must be an object"},
        }

    handler = METHODS.get(method)
    if handler is None:
        return {
            "id": req_id,
            "ok": False,
            "error": {"code": "unknown_method", "message": f"unknown method: {method}"},
        }

    try:
        result = handler(params)
    except RpcError as exc:
        log(f"method {method} rejected: {exc.code}: {exc.message}")
        return {
            "id": req_id,
            "ok": False,
            "error": {"code": exc.code, "message": exc.message},
        }
    except Exception as exc:  # keep the host alive on handler bugs
        log(f"method {method} failed: {exc}")
        return {
            "id": req_id,
            "ok": False,
            "error": {"code": "internal", "message": str(exc)},
        }

    return {"id": req_id, "ok": True, "result": result}


# ---------------------------------------------------------------------------
# Loopback HTTP fallback
# ---------------------------------------------------------------------------
class RpcHandler(BaseHTTPRequestHandler):
    server_version = "MSRHost/0.2"

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        allow_origin = origin if origin.startswith("chrome-extension://") else "*"
        self.send_header("Access-Control-Allow-Origin", allow_origin)
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Vary", "Origin")

    def _send_json(self, status, body):
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._cors_headers()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"ok": True, "host_version": HOST_VERSION, "pid": os.getpid()})
        else:
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "use POST /rpc"}})

    def do_POST(self):
        if self.path != "/rpc":
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "use POST /rpc"}})
            return

        origin = self.headers.get("Origin", "")
        if origin and not origin.startswith("chrome-extension://"):
            self._send_json(403, {"ok": False, "error": {"code": "forbidden", "message": "origin not allowed"}})
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_LINE_BYTES:
            self._send_json(400, {"ok": False, "error": {"code": "bad_request", "message": "invalid body size"}})
            return

        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            log(f"http invalid json: {exc}")
            self._send_json(400, {"ok": False, "error": {"code": "bad_request", "message": "invalid json"}})
            return

        if not isinstance(payload, dict) or payload.get("token") != HTTP_TOKEN:
            self._send_json(403, {"ok": False, "error": {"code": "forbidden", "message": "bad token"}})
            return

        self._send_json(200, handle_message(payload))

    def log_message(self, fmt, *args):
        pass


def start_http_server():
    server = None
    try:
        ThreadingHTTPServer.allow_reuse_address = True
        server = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), RpcHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, name="msr-http", daemon=True)
        thread.start()
        log(f"http fallback listening on {HTTP_HOST}:{HTTP_PORT}")
    except OSError as exc:
        log(f"http fallback unavailable on {HTTP_HOST}:{HTTP_PORT}: {exc}")
        server = None
    return server


def main():
    log(f"started pid={os.getpid()} version={HOST_VERSION} db={DB_PATH}")
    try:
        db()
    except Exception as exc:
        log(f"database init failed: {exc}")
    http_server = start_http_server()
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            if len(line.encode("utf-8")) > MAX_LINE_BYTES:
                log("dropped oversized message")
                continue
            try:
                message = json.loads(line)
            except Exception as exc:
                log(f"invalid json: {exc}")
                continue

            if not isinstance(message, dict):
                log("ignored non-object message")
                continue

            msg_type = message.get("type")
            if msg_type == "shutdown":
                log("shutdown requested")
                break
            if msg_type == "message":
                emit(handle_message(message.get("payload")))
            else:
                log(f"ignored message type={msg_type!r}")
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        if http_server is not None:
            try:
                http_server.shutdown()
                http_server.server_close()
            except Exception:
                pass
        with _DB_LOCK:
            if _DB_CONN is not None:
                try:
                    _DB_CONN.close()
                except Exception:
                    pass
    log("exit")


if __name__ == "__main__":
    main()
