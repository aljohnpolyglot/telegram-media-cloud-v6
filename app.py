from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
import webbrowser
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from flask import Flask, jsonify, request, send_file, send_from_directory
from werkzeug.serving import make_server

from telethon import TelegramClient, functions, types, utils
from telethon.errors import MediaInvalidError, SessionPasswordNeededError

from PIL import Image, ImageOps
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass

try:
    import imageio_ffmpeg
except Exception:
    imageio_ffmpeg = None

APP_ROOT = Path(__file__).resolve().parent
STATIC_DIR = APP_ROOT / "static"
DATA_DIR = APP_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "queue.sqlite3"
PS_HELPER = APP_ROOT / "iphone_wpd.ps1"
PC_PICKER = APP_ROOT / "pc_picker.ps1"

# Telegram's public account limit is 2 GB per file (4 GB with Premium).  We use
# conservative binary-MiB caps so an encoded video never lands right on the edge.
STANDARD_UPLOAD_LIMIT_MIB = 2000
PREMIUM_UPLOAD_LIMIT_MIB = 4000
DEFAULT_COMPRESS_TARGET_RATIO = 0.93

DEFAULT_PIPELINE_CONFIG = {
    "upload_mode": "media",
    "human_readable_video_filenames": True,
    "include_recording_datetime_caption": True,
    "keep_spool_after_upload": False,
    # Blackhole parser/watcher. It is intentionally ON by default: dropping a file into
    # Spool should be enough for the cloud pipeline to notice it.
    "auto_spool_watch_enabled": True,
    "auto_spool_watch_seconds": 5,
    "auto_start_upload": True,
    # Oversized video behavior. Disabled means oversize items are SKIPPED, never deleted.
    "compress_oversize_videos": False,
    "telegram_limit_mib": STANDARD_UPLOAD_LIMIT_MIB,
    # Overlap uploads while verifier and cleanup keep their existing safety checks.
    "upload_workers": 3,
    "prioritize_large_first": False,
    # Telegram album/media-group size. 1 disables grouping; max is 10.
    "photo_album_size": 10,
    # Final cleanup agent. When ON, verified spool files are automatically removed.
    "sweeper_enabled": True,
}

MEDIA_EXTS = {
    ".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".dng",
    ".mov", ".mp4", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts",
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".alac", ".aiff", ".aif",
}
PHOTO_EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".dng"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts"}
AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".alac", ".aiff", ".aif"}
UPLOAD_MODES = {"media", "smart", "file"}
SPOOL_TEMP_SUFFIXES = {".crdownload", ".part", ".partial", ".tmp", ".download"}
SPOOL_IGNORED_DIR_NAMES = frozenset({"adobe premiere pro video previews", "adobe premiere pro audio previews"})
QUEUE_CLOUD_READY_STATUSES = frozenset({"staged", "upload_error"})
QUEUE_ACTIVE_STATUSES = frozenset({"queued", "staging", "compressing", "uploading", "uploaded_pending_verify", "verified_pending_cleanup"})
COMPRESSION_SPACE_RESERVE_BYTES = 256 * 1024 * 1024
COMPRESSION_SPACE_RETRY_GROWTH_BYTES = 64 * 1024 * 1024

APP_TOKEN = secrets.token_urlsafe(32)
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
_config_lock = threading.RLock()
_instance_mutex = None


def claim_single_instance() -> bool:
    """Keep two launch windows from sharing one Telegram session and queue."""
    global _instance_mutex
    if os.name != "nt":
        return True
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\iPhoneTelegramMediaCloudV6")
    if not mutex:
        raise ctypes.WinError()
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.kernel32.CloseHandle(mutex)
        return False
    _instance_mutex = mutex
    return True


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def cloud_home() -> Path:
    """Stable user-owned root for Spool/Cache/Work and the secret .env file."""
    if os.name == "nt" and Path("D:/").exists():
        root = Path("D:/TelegramMediaCloud")
    else:
        root = DATA_DIR / "TelegramMediaCloud"
    root.mkdir(parents=True, exist_ok=True)
    return root


def credential_env_path() -> Path:
    return cloud_home() / ".env"


def telegram_session_base() -> Path:
    """Telethon session base path (Telethon appends .session). Kept beside .env so upgrades survive."""
    return cloud_home() / "telegram_user"


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            out[key] = value
    except Exception:
        return {}
    return out


def _write_env_values(values: dict[str, str]) -> Path:
    path = credential_env_path()
    existing = _parse_env_file(path)
    existing.update({k: str(v) for k, v in values.items()})
    ordered = [
        "# Media -> Telegram Cloud Bridge credentials",
        "# Keep this file private. It is ignored by the bundled .gitignore.",
        f"TELEGRAM_API_ID={existing.get('TELEGRAM_API_ID', '')}",
        f"TELEGRAM_API_HASH={existing.get('TELEGRAM_API_HASH', '')}",
        f"TELEGRAM_PHONE={existing.get('TELEGRAM_PHONE', '')}",
        "",
    ]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(ordered), encoding="utf-8")
    tmp.replace(path)
    return path


def ensure_cloud_files() -> None:
    root = cloud_home()
    env_path = root / ".env"
    if not env_path.exists():
        _write_env_values({})
    ignore = root / ".gitignore"
    desired = (
        "# Media -> Telegram local/private state\n"
        ".env\n"
        "*.session\n"
        "*.session-journal\n"
        "Cache/\n"
        "Spool/\n"
        "Work/\n"
    )
    # Keep user additions, but guarantee our sensitive/runtime entries exist.
    if not ignore.exists():
        ignore.write_text(desired, encoding="utf-8")
    else:
        try:
            current = ignore.read_text(encoding="utf-8")
            required = [".env", "*.session", "*.session-journal", "Cache/", "Spool/", "Work/"]
            missing = [x for x in required if x not in current.splitlines()]
            if missing:
                with ignore.open("a", encoding="utf-8") as fh:
                    if current and not current.endswith("\n"):
                        fh.write("\n")
                    fh.write("\n".join(missing) + "\n")
        except Exception:
            pass


def _config_file_only() -> dict[str, Any]:
    with _config_lock:
        if not CONFIG_PATH.exists():
            return {}
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}


def load_config() -> dict[str, Any]:
    with _config_lock:
        cfg = dict(DEFAULT_PIPELINE_CONFIG)
        cfg.update(_config_file_only())
    # Environment variables win over the .env file; the .env file wins over old config secrets.
    env = _parse_env_file(credential_env_path())
    api_id = os.environ.get("TELEGRAM_API_ID") or env.get("TELEGRAM_API_ID") or cfg.get("api_id")
    api_hash = os.environ.get("TELEGRAM_API_HASH") or env.get("TELEGRAM_API_HASH") or cfg.get("api_hash")
    phone = os.environ.get("TELEGRAM_PHONE") or env.get("TELEGRAM_PHONE") or cfg.get("telegram_phone")
    if api_id:
        try:
            cfg["api_id"] = int(str(api_id).strip())
        except Exception:
            pass
    if api_hash:
        cfg["api_hash"] = str(api_hash).strip()
    if phone:
        cfg["telegram_phone"] = str(phone).strip()
    cfg["credentials_env_path"] = str(credential_env_path())
    cfg["credentials_from_env"] = bool(env.get("TELEGRAM_API_ID") and env.get("TELEGRAM_API_HASH"))
    # Clamp knobs here so stale/manual config edits cannot create pathological behavior.
    cfg["auto_spool_watch_seconds"] = max(2, min(3600, int(cfg.get("auto_spool_watch_seconds") or 5)))
    cfg["upload_workers"] = max(1, min(4, int(cfg.get("upload_workers") or 3)))
    cfg["photo_album_size"] = max(1, min(10, int(cfg.get("photo_album_size") or 10)))
    cfg["telegram_limit_mib"] = PREMIUM_UPLOAD_LIMIT_MIB if int(cfg.get("telegram_limit_mib") or STANDARD_UPLOAD_LIMIT_MIB) >= 4000 else STANDARD_UPLOAD_LIMIT_MIB
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    # Secrets live in D:\\TelegramMediaCloud\\.env, never in config.json in v6.
    with _config_lock:
        clean = dict(cfg)
        for key in ("api_id", "api_hash", "telegram_phone", "credentials_env_path", "credentials_from_env"):
            clean.pop(key, None)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CONFIG_PATH)


def update_config_values(**changes: Any) -> dict[str, Any]:
    """Atomically merge a small settings change without overwriting concurrent edits."""
    with _config_lock:
        cfg = load_config()
        cfg.update(changes)
        save_config(cfg)
        return cfg


def migrate_legacy_credentials_to_env() -> None:
    ensure_cloud_files()
    old = _config_file_only()
    api_id = old.get("api_id")
    api_hash = old.get("api_hash")
    env = _parse_env_file(credential_env_path())
    if api_id and api_hash and not (env.get("TELEGRAM_API_ID") and env.get("TELEGRAM_API_HASH")):
        _write_env_values({"TELEGRAM_API_ID": str(api_id), "TELEGRAM_API_HASH": str(api_hash), "TELEGRAM_PHONE": str(old.get("telegram_phone") or "")})
    if any(k in old for k in ("api_id", "api_hash", "telegram_phone")):
        for k in ("api_id", "api_hash", "telegram_phone"):
            old.pop(k, None)
        save_config(old)


def migrate_legacy_session_to_cloud() -> None:
    """Copy an existing v2-v5 Telethon login session into the stable D: cloud home once."""
    ensure_cloud_files()
    old = DATA_DIR / "telegram_user.session"
    new = telegram_session_base().with_suffix(".session")
    if old.exists() and not new.exists():
        try:
            shutil.copy2(old, new)
        except Exception:
            pass


def telegram_limit_bytes(cfg: dict[str, Any] | None = None) -> int:
    cfg = cfg or load_config()
    # Telegram describes these as 2 GB / 4 GB. Use decimal bytes, which is safer than
    # treating "2000 MiB" as 2,097,152,000 bytes and accidentally crossing the server cap.
    configured = int(cfg.get("telegram_limit_mib") or STANDARD_UPLOAD_LIMIT_MIB)
    return 4_000_000_000 if configured >= PREMIUM_UPLOAD_LIMIT_MIB else 2_000_000_000


def compression_target_bytes(cfg: dict[str, Any] | None = None) -> int:
    cfg = cfg or load_config()
    return int(telegram_limit_bytes(cfg) * DEFAULT_COMPRESS_TARGET_RATIO)


def compression_working_space_bytes(cfg: dict[str, Any] | None = None) -> int:
    return compression_target_bytes(cfg) + COMPRESSION_SPACE_RESERVE_BYTES


def is_compression_space_error(message: Any) -> bool:
    text = str(message or "").casefold()
    return "no space left on device" in text or "not enough free space" in text


def work_root() -> Path:
    root = spool_root().parent / "Work"
    root.mkdir(parents=True, exist_ok=True)
    return root


def media_kind(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext in PHOTO_EXTS:
        return "photo"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    return "other"


def is_media(name: str) -> bool:
    return Path(name).suffix.lower() in MEDIA_EXTS


def human_error(exc: BaseException) -> str:
    text = str(exc).strip() or exc.__class__.__name__
    return text[-1600:]


def safe_filename(name: str) -> str:
    name = Path(name).name.strip() or "media.bin"
    return re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name)


def default_spool_root() -> Path:
    if os.name == "nt" and Path("D:/").exists():
        return Path("D:/TelegramMediaCloud/Spool")
    return DATA_DIR / "spool"


def spool_root() -> Path:
    cfg = load_config()
    raw = str(cfg.get("spool_root") or "").strip()
    root = Path(raw).expanduser() if raw else default_spool_root()
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def cache_root() -> Path:
    root = spool_root().parent / "Cache"
    root.mkdir(parents=True, exist_ok=True)
    return root


def storage_info() -> dict[str, Any]:
    root = spool_root()
    usage = shutil.disk_usage(root)
    cfg = load_config()
    ledger_count = 0
    try:
        with db_conn() as conn:
            ledger_count = int(conn.execute("SELECT COUNT(*) FROM spool_ledger").fetchone()[0])
    except Exception:
        pass
    return {
        "root": str(root),
        "cloud_home": str(cloud_home()),
        "work_root": str(work_root()),
        "credentials_env_path": str(credential_env_path()),
        "credentials_env_ready": bool(cfg.get("credentials_from_env")),
        "session_path": str(telegram_session_base().with_suffix(".session")),
        "free": int(usage.free),
        "total": int(usage.total),
        "used": int(usage.used),
        "keep_spool_after_upload": bool(cfg.get("keep_spool_after_upload", False)),
        "spool_ledger_count": ledger_count,
    }


def pipeline_settings() -> dict[str, Any]:
    cfg = load_config()
    return {
        "human_readable_video_filenames": bool(cfg.get("human_readable_video_filenames", True)),
        "include_recording_datetime_caption": bool(cfg.get("include_recording_datetime_caption", True)),
        "auto_spool_watch_enabled": bool(cfg.get("auto_spool_watch_enabled", True)),
        "auto_spool_watch_seconds": int(cfg.get("auto_spool_watch_seconds") or 5),
        "auto_start_upload": bool(cfg.get("auto_start_upload", True)),
        "compress_oversize_videos": bool(cfg.get("compress_oversize_videos", False)),
        "telegram_limit_mib": int(cfg.get("telegram_limit_mib") or STANDARD_UPLOAD_LIMIT_MIB),
        "compress_target_mib": int(compression_target_bytes(cfg) / 1024 / 1024),
        "upload_workers": int(cfg.get("upload_workers") or 3),
        "prioritize_large_first": bool(cfg.get("prioritize_large_first", False)),
        "photo_album_size": int(cfg.get("photo_album_size") or 10),
        "sweeper_enabled": bool(cfg.get("sweeper_enabled", True)),
        "compression_strategy": "duration-aware bitrate",
    }


def file_sha256(path: Path, progress: Callable[[int, int], None] | None = None) -> str:
    total = path.stat().st_size
    done = 0
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return h.hexdigest()


def is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except Exception:
        return False


def spool_path_key(path: Path) -> str:
    # Windows paths are case-insensitive; normcase also keeps Linux test runs deterministic.
    try:
        value = str(path.resolve())
    except Exception:
        value = str(path.absolute())
    return os.path.normcase(value).casefold()


def stage_signature(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
        return {"stage_mtime_ns": int(st.st_mtime_ns), "stage_file_id": str(getattr(st, "st_ino", ""))}
    except Exception:
        return {"stage_mtime_ns": None, "stage_file_id": None}


def prune_empty_spool_dirs(start: Path) -> None:
    """Remove empty spool subfolders after verified cloud cleanup, never the spool root itself."""
    root = spool_root()
    current = start
    while current != root and is_under(current, root):
        try:
            current.rmdir()
        except OSError:
            break
        except Exception:
            break
        current = current.parent


# ----------------------------- SQLite queue -----------------------------

SQLITE_BUSY_BACKOFF_SECONDS = (0.05, 0.10, 0.25, 0.50, 1.00)


def _sqlite_busy(exc: BaseException) -> bool:
    message = str(exc).casefold()
    code = getattr(exc, "sqlite_errorcode", None)
    return code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or "database is locked" in message or "database table is locked" in message


class RetryingSQLiteConnection(sqlite3.Connection):
    """Connection-local bounded SQLITE_BUSY retry; connections are never shared by threads."""
    def _retry(self, operation: Callable[[], Any]) -> Any:
        for attempt, delay in enumerate((*SQLITE_BUSY_BACKOFF_SECONDS, None)):
            try:
                return operation()
            except sqlite3.OperationalError as exc:
                if not _sqlite_busy(exc) or delay is None:
                    raise
                time.sleep(delay)
        raise AssertionError("unreachable")

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self._retry(lambda: super(RetryingSQLiteConnection, self).execute(sql, parameters))

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        parameters = tuple(seq_of_parameters)
        return self._retry(lambda: super(RetryingSQLiteConnection, self).executemany(sql, parameters))

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        return self._retry(lambda: super(RetryingSQLiteConnection, self).executescript(sql_script))


@contextmanager
def db_conn():
    """Yield one short-lived SQLite connection and always close it on this thread."""
    conn = sqlite3.connect(
        DB_PATH, timeout=15, isolation_level=None, factory=RetryingSQLiteConnection,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
    finally:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        conn.close()


def init_db() -> None:
    with db_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS queue (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                relative_path TEXT NOT NULL,
                name TEXT NOT NULL,
                size INTEGER NOT NULL DEFAULT 0,
                modified TEXT,
                kind TEXT NOT NULL DEFAULT 'other',
                status TEXT NOT NULL DEFAULT 'queued',
                added_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'iphone',
                source_path TEXT,
                delete_source INTEGER NOT NULL DEFAULT 0,
                source_deleted INTEGER NOT NULL DEFAULT 0,
                source_delete_error TEXT,
                stage_path TEXT,
                stage_size INTEGER,
                stage_sha256 TEXT,
                stage_mtime_ns INTEGER,
                stage_file_id TEXT,
                staged_utc TEXT,
                upload_mode TEXT,
                message_id INTEGER,
                remote_size INTEGER,
                remote_name TEXT,
                lossless_verified INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                completed_utc TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
            CREATE INDEX IF NOT EXISTS idx_queue_source ON queue(source_type, source_path);

            CREATE TABLE IF NOT EXISTS spool_ledger (
                path_key TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                message_id INTEGER,
                completed_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_spool_ledger_completed ON spool_ledger(completed_utc);
            """
        )
        existing = {r[1] for r in conn.execute("PRAGMA table_info(queue)").fetchall()}
        migrations = {
            "source_type": "TEXT NOT NULL DEFAULT 'iphone'",
            "source_path": "TEXT",
            "delete_source": "INTEGER NOT NULL DEFAULT 0",
            "source_deleted": "INTEGER NOT NULL DEFAULT 0",
            "source_delete_error": "TEXT",
            "stage_path": "TEXT",
            "stage_size": "INTEGER",
            "stage_sha256": "TEXT",
            "stage_mtime_ns": "INTEGER",
            "stage_file_id": "TEXT",
            "staged_utc": "TEXT",
            "upload_mode": "TEXT",
            "lossless_verified": "INTEGER NOT NULL DEFAULT 0",
            "compression_status": "TEXT",
            "compressed_path": "TEXT",
            "compressed_size": "INTEGER",
            "compression_ratio": "REAL",
            "verified_utc": "TEXT",
            "album_group_id": "TEXT",
            "upload_size": "INTEGER",
            "duration_seconds": "REAL",
            "width": "INTEGER",
            "height": "INTEGER",
            "codec": "TEXT",
            "recorded_at": "TEXT",
            "recorded_at_source": "TEXT",
            "recorded_at_is_fallback": "INTEGER NOT NULL DEFAULT 0",
            "telegram_display_name": "TEXT",
            "metadata_cache_version": "INTEGER",
            "metadata_path": "TEXT",
            "metadata_size": "INTEGER",
            "metadata_mtime_ns": "INTEGER",
            "metadata_file_id": "TEXT",
            "metadata_probe_error": "TEXT",
            "swept_utc": "TEXT",
        }
        for col, decl in migrations.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE queue ADD COLUMN {col} {decl}")

        # v2/v3 compatibility columns may exist. Map cleanup_source only if present.
        existing = {r[1] for r in conn.execute("PRAGMA table_info(queue)").fetchall()}
        if "cleanup_source" in existing:
            conn.execute("UPDATE queue SET delete_source=cleanup_source WHERE delete_source=0 AND cleanup_source=1")
        conn.execute("UPDATE queue SET source_type='iphone' WHERE source_type IS NULL OR source_type='' ")
        # v2 may already have Telegram-delivered rows whose temporary stage was cleaned up.
        # Treat those as completed so v3 never uploads them twice merely because its new D: spool fields are empty.
        conn.execute("UPDATE queue SET status='done', completed_utc=COALESCE(completed_utc,updated_utc) WHERE status='uploaded_verified'")
        conn.execute("UPDATE queue SET status='done', source_delete_error=COALESCE(source_delete_error,last_error), completed_utc=COALESCE(completed_utc,updated_utc) WHERE status='delete_failed'")
        conn.execute("UPDATE queue SET status='queued' WHERE status IN ('error','source_missing') AND stage_path IS NULL")

        # Interrupted work is resumed from the durable stage if possible.
        rows = conn.execute("SELECT id,status,stage_path,size,compressed_path,source_type FROM queue WHERE status IN ('staging','uploading','compressing')").fetchall()
        for row in rows:
            p = Path(row["stage_path"]) if row["stage_path"] else None
            if p and p.exists():
                actual_size = int(p.stat().st_size)
                # A direct Spool row is already the durable local source. If an earlier
                # scanner pass captured an incomplete size, rebaseline to the current
                # file identity instead of sending it back to ingest.
                direct_spool = str(row["source_type"] or "") == "spool" or is_under(p, spool_root())
                size_matches = not row["size"] or actual_size == int(row["size"])
                if direct_spool or size_matches:
                    signature = stage_signature(p)
                    cp = Path(row["compressed_path"]) if row["compressed_path"] else None
                    if row["status"] == "compressing" and cp:
                        try:
                            cp.unlink(missing_ok=True)
                        except Exception:
                            pass
                    conn.execute(
                        "UPDATE queue SET status='staged', size=?, stage_size=?, stage_mtime_ns=?, stage_file_id=?, "
                        "compression_status=CASE WHEN status='compressing' THEN NULL ELSE compression_status END, "
                        "updated_utc=?, last_error='Recovered after restart.' WHERE id=?",
                        (actual_size, actual_size, signature["stage_mtime_ns"], signature["stage_file_id"], utc_now(), row["id"]),
                    )
                    continue
            conn.execute("UPDATE queue SET status='queued', updated_utc=?, last_error='Recovered after restart; source needs staging again.' WHERE id=?", (utc_now(), row["id"]))


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def queue_list(include_done: bool = True) -> list[dict[str, Any]]:
    with db_conn() as conn:
        if include_done:
            rows = conn.execute("SELECT * FROM queue ORDER BY seq").fetchall()
        else:
            rows = conn.execute("SELECT * FROM queue WHERE status <> 'done' ORDER BY seq").fetchall()
    return [row_to_dict(r) for r in rows]


def queue_list_ui(limit: int = 400) -> tuple[list[dict[str, Any]], bool]:
    # Keep the browser responsive even when a whole iPhone (thousands of files) is queued.
    # Active/error rows are shown first; old completed rows are only a UI sample.
    limit = max(50, min(1200, int(limit or 400)))
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM queue ORDER BY CASE WHEN status='done' THEN 1 ELSE 0 END, seq LIMIT ?",
            (limit + 1,),
        ).fetchall()
    truncated = len(rows) > limit
    rows = rows[:limit]
    return [row_to_dict(r) for r in rows], truncated


def queue_get(qid: str) -> dict[str, Any] | None:
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM queue WHERE id=?", (qid,)).fetchone()
    return row_to_dict(row) if row else None


def queue_update(qid: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_utc"] = utc_now()
    keys = list(fields)
    sql = "UPDATE queue SET " + ", ".join(f"{k}=?" for k in keys) + " WHERE id=?"
    vals = [fields[k] for k in keys] + [qid]
    with db_conn() as conn:
        conn.execute(sql, vals)


def queue_claim_upload_job(qids: list[str], album_group_id: str | None = None) -> bool:
    """Atomically claim an upload job and commit before any file/network work begins."""
    ids = [str(qid) for qid in qids if qid]
    if not ids:
        return False
    now = utc_now()
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT id,status,stage_path FROM queue WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
            if len(rows) != len(ids) or any(
                str(row["status"]) not in QUEUE_CLOUD_READY_STATUSES or not row["stage_path"]
                for row in rows
            ):
                conn.execute("ROLLBACK")
                return False
            cursor = conn.execute(
                f"UPDATE queue SET status='uploading',album_group_id=?,last_error=NULL,updated_utc=? "
                f"WHERE id IN ({placeholders}) AND status IN ('staged','upload_error')",
                [album_group_id, now, *ids],
            )
            if int(cursor.rowcount) != len(ids):
                conn.execute("ROLLBACK")
                return False
            conn.execute("COMMIT")
            return True
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


VIDEO_METADATA_CACHE_VERSION = 1
_video_metadata_lock = threading.RLock()


def _ffprobe_exe() -> str | None:
    """Use the system ffprobe when available; imageio-ffmpeg bundles ffmpeg only."""
    found = shutil.which("ffprobe")
    if found:
        return found
    if imageio_ffmpeg is not None:
        try:
            ffmpeg = Path(imageio_ffmpeg.get_ffmpeg_exe())
            sibling = ffmpeg.with_name("ffprobe" + ffmpeg.suffix)
            if sibling.exists():
                return str(sibling)
        except Exception:
            pass
    return None


def _parse_embedded_timestamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    # A few QuickTime writers use a space separator or an offset without a colon.
    if re.search(r"[+-]\d{4}$", raw):
        raw = raw[:-5] + raw[-5:-2] + ":" + raw[-2:]
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        parsed = None
        for fmt in ("%Y:%m:%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if parsed is None or parsed.year < 1970 or parsed.year > 2200:
        return None
    return parsed


def _iso_datetime(value: datetime) -> str:
    # datetime.isoformat preserves a supplied offset instead of normalizing it to UTC.
    return value.isoformat(timespec="seconds")


def _tag_value(tags: dict[str, Any], wanted: str) -> Any:
    wanted_cf = wanted.casefold()
    for key, value in (tags or {}).items():
        if str(key).casefold() == wanted_cf:
            return value
    return None


def _probe_video_metadata(path: Path) -> dict[str, Any]:
    """Read video metadata once with ffprobe. Missing embedded date is not an error."""
    exe = _ffprobe_exe()
    if not exe:
        return {"probe_error": "ffprobe is unavailable"}
    proc = subprocess.run(
        [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=_ps_creationflags(), timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "ffprobe failed").strip()[-1200:])
    payload = json.loads(proc.stdout or "{}")
    fmt = payload.get("format") or {}
    format_tags = fmt.get("tags") or {}
    streams = list(payload.get("streams") or [])
    video = next((x for x in streams if str(x.get("codec_type") or "").casefold() == "video"), {})
    stream_tags = video.get("tags") or {}

    candidates: list[tuple[str, Any]] = [
        ("com.apple.quicktime.creationdate", _tag_value(format_tags, "com.apple.quicktime.creationdate")),
        ("creation_time", _tag_value(format_tags, "creation_time")),
        ("creation_time", _tag_value(stream_tags, "creation_time")),
    ]
    # Cover other explicit recording/creation tags only after the required priority order.
    for scope, tags in (("format", format_tags), ("video_stream", stream_tags)):
        for key, value in tags.items():
            key_text = str(key)
            key_cf = key_text.casefold()
            if key_cf in {"com.apple.quicktime.creationdate", "creation_time"}:
                continue
            if any(token in key_cf for token in ("creation", "record", "timestamp", "date")):
                candidates.append((f"{scope}.{key_text}", value))

    recorded_at = None
    recorded_source = None
    for source, value in candidates:
        parsed = _parse_embedded_timestamp(value)
        if parsed is not None:
            recorded_at = _iso_datetime(parsed)
            recorded_source = source
            break

    def number(value: Any) -> float | None:
        try:
            n = float(value)
            return n if math.isfinite(n) else None
        except (TypeError, ValueError):
            return None

    duration = number(video.get("duration")) or number(fmt.get("duration"))
    return {
        "recorded_at": recorded_at,
        "recorded_at_source": recorded_source,
        "recorded_at_is_fallback": False,
        "duration_seconds": duration if duration and duration > 0 else None,
        "width": int(video["width"]) if str(video.get("width") or "").isdigit() else None,
        "height": int(video["height"]) if str(video.get("height") or "").isdigit() else None,
        "codec": str(video.get("codec_name") or "").strip() or None,
        "probe_error": None,
    }


def _fallback_video_timestamp(record: dict[str, Any], path: Path, stat_result: os.stat_result) -> tuple[str | None, str | None]:
    # For iPhone/WPD rows, modified is the device-provided filesystem date and survives
    # staging. A copied stage file's own mtime may instead be the copy time.
    for value, source in ((record.get("modified"), "filesystem.modified"),):
        parsed = _parse_embedded_timestamp(value)
        if parsed is not None:
            return _iso_datetime(parsed), source
    for value, source in (
        (datetime.fromtimestamp(stat_result.st_mtime, timezone.utc), "filesystem.mtime"),
        (datetime.fromtimestamp(stat_result.st_ctime, timezone.utc), "filesystem.ctime"),
    ):
        if value:
            return _iso_datetime(value), source
    return None, None


def _metadata_signature_matches(record: dict[str, Any], path: Path, stat_result: os.stat_result) -> bool:
    try:
        return (
            int(record.get("metadata_cache_version") or 0) == VIDEO_METADATA_CACHE_VERSION
            and str(record.get("metadata_path") or "").casefold() == str(path.resolve()).casefold()
            and int(record.get("metadata_size") or -1) == int(stat_result.st_size)
            and int(record.get("metadata_mtime_ns") or -1) == int(stat_result.st_mtime_ns)
            and str(record.get("metadata_file_id") or "") == str(getattr(stat_result, "st_ino", ""))
        )
    except Exception:
        return False


def ensure_video_metadata(qid: str, record: dict[str, Any], path: Path) -> dict[str, Any]:
    """Parser/metadata-agent entry point. It caches successes and fallback decisions."""
    if str(record.get("kind") or media_kind(record.get("name", ""))) != "video":
        return record
    try:
        stat_result = path.stat()
    except Exception:
        return record
    if _metadata_signature_matches(record, path, stat_result):
        return record

    with _video_metadata_lock:
        latest = queue_get(qid) or record
        try:
            stat_result = path.stat()
        except Exception:
            return latest
        if _metadata_signature_matches(latest, path, stat_result):
            return latest
        try:
            metadata = _probe_video_metadata(path)
        except Exception as exc:
            metadata = {"probe_error": human_error(exc)}
        recorded_at = metadata.get("recorded_at")
        recorded_source = metadata.get("recorded_at_source")
        is_fallback = bool(metadata.get("recorded_at_is_fallback", False))
        if not recorded_at:
            recorded_at, recorded_source = _fallback_video_timestamp(latest, path, stat_result)
            is_fallback = bool(recorded_at)
        fields: dict[str, Any] = {
            "metadata_cache_version": VIDEO_METADATA_CACHE_VERSION,
            "metadata_path": str(path.resolve()),
            "metadata_size": int(stat_result.st_size),
            "metadata_mtime_ns": int(stat_result.st_mtime_ns),
            "metadata_file_id": str(getattr(stat_result, "st_ino", "")),
            "recorded_at": recorded_at,
            "recorded_at_source": recorded_source,
            "recorded_at_is_fallback": int(is_fallback),
            "metadata_probe_error": metadata.get("probe_error"),
        }
        for key in ("duration_seconds", "width", "height", "codec"):
            if metadata.get(key) is not None:
                fields[key] = metadata[key]
        # This is the original-file display name. Compressed uploads derive their .mp4
        # extension later, while retaining this source identity and timestamp.
        refreshed = dict(latest)
        refreshed.update(fields)
        fields["telegram_display_name"] = telegram_display_filename(refreshed, path=None, cfg=load_config())
        queue_update(qid, **fields)
        return queue_get(qid) or (refreshed | fields)


def _recorded_datetime(record: dict[str, Any]) -> datetime | None:
    return _parse_embedded_timestamp(record.get("recorded_at"))


def telegram_display_filename(record: dict[str, Any], path: Path | None = None, cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    original = safe_filename(str(record.get("name") or (path.name if path else "media.bin")))
    if str(record.get("kind") or media_kind(original)) != "video" or not bool(cfg.get("human_readable_video_filenames", True)):
        return original
    when = _recorded_datetime(record)
    if when is None:
        return original
    stem = Path(original).stem
    suffix = Path(original).suffix
    if path and record.get("compressed_path") and str(path.resolve()).casefold() == str(Path(str(record["compressed_path"])).resolve()).casefold():
        suffix = Path(path.name).suffix or suffix
    stamp = when.strftime("%Y-%m-%d %H-%M-%S")
    return safe_filename(f"{stamp} - {stem}{suffix}")


def _timezone_label(value: datetime) -> str | None:
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    seconds = int(value.utcoffset().total_seconds())
    sign = "+" if seconds >= 0 else "-"
    seconds = abs(seconds)
    return f"{sign}{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}"


def telegram_video_caption(record: dict[str, Any], display_name: str, cfg: dict[str, Any] | None = None, path: Path | None = None) -> str:
    cfg = cfg or load_config()
    lines: list[str] = []
    when = _recorded_datetime(record)
    if bool(cfg.get("include_recording_datetime_caption", True)) and when is not None:
        day = when.strftime("%B %d, %Y").replace(" 0", " ")
        hour = when.strftime("%I:%M:%S %p").lstrip("0")
        if bool(record.get("recorded_at_is_fallback")):
            lines.append(f"Date: {day} · {hour}")
            lines.append("⚠️ Source: filesystem date — embedded recording time unavailable")
        else:
            lines.append(f"Recorded: {day} · {hour}")
        tz_label = _timezone_label(when)
        if tz_label:
            lines.append(f"Timezone: {tz_label}")
    original = safe_filename(str(record.get("name") or "media.bin"))
    if display_name != original:
        lines.append(f"Original: {original}")
    if path and record.get("compressed_path") and str(path.resolve()).casefold() == str(Path(str(record["compressed_path"])).resolve()).casefold():
        lines.append("⚠️ Compressed for Telegram")
    lines.append(f"media-cloud:{record['id']}")
    return "\n".join(lines)


def telegram_photo_caption(record: dict[str, Any], cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    when = _parse_embedded_timestamp(record.get("modified"))
    lines: list[str] = []
    if bool(cfg.get("include_recording_datetime_caption", True)) and when is not None:
        when = when.astimezone() if when.tzinfo is not None else when
        day = when.strftime("%B %d, %Y").replace(" 0", " ")
        hour = when.strftime("%I:%M:%S %p").lstrip("0")
        lines.append(f"Taken: {day} · {hour}")
        tz_label = _timezone_label(when)
        if tz_label:
            lines.append(f"Timezone: {tz_label}")
    else:
        lines.append(safe_filename(str(record.get("name") or "photo")))
    lines.append(f"media-cloud:{record['id']}")
    return "\n".join(lines)


def queue_insert(
    *,
    name: str,
    relative_path: str,
    size: int,
    modified: str | None,
    source_type: str,
    source_path: str | None,
    delete_source: bool,
    status: str = "queued",
    stage_path: str | None = None,
    stage_sha256: str | None = None,
) -> str | None:
    if not is_media(name):
        return None
    identity = source_path or relative_path
    with db_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM queue WHERE source_type=? AND COALESCE(source_path,relative_path)=? AND status <> 'done' LIMIT 1",
            (source_type, identity),
        ).fetchone()
        if existing:
            return None
        qid = str(uuid.uuid4())
        now = utc_now()
        stage_size = None
        staged_utc = None
        if stage_path:
            try:
                stage_size = Path(stage_path).stat().st_size
                staged_utc = now
            except Exception:
                pass
        conn.execute(
            """
            INSERT INTO queue(
                id,relative_path,name,size,modified,kind,status,added_utc,updated_utc,
                source_type,source_path,delete_source,source_deleted,stage_path,stage_size,stage_sha256,staged_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                qid, relative_path, name, int(size or 0), modified, media_kind(name), status, now, now,
                source_type, source_path, int(bool(delete_source)), 0, stage_path, stage_size, stage_sha256, staged_utc,
            ),
        )
        if stage_path:
            signature = stage_signature(Path(stage_path))
            conn.execute("UPDATE queue SET stage_mtime_ns=?,stage_file_id=? WHERE id=?", (signature["stage_mtime_ns"], signature["stage_file_id"], qid))
    return qid


def queue_add_iphone(items: list[dict[str, Any]], delete_source: bool = True) -> tuple[int, int]:
    # Bulk insert in one SQLite transaction. Selecting several cached folders can resolve
    # to many thousands of media files; opening/committing a DB connection per file made
    # v3 feel unnecessarily slow before the first byte even reached the D: spool.
    prepared: list[tuple[str, str, int, Any]] = []
    skipped = 0
    seen: set[str] = set()
    for item in items:
        rel = str(item.get("relative_path") or "").strip().strip("\\")
        name = str(item.get("name") or Path(rel).name).strip()
        if not rel or not name or not is_media(name):
            skipped += 1
            continue
        identity = rel.casefold()
        if identity in seen:
            skipped += 1
            continue
        seen.add(identity)
        prepared.append((rel, name, int(item.get("size") or 0), item.get("modified")))

    if not prepared:
        return 0, skipped

    now = utc_now()
    added = 0
    with db_conn() as conn:
        existing = {
            str(r["identity"] or "").casefold()
            for r in conn.execute(
                "SELECT COALESCE(source_path,relative_path) AS identity FROM queue WHERE source_type='iphone' AND status<>'done'"
            ).fetchall()
        }
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows: list[tuple[Any, ...]] = []
            for rel, name, size, modified in prepared:
                if rel.casefold() in existing:
                    skipped += 1
                    continue
                existing.add(rel.casefold())
                qid = str(uuid.uuid4())
                rows.append((
                    qid, rel, name, size, modified, media_kind(name), "queued", now, now,
                    "iphone", None, int(bool(delete_source)), 0, None, None, None, None,
                ))
            if rows:
                conn.executemany(
                    """
                    INSERT INTO queue(
                        id,relative_path,name,size,modified,kind,status,added_utc,updated_utc,
                        source_type,source_path,delete_source,source_deleted,stage_path,stage_size,stage_sha256,staged_utc
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    rows,
                )
                added = len(rows)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    if added:
        ingest_manager.kick()
    return added, skipped


def local_file_records(paths: list[str], delete_source: bool) -> tuple[int, int]:
    prepared: list[tuple[Path, int, str, bool]] = []
    skipped = 0
    sp_root = spool_root()
    seen: set[str] = set()
    for raw in paths:
        try:
            p = Path(raw).expanduser().resolve()
            if not p.is_file() or not is_media(p.name):
                skipped += 1
                continue
            identity = str(p).casefold()
            if identity in seen:
                skipped += 1
                continue
            seen.add(identity)
            st = p.stat()
            modified = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()
            delete_this = bool(delete_source and not is_under(p, sp_root))
            prepared.append((p, int(st.st_size), modified, delete_this))
        except Exception:
            skipped += 1
    if not prepared:
        return 0, skipped

    now = utc_now()
    added = 0
    with db_conn() as conn:
        existing = {
            str(r["identity"] or "").casefold()
            for r in conn.execute(
                "SELECT COALESCE(source_path,relative_path) AS identity FROM queue WHERE source_type='local' AND status<>'done'"
            ).fetchall()
        }
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows: list[tuple[Any, ...]] = []
            for p, size, modified, delete_this in prepared:
                identity = str(p).casefold()
                if identity in existing:
                    skipped += 1
                    continue
                existing.add(identity)
                qid = str(uuid.uuid4())
                rows.append((
                    qid, str(p), p.name, size, modified, media_kind(p.name), "queued", now, now,
                    "local", str(p), int(delete_this), 0, None, None, None, None,
                ))
            if rows:
                conn.executemany(
                    """
                    INSERT INTO queue(
                        id,relative_path,name,size,modified,kind,status,added_utc,updated_utc,
                        source_type,source_path,delete_source,source_deleted,stage_path,stage_size,stage_sha256,staged_utc
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    rows,
                )
                added = len(rows)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    if added:
        ingest_manager.kick()
    return added, skipped



def spool_ledger_mark(path: Path, message_id: int | None) -> None:
    """Remember a successfully delivered spool file so Keep-on-D: never causes re-upload loops."""
    try:
        st = path.stat()
    except Exception:
        return
    key = spool_path_key(path)
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO spool_ledger(path_key,path,size,mtime_ns,message_id,completed_utc)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(path_key) DO UPDATE SET
                path=excluded.path,
                size=excluded.size,
                mtime_ns=excluded.mtime_ns,
                message_id=excluded.message_id,
                completed_utc=excluded.completed_utc
            """,
            (key, str(path), int(st.st_size), int(st.st_mtime_ns), int(message_id) if message_id is not None else None, utc_now()),
        )


def spool_scan_candidates(settle_seconds: float = 0.8) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Recursively inventory arbitrary media already inside the spool without re-copying it.

    Files already represented by queue rows are skipped. Successfully uploaded files retained by
    Keep-on-D: are skipped using spool_ledger. Candidate size/mtime is sampled twice so an Explorer
    copy that is still growing is not accidentally queued mid-write.
    """
    root = spool_root()
    root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    with db_conn() as conn:
        managed = {}
        for raw in conn.execute(
            "SELECT id,status,stage_path,size,stage_size,stage_mtime_ns,stage_file_id FROM queue WHERE stage_path IS NOT NULL AND stage_path<>''"
        ).fetchall():
            if raw["stage_path"]:
                managed[spool_path_key(Path(str(raw["stage_path"])))] = row_to_dict(raw)
        ledger = {
            str(r["path_key"]): (int(r["size"]), int(r["mtime_ns"]))
            for r in conn.execute("SELECT path_key,size,mtime_ns FROM spool_ledger").fetchall()
        }

    first: dict[str, dict[str, Any]] = {}
    stats = {
        "folders": 0, "media_seen": 0, "bytes_seen": 0,
        "already_queued": 0, "already_uploaded": 0, "unsettled": 0, "errors": 0,
        "stabilized_existing": 0,
    }

    def on_walk_error(_exc: OSError) -> None:
        stats["errors"] += 1

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=on_walk_error, followlinks=False):
        stats["folders"] += 1
        # Never follow directory symlinks/reparse-style links into another tree.
        safe_dirs = []
        for d in dirnames:
            if d.casefold() in SPOOL_IGNORED_DIR_NAMES:
                continue
            dp = Path(dirpath) / d
            try:
                if not dp.is_symlink():
                    safe_dirs.append(d)
            except Exception:
                continue
        dirnames[:] = safe_dirs

        for filename in filenames:
            if Path(filename).suffix.lower() in SPOOL_TEMP_SUFFIXES:
                continue
            p = Path(dirpath) / filename
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
                if int(st.st_size) <= 0:
                    stats["unsettled"] += 1
                    continue
            except Exception:
                stats["errors"] += 1
                continue

            stats["media_seen"] += 1
            stats["bytes_seen"] += int(st.st_size)
            key = spool_path_key(p)
            if key in managed:
                row = managed[key]
                size_changed = int(row.get("stage_size") or row.get("size") or -1) != int(st.st_size)
                mtime_changed = row.get("stage_mtime_ns") is None or int(row.get("stage_mtime_ns")) != int(st.st_mtime_ns)
                identity_changed = row.get("stage_file_id") is None or str(row.get("stage_file_id")) != str(getattr(st, "st_ino", ""))
                if size_changed or mtime_changed or identity_changed:
                    first[key] = {
                        "path": p, "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns),
                        "existing_qid": str(row["id"]),
                    }
                    stats["stabilized_existing"] += 1
                else:
                    stats["already_queued"] += 1
                continue
            old = ledger.get(key)
            if old and old == (int(st.st_size), int(st.st_mtime_ns)):
                stats["already_uploaded"] += 1
                continue
            first[key] = {"path": p, "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}

    # One batched settle window for the whole scan instead of sleeping once per file.
    if first and settle_seconds > 0:
        time.sleep(max(0.15, min(3.0, float(settle_seconds))))

    candidates: list[dict[str, Any]] = []
    for key, first_item in first.items():
        p = first_item["path"]
        size1 = int(first_item["size"])
        mtime1 = int(first_item["mtime_ns"])
        try:
            st = p.stat()
            size2 = int(st.st_size)
            mtime2 = int(st.st_mtime_ns)
            if size2 <= 0 or size2 != size1 or mtime2 != mtime1:
                stats["unsettled"] += 1
                continue
            try:
                rel = str(p.relative_to(root))
            except Exception:
                rel = p.name
            candidates.append({
                "path": str(p),
                "path_key": key,
                "relative_path": rel.replace("/", "\\"),
                "name": p.name,
                "size": size2,
                "mtime_ns": mtime2,
                "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            })
            if first_item.get("existing_qid"):
                candidates[-1]["existing_qid"] = first_item["existing_qid"]
        except Exception:
            stats["errors"] += 1

    stats["candidates"] = len(candidates)
    stats["candidate_bytes"] = sum(int(x["size"]) for x in candidates)
    stats["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return candidates, stats


def queue_add_spool(items: list[dict[str, Any]]) -> tuple[int, int]:
    """Register spool-resident media as already-staged queue rows in one transaction."""
    if not items:
        return 0, 0
    now = utc_now()
    added = 0
    skipped = 0
    added_ids: list[tuple[str, Path]] = []
    updated_ids: list[tuple[str, Path]] = []
    cfg = load_config()
    with db_conn() as conn:
        existing = {
            spool_path_key(Path(str(r["stage_path"]))) : row_to_dict(r)
            for r in conn.execute("SELECT * FROM queue WHERE stage_path IS NOT NULL AND stage_path<>''").fetchall()
            if r["stage_path"]
        }
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows: list[tuple[Any, ...]] = []
            for item in items:
                p = Path(str(item.get("path") or ""))
                if not p.exists() or not p.is_file() or p.suffix.lower() in SPOOL_TEMP_SUFFIXES or not is_under(p, spool_root()):
                    skipped += 1
                    continue
                key = spool_path_key(p)
                try:
                    st = p.stat()
                except Exception:
                    skipped += 1
                    continue
                # Re-check the scan signature right before inserting.
                if int(st.st_size) != int(item.get("size") or -1) or int(st.st_mtime_ns) != int(item.get("mtime_ns") or -1):
                    skipped += 1
                    continue
                current = existing.get(key)
                if current:
                    active_states = {"staging", "uploading", "uploaded_pending_verify", "verified_pending_cleanup"}
                    if str(current.get("status") or "") in active_states or str(current.get("status") or "") == "done":
                        skipped += 1
                        continue
                    physical_changed = (
                        int(current.get("stage_size") or current.get("size") or -1) != int(st.st_size)
                        or current.get("stage_mtime_ns") is None
                        or int(current.get("stage_mtime_ns")) != int(st.st_mtime_ns)
                        or current.get("stage_file_id") is None
                        or str(current.get("stage_file_id")) != str(getattr(st, "st_ino", ""))
                    )
                    status = str(current.get("status") or "")
                    can_rearm_oversize = int(st.st_size) <= telegram_limit_bytes(cfg) or (
                        str(current.get("kind") or media_kind(p.name)) == "video" and bool(cfg.get("compress_oversize_videos", False))
                    )
                    target_status = "staged" if status != "skipped_oversize" or can_rearm_oversize else "skipped_oversize"
                    updates: dict[str, Any] = {
                        "size": int(st.st_size), "stage_size": int(st.st_size), "stage_mtime_ns": int(st.st_mtime_ns),
                        "stage_file_id": str(getattr(st, "st_ino", "")), "modified": item.get("modified"),
                        "stage_path": str(p), "status": target_status, "staged_utc": now,
                    }
                    if target_status == "staged":
                        updates["last_error"] = None
                    if physical_changed:
                        updates.update({"stage_sha256": None, "compressed_path": None, "compressed_size": None,
                                        "compression_ratio": None, "compression_status": None})
                    conn.execute(
                        "UPDATE queue SET " + ", ".join(f"{key_name}=?" for key_name in updates) + ", updated_utc=? WHERE id=?",
                        list(updates.values()) + [now, str(current["id"])],
                    )
                    updated_ids.append((str(current["id"]), p))
                    continue
                qid = str(uuid.uuid4())
                existing[key] = {"id": qid, "status": "staged", "kind": media_kind(p.name), "stage_size": int(st.st_size),
                                 "size": int(st.st_size), "stage_mtime_ns": int(st.st_mtime_ns),
                                 "stage_file_id": str(getattr(st, "st_ino", ""))}
                rows.append((
                    qid,
                    str(item.get("relative_path") or p.name),
                    p.name,
                    int(st.st_size),
                    item.get("modified"),
                    media_kind(p.name),
                    "staged",
                    now, now,
                    "spool", str(p), 0, 0,
                    str(p), int(st.st_size), None, int(st.st_mtime_ns), str(getattr(st, "st_ino", "")), now,
                ))
                added_ids.append((qid, p))
            if rows:
                conn.executemany(
                    """
                    INSERT INTO queue(
                        id,relative_path,name,size,modified,kind,status,added_utc,updated_utc,
                        source_type,source_path,delete_source,source_deleted,stage_path,stage_size,stage_sha256,stage_mtime_ns,stage_file_id,staged_utc
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    rows,
                )
                added = len(rows)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    for qid, path in added_ids:
        try:
            record = queue_get(qid)
            if record and record.get("kind") == "video":
                ensure_video_metadata(qid, record, path)
        except Exception:
            # Metadata must never prevent a spool item from entering the durable queue.
            pass
    for qid, path in updated_ids:
        try:
            record = queue_get(qid)
            if record and record.get("kind") == "video":
                ensure_video_metadata(qid, record, path)
        except Exception:
            pass
    return added, skipped


_spool_scan_lock = threading.Lock()


def spool_clean_scan(settle_seconds: float = 0.8) -> dict[str, Any]:
    # Manual scans and the automatic blackhole watcher share one scanner so they never
    # race each other or double-admit a just-finished Explorer copy.
    with _spool_scan_lock:
        candidates, stats = spool_scan_candidates(settle_seconds=settle_seconds)
        cfg = load_config()
        if bool(cfg.get("prioritize_large_first")):
            candidates.sort(key=lambda x: int(x.get("size") or 0), reverse=True)
        added, skipped = queue_add_spool(candidates)
        stats.update({
            "added": added,
            "updated_existing": sum(1 for x in candidates if x.get("existing_qid")),
            "insert_skipped": skipped,
            "root": str(spool_root()),
            "scanned_utc": utc_now(),
        })
        return stats


@dataclass
class WatcherState:
    running: bool = False
    enabled: bool = True
    interval_seconds: int = 5
    scans: int = 0
    added_total: int = 0
    last_scan_utc: str | None = None
    last_added: int = 0
    last_seen: int = 0
    last_error: str | None = None
    message: str = "Waiting"


class SpoolWatcher:
    """Low-cost recursive blackhole detector. It only indexes metadata; it never opens media bytes."""
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._shutdown = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = WatcherState()

    def snapshot(self) -> dict[str, Any]:
        cfg = load_config()
        with self._lock:
            data = asdict(self._state)
        data["enabled"] = bool(cfg.get("auto_spool_watch_enabled", True))
        data["interval_seconds"] = int(cfg.get("auto_spool_watch_seconds") or 5)
        data["auto_start_upload"] = bool(cfg.get("auto_start_upload", True))
        return data

    def start_daemon(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                self._wake.set()
                return
            self._shutdown.clear()
            self._thread = threading.Thread(target=self._run, name="spool-watcher-agent", daemon=True)
            self._thread.start()

    def reconfigure(self) -> None:
        self.start_daemon()
        self._wake.set()

    def stop_daemon(self) -> None:
        self._shutdown.set()
        self._wake.set()

    def _patch(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._state, k, v)

    def _run(self) -> None:
        self._patch(running=True)
        while not self._shutdown.is_set():
            cfg = load_config()
            enabled = bool(cfg.get("auto_spool_watch_enabled", True))
            interval = max(2, min(3600, int(cfg.get("auto_spool_watch_seconds") or 5)))
            if not enabled:
                self._patch(enabled=False, interval_seconds=interval, message="Auto-watch is off")
                self._wake.wait(timeout=min(30, interval))
                self._wake.clear()
                continue
            try:
                self._patch(enabled=True, interval_seconds=interval, message="Scanning Spool recursively…", last_error=None)
                result = spool_clean_scan(settle_seconds=min(0.8, max(0.2, interval / 5)))
                added = int(result.get("added") or 0)
                seen = int(result.get("media_seen") or 0)
                with self._lock:
                    self._state.scans += 1
                    self._state.added_total += added
                self._patch(last_scan_utc=utc_now(), last_added=added, last_seen=seen,
                            message=(f"Found {added} new media item(s)." if added else f"Watching {seen} spool media item(s)."))
                if added:
                    try:
                        compressor_manager.kick()
                    except Exception:
                        pass
                    if bool(cfg.get("auto_start_upload", True)):
                        try:
                            transfer_manager.start_if_idle()
                        except Exception:
                            pass
            except Exception as exc:
                self._patch(last_error=human_error(exc), message=f"Watcher error: {human_error(exc)}")
            self._wake.wait(timeout=interval)
            self._wake.clear()
        self._patch(running=False, message="Stopped")


spool_watcher = SpoolWatcher()


def queue_summary() -> dict[str, Any]:
    with db_conn() as conn:
        rows = conn.execute("SELECT status, COUNT(*) n, COALESCE(SUM(size),0) bytes FROM queue GROUP BY status").fetchall()
        total = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM queue").fetchone()
        safe = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(stage_size),0) bytes FROM queue WHERE stage_path IS NOT NULL AND status <> 'done'").fetchone()
        freed = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM queue WHERE source_deleted=1").fetchone()
        need_source = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM queue WHERE status IN ('queued','staging','ingest_error') AND stage_path IS NULL").fetchone()
        done = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM queue WHERE status='done'").fetchone()
        spool_pending = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(stage_size),0) bytes FROM queue WHERE source_type='spool' AND status<>'done'").fetchone()
        retained = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(stage_size),0) bytes FROM queue WHERE status='done' AND stage_path IS NOT NULL").fetchone()
    by_status = {r["status"]: {"count": int(r["n"]), "bytes": int(r["bytes"])} for r in rows}
    eligible_count = queue_upload_eligible_count()
    return {
        "total": int(total["n"]), "bytes": int(total["bytes"]), "by_status": by_status,
        "safe_on_disk": {"count": int(safe["n"]), "bytes": int(safe["bytes"])},
        "source_freed": {"count": int(freed["n"]), "bytes": int(freed["bytes"])},
        "needs_source": {"count": int(need_source["n"]), "bytes": int(need_source["bytes"])},
        "done": {"count": int(done["n"]), "bytes": int(done["bytes"])},
        "spool_pending": {"count": int(spool_pending["n"]), "bytes": int(spool_pending["bytes"])},
        "retained_verified": {"count": int(retained["n"]), "bytes": int(retained["bytes"])},
        "upload_eligible": {"count": eligible_count},
    }


def queue_upload_eligible_count() -> int:
    """Count staged rows the existing Telegram scheduler can upload now.

    This is deliberately read-only: rescanning Spool must not reset, duplicate, or
    otherwise mutate queue rows. Oversized videos waiting for compression are not
    counted until their compressed derivative is uploadable.
    """
    cfg = load_config()
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM queue WHERE status IN ('staged','upload_error') AND stage_path IS NOT NULL AND stage_path<>''"
        ).fetchall()
    return sum(1 for row in rows if record_upload_path(row_to_dict(row), cfg) is not None)


# ----------------------------- PowerShell WPD bridge -----------------------------

def _ps_creationflags() -> int:
    return 0x08000000 if os.name == "nt" else 0


def powershell_exe() -> str:
    if os.name != "nt":
        raise RuntimeError("This bridge must run on Windows because iPhone access uses Windows Portable Device / Explorer APIs.")
    return "powershell.exe"


def ps_call(action: str, relative_path: str = "", destination: str = "", expected_size: int = 0) -> dict[str, Any]:
    args = [
        powershell_exe(), "-NoLogo", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
        "-File", str(PS_HELPER), "-Action", action,
        "-RelativePath", relative_path,
        "-Destination", destination,
        "-ExpectedSize", str(int(expected_size or 0)),
    ]
    proc = subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=_ps_creationflags(), timeout=900,
    )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode != 0:
        msg = proc.stderr.strip() or "\n".join(lines[-8:]) or f"PowerShell exited {proc.returncode}"
        raise RuntimeError(msg)
    if not lines:
        raise RuntimeError("The iPhone helper returned no result.")
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise RuntimeError("Could not parse iPhone helper response: " + lines[-1]) from exc


class TransferStopped(RuntimeError):
    pass


def ps_copy_stream(
    relative_path: str,
    destination: Path,
    expected_size: int,
    progress: Callable[[int, int], None],
    should_stop: Callable[[], bool],
) -> dict[str, Any]:
    destination.mkdir(parents=True, exist_ok=True)
    args = [
        powershell_exe(), "-NoLogo", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
        "-File", str(PS_HELPER), "-Action", "copy",
        "-RelativePath", relative_path,
        "-Destination", str(destination),
        "-ExpectedSize", str(int(expected_size or 0)),
    ]
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        creationflags=_ps_creationflags(), bufsize=1,
    )
    result: dict[str, Any] | None = None
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = raw.strip()
            if line.startswith("PROGRESS|"):
                parts = line.split("|", 2)
                if len(parts) == 3:
                    try:
                        progress(int(parts[1]), int(parts[2]))
                    except Exception:
                        pass
            elif line.startswith("RESULT|"):
                result = json.loads(line[len("RESULT|"):])
            if should_stop() and result is None:
                proc.terminate()
                raise TransferStopped("Stopped while copying from the iPhone.")
        rc = proc.wait(timeout=15)
        if rc != 0:
            err = proc.stderr.read().strip() if proc.stderr else ""
            raise RuntimeError(err or f"iPhone copy helper exited {rc}.")
        if not result:
            raise RuntimeError("iPhone copy helper finished without a result.")
        return result
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


# ----------------------------- iPhone index / native pick -----------------------------

_iphone_index_lock = threading.RLock()
_iphone_index_cache: dict[str, dict[str, Any]] = {}


def invalidate_iphone_index() -> None:
    with _iphone_index_lock:
        _iphone_index_cache.clear()


def iphone_walk_cached(path: str, refresh: bool = False) -> list[dict[str, Any]]:
    key = path.strip().strip("\\")
    if not refresh:
        try:
            cached_items = cache_files_under(key)
            if cached_items:
                return cached_items
        except Exception:
            pass
    with _iphone_index_lock:
        hit = _iphone_index_cache.get(key)
        if hit and not refresh and (time.time() - float(hit.get("time", 0))) < 180:
            return list(hit.get("items") or [])
    result = ps_call("walk", relative_path=key)
    items = result.get("items") or []
    for item in items:
        item["kind"] = media_kind(item.get("name", ""))
        item["is_media"] = is_media(item.get("name", ""))
    with _iphone_index_lock:
        _iphone_index_cache[key] = {"time": time.time(), "items": list(items)}
    return items


def iphone_analysis(path: str, include_items: bool = False, refresh: bool = False) -> dict[str, Any]:
    base = path.strip().strip("\\")
    if not refresh:
        try:
            cached = cache_analysis(base, include_items=include_items)
            if cached is not None:
                return cached
        except Exception:
            pass
    items = iphone_walk_cached(base, refresh=refresh)
    prefix = (base + "\\") if base else ""
    folders: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    for item in items:
        size = int(item.get("size") or 0)
        total_bytes += size
        rel = str(item.get("relative_path") or "")
        tail = rel[len(prefix):] if prefix and rel.casefold().startswith(prefix.casefold()) else rel
        parts = [x for x in tail.split("\\") if x]
        if len(parts) > 1:
            folder_name = parts[0]
            folder_path = (prefix + folder_name).strip("\\")
            stat = folders.setdefault(folder_path, {"relative_path": folder_path, "size": 0, "count": 0, "latest": None})
            stat["size"] += size
            stat["count"] += 1
            mod = item.get("modified")
            if mod and (not stat["latest"] or mod > stat["latest"]):
                stat["latest"] = mod
    payload: dict[str, Any] = {
        "ok": True, "path": base, "total_media_count": len(items), "total_media_bytes": total_bytes,
        "folders": list(folders.values()),
    }
    if include_items:
        payload["items"] = items
    return payload


def pick_local_media(mode: str = "files") -> list[str]:
    if os.name != "nt":
        raise RuntimeError("Native file picking is available on Windows only.")
    proc = subprocess.run(
        [powershell_exe(), "-NoLogo", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(PC_PICKER), "-Mode", mode],
        capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=_ps_creationflags(), timeout=3600,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "The Windows file picker failed.")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        return []
    data = json.loads(lines[-1])
    return [str(x) for x in (data.get("paths") or [])]


def expand_local_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file() and is_media(p.name):
            out.append(str(p))
        elif p.is_dir():
            try:
                for child in p.rglob("*"):
                    if child.is_file() and is_media(child.name):
                        out.append(str(child))
            except Exception:
                pass
    return out



# ----------------------------- Persistent iPhone media index -----------------------------
#
# iPhone/MTP directory enumeration is the slowest part of the whole app.  v4 keeps a
# durable metadata index beside the D: cache and uses it as the primary read path after
# one scan.  A full scan is performed by ONE long-lived PowerShell/WPD process and emits
# NDJSON batches, so navigation/search/sorting no longer re-traverses the phone.

INDEX_PAGE_MAX = 1000


def iphone_index_db_path() -> Path:
    p = cache_root() / "iphone_media_index.sqlite3"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@contextmanager
def index_conn():
    conn = sqlite3.connect(
        iphone_index_db_path(), timeout=15, isolation_level=None, factory=RetryingSQLiteConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.executescript(
            """
        CREATE TABLE IF NOT EXISTS iphone_media (
            relative_path TEXT PRIMARY KEY COLLATE NOCASE,
            root_path TEXT NOT NULL COLLATE NOCASE,
            parent_path TEXT NOT NULL COLLATE NOCASE,
            name TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            modified TEXT,
            kind TEXT NOT NULL,
            scan_id TEXT NOT NULL,
            cached_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_iphone_media_root ON iphone_media(root_path);
        CREATE INDEX IF NOT EXISTS idx_iphone_media_parent ON iphone_media(parent_path);
        CREATE INDEX IF NOT EXISTS idx_iphone_media_size ON iphone_media(size DESC);
        CREATE INDEX IF NOT EXISTS idx_iphone_media_modified ON iphone_media(modified DESC);

        CREATE TABLE IF NOT EXISTS iphone_folders (
            folder_path TEXT PRIMARY KEY COLLATE NOCASE,
            root_path TEXT NOT NULL COLLATE NOCASE,
            parent_path TEXT NOT NULL COLLATE NOCASE,
            name TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            count INTEGER NOT NULL DEFAULT 0,
            latest TEXT,
            cached_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_iphone_folders_root ON iphone_folders(root_path);
        CREATE INDEX IF NOT EXISTS idx_iphone_folders_parent ON iphone_folders(parent_path);
        CREATE INDEX IF NOT EXISTS idx_iphone_folders_size ON iphone_folders(size DESC);

        CREATE TABLE IF NOT EXISTS iphone_dirs (
            path TEXT PRIMARY KEY COLLATE NOCASE,
            payload TEXT NOT NULL,
            cached_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS iphone_scans (
            root_path TEXT PRIMARY KEY COLLATE NOCASE,
            scan_id TEXT,
            status TEXT NOT NULL DEFAULT 'empty',
            started_utc TEXT,
            finished_utc TEXT,
            media_count INTEGER NOT NULL DEFAULT 0,
            media_bytes INTEGER NOT NULL DEFAULT 0,
            current_path TEXT,
            error TEXT
        );
            """
        )
        yield conn
    finally:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        conn.close()


def device_parent_path(path: str) -> str:
    parts = [x for x in str(path or "").strip().strip("\\").split("\\") if x]
    return "\\".join(parts[:-1]) if len(parts) > 1 else ""


def device_path_parts(path: str) -> list[str]:
    return [x for x in str(path or "").strip().strip("\\").split("\\") if x]


def _sql_like_prefix(path: str) -> str:
    # Escape LIKE wildcards while leaving backslashes as normal path characters.
    p = str(path or "").replace("^", "^^").replace("%", "^%").replace("_", "^_").strip().strip("\\")
    return (p + "\\%") if p else "%"


def cache_store_dir(path: str, items: list[dict[str, Any]]) -> None:
    key = str(path or "").strip().strip("\\")
    payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    with index_conn() as conn:
        conn.execute(
            "INSERT INTO iphone_dirs(path,payload,cached_utc) VALUES(?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET payload=excluded.payload,cached_utc=excluded.cached_utc",
            (key, payload, utc_now()),
        )


def cache_get_dir(path: str) -> tuple[list[dict[str, Any]], str | None] | None:
    key = str(path or "").strip().strip("\\")
    with index_conn() as conn:
        row = conn.execute("SELECT payload,cached_utc FROM iphone_dirs WHERE path=?", (key,)).fetchone()
    if not row:
        return None
    try:
        return list(json.loads(row["payload"]) or []), row["cached_utc"]
    except Exception:
        return None


def cache_upsert_scan_batch(root: str, scan_id: str, items: list[dict[str, Any]]) -> tuple[int, int]:
    root = str(root or "").strip().strip("\\")
    now = utc_now()
    rows: list[tuple[Any, ...]] = []
    total = 0
    for item in items:
        rel = str(item.get("relative_path") or "").strip().strip("\\")
        name = str(item.get("name") or Path(rel).name).strip()
        if not rel or not is_media(name):
            continue
        size = int(item.get("size") or 0)
        rows.append((rel, root, device_parent_path(rel), name, size, item.get("modified"), media_kind(name), scan_id, now))
        total += size
    if not rows:
        return 0, 0
    with index_conn() as conn:
        conn.executemany(
            """
            INSERT INTO iphone_media(relative_path,root_path,parent_path,name,size,modified,kind,scan_id,cached_utc)
            VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(relative_path) DO UPDATE SET
                root_path=excluded.root_path,parent_path=excluded.parent_path,name=excluded.name,size=excluded.size,
                modified=excluded.modified,kind=excluded.kind,scan_id=excluded.scan_id,cached_utc=excluded.cached_utc
            """,
            rows,
        )
    return len(rows), total


def cache_rebuild_folders(root: str, scan_id: str) -> None:
    root = str(root or "").strip().strip("\\")
    with index_conn() as conn:
        media = conn.execute(
            "SELECT relative_path,size,modified FROM iphone_media WHERE root_path=? AND scan_id=?",
            (root, scan_id),
        ).fetchall()
    agg: dict[str, dict[str, Any]] = {}
    root_parts = device_path_parts(root)
    root_len = len(root_parts)
    for row in media:
        parts = device_path_parts(device_parent_path(row["relative_path"]))
        # Every ancestor *below* the scan root becomes a folder summary. This allows
        # global 'Big folders' sorting without touching the phone again.
        for i in range(root_len + 1, len(parts) + 1):
            folder_parts = parts[:i]
            folder_path = "\\".join(folder_parts)
            parent = "\\".join(folder_parts[:-1])
            st = agg.setdefault(folder_path, {
                "folder_path": folder_path, "root_path": root, "parent_path": parent,
                "name": folder_parts[-1], "size": 0, "count": 0, "latest": None,
            })
            st["size"] += int(row["size"] or 0)
            st["count"] += 1
            mod = row["modified"]
            if mod and (not st["latest"] or mod > st["latest"]):
                st["latest"] = mod
    now = utc_now()
    with index_conn() as conn:
        conn.execute("DELETE FROM iphone_folders WHERE root_path=?", (root,))
        if agg:
            conn.executemany(
                "INSERT INTO iphone_folders(folder_path,root_path,parent_path,name,size,count,latest,cached_utc) VALUES(?,?,?,?,?,?,?,?)",
                [(x["folder_path"], root, x["parent_path"], x["name"], x["size"], x["count"], x["latest"], now) for x in agg.values()],
            )


def cache_finalize_scan(root: str, scan_id: str, count: int, total_bytes: int) -> None:
    root = str(root or "").strip().strip("\\")
    with index_conn() as conn:
        conn.execute("DELETE FROM iphone_media WHERE root_path=? AND scan_id<>?", (root, scan_id))
    cache_rebuild_folders(root, scan_id)
    with index_conn() as conn:
        conn.execute(
            """INSERT INTO iphone_scans(root_path,scan_id,status,started_utc,finished_utc,media_count,media_bytes,current_path,error)
               VALUES(?,?, 'ready', NULL, ?, ?, ?, NULL, NULL)
               ON CONFLICT(root_path) DO UPDATE SET scan_id=excluded.scan_id,status='ready',finished_utc=excluded.finished_utc,
               media_count=excluded.media_count,media_bytes=excluded.media_bytes,current_path=NULL,error=NULL""",
            (root, scan_id, utc_now(), int(count), int(total_bytes)),
        )


def cache_scan_row(root: str | None = None) -> dict[str, Any] | None:
    with index_conn() as conn:
        if root:
            row = conn.execute("SELECT * FROM iphone_scans WHERE root_path=?", (root.strip().strip("\\"),)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM iphone_scans ORDER BY CASE status WHEN 'ready' THEN 0 ELSE 1 END, COALESCE(finished_utc,started_utc) DESC LIMIT 1"
            ).fetchone()
    return dict(row) if row else None


def cache_root_for_path(path: str) -> dict[str, Any] | None:
    key = str(path or "").strip().strip("\\")
    with index_conn() as conn:
        rows = conn.execute("SELECT * FROM iphone_scans WHERE status<>'empty' ORDER BY length(root_path) DESC").fetchall()
    for row in rows:
        root = str(row["root_path"] or "").strip().strip("\\")
        if not (not root or key.casefold() == root.casefold() or key.casefold().startswith((root + "\\").casefold())):
            continue
        # A scan row alone is not enough on the very first scan; until at least one
        # record is cached, let normal folder browsing fall back to the live/device cache.
        if row["finished_utc"] or int(row["media_count"] or 0) > 0:
            return dict(row)
        with index_conn() as conn:
            hit = conn.execute("SELECT 1 FROM iphone_media WHERE root_path=? LIMIT 1", (root,)).fetchone()
        if hit:
            return dict(row)
    return None


def cache_query_media(path: str, kind: str = "media", q: str = "", sort: str = "size-desc", offset: int = 0, limit: int = 200) -> dict[str, Any]:
    path = str(path or "").strip().strip("\\")
    root_row = cache_root_for_path(path)
    if not root_row:
        return {"ok": True, "cached": False, "items": [], "total": 0, "total_bytes": 0, "has_more": False}
    root = root_row["root_path"]
    where = ["root_path=?", "(relative_path=? OR relative_path LIKE ? ESCAPE '^')"]
    params: list[Any] = [root, path, _sql_like_prefix(path)]
    if kind in {"photo", "video", "audio"}:
        where.append("kind=?")
        params.append(kind)
    q = str(q or "").strip()
    if q:
        where.append("(name LIKE ? OR relative_path LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    order = {
        "size-desc": "size DESC, name COLLATE NOCASE ASC",
        "date-desc": "modified DESC, name COLLATE NOCASE ASC",
        "date-asc": "modified ASC, name COLLATE NOCASE ASC",
        "name-asc": "name COLLATE NOCASE ASC",
    }.get(sort, "size DESC, name COLLATE NOCASE ASC")
    limit = max(1, min(INDEX_PAGE_MAX, int(limit or 200)))
    offset = max(0, int(offset or 0))
    sql_where = " AND ".join(where)
    with index_conn() as conn:
        summary = conn.execute(f"SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM iphone_media WHERE {sql_where}", params).fetchone()
        rows = conn.execute(
            f"SELECT relative_path,name,size,modified,kind FROM iphone_media WHERE {sql_where} ORDER BY {order} LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    items = [dict(r) | {"is_folder": False, "is_media": True} for r in rows]
    total = int(summary["n"] or 0)
    return {
        "ok": True, "cached": True, "root": root, "items": items, "total": total,
        "total_bytes": int(summary["bytes"] or 0), "offset": offset, "limit": limit,
        "has_more": offset + len(items) < total, "scan": root_row,
    }


def cache_query_folders(path: str, q: str = "", sort: str = "size-desc", offset: int = 0, limit: int = 200, recursive: bool = True) -> dict[str, Any]:
    path = str(path or "").strip().strip("\\")
    root_row = cache_root_for_path(path)
    if not root_row:
        return {"ok": True, "cached": False, "items": [], "total": 0, "total_bytes": 0, "has_more": False}
    root = root_row["root_path"]
    if recursive:
        where = ["root_path=?", "(folder_path=? OR folder_path LIKE ? ESCAPE '^')"]
        params: list[Any] = [root, path, _sql_like_prefix(path)]
    else:
        where = ["root_path=?", "parent_path=?"]
        params = [root, path]
    q = str(q or "").strip()
    if q:
        where.append("(name LIKE ? OR folder_path LIKE ?)")
        params.extend([f"%{q}%", f"%{q}%"])
    order = {
        "size-desc": "size DESC, name COLLATE NOCASE ASC",
        "date-desc": "latest DESC, name COLLATE NOCASE ASC",
        "date-asc": "latest ASC, name COLLATE NOCASE ASC",
        "name-asc": "name COLLATE NOCASE ASC",
    }.get(sort, "size DESC, name COLLATE NOCASE ASC")
    limit = max(1, min(INDEX_PAGE_MAX, int(limit or 200)))
    offset = max(0, int(offset or 0))
    sql_where = " AND ".join(where)
    with index_conn() as conn:
        summary = conn.execute(f"SELECT COUNT(*) n, COALESCE(SUM(size),0) bytes FROM iphone_folders WHERE {sql_where}", params).fetchone()
        rows = conn.execute(
            f"SELECT folder_path AS relative_path,name,size,count,latest AS modified FROM iphone_folders WHERE {sql_where} ORDER BY {order} LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    items = [dict(r) | {"is_folder": True, "is_media": True, "kind": "folder"} for r in rows]
    total = int(summary["n"] or 0)
    return {
        "ok": True, "cached": True, "root": root, "items": items, "total": total,
        "total_bytes": int(summary["bytes"] or 0), "offset": offset, "limit": limit,
        "has_more": offset + len(items) < total, "scan": root_row,
    }


def cache_files_under(path: str, require_complete: bool = False) -> list[dict[str, Any]]:
    path = str(path or "").strip().strip("\\")
    root_row = cache_root_for_path(path)
    if not root_row or (require_complete and not root_row.get("finished_utc")):
        return []
    with index_conn() as conn:
        rows = conn.execute(
            "SELECT relative_path,name,size,modified,kind FROM iphone_media WHERE root_path=? AND (relative_path=? OR relative_path LIKE ? ESCAPE '^') ORDER BY relative_path COLLATE NOCASE",
            (root_row["root_path"], path, _sql_like_prefix(path)),
        ).fetchall()
    return [dict(r) | {"is_folder": False, "is_media": True} for r in rows]


def cache_browse_virtual(path: str) -> dict[str, Any] | None:
    path = str(path or "").strip().strip("\\")
    root_row = cache_root_for_path(path)
    if not root_row:
        return None
    root = root_row["root_path"]
    with index_conn() as conn:
        files = conn.execute(
            "SELECT relative_path,name,size,modified,kind FROM iphone_media WHERE root_path=? AND parent_path=? ORDER BY name COLLATE NOCASE",
            (root, path),
        ).fetchall()
        folders = conn.execute(
            "SELECT folder_path AS relative_path,name,size,count,latest AS modified FROM iphone_folders WHERE root_path=? AND parent_path=? ORDER BY name COLLATE NOCASE",
            (root, path),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for r in folders:
        items.append(dict(r) | {"is_folder": True, "is_media": True, "kind": "folder"})
    for r in files:
        items.append(dict(r) | {"is_folder": False, "is_media": True})
    return {"ok": True, "path": path, "items": items, "cached": True, "cache_source": "full-index", "scan": root_row}


def cache_analysis(path: str, include_items: bool = False) -> dict[str, Any] | None:
    path = str(path or "").strip().strip("\\")
    root_row = cache_root_for_path(path)
    if not root_row:
        return None
    media = cache_files_under(path)
    folders_payload = cache_query_folders(path, limit=INDEX_PAGE_MAX, recursive=False)
    payload: dict[str, Any] = {
        "ok": True, "path": path, "cached": True, "scan": root_row,
        "total_media_count": len(media), "total_media_bytes": sum(int(x.get("size") or 0) for x in media),
        "folders": [
            {"relative_path": x["relative_path"], "size": x.get("size", 0), "count": x.get("count", 0), "latest": x.get("modified")}
            for x in folders_payload.get("items", [])
        ],
    }
    if include_items:
        payload["items"] = media
    return payload


def cache_remove_media(relative_path: str) -> None:
    rel = str(relative_path or "").strip().strip("\\")
    if not rel:
        return
    with index_conn() as conn:
        row = conn.execute("SELECT root_path,size,parent_path FROM iphone_media WHERE relative_path=?", (rel,)).fetchone()
        if not row:
            conn.execute("DELETE FROM iphone_dirs WHERE path=?", (device_parent_path(rel),))
            return
        root = str(row["root_path"] or "")
        size = int(row["size"] or 0)
        conn.execute("DELETE FROM iphone_media WHERE relative_path=?", (rel,))
        parts = device_path_parts(row["parent_path"])
        root_len = len(device_path_parts(root))
        for i in range(root_len + 1, len(parts) + 1):
            folder = "\\".join(parts[:i])
            conn.execute("UPDATE iphone_folders SET size=MAX(0,size-?), count=MAX(0,count-1) WHERE folder_path=?", (size, folder))
            conn.execute("DELETE FROM iphone_folders WHERE folder_path=? AND count<=0", (folder,))
        conn.execute("DELETE FROM iphone_dirs WHERE path=?", (device_parent_path(rel),))
        conn.execute(
            "UPDATE iphone_scans SET media_count=MAX(0,media_count-1), media_bytes=MAX(0,media_bytes-?) WHERE root_path=? AND status='ready'",
            (size, root),
        )


def cache_clear(root: str | None = None, thumbnails: bool = False) -> None:
    with index_conn() as conn:
        if root:
            key = root.strip().strip("\\")
            conn.execute("DELETE FROM iphone_media WHERE root_path=?", (key,))
            conn.execute("DELETE FROM iphone_folders WHERE root_path=?", (key,))
            conn.execute("DELETE FROM iphone_scans WHERE root_path=?", (key,))
            conn.execute("DELETE FROM iphone_dirs WHERE path=? OR path LIKE ? ESCAPE '^'", (key, _sql_like_prefix(key)))
        else:
            conn.execute("DELETE FROM iphone_media")
            conn.execute("DELETE FROM iphone_folders")
            conn.execute("DELETE FROM iphone_scans")
            conn.execute("DELETE FROM iphone_dirs")
    if thumbnails:
        for sub in (cache_root() / "thumbs", cache_root() / "previews"):
            try:
                shutil.rmtree(sub, ignore_errors=True)
            except Exception:
                pass


@dataclass
class IPhoneIndexState:
    running: bool = False
    status: str = "idle"
    root: str = ""
    scan_id: str | None = None
    count: int = 0
    bytes: int = 0
    current_path: str | None = None
    started_utc: str | None = None
    finished_utc: str | None = None
    last_error: str | None = None
    stop_requested: bool = False


class IPhoneIndexManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = IPhoneIndexState()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._proc: subprocess.Popen[str] | None = None

    def snapshot(self, root: str | None = None) -> dict[str, Any]:
        with self._lock:
            state = asdict(self._state)
        cached = cache_scan_row(root or state.get("root") or None)
        state["cache"] = cached
        state["db_path"] = str(iphone_index_db_path())
        return state

    def _patch(self, **fields: Any) -> None:
        with self._lock:
            for k, v in fields.items():
                setattr(self._state, k, v)

    def start(self, root: str) -> dict[str, Any]:
        root = str(root or "").strip().strip("\\")
        if not root:
            raise RuntimeError("The iPhone media root is empty. Reconnect the phone and try again.")
        with self._lock:
            if self._state.running:
                return self.snapshot(root)
            scan_id = uuid.uuid4().hex
            self._stop.clear()
            self._state = IPhoneIndexState(
                running=True, status="scanning", root=root, scan_id=scan_id,
                started_utc=utc_now(), current_path=root,
            )
            with index_conn() as conn:
                conn.execute(
                    """INSERT INTO iphone_scans(root_path,scan_id,status,started_utc,finished_utc,media_count,media_bytes,current_path,error)
                       VALUES(?,?, 'scanning', ?, NULL, 0, 0, ?, NULL)
                       ON CONFLICT(root_path) DO UPDATE SET scan_id=excluded.scan_id,status='scanning',started_utc=excluded.started_utc,
                       current_path=excluded.current_path,error=NULL""",
                    (root, scan_id, self._state.started_utc, root),
                )
            self._thread = threading.Thread(target=self._run, args=(root, scan_id), daemon=True)
            self._thread.start()
        return self.snapshot(root)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        self._patch(stop_requested=True, status="stopping")
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return self.snapshot()

    def _run_stream(self, root: str, scan_id: str) -> tuple[int, int]:
        args = [
            powershell_exe(), "-NoLogo", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
            "-File", str(PS_HELPER), "-Action", "walkstream", "-RelativePath", root,
            "-Destination", "", "-ExpectedSize", "0",
        ]
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            bufsize=1, creationflags=_ps_creationflags(),
        )
        with self._lock:
            self._proc = proc
        count = 0
        total_bytes = 0
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if self._stop.is_set():
                    raise TransferStopped("iPhone index scan stopped.")
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                typ = msg.get("type")
                if typ == "batch":
                    batch = list(msg.get("items") or [])
                    cache_upsert_scan_batch(root, scan_id, batch)
                    count = int(msg.get("count") or count)
                    total_bytes = int(msg.get("bytes") or total_bytes)
                    current = str(batch[-1].get("relative_path") or root) if batch else root
                    self._patch(count=count, bytes=total_bytes, current_path=current)
                    with index_conn() as conn:
                        conn.execute("UPDATE iphone_scans SET current_path=? WHERE root_path=?", (current, root))
                elif typ == "progress":
                    count = int(msg.get("count") or count)
                    total_bytes = int(msg.get("bytes") or total_bytes)
                    current = msg.get("path")
                    self._patch(count=count, bytes=total_bytes, current_path=current)
                    with index_conn() as conn:
                        conn.execute("UPDATE iphone_scans SET current_path=? WHERE root_path=?", (current, root))
                elif typ == "done":
                    count = int(msg.get("count") or count)
                    total_bytes = int(msg.get("bytes") or total_bytes)
            rc = proc.wait()
            err = proc.stderr.read().strip() if proc.stderr else ""
            if rc != 0:
                raise RuntimeError(err or f"iPhone index helper exited with code {rc}.")
            return count, total_bytes
        finally:
            with self._lock:
                self._proc = None

    def _run(self, root: str, scan_id: str) -> None:
        try:
            count, total_bytes = self._run_stream(root, scan_id)
            if self._stop.is_set():
                raise TransferStopped("iPhone index scan stopped.")
            self._patch(status="finalizing", count=count, bytes=total_bytes, current_path=None)
            cache_finalize_scan(root, scan_id, count, total_bytes)
            finished = utc_now()
            self._patch(running=False, status="ready", finished_utc=finished, current_path=None, last_error=None, stop_requested=False)
        except TransferStopped as exc:
            msg = human_error(exc)
            with index_conn() as conn:
                conn.execute("UPDATE iphone_scans SET status='stopped',error=?,current_path=? WHERE root_path=?", (msg, self._state.current_path, root))
            self._patch(running=False, status="stopped", last_error=msg, stop_requested=False)
        except Exception as exc:
            msg = human_error(exc)
            # Keep the previous completed cache. Partial rows are not promoted because their
            # scan_id differs from the last successful scan's folder summaries.
            with index_conn() as conn:
                conn.execute("UPDATE iphone_scans SET status='error',error=?,current_path=? WHERE root_path=?", (msg, self._state.current_path, root))
            self._patch(running=False, status="error", last_error=msg, stop_requested=False)


iphone_index_manager = IPhoneIndexManager()

# ----------------------------- Preview / thumbnails -----------------------------

def thumb_cache_path(key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:32]
    return cache_root() / "thumbs" / f"{digest}.jpg"


def preview_cache_path(key: str, name: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:24]
    return cache_root() / "previews" / digest / safe_filename(name)


def make_thumbnail(source: Path, dest: Path, kind: str | None = None) -> bool:
    kind = kind or media_kind(source.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp.jpg")
    try:
        if kind == "photo":
            with Image.open(source) as im:
                im = ImageOps.exif_transpose(im)
                if getattr(im, "is_animated", False):
                    try:
                        im.seek(0)
                    except Exception:
                        pass
                im.thumbnail((720, 720))
                if im.mode not in ("RGB", "L"):
                    background = Image.new("RGB", im.size, "white")
                    if "A" in im.getbands():
                        background.paste(im, mask=im.getchannel("A"))
                    else:
                        background.paste(im.convert("RGB"))
                    im = background
                elif im.mode != "RGB":
                    im = im.convert("RGB")
                im.save(tmp, "JPEG", quality=86, optimize=True)
        elif kind == "video":
            if imageio_ffmpeg is None:
                return False
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            proc = subprocess.run(
                [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", "0", "-i", str(source), "-frames:v", "1",
                    "-vf", "scale=720:-2:force_original_aspect_ratio=decrease",
                    "-q:v", "3", str(tmp),
                ],
                capture_output=True, creationflags=_ps_creationflags(), timeout=180,
            )
            if proc.returncode != 0 or not tmp.exists():
                return False
        else:
            return False
        tmp.replace(dest)
        return dest.exists() and dest.stat().st_size > 0
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


_thumb_semaphore = threading.Semaphore(2)


def try_iphone_shell_thumbnail(relative_path: str, dest: Path) -> bool:
    raw = dest.with_suffix(".raw")
    raw.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _thumb_semaphore:
            result = ps_call("thumbnail", relative_path=relative_path, destination=str(raw))
        if not bool(result.get("thumbnail")) or not raw.exists() or raw.stat().st_size <= 0:
            return False
        try:
            with Image.open(raw) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((720, 720))
                im.save(dest, "JPEG", quality=86)
            return dest.exists() and dest.stat().st_size > 0
        finally:
            raw.unlink(missing_ok=True)
    except Exception:
        try:
            raw.unlink(missing_ok=True)
        except Exception:
            pass
        return False


class PreviewManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def start_iphone(self, relative_path: str, name: str, size: int) -> dict[str, Any]:
        key = "iphone:" + relative_path
        target = preview_cache_path(key, name)
        thumb = thumb_cache_path(key)
        with self._lock:
            for job in self._jobs.values():
                if job.get("relative_path") == relative_path and job.get("status") in {"preparing", "ready"}:
                    return dict(job)
            job_id = uuid.uuid4().hex
            state = {
                "id": job_id, "status": "preparing", "phase": "Fetching preview", "name": name,
                "relative_path": relative_path, "size": int(size or 0), "bytes": 0, "total": int(size or 0),
                "pct": 0.0, "error": None, "path": None, "thumb_path": None,
            }
            self._jobs[job_id] = state
        if target.exists() and (not size or target.stat().st_size == int(size)):
            if not thumb.exists():
                make_thumbnail(target, thumb, media_kind(name))
            with self._lock:
                state.update({"status": "ready", "phase": "Ready", "bytes": target.stat().st_size, "total": target.stat().st_size,
                              "pct": 100.0, "path": str(target), "thumb_path": str(thumb) if thumb.exists() else None})
            return dict(state)
        threading.Thread(target=self._prepare_iphone, args=(job_id, target, thumb), daemon=True).start()
        return dict(state)

    def _prepare_iphone(self, job_id: str, target: Path, thumb: Path) -> None:
        with self._lock:
            state = self._jobs[job_id]
            relative_path = state["relative_path"]
            expected = int(state.get("size") or 0)
            name = state["name"]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)

            def progress(done: int, total: int) -> None:
                with self._lock:
                    st = self._jobs.get(job_id)
                    if st:
                        st.update({"phase": "Copying preview from iPhone", "bytes": int(done), "total": int(total),
                                   "pct": (done / total * 100.0) if total else 0.0})

            result = ps_copy_stream(relative_path, target.parent, expected, progress, lambda: False)
            path = Path(result.get("path") or target)
            actual = path.stat().st_size
            if expected and actual != expected:
                raise RuntimeError(f"Preview copy size mismatch: expected {expected}, got {actual} bytes.")
            with self._lock:
                self._jobs[job_id].update({"phase": "Extracting preview frame", "pct": 100.0})
            made = make_thumbnail(path, thumb, media_kind(name))
            with self._lock:
                self._jobs[job_id].update({
                    "status": "ready", "phase": "Ready", "bytes": actual, "total": actual, "pct": 100.0,
                    "path": str(path), "thumb_path": str(thumb) if made else None,
                })
        except Exception as exc:
            with self._lock:
                st = self._jobs.get(job_id)
                if st:
                    st.update({"status": "error", "phase": "Preview failed", "error": human_error(exc)})

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            st = self._jobs.get(job_id)
            return dict(st) if st else None


preview_manager = PreviewManager()


# ----------------------------- Ingest manager: source -> D spool -----------------------------

@dataclass
class IngestState:
    running: bool = False
    phase: str = "Idle"
    current_id: str | None = None
    current_name: str | None = None
    current_bytes: int = 0
    current_total: int = 0
    current_pct: float = 0.0
    message: str = "Ready"
    files_done: int = 0
    files_total: int = 0
    last_error: str | None = None


class IngestManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state = IngestState()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self._state)

    def _patch(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._state, k, v)

    def _pending(self) -> list[dict[str, Any]]:
        pending = [r for r in queue_list(False) if r.get("status") == "queued"]
        if bool(load_config().get("prioritize_large_first")):
            pending.sort(key=lambda r: int(r.get("size") or 0), reverse=True)
        return pending

    def kick(self) -> None:
        with self._lock:
            if self._state.running:
                return
            pending = self._pending()
            if not pending:
                return
            self._state = IngestState(running=True, phase="Starting", files_total=len(pending), message="Preparing safe D: copies…")
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def retry(self, ids: list[str]) -> None:
        for qid in ids:
            item = queue_get(qid)
            if item and item.get("status") in {"ingest_error"}:
                queue_update(qid, status="queued", last_error=None)
        self.kick()

    def _run(self) -> None:
        done = 0
        try:
            while True:
                pending = self._pending()
                if not pending:
                    break
                record = pending[0]
                self._patch(
                    phase="Preparing", current_id=record["id"], current_name=record["name"], current_bytes=0,
                    current_total=int(record.get("size") or 0), current_pct=0.0, files_done=done,
                    message=f"Preparing {record['name']}…", last_error=None,
                )
                try:
                    self._process(record)
                    done += 1
                    self._patch(files_done=done)
                    # Pipeline agents are independent: compression/upload may begin while the
                    # ingest agent continues freeing the removable source.
                    try:
                        compressor_manager.kick()
                    except Exception:
                        pass
                    if bool(load_config().get("auto_start_upload", True)):
                        try:
                            transfer_manager.start_if_idle()
                        except Exception:
                            pass
                except Exception as exc:
                    msg = human_error(exc)
                    queue_update(record["id"], status="ingest_error", last_error=msg)
                    self._patch(last_error=msg, message=f"Could not stage {record['name']}: {msg}")
                    # Continue with other queue items. The failed source can be retried later.
                    continue
        finally:
            self._patch(running=False, phase="Idle", current_id=None, current_name=None, current_bytes=0, current_total=0,
                        current_pct=0.0, message="Safe-ingest pass finished.")

    def _ensure_space(self, expected: int) -> None:
        info = storage_info()
        reserve = 256 * 1024 * 1024
        if expected > 0 and info["free"] < expected + reserve:
            raise RuntimeError(f"Not enough free space in the D: spool. Need about {expected:,} bytes plus safety reserve.")

    def _copy_local(self, source: Path, target: Path, expected: int) -> tuple[int, str]:
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        part.unlink(missing_ok=True)
        before = source.stat()
        total = int(before.st_size)
        if expected and total != expected:
            raise RuntimeError(f"Source size changed before staging: expected {expected}, now {total} bytes.")
        self._ensure_space(total)
        h = hashlib.sha256()
        done = 0
        with source.open("rb") as src, part.open("wb") as dst:
            while True:
                chunk = src.read(8 * 1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                h.update(chunk)
                done += len(chunk)
                self._patch(current_bytes=done, current_total=total, current_pct=(done / total * 100.0) if total else 0.0)
            dst.flush()
            os.fsync(dst.fileno())
        after = source.stat()
        if int(after.st_size) != total or int(part.stat().st_size) != total:
            part.unlink(missing_ok=True)
            raise RuntimeError("Source changed while it was being copied. Nothing was deleted.")
        target.unlink(missing_ok=True)
        part.replace(target)
        return total, h.hexdigest()

    def _process(self, record: dict[str, Any]) -> None:
        qid = record["id"]
        expected = int(record.get("size") or 0)
        dest_dir = spool_root() / qid
        dest = dest_dir / safe_filename(record["name"])

        # Reuse a complete durable stage left by a previous run.
        existing_stage = Path(record["stage_path"]) if record.get("stage_path") else dest
        if existing_stage.exists() and (expected <= 0 or existing_stage.stat().st_size == expected):
            dest = existing_stage
            actual = int(dest.stat().st_size)
            digest = record.get("stage_sha256") or file_sha256(dest)
            queue_update(qid, status="staged", stage_path=str(dest), stage_size=actual, stage_sha256=digest,
                         staged_utc=record.get("staged_utc") or utc_now(), last_error=None, **stage_signature(dest))
            if media_kind(record.get("name", "")) == "video":
                ensure_video_metadata(qid, queue_get(qid) or record, dest)
            self._delete_source_if_requested(queue_get(qid) or record)
            return

        queue_update(qid, status="staging", last_error=None)
        self._ensure_space(expected)
        source_type = str(record.get("source_type") or "iphone")

        if source_type == "iphone":
            self._patch(phase="Copying to D:", message=f"Copying {record['name']} from iPhone to the D: safety spool…")

            def progress(done: int, total: int) -> None:
                self._patch(current_bytes=done, current_total=total, current_pct=(done / total * 100.0) if total else 0.0)

            result = ps_copy_stream(record["relative_path"], dest_dir, expected, progress, lambda: False)
            dest = Path(result.get("path") or dest)
            actual = int(dest.stat().st_size)
        elif source_type == "local":
            raw = str(record.get("source_path") or "")
            source = Path(raw)
            if not source.exists() or not source.is_file():
                raise RuntimeError(f"Local source is missing: {raw}")
            if is_under(source, spool_root()):
                dest = source
                actual = int(source.stat().st_size)
            else:
                self._patch(phase="Copying to D:", message=f"Copying {record['name']} to the D: safety spool…")
                actual, digest = self._copy_local(source, dest, expected)
                queue_update(qid, stage_sha256=digest)
        else:
            raise RuntimeError(f"Unsupported source type: {source_type}")

        if expected and actual != expected:
            raise RuntimeError(f"D: stage verification failed: expected {expected}, got {actual} bytes.")
        if expected <= 0:
            expected = actual
            queue_update(qid, size=actual)

        self._patch(phase="Verifying D: copy", message=f"Verifying {record['name']} on D: before touching the source…", current_pct=100.0)
        digest = (queue_get(qid) or {}).get("stage_sha256") or file_sha256(dest)
        queue_update(
            qid, status="staged", stage_path=str(dest), stage_size=actual, stage_sha256=digest,
            staged_utc=utc_now(), last_error=None, **stage_signature(dest),
        )
        if media_kind(record.get("name", "")) == "video":
            ensure_video_metadata(qid, queue_get(qid) or record, dest)
        self._delete_source_if_requested(queue_get(qid) or record)

    def _delete_source_if_requested(self, record: dict[str, Any]) -> None:
        if not bool(record.get("delete_source")) or bool(record.get("source_deleted")):
            return
        qid = record["id"]
        source_type = str(record.get("source_type") or "iphone")
        self._patch(phase="Freeing source", message=f"D: copy is safe. Removing {record['name']} from the source now…", current_pct=100.0)
        try:
            if source_type == "iphone":
                result = ps_call("delete", relative_path=record["relative_path"])
                if not bool(result.get("deleted")):
                    raise RuntimeError(str(result.get("error") or "Windows did not confirm deletion from the iPhone."))
                try:
                    cache_remove_media(record["relative_path"])
                except Exception:
                    pass
                # Keep the durable full-phone cache; only the tiny legacy RAM cache is invalidated.
                invalidate_iphone_index()
            elif source_type == "local":
                p = Path(str(record.get("source_path") or ""))
                if p.exists():
                    if is_under(p, spool_root()):
                        raise RuntimeError("Refusing to delete a source that is already inside the spool.")
                    p.unlink()
            queue_update(qid, source_deleted=1, source_delete_error=None, last_error=None)
            self._patch(phase="Safe on D:", message=f"{record['name']} is safe on D: and the source copy was removed.")
        except Exception as exc:
            # The durable D: copy remains usable even if source cleanup failed.
            msg = human_error(exc)
            queue_update(qid, source_delete_error=msg)
            self._patch(phase="Safe on D:", message=f"D: copy is safe, but source cleanup failed: {msg}", last_error=msg)


ingest_manager = IngestManager()


# ----------------------------- Compressor agent -----------------------------

@dataclass
class CompressorState:
    running: bool = False
    enabled: bool = False
    phase: str = "Idle"
    current_id: str | None = None
    current_name: str | None = None
    current_pct: float = 0.0
    input_size: int = 0
    output_size: int = 0
    files_done: int = 0
    message: str = "Oversized videos wait here"
    last_error: str | None = None


def _probe_duration_seconds(path: Path) -> float:
    if imageio_ffmpeg is None:
        raise RuntimeError("ffmpeg is unavailable. Relaunch the BAT so dependencies can be repaired.")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True,
        creationflags=_ps_creationflags(), timeout=120,
    )
    text = (proc.stderr or "") + "\n" + (proc.stdout or "")
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not match:
        raise RuntimeError("Could not read video duration for compression.")
    hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
    duration = hours * 3600 + minutes * 60 + seconds
    if duration <= 0:
        raise RuntimeError("Video duration is zero or unreadable.")
    return duration


class CompressorManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state = CompressorState()
        self._stop = threading.Event()
        self._space_error_free: dict[str, int] = {}

    def snapshot(self) -> dict[str, Any]:
        cfg = load_config()
        with self._lock:
            data = asdict(self._state)
        data["enabled"] = bool(cfg.get("compress_oversize_videos", False))
        data["limit_bytes"] = telegram_limit_bytes(cfg)
        data["target_bytes"] = compression_target_bytes(cfg)
        return data

    def _patch(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._state, k, v)

    def kick(self) -> None:
        cfg = load_config()
        self._patch(enabled=bool(cfg.get("compress_oversize_videos", False)))
        if not bool(cfg.get("compress_oversize_videos", False)):
            return
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if not self._next_candidate(cfg):
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="video-compressor-agent", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _next_candidate(self, cfg: dict[str, Any]) -> dict[str, Any] | None:
        limit = telegram_limit_bytes(cfg)
        rows = [
            r for r in queue_list(False)
            if r.get("status") in {"staged", "compression_error"}
            and r.get("kind") == "video"
            and r.get("stage_path")
            and int(r.get("stage_size") or r.get("size") or 0) > limit
            and not (r.get("compressed_path") and Path(str(r.get("compressed_path"))).exists()
                     and int(r.get("compressed_size") or 0) <= limit)
        ]
        staged = [r for r in rows if r.get("status") == "staged"]
        if bool(cfg.get("prioritize_large_first")):
            staged.sort(key=lambda r: int(r.get("stage_size") or r.get("size") or 0), reverse=True)
        if staged:
            return staged[0]

        available = int(storage_info()["free"])
        required = compression_working_space_bytes(cfg)
        for row in rows:
            if row.get("status") != "compression_error" or not is_compression_space_error(row.get("last_error")):
                continue
            qid = str(row["id"])
            failed_free = int(self._space_error_free.get(qid) or 0)
            if available < required or (failed_free and available < failed_free + COMPRESSION_SPACE_RETRY_GROWTH_BYTES):
                self._patch(
                    phase="Waiting for space",
                    message=f"Waiting for {max(0, required - available) / 1024**3:.2f} GB more free space before retrying {row['name']}…",
                )
                continue
            queue_update(qid, status="staged", compression_status=None, last_error=None)
            self._patch(phase="Retrying", message=f"Space recovered; retrying {row['name']} automatically…")
            return dict(row, status="staged", compression_status=None, last_error=None)
        return None

    def _run_ffmpeg(self, source: Path, output: Path, duration: float, video_bps: int, audio_bps: int) -> None:
        if imageio_ffmpeg is None:
            raise RuntimeError("ffmpeg is unavailable.")
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        output.parent.mkdir(parents=True, exist_ok=True)
        part = output.with_name(output.stem + ".part.mp4")
        part.unlink(missing_ok=True)
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-b:v", str(max(250_000, int(video_bps))),
            "-maxrate", str(max(300_000, int(video_bps * 1.15))),
            "-bufsize", str(max(600_000, int(video_bps * 2))),
            "-c:a", "aac", "-b:a", str(audio_bps),
            "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(part),
        ]
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            creationflags=_ps_creationflags(), bufsize=1,
        )
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if self._stop.is_set():
                    proc.terminate()
                    raise TransferStopped("Compression stopped.")
                line = raw.strip()
                if line.startswith("out_time_ms="):
                    try:
                        # ffmpeg progress reports microseconds despite the historical key name.
                        seconds = int(line.split("=", 1)[1]) / 1_000_000.0
                        self._patch(current_pct=max(0.0, min(99.0, seconds / duration * 100.0)))
                    except Exception:
                        pass
            rc = proc.wait()
            err = proc.stderr.read().strip() if proc.stderr else ""
            if rc != 0 or not part.exists() or part.stat().st_size <= 0:
                raise RuntimeError(err[-1200:] or f"ffmpeg exited with code {rc}.")
            output.unlink(missing_ok=True)
            part.replace(output)
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                part.unlink(missing_ok=True)
            except Exception:
                pass

    def _compress(self, record: dict[str, Any], cfg: dict[str, Any]) -> None:
        qid = str(record["id"])
        source = Path(str(record.get("stage_path") or ""))
        if not source.exists() or not source.is_file():
            raise RuntimeError("Staged source disappeared before compression.")
        record = ensure_video_metadata(qid, record, source)
        source_size = int(source.stat().st_size)
        limit = telegram_limit_bytes(cfg)
        if source_size <= limit:
            queue_update(qid, compression_status=None, compressed_path=None, compressed_size=None, compression_ratio=None, status="staged")
            return
        available = int(storage_info()["free"])
        required = compression_working_space_bytes(cfg)
        if available < required:
            raise RuntimeError(
                f"Not enough free space for compression. Need {required:,} bytes including safety reserve; "
                f"currently {available:,} bytes free. The sweeper will retry automatically after space is recovered."
            )
        duration = float(record.get("duration_seconds") or 0)
        if duration <= 0:
            duration = _probe_duration_seconds(source)
            queue_update(qid, duration_seconds=float(duration))
        target = compression_target_bytes(cfg)
        audio_bps = 128_000
        video_bps = max(250_000, int((target * 8 / duration - audio_bps) * 0.97))
        out_dir = work_root() / "compressed" / qid
        out = out_dir / (safe_filename(Path(record["name"]).stem) + "__telegram.mp4")
        queue_update(qid, status="compressing", compression_status="compressing", last_error=None)
        self._patch(
            phase="Compressing", current_id=qid, current_name=record["name"], current_pct=0.0,
            input_size=source_size, output_size=0,
            message=f"Duration-aware encode · {duration / 60:.1f} min · targeting below {'4 GB' if telegram_limit_bytes(cfg) > 2_000_000_000 else '2 GB'}…",
            last_error=None,
        )
        # One normal target pass plus one conservative retry if container overhead surprises us.
        for attempt in range(2):
            self._run_ffmpeg(source, out, duration, video_bps, audio_bps)
            out_size = int(out.stat().st_size)
            self._patch(output_size=out_size)
            if out_size < limit:
                ratio = out_size / source_size if source_size else 0.0
                queue_update(
                    qid, status="staged", compression_status="ready", compressed_path=str(out), compressed_size=out_size,
                    compression_ratio=ratio, last_error=None,
                )
                self._patch(current_pct=100.0, phase="Ready", message=f"Compressed {record['name']} to {out_size / 1024**2:.0f} MiB.")
                return
            # Recalculate from actual output and leave extra headroom.
            video_bps = max(220_000, int(video_bps * (target / max(out_size, 1)) * 0.90))
        out.unlink(missing_ok=True)
        raise RuntimeError("Compressed video still exceeded the configured Telegram file limit after retry.")

    def _run(self) -> None:
        done = 0
        self._patch(running=True, phase="Starting", files_done=0, last_error=None)
        try:
            while not self._stop.is_set():
                cfg = load_config()
                if not bool(cfg.get("compress_oversize_videos", False)):
                    break
                record = self._next_candidate(cfg)
                if not record:
                    break
                try:
                    self._compress(record, cfg)
                    self._space_error_free.pop(str(record["id"]), None)
                    done += 1
                    self._patch(files_done=done)
                    if bool(cfg.get("auto_start_upload", True)):
                        try:
                            transfer_manager.start_if_idle()
                        except Exception:
                            pass
                except TransferStopped:
                    current = queue_get(str(record["id"]))
                    if current and current.get("status") == "compressing":
                        queue_update(str(record["id"]), status="staged", compression_status=None, last_error="Compression stopped; ready to retry.")
                    break
                except Exception as exc:
                    msg = human_error(exc)
                    if is_compression_space_error(msg):
                        self._space_error_free[str(record["id"])] = int(storage_info()["free"])
                    queue_update(str(record["id"]), status="compression_error", compression_status="error", last_error=msg)
                    self._patch(last_error=msg, message=f"Compression failed: {msg}")
                    continue
        finally:
            self._patch(running=False, phase="Idle", current_id=None, current_name=None, current_pct=0.0,
                        message="Compression queue is idle." if not self._stop.is_set() else "Compression stopped.")


compressor_manager = CompressorManager()


# ----------------------------- Telegram -----------------------------

_login_state_lock = threading.Lock()
_login_state: dict[str, Any] = {}


def tg_config_ready(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg or load_config()
    return bool(cfg.get("api_id") and cfg.get("api_hash"))


def tg_target_ready(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg or load_config()
    return tg_config_ready(cfg) and bool(cfg.get("target_peer_id"))


def tg_client(cfg: dict[str, Any]) -> TelegramClient:
    return TelegramClient(str(telegram_session_base()), int(cfg["api_id"]), str(cfg["api_hash"]))


async def tg_authorization_status_async() -> dict[str, Any]:
    cfg = load_config()
    if not tg_config_ready(cfg):
        return {
            "configured": False, "authorized": False, "target": cfg.get("target_name"),
            "upload_mode": str(cfg.get("upload_mode") or "media"),
            "credentials_from_env": bool(cfg.get("credentials_from_env")),
            "credentials_env_path": cfg.get("credentials_env_path"),
            "phone_hint": cfg.get("telegram_phone"),
        }
    client = tg_client(cfg)
    await client.connect()
    try:
        authorized = await client.is_user_authorized()
        me = await client.get_me() if authorized else None
        return {
            "configured": True,
            "authorized": bool(authorized),
            "user": ({"id": int(me.id), "name": " ".join(x for x in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if x).strip()} if me else None),
            "target": cfg.get("target_name"),
            "target_peer_id": cfg.get("target_peer_id"),
            "upload_mode": str(cfg.get("upload_mode") or "media"),
            "credentials_from_env": bool(cfg.get("credentials_from_env")),
            "credentials_env_path": cfg.get("credentials_env_path"),
            "phone_hint": cfg.get("telegram_phone"),
        }
    finally:
        await client.disconnect()


async def tg_save_api_async(api_id: int, api_hash: str) -> dict[str, Any]:
    # v6 stores Telegram app credentials in D:\TelegramMediaCloud\.env so upgrades/re-extracts
    # never require typing them again. The Telethon login session is stable beside it as well.
    _write_env_values({"TELEGRAM_API_ID": str(int(api_id)), "TELEGRAM_API_HASH": api_hash.strip()})
    return await tg_authorization_status_async()


async def tg_send_code_async(phone: str) -> dict[str, Any]:
    cfg = load_config()
    if not tg_config_ready(cfg):
        raise RuntimeError("Add TELEGRAM_API_ID and TELEGRAM_API_HASH to the .env file first (or save them once in Settings).")
    _write_env_values({"TELEGRAM_PHONE": phone})
    client = tg_client(cfg)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
        with _login_state_lock:
            _login_state.clear()
            _login_state.update({"phone": phone, "phone_code_hash": sent.phone_code_hash})
        return {"ok": True, "phone": phone, "message": "Telegram sent a login code."}
    finally:
        await client.disconnect()


async def tg_sign_in_code_async(code: str) -> dict[str, Any]:
    cfg = load_config()
    with _login_state_lock:
        phone = _login_state.get("phone")
        code_hash = _login_state.get("phone_code_hash")
    if not phone or not code_hash:
        raise RuntimeError("Request a Telegram login code first.")
    client = tg_client(cfg)
    await client.connect()
    try:
        try:
            await client.sign_in(phone=phone, code=code.strip(), phone_code_hash=code_hash)
        except SessionPasswordNeededError:
            return {"ok": False, "needs_password": True, "message": "Your Telegram account uses two-step verification."}
        me = await client.get_me()
        with _login_state_lock:
            _login_state.clear()
        authorized_name = getattr(me, "first_name", "") or str(me.id)
        update_config_values(authorized_name=authorized_name)
        return {"ok": True, "authorized": True, "name": authorized_name}
    finally:
        await client.disconnect()


async def tg_sign_in_password_async(password: str) -> dict[str, Any]:
    cfg = load_config()
    client = tg_client(cfg)
    await client.connect()
    try:
        await client.sign_in(password=password)
        me = await client.get_me()
        with _login_state_lock:
            _login_state.clear()
        authorized_name = getattr(me, "first_name", "") or str(me.id)
        update_config_values(authorized_name=authorized_name)
        return {"ok": True, "authorized": True, "name": authorized_name}
    finally:
        await client.disconnect()


def _invite_hash(value: str) -> str | None:
    m = re.search(r"(?:https?://)?t\.me/\+([A-Za-z0-9_-]+)", value.strip())
    if m:
        return m.group(1)
    m = re.search(r"(?:https?://)?t\.me/joinchat/([A-Za-z0-9_-]+)", value.strip())
    return m.group(1) if m else None


async def tg_dialogs_async(query: str = "") -> list[dict[str, Any]]:
    cfg = load_config()
    client = tg_client(cfg)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram is not logged in yet.")
        q = query.casefold().strip()
        out: list[dict[str, Any]] = []
        dialogs = await client.get_dialogs(limit=None)
        for d in dialogs:
            name = (d.name or "").strip()
            if q and q not in name.casefold():
                continue
            entity = d.entity
            if not isinstance(entity, (types.Chat, types.Channel)):
                continue
            try:
                pid = int(utils.get_peer_id(entity))
            except Exception:
                continue
            out.append({"name": name or str(pid), "peer_id": pid})
        out.sort(key=lambda x: (0 if x["name"].casefold() == "aljohn drive" else 1, x["name"].casefold()))
        return out[:200]
    finally:
        await client.disconnect()


async def tg_set_target_async(value: str | None, peer_id: int | None) -> dict[str, Any]:
    cfg = load_config()
    client = tg_client(cfg)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram is not logged in yet.")
        entity = None
        if peer_id is not None:
            dialogs = await client.get_dialogs(limit=None)
            for d in dialogs:
                try:
                    if int(utils.get_peer_id(d.entity)) == int(peer_id):
                        entity = d.entity
                        break
                except Exception:
                    pass
            if entity is None:
                raise RuntimeError("That Telegram chat is not available in your dialogs.")
        else:
            target = (value or "Aljohn Drive").strip()
            invite_hash = _invite_hash(target)
            if invite_hash:
                info = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
                if isinstance(info, types.ChatInviteAlready):
                    entity = info.chat
                else:
                    joined = await client(functions.messages.ImportChatInviteRequest(hash=invite_hash))
                    if joined.chats:
                        entity = joined.chats[0]
            else:
                dialogs = await client.get_dialogs(limit=None)
                exact = [d.entity for d in dialogs if (d.name or "").casefold() == target.casefold()]
                if exact:
                    entity = exact[0]
                else:
                    partial = [d.entity for d in dialogs if target.casefold() in (d.name or "").casefold()]
                    if len(partial) == 1:
                        entity = partial[0]
                    elif len(partial) > 1:
                        raise RuntimeError("Several Telegram chats match that name. Choose one from the list instead.")
            if entity is None:
                raise RuntimeError(f"Could not find Telegram chat '{target}'.")
        marked_id = int(utils.get_peer_id(entity))
        title = getattr(entity, "title", None) or getattr(entity, "username", None) or str(marked_id)
        update_config_values(target_peer_id=marked_id, target_name=title)
        return {"ok": True, "target": title, "target_peer_id": marked_id}
    finally:
        await client.disconnect()


async def tg_get_target_entity(client: TelegramClient, peer_id: int):
    dialogs = await client.get_dialogs(limit=None)
    for d in dialogs:
        try:
            if int(utils.get_peer_id(d.entity)) == int(peer_id):
                return d.entity
        except Exception:
            pass
    return await client.get_entity(peer_id)


def tg_remote_file_info(message) -> tuple[int | None, str | None]:
    if message is None or message.file is None:
        return None, None
    return getattr(message.file, "size", None), getattr(message.file, "name", None)


def telegram_upload_behavior(record: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    mode = str(record.get("upload_mode") or cfg.get("upload_mode") or "media").lower()
    if mode not in UPLOAD_MODES:
        mode = "media"
    kind = str(record.get("kind") or media_kind(record.get("name", "")))
    if kind == "other":
        return {"mode": "file", "force_document": True, "lossless_expected": True, "supports_streaming": False}
    if mode == "file":
        return {"mode": mode, "force_document": True, "lossless_expected": True, "supports_streaming": False}
    if mode == "smart":
        # Videos/audio behave like media attachments; photos stay exact originals.
        return {"mode": mode, "force_document": kind == "photo", "lossless_expected": True, "supports_streaming": kind == "video"}
    # "media" mirrors Telegram's + -> Media behavior as closely as Telethon allows.
    # Telegram may recompress image uploads; video/audio are still sent as native media documents.
    return {"mode": mode, "force_document": False, "lossless_expected": kind in {"video", "audio"}, "supports_streaming": kind == "video"}


def record_upload_path(record: dict[str, Any], cfg: dict[str, Any] | None = None) -> Path | None:
    if record.get("source_type") == "spool" and Path(str(record.get("name") or "")).suffix.lower() in SPOOL_TEMP_SUFFIXES:
        return None
    cfg = cfg or load_config()
    limit = telegram_limit_bytes(cfg)
    compressed = Path(str(record.get("compressed_path") or "")) if record.get("compressed_path") else None
    if bool(cfg.get("compress_oversize_videos", False)) and compressed and compressed.exists() and compressed.is_file() and int(compressed.stat().st_size) <= limit:
        return compressed
    stage = Path(str(record.get("stage_path") or "")) if record.get("stage_path") else None
    if stage and stage.exists() and stage.is_file() and int(stage.stat().st_size) <= limit:
        return stage
    return None


def record_expected_upload_size(record: dict[str, Any], cfg: dict[str, Any] | None = None) -> int:
    path = record_upload_path(record, cfg)
    if path and path.exists():
        return int(path.stat().st_size)
    return int(record.get("compressed_size") or record.get("stage_size") or record.get("size") or 0)


async def tg_recent_marker_index_async(client: TelegramClient, entity, wanted_ids: set[str]) -> dict[str, Any]:
    """One recent-history pass replaces the old per-file 700-message dedupe scan."""
    if not wanted_ids:
        return {}
    found: dict[str, Any] = {}
    pattern = re.compile(r"media-cloud:([0-9a-fA-F-]{20,64})")
    async for msg in client.iter_messages(entity, limit=3500):
        text = msg.message or ""
        for match in pattern.finditer(text):
            qid = match.group(1)
            if qid in wanted_ids and qid not in found:
                found[qid] = msg
        if len(found) >= len(wanted_ids):
            break
    return found


async def tg_send_records_async(
    client: TelegramClient,
    entity,
    records: list[dict[str, Any]],
    paths: list[Path],
    progress: Callable[[int, int], None],
    should_stop: Callable[[], bool],
    marker_index: dict[str, Any],
) -> list[dict[str, Any]]:
    cfg = load_config()
    results: dict[str, dict[str, Any]] = {}
    missing_records: list[dict[str, Any]] = []
    missing_paths: list[Path] = []

    for record, path in zip(records, paths):
        behavior = telegram_upload_behavior(record, cfg)
        expected_size = int(path.stat().st_size)
        existing = marker_index.get(str(record["id"]))
        if existing is not None:
            remote_size, remote_name = tg_remote_file_info(existing)
            ok = (behavior["lossless_expected"] and remote_size == expected_size) or (not behavior["lossless_expected"] and existing.media is not None)
            if ok:
                results[str(record["id"])] = {
                    "message_id": int(existing.id), "remote_size": int(remote_size or 0), "remote_name": remote_name,
                    "lossless_verified": bool(behavior["lossless_expected"] and remote_size == expected_size),
                    "upload_mode": behavior["mode"], "deduplicated": True,
                }
                continue
        missing_records.append(record)
        missing_paths.append(path)

    if missing_records:
        if should_stop():
            raise TransferStopped("Stopped before upload.")

        def on_progress(sent: int, total: int) -> None:
            progress(int(sent), int(total))
            if should_stop():
                raise TransferStopped("Stopped by user while uploading.")

        displays = [telegram_display_filename(r, path=p, cfg=cfg) if r.get("kind") == "video" else safe_filename(str(r.get("name") or p.name))
                    for r, p in zip(missing_records, missing_paths)]
        captions = [
            telegram_video_caption(r, display, cfg, p) if r.get("kind") == "video"
            else telegram_photo_caption(r, cfg) if r.get("kind") == "photo"
            else f"{safe_filename(str(r.get('name') or p.name))}\nmedia-cloud:{r['id']}"
            for r, display, p in zip(missing_records, displays, missing_paths)
        ]
        # Albums are only constructed by the scheduler for photo + Media-mode jobs, so their
        # force_document/supports_streaming behavior is uniform. Single jobs preserve all modes.
        behavior0 = telegram_upload_behavior(missing_records[0], cfg)
        file_arg: Any = [str(x) for x in missing_paths] if len(missing_paths) > 1 else str(missing_paths[0])
        caption_arg: Any = captions if len(missing_paths) > 1 else captions[0]
        attributes = None
        if len(missing_records) == 1 and missing_records[0].get("kind") == "video":
            # Telethon merges this override with its normal video/audio attributes, so
            # duration, dimensions, thumbnails, streaming, and media mode stay intact.
            attributes = [types.DocumentAttributeFilename(displays[0])]
        sent = await client.send_file(
            entity,
            file_arg,
            force_document=bool(behavior0["force_document"]),
            supports_streaming=bool(behavior0["supports_streaming"]),
            caption=caption_arg,
            progress_callback=on_progress,
            attributes=attributes,
        )
        messages = list(sent) if isinstance(sent, (list, tuple)) else [sent]
        if len(messages) != len(missing_records):
            raise RuntimeError(f"Telegram returned {len(messages)} messages for {len(missing_records)} uploaded media items.")
        for record, path, msg in zip(missing_records, missing_paths, messages):
            if msg is None or msg.media is None:
                raise RuntimeError(f"Telegram did not return media for {record['name']}.")
            behavior = telegram_upload_behavior(record, cfg)
            remote_size, remote_name = tg_remote_file_info(msg)
            expected_size = int(path.stat().st_size)
            lossless = bool(behavior["lossless_expected"] and remote_size == expected_size)
            results[str(record["id"])] = {
                "message_id": int(msg.id), "remote_size": int(remote_size or 0), "remote_name": remote_name,
                "lossless_verified": lossless, "upload_mode": behavior["mode"], "deduplicated": False,
            }
            marker_index[str(record["id"])] = msg

    return [results[str(r["id"])] for r in records]


# ----------------------------- Telegram pipeline agents -----------------------------

@dataclass
class TransferState:
    run_id: str | None = None
    running: bool = False
    phase: str = "Idle"
    current_id: str | None = None
    current_name: str | None = None
    current_bytes: float = 0
    current_total: int = 0
    current_pct: float = 0.0
    current_unit: str = "bytes"
    files_done: int = 0
    files_total: int = 0
    bytes_done: int = 0
    bytes_uploaded: int = 0
    bytes_total: int = 0
    active_workers: int = 0
    worker_limit: int = 1
    verifying: int = 0
    cleaning: int = 0
    stop_requested: bool = False
    message: str = "Ready"
    last_error: str | None = None


class TransferManager:
    """One Telegram connection, N concurrent upload tasks, plus verifier and deleter agents."""
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = TransferState()
        self._worker_progress: dict[str, tuple[str, float, int, str]] = {}
        self._started_monotonic: float | None = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = asdict(self._state)
            started = self._started_monotonic
        progressed = min(
            int(data["bytes_total"]),
            int(max(data["bytes_done"], data["bytes_uploaded"]) + data["current_bytes"]),
        )
        elapsed = max(0.0, time.monotonic() - started) if data["running"] and started is not None else 0.0
        rate = progressed / elapsed if progressed > 0 and elapsed >= 1 else 0.0
        remaining = max(0, int(data["bytes_total"]) - progressed)
        data["overall_pct"] = (progressed / int(data["bytes_total"]) * 100.0) if data["bytes_total"] else 0.0
        data["bytes_per_second"] = rate
        data["eta_seconds"] = (remaining / rate) if rate > 0 and remaining > 0 else (0.0 if data["bytes_total"] and not remaining else None)
        return data

    def _patch(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self._state, k, v)

    def _patch_run(self, run_id: str, **kwargs: Any) -> bool:
        """Ignore late worker/finalizer state from an older pipeline generation."""
        with self._lock:
            if self._state.run_id != run_id:
                return False
            for k, v in kwargs.items():
                setattr(self._state, k, v)
            return True

    def _set_worker_progress(self, job_id: str, label: str, done: float, total: int, unit: str = "bytes") -> None:
        with self._lock:
            self._worker_progress[job_id] = (label, done, int(total), unit)
            items = list(self._worker_progress.values())
            current = items[0]
            self._state.active_workers = len(items)
            self._state.current_name = current[0] if len(items) == 1 else (f"{current[0]} + {len(items)-1} concurrent")
            self._state.current_bytes = sum(item[1] for item in items)
            self._state.current_total = sum(item[2] for item in items)
            self._state.current_unit = "bytes"
            self._state.current_pct = (self._state.current_bytes / self._state.current_total * 100.0) if self._state.current_total else 0.0

    def _drop_worker_progress(self, job_id: str) -> None:
        with self._lock:
            self._worker_progress.pop(job_id, None)
            items = list(self._worker_progress.values())
            self._state.active_workers = len(items)
            if not items:
                self._state.current_id = None
                self._state.current_name = None
                self._state.current_bytes = 0
                self._state.current_total = 0
                self._state.current_pct = 0.0
                self._state.current_unit = "bytes"
            else:
                self._set_worker_progress(next(iter(self._worker_progress)), *items[0])

    def _work_rows(self) -> list[dict[str, Any]]:
        statuses = QUEUE_CLOUD_READY_STATUSES | {"uploaded_pending_verify", "verify_error", "verified_pending_cleanup", "cleanup_error"}
        rows = [r for r in queue_list(False) if r.get("status") in statuses and r.get("stage_path")]
        prepared: list[dict[str, Any]] = []
        for row in rows:
            if row.get("kind") == "video":
                stage = Path(str(row.get("stage_path") or ""))
                if stage.exists():
                    row = ensure_video_metadata(str(row["id"]), row, stage)
            prepared.append(row)
        return prepared

    def start_if_idle(self) -> bool:
        with self._lock:
            if self._state.running or (self._thread is not None and self._thread.is_alive()):
                return False
        try:
            self.start()
            return True
        except Exception:
            return False

    def start(self) -> None:
        with self._lock:
            if self._state.running or (self._thread is not None and self._thread.is_alive()):
                raise RuntimeError("A Telegram transfer is already running.")
            cfg = load_config()
            if not tg_target_ready(cfg):
                raise RuntimeError("Telegram is not ready. Finish Settings first.")
            # A generation owns its own stop event. Create it before candidate discovery so
            # an earlier Stop/finalizer can never poison this deliberate new run.
            run_id = uuid.uuid4().hex
            stop_event = threading.Event()
            self._stop = stop_event
            self._worker_progress.clear()
            self._state = TransferState(
                run_id=run_id, running=True, phase="Preparing",
                worker_limit=int(cfg.get("upload_workers") or 3), stop_requested=False,
                message="Discovering current Safe-on-D work…",
            )
            try:
                compressor_manager.kick()
                work = self._work_rows()
            except Exception:
                self._state = TransferState(message="Ready")
                raise
            if not work:
                pending_ingest = queue_summary()["needs_source"]["count"]
                self._state = TransferState(message="Ready")
                if pending_ingest:
                    raise RuntimeError("Nothing is staged yet. Keep the source connected until the D: safety copy finishes.")
                raise RuntimeError("There is nothing ready to upload.")
            self._state = TransferState(
                run_id=run_id, running=True, phase="Connecting", files_total=len(work),
                bytes_total=sum(int(r.get("stage_size") or r.get("size") or 0) for r in work),
                worker_limit=int(cfg.get("upload_workers") or 3),
                message="Starting Telegram pipeline agents…",
            )
            self._started_monotonic = time.monotonic()
            self._thread = threading.Thread(target=self._run, args=(run_id, stop_event), name=f"telegram-pipeline-{run_id[:8]}", daemon=True)
            self._thread.start()

    def stop(self, run_id: str | None = None) -> bool:
        with self._lock:
            current_run = self._state.run_id
            if not self._state.running or not current_run:
                return False
            if run_id and run_id != current_run:
                return False
            self._stop.set()
            # The Telegram agent is independent from the compressor agent. Stopping uploads must
            # not kill a long-running encode that is safely producing a D: work derivative.
            self._state.stop_requested = True
            self._state.phase = "Stopping"
            self._state.message = "Stopping new uploads safely; already-uploaded media will still verify and clean up…"
            return True

    def _classify_oversize(self, cfg: dict[str, Any]) -> None:
        limit = telegram_limit_bytes(cfg)
        compress = bool(cfg.get("compress_oversize_videos", False))
        for row in [r for r in queue_list(False) if r.get("status") in {"staged", "upload_error"} and r.get("stage_path")]:
            stage = Path(str(row.get("stage_path") or ""))
            if not stage.exists():
                continue
            if record_upload_path(row, cfg):
                continue
            size = int(stage.stat().st_size)
            if size <= limit:
                continue
            if row.get("kind") == "video" and compress:
                # Compressor agent owns it; don't mark it as an upload failure.
                continue
            queue_update(
                str(row["id"]), status="skipped_oversize",
                last_error=f"Skipped: {size / 1024**2:.0f} MiB exceeds the configured Telegram limit ({int(cfg.get('telegram_limit_mib') or STANDARD_UPLOAD_LIMIT_MIB)} MiB). Enable video auto-compression to handle oversized videos.",
            )

    def _eligible_upload_rows(self, cfg: dict[str, Any], claimed: set[str]) -> list[dict[str, Any]]:
        rows = [
            r for r in queue_list(False)
            if r.get("status") in QUEUE_CLOUD_READY_STATUSES
            and r.get("stage_path")
            # claimed is only an in-pass concurrency guard. A durable Safe-on-D
            # transition reopens the row even if an earlier task saw this id.
            and (str(r.get("id")) not in claimed or r.get("status") == "staged")
            and record_upload_path(r, cfg) is not None
        ]
        if bool(cfg.get("prioritize_large_first")):
            rows.sort(key=lambda r: record_expected_upload_size(r, cfg), reverse=True)
        else:
            rows.sort(key=lambda r: int(r.get("seq") or 0))
        return rows

    def _build_jobs(self, cfg: dict[str, Any], claimed: set[str], slots: int) -> list[list[dict[str, Any]]]:
        rows = self._eligible_upload_rows(cfg, claimed)
        jobs: list[list[dict[str, Any]]] = []
        album_size = max(1, min(10, int(cfg.get("photo_album_size") or 10)))
        upload_mode = str(cfg.get("upload_mode") or "media")
        used: set[str] = set()
        photos = [row for row in rows if row.get("kind") == "photo"]
        photo_offset = 0
        for row in rows:
            if len(jobs) >= slots:
                break
            qid = str(row["id"])
            if qid in used:
                continue
            if album_size > 1 and upload_mode == "media" and row.get("kind") == "photo":
                group = photos[photo_offset:photo_offset + album_size]
                if len(group) >= 2:
                    jobs.append(group)
                    used.update(str(x["id"]) for x in group)
                    photo_offset += len(group)
                    continue
                photo_offset += 1
            jobs.append([row])
            used.add(qid)
        return jobs

    def _idle_action(self, cfg: dict[str, Any], claimed: set[str]) -> str:
        """Ready uploads always outrank waiting for an independent compression job."""
        if self._eligible_upload_rows(cfg, claimed):
            return "upload"
        if compressor_manager.snapshot().get("running"):
            return "compressor"
        return "idle"

    async def _verify_agent(self, client: TelegramClient, entity, verify_q: asyncio.Queue, cleanup_q: asyncio.Queue) -> None:
        while True:
            qid = await verify_q.get()
            if qid is None:
                verify_q.task_done()
                break
            self._patch(verifying=self._state.verifying + 1, phase="Verifying", message="Verifier agent is confirming Telegram messages…")
            try:
                row = queue_get(str(qid))
                if not row or not row.get("message_id"):
                    raise RuntimeError("Upload has no Telegram message ID to verify.")
                msg = await client.get_messages(entity, ids=int(row["message_id"]))
                if msg is None or msg.media is None:
                    raise RuntimeError("Telegram message is missing or has no media.")
                cfg = load_config()
                behavior = telegram_upload_behavior(row, cfg)
                expected = int(row.get("upload_size") or record_expected_upload_size(row, cfg))
                remote_size, remote_name = tg_remote_file_info(msg)
                if behavior["lossless_expected"] and int(remote_size or -1) != int(expected):
                    raise RuntimeError(f"Telegram verification failed: local upload bytes={expected}, remote={remote_size!r}.")
                queue_update(
                    str(qid), status="verified_pending_cleanup", verified_utc=utc_now(), remote_size=int(remote_size or 0),
                    remote_name=remote_name, lossless_verified=int(bool(behavior["lossless_expected"] and int(remote_size or -1) == int(expected))),
                    last_error=None,
                )
                await cleanup_q.put(str(qid))
            except Exception as exc:
                queue_update(str(qid), status="verify_error", last_error=human_error(exc))
                self._patch(last_error=human_error(exc), message=f"Verifier error: {human_error(exc)}")
            finally:
                self._patch(verifying=max(0, self._state.verifying - 1))
                verify_q.task_done()

    def _cleanup_verified_record(self, qid: str) -> int:
        row = queue_get(qid)
        if not row:
            return 0
        stage = Path(str(row.get("stage_path") or "")) if row.get("stage_path") else None
        compressed = Path(str(row.get("compressed_path") or "")) if row.get("compressed_path") else None
        cfg = load_config()
        size_done = int(row.get("stage_size") or row.get("size") or 0)
        # Mark the exact spool path as clouded BEFORE optional deletion. If Sweeper is off,
        # the watcher will not re-add this retained verified file every X seconds.
        if stage and stage.exists() and is_under(stage, spool_root()):
            spool_ledger_mark(stage, int(row.get("message_id") or 0) or None)
        # Encoded derivatives are temporary work products, not originals. Always discard them
        # after Telegram verification, regardless of the Sweeper setting.
        if compressed and compressed.exists():
            compressed.unlink(missing_ok=True)
            prune_root = work_root()
            current = compressed.parent
            while current != prune_root and is_under(current, prune_root):
                try:
                    current.rmdir()
                except Exception:
                    break
                current = current.parent
            queue_update(qid, compressed_path=None)
        blackhole = str(row.get("source_type") or "") == "spool"
        sweeper = bool(cfg.get("sweeper_enabled", True))
        normal_cleanup = not bool(cfg.get("keep_spool_after_upload", False))
        should_delete_stage = sweeper and (blackhole or normal_cleanup)
        if stage and stage.exists() and should_delete_stage:
            stage.unlink(missing_ok=True)
            if is_under(stage, spool_root()):
                prune_empty_spool_dirs(stage.parent)
            queue_update(qid, stage_path=None, swept_utc=utc_now())
        queue_update(qid, status="done", last_error=None, completed_utc=utc_now())
        return size_done

    async def _cleanup_agent(self, cleanup_q: asyncio.Queue) -> None:
        while True:
            qid = await cleanup_q.get()
            if qid is None:
                cleanup_q.task_done()
                break
            self._patch(cleaning=self._state.cleaning + 1, phase="Cleaning", message="Deleter agent is freeing verified local spool media…")
            try:
                size_done = self._cleanup_verified_record(str(qid))
                with self._lock:
                    self._state.files_done += 1
                    self._state.bytes_done += int(size_done)
            except Exception as exc:
                queue_update(str(qid), status="cleanup_error", last_error=f"Telegram is verified, but local cleanup failed: {human_error(exc)}")
                self._patch(last_error=human_error(exc), message=f"Cleanup error: {human_error(exc)}")
            finally:
                self._patch(cleaning=max(0, self._state.cleaning - 1))
                cleanup_q.task_done()

    async def _upload_job(
        self, client: TelegramClient, entity, records: list[dict[str, Any]], marker_index: dict[str, Any],
        verify_q: asyncio.Queue, stop_event: threading.Event, album_id: str | None, reconnect_lock: asyncio.Lock,
    ) -> None:
        cfg = load_config()
        job_id = uuid.uuid4().hex
        rows = [queue_get(str(r["id"])) or r for r in records]
        paths = [record_upload_path(r, cfg) for r in rows]
        if any(p is None for p in paths):
            raise RuntimeError("An upload path became unavailable while the job was being scheduled.")
        real_paths = [p for p in paths if p is not None]
        label = rows[0]["name"] if len(rows) == 1 else f"{rows[0]['name']} + {len(rows)-1} photo(s)"
        total = sum(int(p.stat().st_size) for p in real_paths)
        unit = "bytes"
        self._set_worker_progress(job_id, label, 0, total, unit)
        self._patch(phase="Uploading", message=f"Telegram agent: {self._state.active_workers}/{self._state.worker_limit} upload worker(s) active")

        def progress(done: float, total_bytes: int) -> None:
            self._set_worker_progress(job_id, label, done, total_bytes, unit)

        async def send(batch: list[dict[str, Any]], batch_paths: list[Path]):
            try:
                return await tg_send_records_async(client, entity, batch, batch_paths, progress, stop_event.is_set, marker_index)
            except Exception:
                if client.is_connected():
                    raise
                async with reconnect_lock:
                    if not client.is_connected():
                        await client.connect()
                marker_index.update(await tg_recent_marker_index_async(client, entity, {str(r["id"]) for r in batch}))
                return await tg_send_records_async(client, entity, batch, batch_paths, progress, stop_event.is_set, marker_index)

        async def save_result(row: dict[str, Any], path: Path, result: dict[str, Any]) -> None:
            upload_size = int(path.stat().st_size)
            queue_update(
                str(row["id"]), status="uploaded_pending_verify", message_id=int(result["message_id"]),
                remote_size=int(result.get("remote_size") or 0), remote_name=result.get("remote_name"),
                upload_mode=result.get("upload_mode"), upload_size=upload_size,
                lossless_verified=int(bool(result.get("lossless_verified"))), last_error=None,
            )
            with self._lock:
                self._state.bytes_uploaded += upload_size
            await verify_q.put(str(row["id"]))

        try:
            try:
                results = await send(rows, real_paths)
            except MediaInvalidError:
                if len(rows) == 1:
                    raise
                # Telegram can reject an entire album for one photo. Keep valid photos moving.
                self._patch(message="Telegram rejected the photo album; trying its photos individually…")
                marker_index.update(await tg_recent_marker_index_async(client, entity, {str(r["id"]) for r in rows}))
                for row, path in zip(rows, real_paths):
                    try:
                        label = str(row["name"])
                        unit = "bytes"
                        self._set_worker_progress(job_id, label, 0, int(path.stat().st_size), unit)
                        result = (await send([row], [path]))[0]
                        await save_result(row, path, result)
                    except TransferStopped:
                        raise
                    except Exception as exc:
                        queue_update(str(row["id"]), status="upload_error", last_error=human_error(exc))
                return
            for row, path, result in zip(rows, real_paths, results):
                await save_result(row, path, result)
        except TransferStopped:
            for row in rows:
                cur = queue_get(str(row["id"]))
                if cur and cur.get("status") == "uploading":
                    queue_update(str(row["id"]), status="staged", last_error="Stopped safely; ready to resume.")
        except Exception as exc:
            msg = human_error(exc)
            for row in rows:
                cur = queue_get(str(row["id"]))
                if cur and cur.get("status") == "uploading":
                    queue_update(str(row["id"]), status="upload_error", last_error=msg)
            self._patch(last_error=msg, message=f"Upload skipped: {msg}")
        finally:
            self._drop_worker_progress(job_id)

    async def _run_async(self, run_id: str, stop_event: threading.Event) -> None:
        cfg = load_config()
        client = tg_client(cfg)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram session is no longer authorized. Open Settings and log in again.")
            entity = await tg_get_target_entity(client, int(cfg["target_peer_id"]))
            wanted = {str(r["id"]) for r in self._work_rows()}
            self._patch(phase="Indexing", message="Telegram agent: checking recent cloud markers once for safe resume…")
            marker_index = await tg_recent_marker_index_async(client, entity, wanted)
            verify_q: asyncio.Queue = asyncio.Queue()
            cleanup_q: asyncio.Queue = asyncio.Queue()
            verifier_task = asyncio.create_task(self._verify_agent(client, entity, verify_q, cleanup_q), name="verifier-agent")
            cleanup_task = asyncio.create_task(self._cleanup_agent(cleanup_q), name="deleter-agent")
            claimed: set[str] = set()
            active: set[asyncio.Task] = set()
            reconnect_lock = asyncio.Lock()
            quiet_rounds = 0

            # Resume post-upload work without re-uploading.
            for row in self._work_rows():
                qid = str(row["id"])
                if row.get("status") in {"uploaded_pending_verify", "verify_error"} and row.get("message_id"):
                    claimed.add(qid)
                    await verify_q.put(qid)
                elif row.get("status") in {"verified_pending_cleanup", "cleanup_error"}:
                    claimed.add(qid)
                    await cleanup_q.put(qid)

            while True:
                cfg = load_config()
                self._patch(worker_limit=int(cfg.get("upload_workers") or 3))
                self._classify_oversize(cfg)
                if bool(cfg.get("compress_oversize_videos", False)):
                    compressor_manager.kick()

                # Pick up verifier/deleter work that may have appeared while this long-lived
                # Telegram connection was idling. This keeps each pipeline stage independent.
                for row in self._work_rows():
                    qid = str(row["id"])
                    if qid in claimed:
                        continue
                    if row.get("status") in {"uploaded_pending_verify", "verify_error"} and row.get("message_id"):
                        claimed.add(qid)
                        await verify_q.put(qid)
                    elif row.get("status") in {"verified_pending_cleanup", "cleanup_error"}:
                        claimed.add(qid)
                        await cleanup_q.put(qid)

                if not stop_event.is_set():
                    slots = max(0, int(cfg.get("upload_workers") or 3) - len(active))
                    for job in self._build_jobs(cfg, claimed, slots):
                        job_ids = [str(row["id"]) for row in job]
                        album_id = uuid.uuid4().hex if len(job) > 1 else None
                        if not queue_claim_upload_job(job_ids, album_id):
                            continue
                        claimed.update(job_ids)
                        task = asyncio.create_task(self._upload_job(client, entity, job, marker_index, verify_q, stop_event, album_id, reconnect_lock))
                        active.add(task)

                if active:
                    done, _ = await asyncio.wait(active, timeout=0.45, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        active.discard(task)
                        try:
                            await task
                        except Exception as exc:
                            self._patch(last_error=human_error(exc), message=f"Upload worker error: {human_error(exc)}")
                    quiet_rounds = 0
                    continue

                # Existing upload tasks are gone. Let verifier/deleter agents drain before deciding idle.
                if verify_q.qsize() or cleanup_q.qsize() or self._state.verifying or self._state.cleaning:
                    await asyncio.sleep(0.25)
                    quiet_rounds = 0
                    continue

                if stop_event.is_set():
                    break

                # Recheck independently uploadable rows before waiting for the compressor. A single
                # oversized encode must never stall smaller Safe-on-D media after a transient claim
                # miss or after new rows arrive while compression is already active.
                idle_action = self._idle_action(cfg, claimed)
                if idle_action == "upload":
                    self._patch(phase="Scheduling", message="Telegram agent is sending ready media while compression continues…")
                    quiet_rounds = 0
                    await asyncio.sleep(0)
                    continue

                # Only wait when compression is active AND no independent upload is ready now.
                if idle_action == "compressor":
                    self._patch(phase="Waiting", message="Telegram agent is waiting for the compressor agent…")
                    await asyncio.sleep(0.6)
                    quiet_rounds = 0
                    continue

                # In full blackhole mode the Telegram connection can remain idle and instantly accept
                # the next watcher batch. Otherwise a manual pass exits after a short quiet window.
                daemon_idle = bool(cfg.get("auto_spool_watch_enabled", True) and cfg.get("auto_start_upload", True))
                if daemon_idle and not stop_event.is_set():
                    self._patch(phase="Idle watching", message="Telegram agent online · waiting for the blackhole watcher")
                    await asyncio.sleep(0.8)
                    continue

                quiet_rounds += 1
                if stop_event.is_set() or quiet_rounds >= 2:
                    break
                await asyncio.sleep(0.4)

            # Stop means no new uploads; completed uploads still get verified/deleted safely.
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            await verify_q.join()
            await cleanup_q.join()
            await verify_q.put(None)
            await cleanup_q.put(None)
            await verifier_task
            await cleanup_task
        finally:
            await client.disconnect()

    def _run(self, run_id: str, stop_event: threading.Event) -> None:
        try:
            asyncio.run(self._run_async(run_id, stop_event))
        except Exception as exc:
            self._patch_run(run_id, last_error=human_error(exc), message=f"Telegram pipeline stopped: {human_error(exc)}")
        finally:
            with self._lock:
                if self._state.run_id == run_id:
                    self._state.running = False
                    self._state.phase = "Idle"
                    self._state.current_id = None
                    self._state.current_name = None
                    self._state.current_bytes = 0
                    self._state.current_total = 0
                    self._state.current_pct = 0.0
                    self._state.active_workers = 0
                    self._state.verifying = 0
                    self._state.cleaning = 0
                    self._state.stop_requested = False
                    self._state.message = "Stopped. Ready to resume." if stop_event.is_set() else "Telegram pipeline is idle."


transfer_manager = TransferManager()


def sweep_verified_local_files() -> dict[str, int]:
    """Delete verified retained stage files. Never touches rows that are not already done."""
    deleted = 0
    bytes_freed = 0
    errors = 0
    with db_conn() as conn:
        rows = conn.execute("SELECT id,stage_path,stage_size,source_type,message_id FROM queue WHERE status='done' AND stage_path IS NOT NULL").fetchall()
    for raw in rows:
        row = row_to_dict(raw)
        path = Path(str(row.get("stage_path") or ""))
        if not path.exists():
            queue_update(str(row["id"]), stage_path=None, swept_utc=utc_now())
            continue
        # Only sweep files inside the configured spool root. A stale/malformed DB row can never
        # make this feature delete an arbitrary path elsewhere on the machine.
        if not is_under(path, spool_root()):
            errors += 1
            continue
        try:
            if str(row.get("source_type") or "") == "spool":
                spool_ledger_mark(path, int(row.get("message_id") or 0) or None)
            size = int(path.stat().st_size)
            path.unlink(missing_ok=True)
            prune_empty_spool_dirs(path.parent)
            queue_update(str(row["id"]), stage_path=None, swept_utc=utc_now())
            deleted += 1
            bytes_freed += size
        except Exception:
            errors += 1
    return {"deleted": deleted, "bytes_freed": bytes_freed, "errors": errors}


# ----------------------------- HTTP helpers/routes -----------------------------

def require_token(allow_query: bool = False) -> None:
    supplied = request.headers.get("X-Bridge-Token", "")
    if allow_query and not supplied:
        supplied = request.args.get("token", "")
    if not secrets.compare_digest(supplied, APP_TOKEN):
        from flask import abort
        abort(403)


@app.after_request
def security_headers(resp):
    # Metadata APIs stay no-store, but generated/local thumbnails are immutable enough to
    # let the browser cache them for a week. This dramatically reduces repeat WPD thumbnail
    # retrieval while browsing the same iPhone media.
    if request.path.startswith("/api/thumb/") or request.path.startswith("/api/preview/thumb/"):
        resp.headers["Cache-Control"] = "private, max-age=604800, immutable"
    else:
        resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    return resp


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/bootstrap")
def api_bootstrap():
    require_token()
    cfg = load_config()
    return jsonify({
        "ok": True,
        "queue": queue_summary(),
        "ingest": ingest_manager.snapshot(),
        "compressor": compressor_manager.snapshot(),
        "transfer": transfer_manager.snapshot(),
        "watcher": spool_watcher.snapshot(),
        "pipeline": pipeline_settings(),
        "storage": storage_info(),
        "telegram": {
            "configured": tg_config_ready(cfg), "target_ready": tg_target_ready(cfg), "target": cfg.get("target_name"),
            "authorized_name": cfg.get("authorized_name"), "upload_mode": str(cfg.get("upload_mode") or "media"),
            "credentials_from_env": bool(cfg.get("credentials_from_env")),
            "credentials_env_path": cfg.get("credentials_env_path"),
            "phone_hint": cfg.get("telegram_phone"),
        },
    })


@app.get("/api/iphone/status")
def api_iphone_status():
    require_token()
    try:
        return jsonify(ps_call("status"))
    except Exception as exc:
        return jsonify({"ok": False, "connected": False, "error": human_error(exc)}), 500


@app.get("/api/iphone/browse")
def api_iphone_browse():
    require_token()
    path = request.args.get("path", "").strip().strip("\\")
    refresh = request.args.get("refresh", "0") == "1"
    try:
        # Fast path: after a full scan, browsing is pure SQLite and does not touch MTP/WPD.
        if not refresh:
            virtual = cache_browse_virtual(path)
            if virtual is not None:
                return jsonify(virtual)
            # Even before a full scan, remember every directory the user has opened.
            hit = cache_get_dir(path)
            if hit:
                items, cached_utc = hit
                return jsonify({"ok": True, "path": path, "items": items, "cached": True, "cache_source": "directory", "cached_utc": cached_utc})

        result = ps_call("list", relative_path=path)
        items = result.get("items") or []
        for item in items:
            item["kind"] = "folder" if item.get("is_folder") else media_kind(item.get("name", ""))
            item["is_media"] = bool(item.get("is_folder") or is_media(item.get("name", "")))
        result["items"] = items
        result["cached"] = False
        result["cache_source"] = "iphone-live"
        cache_store_dir(path, items)
        return jsonify(result)
    except Exception as exc:
        # A stale cached listing is more useful than a blank page when the phone hiccups.
        hit = cache_get_dir(path)
        if hit:
            items, cached_utc = hit
            return jsonify({"ok": True, "path": path, "items": items, "cached": True, "cache_source": "directory-stale", "cached_utc": cached_utc, "warning": human_error(exc)})
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.get("/api/iphone/analyze")
def api_iphone_analyze():
    require_token()
    path = request.args.get("path", "")
    include_items = request.args.get("include_items", "0") == "1"
    refresh = request.args.get("refresh", "0") == "1"
    try:
        return jsonify(iphone_analysis(path, include_items=include_items, refresh=refresh))
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.get("/api/iphone/index/status")
def api_iphone_index_status():
    require_token()
    root = str(request.args.get("root") or "").strip().strip("\\") or None
    return jsonify({"ok": True, "index": iphone_index_manager.snapshot(root)})


@app.post("/api/iphone/index/start")
def api_iphone_index_start():
    require_token()
    data = request.get_json(silent=True) or {}
    root = str(data.get("root") or "").strip().strip("\\")
    if not root:
        try:
            status = ps_call("status")
            root = str(status.get("default_path") or "").strip().strip("\\")
        except Exception:
            root = ""
    try:
        return jsonify({"ok": True, "index": iphone_index_manager.start(root)})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/iphone/index/stop")
def api_iphone_index_stop():
    require_token()
    return jsonify({"ok": True, "index": iphone_index_manager.stop()})


@app.post("/api/iphone/index/clear")
def api_iphone_index_clear():
    require_token()
    data = request.get_json(silent=True) or {}
    root = str(data.get("root") or "").strip().strip("\\") or None
    thumbnails = bool(data.get("thumbnails", False))
    if iphone_index_manager.snapshot().get("running"):
        return jsonify({"ok": False, "error": "Stop the iPhone scan before clearing its cache."}), 409
    try:
        cache_clear(root, thumbnails=thumbnails)
        invalidate_iphone_index()
        return jsonify({"ok": True, "index": iphone_index_manager.snapshot(root)})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.get("/api/iphone/index/query")
def api_iphone_index_query():
    require_token()
    path = str(request.args.get("path") or "").strip().strip("\\")
    view = str(request.args.get("view") or "media")
    q = str(request.args.get("q") or "")
    kind = str(request.args.get("kind") or "media")
    sort = str(request.args.get("sort") or "size-desc")
    try:
        offset = int(request.args.get("offset") or 0)
        limit = int(request.args.get("limit") or 200)
    except Exception:
        offset, limit = 0, 200
    try:
        if view == "folders":
            payload = cache_query_folders(path, q=q, sort=sort, offset=offset, limit=limit, recursive=True)
        else:
            payload = cache_query_media(path, kind=kind, q=q, sort=sort, offset=offset, limit=limit)
        if not payload.get("cached"):
            return jsonify({"ok": False, "error": "No persistent iPhone index yet. Click Scan whole iPhone first."}), 409
        return jsonify(payload)
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/iphone/open")
def api_iphone_open():
    require_token()
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(ps_call("open", relative_path=str(data.get("path") or "")))
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.get("/api/thumb/iphone")
def api_thumb_iphone():
    require_token(allow_query=True)
    rel = str(request.args.get("path") or "").strip().strip("\\")
    name = str(request.args.get("name") or Path(rel).name)
    if not rel or not is_media(name) or media_kind(name) == "audio":
        return "", 404
    out = thumb_cache_path("iphone:" + rel)
    if not out.exists():
        if not try_iphone_shell_thumbnail(rel, out):
            return "", 404
    return send_file(out, mimetype="image/jpeg", conditional=True)


@app.post("/api/preview/iphone")
def api_preview_iphone():
    require_token()
    data = request.get_json(silent=True) or {}
    path = str(data.get("path") or "").strip().strip("\\")
    name = str(data.get("name") or Path(path).name).strip()
    size = int(data.get("size") or 0)
    if not path or not name or not is_media(name):
        return jsonify({"ok": False, "error": "Choose an iPhone media file to preview."}), 400
    try:
        job = preview_manager.start_iphone(path, name, size)
        return jsonify({"ok": True, "job": enrich_preview_job(job)})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


def enrich_preview_job(job: dict[str, Any]) -> dict[str, Any]:
    job = dict(job)
    if job.get("status") == "ready":
        job["media_url"] = f"/api/preview/media/{job['id']}?token={APP_TOKEN}"
        if job.get("thumb_path"):
            job["thumb_url"] = f"/api/preview/thumb/{job['id']}?token={APP_TOKEN}"
    return job


@app.get("/api/preview/status/<job_id>")
def api_preview_status(job_id: str):
    require_token()
    job = preview_manager.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Preview job was not found."}), 404
    return jsonify({"ok": True, "job": enrich_preview_job(job)})


@app.get("/api/preview/media/<job_id>")
def api_preview_media(job_id: str):
    require_token(allow_query=True)
    job = preview_manager.get(job_id)
    if not job or job.get("status") != "ready" or not job.get("path"):
        return "", 404
    path = Path(job["path"])
    if not path.exists():
        return "", 404
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return send_file(path, mimetype=mime, conditional=True, download_name=path.name)


@app.get("/api/preview/thumb/<job_id>")
def api_preview_thumb(job_id: str):
    require_token(allow_query=True)
    job = preview_manager.get(job_id)
    if not job or not job.get("thumb_path"):
        return "", 404
    path = Path(job["thumb_path"])
    if not path.exists():
        return "", 404
    return send_file(path, mimetype="image/jpeg", conditional=True)


@app.post("/api/queue/add-iphone")
def api_queue_add_iphone():
    require_token()
    data = request.get_json(silent=True) or {}
    items = list(data.get("items") or [])
    delete_source = bool(data.get("delete_source", True))
    added, skipped = queue_add_iphone(items, delete_source=delete_source)
    return jsonify({"ok": True, "added": added, "skipped": skipped, "summary": queue_summary(), "ingest": ingest_manager.snapshot()})


@app.post("/api/queue/add-iphone-selection")
def api_queue_add_iphone_selection():
    require_token()
    data = request.get_json(silent=True) or {}
    direct = list(data.get("items") or [])
    folders = [str(x or "").strip().strip("\\") for x in (data.get("folders") or []) if str(x or "").strip()]
    delete_source = bool(data.get("delete_source", True))
    try:
        merged: dict[str, dict[str, Any]] = {}
        for item in direct:
            rel = str(item.get("relative_path") or "").strip().strip("\\")
            if rel and is_media(str(item.get("name") or Path(rel).name)):
                merged[rel.casefold()] = item
        cache_used = True
        for folder in folders:
            files = cache_files_under(folder, require_complete=True)
            if not files:
                cache_used = False
                files = [x for x in iphone_walk_cached(folder, refresh=True) if is_media(x.get("name", ""))]
            for item in files:
                rel = str(item.get("relative_path") or "").strip().strip("\\")
                if rel:
                    merged[rel.casefold()] = item
        added, skipped = queue_add_iphone(list(merged.values()), delete_source=delete_source)
        return jsonify({
            "ok": True, "found": len(merged), "added": added, "skipped": skipped,
            "folders": len(folders), "cache_used": cache_used,
            "summary": queue_summary(), "ingest": ingest_manager.snapshot(),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/queue/add-iphone-recursive")
def api_queue_add_iphone_recursive():
    require_token()
    data = request.get_json(silent=True) or {}
    path = str(data.get("path") or "")
    delete_source = bool(data.get("delete_source", True))
    try:
        files = cache_files_under(path, require_complete=True)
        if not files:
            files = [x for x in iphone_walk_cached(path, refresh=True) if is_media(x.get("name", ""))]
        added, skipped = queue_add_iphone(files, delete_source=delete_source)
        return jsonify({"ok": True, "found": len(files), "added": added, "skipped": skipped, "summary": queue_summary()})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/local/pick")
def api_local_pick():
    require_token()
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "files")
    delete_source = bool(data.get("delete_source", False))
    if mode not in {"files", "folder"}:
        mode = "files"
    try:
        selected = pick_local_media(mode)
        paths = expand_local_paths(selected)
        added, skipped = local_file_records(paths, delete_source=delete_source)
        return jsonify({"ok": True, "picked": len(paths), "added": added, "skipped": skipped, "summary": queue_summary()})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/local/drop")
def api_local_drop():
    require_token()
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"ok": False, "error": "No dropped file was received."}), 400
    raw_name = safe_filename(upload.filename or "media.bin")
    if not is_media(raw_name):
        return jsonify({"ok": False, "error": f"Unsupported media type: {raw_name}"}), 400
    display_path = str(request.form.get("relative_path") or raw_name).replace("/", "\\")
    qid = str(uuid.uuid4())
    dest_dir = spool_root() / qid
    dest_dir.mkdir(parents=True, exist_ok=True)
    part = dest_dir / (raw_name + ".part")
    dest = dest_dir / raw_name
    try:
        h = hashlib.sha256()
        total = 0
        with part.open("wb") as f:
            while True:
                chunk = upload.stream.read(8 * 1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                total += len(chunk)
            f.flush()
            os.fsync(f.fileno())
        part.replace(dest)
        now = utc_now()
        with db_conn() as conn:
            conn.execute(
                """
                INSERT INTO queue(
                    id,relative_path,name,size,modified,kind,status,added_utc,updated_utc,
                    source_type,source_path,delete_source,source_deleted,stage_path,stage_size,stage_sha256,stage_mtime_ns,stage_file_id,staged_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (qid, display_path, raw_name, total, now, media_kind(raw_name), "staged", now, now,
                 "drop", None, 0, 0, str(dest), total, h.hexdigest(), int(dest.stat().st_mtime_ns), str(getattr(dest.stat(), "st_ino", "")), now),
            )
        if media_kind(raw_name) == "video":
            ensure_video_metadata(qid, queue_get(qid) or {"id": qid, "name": raw_name, "kind": "video", "modified": now}, dest)
        return jsonify({"ok": True, "id": qid, "name": raw_name, "size": total, "summary": queue_summary()})
    except Exception as exc:
        shutil.rmtree(dest_dir, ignore_errors=True)
        return jsonify({"ok": False, "error": human_error(exc)}), 500



@app.post("/api/spool/clean")
def api_spool_clean():
    """Recursively ingest everything already in Spool as a direct-to-cloud blackhole queue."""
    require_token()
    data = request.get_json(silent=True) or {}
    start_upload = bool(data.get("start_upload", True))
    try:
        result = spool_clean_scan(settle_seconds=float(data.get("settle_seconds") or 0.8))
        eligible_queued = queue_upload_eligible_count()
        transfer_started = False
        transfer_note = None
        if result.get("added", 0):
            compressor_manager.kick()
        transfer_before = transfer_manager.snapshot()
        if start_upload and (result.get("added", 0) or eligible_queued):
            if transfer_before.get("running"):
                transfer_note = (
                    "Telegram pipeline is already running; queued media remains in the live pass."
                    if not result.get("added")
                    else "Telegram agent is already online; new spool media joined the live pass."
                )
            else:
                try:
                    transfer_started = bool(transfer_manager.start_if_idle())
                    if transfer_started and not result.get("added"):
                        transfer_note = f"No new media discovered. {eligible_queued:,} files are already queued. Starting Telegram pipeline…"
                except Exception as exc:
                    transfer_note = human_error(exc)
        elif not start_upload and eligible_queued:
            transfer_note = f"No new media discovered. {eligible_queued:,} files are waiting for Telegram."
        return jsonify({
            "ok": True,
            "scan": result,
            "eligible_queued": eligible_queued,
            "transfer_started": transfer_started,
            "transfer_note": transfer_note,
            "summary": queue_summary(),
            "transfer": transfer_manager.snapshot(),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.get("/api/queue")
def api_queue():
    require_token()
    try:
        limit = int(request.args.get("limit") or 400)
    except Exception:
        limit = 400
    items, truncated = queue_list_ui(limit)
    return jsonify({
        "ok": True, "items": items, "truncated": truncated, "summary": queue_summary(),
        "ingest": ingest_manager.snapshot(), "compressor": compressor_manager.snapshot(),
        "transfer": transfer_manager.snapshot(), "watcher": spool_watcher.snapshot(), "pipeline": pipeline_settings(),
    })


@app.get("/api/thumb/queue/<qid>")
def api_thumb_queue(qid: str):
    require_token(allow_query=True)
    item = queue_get(qid)
    if not item or item.get("kind") == "audio":
        return "", 404
    source = Path(str(item.get("stage_path") or "")) if item.get("stage_path") else None
    if not source or not source.exists():
        return "", 404
    out = thumb_cache_path("queue:" + qid + ":" + str(item.get("stage_sha256") or item.get("size") or ""))
    if not out.exists() and not make_thumbnail(source, out, str(item.get("kind"))):
        return "", 404
    return send_file(out, mimetype="image/jpeg", conditional=True)


@app.get("/api/preview/queue/<qid>")
def api_preview_queue(qid: str):
    require_token()
    item = queue_get(qid)
    if not item:
        return jsonify({"ok": False, "error": "Queue item not found."}), 404
    path = Path(str(item.get("stage_path") or "")) if item.get("stage_path") else None
    if path and path.exists():
        return jsonify({
            "ok": True, "ready": True, "kind": item.get("kind"),
            "media_url": f"/api/preview/queue-media/{qid}?token={APP_TOKEN}",
            "thumb_url": f"/api/thumb/queue/{qid}?token={APP_TOKEN}" if item.get("kind") in {"photo", "video"} else None,
        })
    if str(item.get("source_type") or "") == "iphone":
        job = preview_manager.start_iphone(item["relative_path"], item["name"], int(item.get("size") or 0))
        return jsonify({"ok": True, "job": enrich_preview_job(job)})
    return jsonify({"ok": False, "error": "This item has not finished staging to D: yet."}), 409


@app.get("/api/preview/queue-media/<qid>")
def api_preview_queue_media(qid: str):
    require_token(allow_query=True)
    item = queue_get(qid)
    if not item or not item.get("stage_path"):
        return "", 404
    path = Path(str(item["stage_path"]))
    if not path.exists():
        return "", 404
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return send_file(path, mimetype=mime, conditional=True, download_name=path.name)


@app.post("/api/queue/remove")
def api_queue_remove():
    require_token()
    data = request.get_json(silent=True) or {}
    ids = [str(x) for x in (data.get("ids") or [])]
    discard_safe_copy = bool(data.get("discard_safe_copy", False))
    active_ids = {ingest_manager.snapshot().get("current_id"), transfer_manager.snapshot().get("current_id")}
    blocked: list[str] = []
    with db_conn() as conn:
        for qid in ids:
            if qid in active_ids:
                continue
            row = conn.execute("SELECT * FROM queue WHERE id=?", (qid,)).fetchone()
            if not row:
                continue
            item = row_to_dict(row)
            stage = Path(str(item.get("stage_path") or "")) if item.get("stage_path") else None
            dangerous = (bool(item.get("source_deleted")) or str(item.get("source_type") or "") == "spool") and item.get("status") != "done" and stage and stage.exists()
            if dangerous and not discard_safe_copy:
                blocked.append(qid)
                continue
            if stage and stage.exists():
                try:
                    stage.unlink(missing_ok=True)
                    try:
                        stage.parent.rmdir()
                    except Exception:
                        pass
                except Exception:
                    pass
            compressed = Path(str(item.get("compressed_path") or "")) if item.get("compressed_path") else None
            if compressed and compressed.exists():
                try:
                    compressed.unlink(missing_ok=True)
                except Exception:
                    pass
            conn.execute("DELETE FROM queue WHERE id=?", (qid,))
    if blocked:
        return jsonify({"ok": False, "error": "One or more items are only safe because their D: staged copy exists. Confirm discarding the safe copy first.", "blocked": blocked}), 409
    return jsonify({"ok": True, "summary": queue_summary()})


@app.post("/api/queue/retry-ingest")
def api_queue_retry_ingest():
    require_token()
    data = request.get_json(silent=True) or {}
    ids = [str(x) for x in (data.get("ids") or [])]
    ingest_manager.retry(ids)
    return jsonify({"ok": True, "ingest": ingest_manager.snapshot()})


@app.post("/api/queue/retry-upload")
def api_queue_retry_upload():
    require_token()
    data = request.get_json(silent=True) or {}
    ids = [str(x) for x in (data.get("ids") or [])]
    cfg = load_config()
    for qid in ids:
        item = queue_get(qid)
        if not item or not item.get("stage_path"):
            continue
        status = str(item.get("status") or "")
        if status in {"upload_error", "compression_error"}:
            queue_update(qid, status="staged", compression_status=None if status == "compression_error" else item.get("compression_status"), last_error=None)
        elif status == "skipped_oversize" and item.get("kind") == "video" and bool(cfg.get("compress_oversize_videos", False)):
            queue_update(qid, status="staged", compression_status=None, last_error=None)
        elif status == "verify_error" and item.get("message_id"):
            queue_update(qid, status="uploaded_pending_verify", last_error=None)
        elif status == "cleanup_error":
            queue_update(qid, status="verified_pending_cleanup", last_error=None)
    compressor_manager.kick()
    try:
        transfer_manager.start_if_idle()
    except Exception:
        pass
    return jsonify({"ok": True})


@app.post("/api/queue/retry-source-delete")
def api_retry_source_delete():
    require_token()
    data = request.get_json(silent=True) or {}
    ids = [str(x) for x in (data.get("ids") or [])]
    results = []
    for qid in ids:
        item = queue_get(qid)
        if not item or not item.get("stage_path") or item.get("source_deleted") or not item.get("delete_source"):
            continue
        try:
            ingest_manager._delete_source_if_requested(item)
            results.append({"id": qid, "ok": True})
        except Exception as exc:
            results.append({"id": qid, "ok": False, "error": human_error(exc)})
    return jsonify({"ok": True, "results": results})


@app.post("/api/queue/clear-done")
def api_queue_clear_done():
    require_token()
    with db_conn() as conn:
        conn.execute("DELETE FROM queue WHERE status='done'")
    return jsonify({"ok": True, "summary": queue_summary()})


@app.get("/api/ingest/state")
def api_ingest_state():
    require_token()
    return jsonify({"ok": True, "ingest": ingest_manager.snapshot(), "queue": queue_summary(), "storage": storage_info()})


@app.get("/api/transfer/state")
def api_transfer_state():
    require_token()
    return jsonify({
        "ok": True, "transfer": transfer_manager.snapshot(), "compressor": compressor_manager.snapshot(),
        "watcher": spool_watcher.snapshot(), "pipeline": pipeline_settings(), "queue": queue_summary(),
    })


@app.post("/api/transfer/start")
def api_transfer_start():
    require_token()
    try:
        transfer_manager.start()
        return jsonify({"ok": True, "eligible_queued": queue_upload_eligible_count(), "transfer": transfer_manager.snapshot()})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.post("/api/transfer/stop")
def api_transfer_stop():
    require_token()
    data = request.get_json(silent=True) or {}
    stopped = transfer_manager.stop(str(data.get("run_id") or "") or None)
    return jsonify({"ok": True, "stop_accepted": stopped, "transfer": transfer_manager.snapshot()})


@app.get("/api/storage/status")
def api_storage_status():
    require_token()
    return jsonify({"ok": True, **storage_info()})


@app.post("/api/storage/open")
def api_storage_open():
    require_token()
    if os.name != "nt":
        return jsonify({"ok": False, "error": "Explorer is only available on Windows."}), 400
    try:
        os.startfile(str(spool_root()))  # type: ignore[attr-defined]
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/settings/storage")
def api_settings_storage():
    require_token()
    data = request.get_json(silent=True) or {}
    if ingest_manager.snapshot().get("running") or transfer_manager.snapshot().get("running"):
        return jsonify({"ok": False, "error": "Wait for current staging/upload work to finish before changing storage settings."}), 409
    with _config_lock:
        cfg = load_config()
        raw = str(data.get("spool_root") or "").strip()
        if raw:
            root = Path(raw).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            cfg["spool_root"] = str(root)
        else:
            cfg.pop("spool_root", None)
        cfg["keep_spool_after_upload"] = bool(data.get("keep_spool_after_upload", False))
        save_config(cfg)
    return jsonify({"ok": True, "storage": storage_info()})


@app.get("/api/settings/pipeline")
def api_pipeline_settings():
    require_token()
    return jsonify({"ok": True, "pipeline": pipeline_settings(), "watcher": spool_watcher.snapshot(), "compressor": compressor_manager.snapshot()})


@app.post("/api/settings/pipeline")
def api_pipeline_settings_save():
    require_token()
    data = request.get_json(silent=True) or {}
    with _config_lock:
        cfg = load_config()
        cfg["auto_spool_watch_enabled"] = bool(data.get("auto_spool_watch_enabled", cfg.get("auto_spool_watch_enabled", True)))
        cfg["auto_spool_watch_seconds"] = max(2, min(3600, int(data.get("auto_spool_watch_seconds") or cfg.get("auto_spool_watch_seconds") or 5)))
        cfg["auto_start_upload"] = bool(data.get("auto_start_upload", cfg.get("auto_start_upload", True)))
        cfg["human_readable_video_filenames"] = bool(data.get("human_readable_video_filenames", cfg.get("human_readable_video_filenames", True)))
        cfg["include_recording_datetime_caption"] = bool(data.get("include_recording_datetime_caption", cfg.get("include_recording_datetime_caption", True)))
        cfg["compress_oversize_videos"] = bool(data.get("compress_oversize_videos", cfg.get("compress_oversize_videos", False)))
        limit = int(data.get("telegram_limit_mib") or cfg.get("telegram_limit_mib") or STANDARD_UPLOAD_LIMIT_MIB)
        cfg["telegram_limit_mib"] = PREMIUM_UPLOAD_LIMIT_MIB if limit >= PREMIUM_UPLOAD_LIMIT_MIB else STANDARD_UPLOAD_LIMIT_MIB
        cfg["upload_workers"] = max(1, min(4, int(data.get("upload_workers") or cfg.get("upload_workers") or 3)))
        cfg["prioritize_large_first"] = bool(data.get("prioritize_large_first", cfg.get("prioritize_large_first", False)))
        cfg["photo_album_size"] = max(1, min(10, int(data.get("photo_album_size") or cfg.get("photo_album_size") or 10)))
        cfg["sweeper_enabled"] = bool(data.get("sweeper_enabled", cfg.get("sweeper_enabled", True)))
        save_config(cfg)

    sweep_result = None
    if cfg["sweeper_enabled"]:
        # Also catches files that were cloud-verified while Sweeper was previously disabled.
        sweep_result = sweep_verified_local_files()

    new_limit_bytes = telegram_limit_bytes(cfg)
    # Re-arm skipped files whenever a new cap makes the staged original uploadable, or when
    # video compression has just become available. This also fixes Standard -> Premium changes.
    with db_conn() as conn:
        skipped_rows = conn.execute("SELECT id,kind,stage_path FROM queue WHERE status='skipped_oversize' AND stage_path IS NOT NULL").fetchall()
    for raw in skipped_rows:
        row = row_to_dict(raw)
        stage = Path(str(row.get("stage_path") or ""))
        try:
            size = int(stage.stat().st_size)
        except Exception:
            continue
        if size <= new_limit_bytes or (row.get("kind") == "video" and cfg["compress_oversize_videos"]):
            queue_update(str(row["id"]), status="staged", last_error=None, compression_status=None)

    if cfg["compress_oversize_videos"]:
        compressor_manager.kick()
    else:
        compressor_manager.stop()
        # Compression OFF means oversize files must skip, even if a derivative from an older
        # run exists. Reclaim those temporary Work files now unless they are already uploading.
        if not transfer_manager.snapshot().get("running"):
            for row in queue_list(False):
                cp = Path(str(row.get("compressed_path") or "")) if row.get("compressed_path") else None
                if cp and cp.exists():
                    try: cp.unlink(missing_ok=True)
                    except Exception: pass
                    queue_update(str(row["id"]), compressed_path=None, compressed_size=None, compression_ratio=None, compression_status=None)

    spool_watcher.reconfigure()
    if cfg["auto_start_upload"] and tg_target_ready(load_config()):
        try:
            transfer_manager.start_if_idle()
        except Exception:
            pass
    return jsonify({"ok": True, "pipeline": pipeline_settings(), "watcher": spool_watcher.snapshot(), "compressor": compressor_manager.snapshot(), "transfer": transfer_manager.snapshot(), "sweep": sweep_result})


@app.post("/api/sweeper/run")
def api_sweeper_run():
    require_token()
    try:
        result = sweep_verified_local_files()
        return jsonify({"ok": True, "sweep": result, "queue": queue_summary(), "storage": storage_info()})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.post("/api/storage/open-env")
def api_open_env():
    require_token()
    ensure_cloud_files()
    if os.name != "nt":
        return jsonify({"ok": False, "error": f"Open this file in a text editor: {credential_env_path()}"}), 400
    try:
        subprocess.Popen(["notepad.exe", str(credential_env_path())], creationflags=_ps_creationflags())
        return jsonify({"ok": True, "path": str(credential_env_path())})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 500


@app.get("/api/telegram/status")
def api_tg_status():
    require_token()
    try:
        return jsonify(asyncio.run(tg_authorization_status_async()))
    except Exception as exc:
        return jsonify({"configured": tg_config_ready(), "authorized": False, "error": human_error(exc)}), 500


@app.post("/api/telegram/api")
def api_tg_api():
    require_token()
    data = request.get_json(silent=True) or {}
    try:
        api_id = int(str(data.get("api_id") or "").strip())
        api_hash = str(data.get("api_hash") or "").strip()
        if not api_hash:
            raise ValueError("API hash is required.")
        result = asyncio.run(tg_save_api_async(api_id, api_hash))
        return jsonify({"ok": True, **result})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.post("/api/telegram/send-code")
def api_tg_send_code():
    require_token()
    data = request.get_json(silent=True) or {}
    try:
        phone = str(data.get("phone") or "").strip()
        if not phone:
            raise ValueError("Phone number is required.")
        return jsonify(asyncio.run(tg_send_code_async(phone)))
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.post("/api/telegram/sign-in")
def api_tg_sign_in():
    require_token()
    data = request.get_json(silent=True) or {}
    try:
        code = str(data.get("code") or "").strip()
        if not code:
            raise ValueError("Login code is required.")
        return jsonify(asyncio.run(tg_sign_in_code_async(code)))
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.post("/api/telegram/password")
def api_tg_password():
    require_token()
    data = request.get_json(silent=True) or {}
    try:
        password = str(data.get("password") or "")
        if not password:
            raise ValueError("Two-step verification password is required.")
        return jsonify(asyncio.run(tg_sign_in_password_async(password)))
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.get("/api/telegram/dialogs")
def api_tg_dialogs():
    require_token()
    try:
        dialogs = asyncio.run(tg_dialogs_async(request.args.get("q", "")))
        return jsonify({"ok": True, "dialogs": dialogs})
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.post("/api/telegram/target")
def api_tg_target():
    require_token()
    data = request.get_json(silent=True) or {}
    try:
        peer = data.get("peer_id")
        peer_id = int(peer) if peer is not None and str(peer).strip() else None
        value = str(data.get("value") or "Aljohn Drive")
        return jsonify(asyncio.run(tg_set_target_async(value, peer_id)))
    except Exception as exc:
        return jsonify({"ok": False, "error": human_error(exc)}), 400


@app.post("/api/settings/upload-mode")
def api_upload_mode():
    require_token()
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode") or "media").lower().strip()
    if mode not in UPLOAD_MODES:
        return jsonify({"ok": False, "error": "Upload mode must be media, smart, or file."}), 400
    if transfer_manager.snapshot().get("running"):
        return jsonify({"ok": False, "error": "Stop the current Telegram upload before changing mode."}), 409
    update_config_values(upload_mode=mode)
    return jsonify({"ok": True, "upload_mode": mode})


@app.errorhandler(403)
def forbidden(_exc):
    return jsonify({"ok": False, "error": "This local page is not authorized. Close it and reopen the BAT launcher."}), 403


def main() -> None:
    if not claim_single_instance():
        print("Media -> Telegram Cloud Bridge is already running. Use the browser tab it opened.")
        return
    migrate_legacy_credentials_to_env()
    migrate_legacy_session_to_cloud()
    init_db()
    # Independent agents can overlap: source ingest, spool watcher, video compressor and Telegram.
    spool_watcher.start_daemon()
    ingest_manager.kick()
    compressor_manager.kick()
    cfg = load_config()
    if bool(cfg.get("auto_start_upload", True)) and tg_target_ready(cfg):
        try:
            transfer_manager.start_if_idle()
        except Exception:
            pass
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = int(server.server_port)
    url = f"http://127.0.0.1:{port}/?token={APP_TOKEN}"
    print("\n" + "=" * 76)
    print(" Media -> Telegram Cloud Bridge v6")
    print("=" * 76)
    print(f" Local app: {url}")
    print(f" Safety spool: {spool_root()}")
    print(f" Telegram credentials: {credential_env_path()}")
    print(f" Telegram session: {telegram_session_base().with_suffix('.session')}")
    print(" Agents: parser/watcher + ingest + duration-aware compressor + concurrent Telegram + verifier + sweeper.")
    print(" Keep this window open. The server listens only on 127.0.0.1.\n")
    threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping local server…")
    finally:
        spool_watcher.stop_daemon()
        compressor_manager.stop()
        transfer_manager.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
