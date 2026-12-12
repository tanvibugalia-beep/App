import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, Response as RawResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_DIR = Path(os.getenv("CONNECT_DATA_DIR", "").strip() or (BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
JSON_FILE = DATA_DIR / "daksh.json"
LEGACY_JSON_FILE = BASE_DIR / "data" / "daksh.json"
DB_FILE = DATA_DIR / "connect.db"
SECRET_FILE = DATA_DIR / ".connect_secret"
COOKIE_NAME = "daksh_session"
MAX_FILE_BYTES = 25 * 1024 * 1024  # 25 MB per file
MAX_DB_BLOB_BYTES = 15 * 1024 * 1024  # Mirror files <= 15 MB into DB so redeployments preserve them

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def _load_secret() -> str:
    env_val = os.getenv("CONNECT_COOKIE_SECRET", "").strip()
    if env_val:
        return env_val
    if SECRET_FILE.exists():
        val = SECRET_FILE.read_text(encoding="utf-8").strip()
        if val:
            return val
    val = secrets.token_hex(32)
    SECRET_FILE.write_text(val, encoding="utf-8")
    return val


COOKIE_SECRET = _load_secret()
_sessions: dict[str, str] = {}
_revoked_tokens: set[str] = set()
_user_sockets: dict[str, set[WebSocket]] = defaultdict(set)


# ---------------------------------------------------------------------------
# Persistence Layer: SQLite (+ optional PostgreSQL via DATABASE_URL) + JSON sync
# ---------------------------------------------------------------------------
class _ConnectStore:
    def __init__(self) -> None:
        self.pg_url = os.getenv("CONNECT_DATABASE_URL", "").strip() or os.getenv("DATABASE_URL", "").strip()
        self.use_pg = False
        self._pg_mod = None
        if self.pg_url.startswith(("postgres://", "postgresql://")):
            try:
                import pg8000.native as pg_native  # type: ignore

                self._pg_mod = pg_native
                self.use_pg = True
            except Exception as e:
                print(f"[Daksh Connect] DATABASE_URL set but pg8000 unavailable ({e}); using SQLite.")

        self._init_schema()
        self._migrate_legacy_json()

    def _sqlite_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row
        return conn

    def _pg_conn(self):
        parsed = urlparse(self.pg_url)
        ssl_ctx = None
        if "sslmode=disable" not in self.pg_url and parsed.hostname not in ("localhost", "127.0.0.1"):
            import ssl

            ssl_ctx = ssl.create_default_context()
        return self._pg_mod.Connection(
            user=parsed.username or "postgres",
            password=parsed.password or "",
            host=parsed.hostname or "localhost",
            port=parsed.port or 5432,
            database=(parsed.path or "/postgres").lstrip("/"),
            ssl_context=ssl_ctx,
        )

    def _init_schema(self) -> None:
        with self._sqlite_conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    hash TEXT NOT NULL,
                    show_online INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY,
                    from_id TEXT NOT NULL,
                    to_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS friends (
                    pair_key TEXT PRIMARY KEY,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    pair_key TEXT NOT NULL,
                    from_id TEXT NOT NULL,
                    to_id TEXT NOT NULL,
                    msg_type TEXT NOT NULL DEFAULT 'text',
                    text TEXT NOT NULL DEFAULT '',
                    file_id TEXT,
                    file_name TEXT,
                    mime_type TEXT,
                    file_size INTEGER,
                    duration_sec REAL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY,
                    uploader_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    stored_name TEXT NOT NULL,
                    data BLOB,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_pair_time ON messages(pair_key, created_at);
                """
            )

        if self.use_pg:
            try:
                pg = self._pg_conn()
                try:
                    pg.run(
                        """
                        CREATE TABLE IF NOT EXISTS dc_users (
                            id TEXT PRIMARY KEY,
                            username TEXT UNIQUE NOT NULL,
                            display_name TEXT NOT NULL,
                            salt TEXT NOT NULL,
                            hash TEXT NOT NULL,
                            show_online BOOLEAN NOT NULL DEFAULT TRUE,
                            created_at BIGINT NOT NULL
                        );
                        """
                    )
                    pg.run(
                        """
                        CREATE TABLE IF NOT EXISTS dc_requests (
                            id TEXT PRIMARY KEY,
                            from_id TEXT NOT NULL,
                            to_id TEXT NOT NULL,
                            status TEXT NOT NULL,
                            created_at BIGINT NOT NULL
                        );
                        """
                    )
                    pg.run(
                        """
                        CREATE TABLE IF NOT EXISTS dc_friends (
                            pair_key TEXT PRIMARY KEY,
                            created_at BIGINT NOT NULL
                        );
                        """
                    )
                    pg.run(
                        """
                        CREATE TABLE IF NOT EXISTS dc_messages (
                            id TEXT PRIMARY KEY,
                            pair_key TEXT NOT NULL,
                            from_id TEXT NOT NULL,
                            to_id TEXT NOT NULL,
                            msg_type TEXT NOT NULL DEFAULT 'text',
                            text TEXT NOT NULL DEFAULT '',
                            file_id TEXT,
                            file_name TEXT,
                            mime_type TEXT,
                            file_size BIGINT,
                            duration_sec DOUBLE PRECISION,
                            created_at BIGINT NOT NULL
                        );
                        """
                    )
                    pg.run(
                        """
                        CREATE TABLE IF NOT EXISTS dc_files (
                            id TEXT PRIMARY KEY,
                            uploader_id TEXT NOT NULL,
                            filename TEXT NOT NULL,
                            mime_type TEXT NOT NULL,
                            file_size BIGINT NOT NULL,
                            stored_name TEXT NOT NULL,
                            data BYTEA,
                            created_at BIGINT NOT NULL
                        );
                        """
                    )
                finally:
                    pg.close()
            except Exception as e:
                print(f"[Daksh Connect] Postgres init failed ({e}); falling back to SQLite.")
                self.use_pg = False

    def _migrate_legacy_json(self) -> None:
        seed_path = JSON_FILE if JSON_FILE.exists() else (LEGACY_JSON_FILE if LEGACY_JSON_FILE.exists() else None)
        if not seed_path:
            return
        try:
            raw = json.loads(seed_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        for u in raw.get("users", []):
            h = u.get("hash") or u.get("passwordHash") or ""
            if not u.get("id") or not u.get("username") or not h:
                continue
            self.insert_user_if_missing(
                {
                    "id": u["id"],
                    "username": u["username"],
                    "displayName": u.get("displayName") or u["username"],
                    "salt": u.get("salt", ""),
                    "hash": h,
                    "showOnline": u.get("showOnline", True) is not False,
                    "createdAt": int(u.get("createdAt") or int(time.time() * 1000)),
                }
            )
        for req in raw.get("requests", []):
            if req.get("id") and req.get("from") and req.get("to"):
                self.insert_request_if_missing(req)
        for pair_key in raw.get("friends", []):
            if isinstance(pair_key, str) and ":" in pair_key:
                self.add_friend_pair(pair_key)
        for m in raw.get("messages", []):
            if m.get("id") and m.get("from") and m.get("to"):
                self.insert_message_if_missing(m)

    def _sync_json_mirror(self) -> None:
        try:
            users = self.list_users()
            requests_list = self.list_requests()
            friends = self.list_friend_pairs()
            messages = self.list_all_messages()
            payload = {
                "users": users,
                "requests": requests_list,
                "friends": friends,
                "messages": messages,
            }
            tmp = DATA_DIR / "daksh.json.tmp"
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(JSON_FILE)
        except Exception:
            pass

    def insert_user_if_missing(self, u: dict[str, Any]) -> None:
        with self._sqlite_conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO users (id, username, display_name, salt, hash, show_online, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (u["id"], u["username"], u["displayName"], u["salt"], u["hash"], 1 if u.get("showOnline", True) else 0, int(u["createdAt"])),
            )
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run(
                    """
                    INSERT INTO dc_users (id, username, display_name, salt, hash, show_online, created_at)
                    VALUES (:id, :un, :dn, :sa, :ha, :so, :ca)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    id=u["id"],
                    un=u["username"],
                    dn=u["displayName"],
                    sa=u["salt"],
                    ha=u["hash"],
                    so=bool(u.get("showOnline", True)),
                    ca=int(u["createdAt"]),
                )
            finally:
                pg.close()

    def create_user(self, u: dict[str, Any]) -> None:
        with self._sqlite_conn() as conn:
            conn.execute(
                """
                INSERT INTO users (id, username, display_name, salt, hash, show_online, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (u["id"], u["username"], u["displayName"], u["salt"], u["hash"], 1 if u.get("showOnline", True) else 0, int(u["createdAt"])),
            )
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run(
                    """
                    INSERT INTO dc_users (id, username, display_name, salt, hash, show_online, created_at)
                    VALUES (:id, :un, :dn, :sa, :ha, :so, :ca)
                    """,
                    id=u["id"],
                    un=u["username"],
                    dn=u["displayName"],
                    sa=u["salt"],
                    ha=u["hash"],
                    so=bool(u.get("showOnline", True)),
                    ca=int(u["createdAt"]),
                )
            finally:
                pg.close()
        self._sync_json_mirror()

    def update_user_profile(self, uid: str, display_name: str, show_online: bool) -> None:
        with self._sqlite_conn() as conn:
            conn.execute(
                "UPDATE users SET display_name = ?, show_online = ? WHERE id = ?",
                (display_name, 1 if show_online else 0, uid),
            )
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run(
                    "UPDATE dc_users SET display_name = :dn, show_online = :so WHERE id = :id",
                    dn=display_name,
                    so=bool(show_online),
                    id=uid,
                )
            finally:
                pg.close()
        self._sync_json_mirror()

    def update_user_password(self, uid: str, salt: str, pw_hash: str) -> None:
        with self._sqlite_conn() as conn:
            conn.execute("UPDATE users SET salt = ?, hash = ? WHERE id = ?", (salt, pw_hash, uid))
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run("UPDATE dc_users SET salt = :sa, hash = :ha WHERE id = :id", sa=salt, ha=pw_hash, id=uid)
            finally:
                pg.close()
        self._sync_json_mirror()

    def list_users(self) -> list[dict[str, Any]]:
        if self.use_pg:
            pg = self._pg_conn()
            try:
                rows = pg.run(
                    "SELECT id, username, display_name, salt, hash, show_online, created_at FROM dc_users ORDER BY created_at ASC"
                )
                return [
                    {
                        "id": r[0],
                        "username": r[1],
                        "displayName": r[2],
                        "salt": r[3],
                        "hash": r[4],
                        "showOnline": bool(r[5]),
                        "createdAt": int(r[6]),
                    }
                    for r in rows
                ]
            finally:
                pg.close()
        with self._sqlite_conn() as conn:
            rows = conn.execute(
                "SELECT id, username, display_name, salt, hash, show_online, created_at FROM users ORDER BY created_at ASC"
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "username": r["username"],
                    "displayName": r["display_name"],
                    "salt": r["salt"],
                    "hash": r["hash"],
                    "showOnline": bool(r["show_online"]),
                    "createdAt": int(r["created_at"]),
                }
                for r in rows
            ]

    def get_user_by_id(self, uid: str) -> dict[str, Any] | None:
        return next((u for u in self.list_users() if u["id"] == uid), None)

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        return next((u for u in self.list_users() if u["username"] == username), None)

    def insert_request_if_missing(self, r: dict[str, Any]) -> None:
        with self._sqlite_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO requests (id, from_id, to_id, status, created_at) VALUES (?, ?, ?, ?, ?)",
                (r["id"], r["from"], r["to"], r.get("status", "pending"), int(r.get("createdAt") or int(time.time() * 1000))),
            )
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run(
                    """
                    INSERT INTO dc_requests (id, from_id, to_id, status, created_at)
                    VALUES (:id, :f, :t, :s, :c) ON CONFLICT (id) DO NOTHING
                    """,
                    id=r["id"],
                    f=r["from"],
                    t=r["to"],
                    s=r.get("status", "pending"),
                    c=int(r.get("createdAt") or int(time.time() * 1000)),
                )
            finally:
                pg.close()

    def create_request(self, r: dict[str, Any]) -> None:
        self.insert_request_if_missing(r)
        self._sync_json_mirror()

    def list_requests(self) -> list[dict[str, Any]]:
        if self.use_pg:
            pg = self._pg_conn()
            try:
                rows = pg.run("SELECT id, from_id, to_id, status, created_at FROM dc_requests")
                return [{"id": r[0], "from": r[1], "to": r[2], "status": r[3], "createdAt": int(r[4])} for r in rows]
            finally:
                pg.close()
        with self._sqlite_conn() as conn:
            rows = conn.execute("SELECT id, from_id, to_id, status, created_at FROM requests").fetchall()
            return [
                {"id": r["id"], "from": r["from_id"], "to": r["to_id"], "status": r["status"], "createdAt": int(r["created_at"])}
                for r in rows
            ]

    def accept_request(self, req_id: str, pair_key: str) -> None:
        now_ms = int(time.time() * 1000)
        with self._sqlite_conn() as conn:
            conn.execute("UPDATE requests SET status = 'accepted' WHERE id = ?", (req_id,))
            conn.execute("INSERT OR IGNORE INTO friends (pair_key, created_at) VALUES (?, ?)", (pair_key, now_ms))
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run("UPDATE dc_requests SET status = 'accepted' WHERE id = :id", id=req_id)
                pg.run(
                    "INSERT INTO dc_friends (pair_key, created_at) VALUES (:pk, :ca) ON CONFLICT (pair_key) DO NOTHING",
                    pk=pair_key,
                    ca=now_ms,
                )
            finally:
                pg.close()
        self._sync_json_mirror()

    def delete_request(self, req_id: str) -> None:
        with self._sqlite_conn() as conn:
            conn.execute("DELETE FROM requests WHERE id = ?", (req_id,))
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run("DELETE FROM dc_requests WHERE id = :id", id=req_id)
            finally:
                pg.close()
        self._sync_json_mirror()

    def add_friend_pair(self, pair_key: str) -> None:
        now_ms = int(time.time() * 1000)
        with self._sqlite_conn() as conn:
            conn.execute("INSERT OR IGNORE INTO friends (pair_key, created_at) VALUES (?, ?)", (pair_key, now_ms))
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run(
                    "INSERT INTO dc_friends (pair_key, created_at) VALUES (:pk, :ca) ON CONFLICT (pair_key) DO NOTHING",
                    pk=pair_key,
                    ca=now_ms,
                )
            finally:
                pg.close()

    def list_friend_pairs(self) -> list[str]:
        if self.use_pg:
            pg = self._pg_conn()
            try:
                return [r[0] for r in pg.run("SELECT pair_key FROM dc_friends")]
            finally:
                pg.close()
        with self._sqlite_conn() as conn:
            return [r["pair_key"] for r in conn.execute("SELECT pair_key FROM friends").fetchall()]

    def remove_friend_and_messages(self, pair_key: str) -> None:
        with self._sqlite_conn() as conn:
            file_rows = conn.execute("SELECT file_id FROM messages WHERE pair_key = ? AND file_id IS NOT NULL", (pair_key,)).fetchall()
            for fr in file_rows:
                fid = fr["file_id"]
                f_meta = conn.execute("SELECT stored_name FROM files WHERE id = ?", (fid,)).fetchone()
                if f_meta:
                    fp = UPLOAD_DIR / f_meta["stored_name"]
                    if fp.exists():
                        fp.unlink(missing_ok=True)
                    conn.execute("DELETE FROM files WHERE id = ?", (fid,))
            conn.execute("DELETE FROM friends WHERE pair_key = ?", (pair_key,))
            conn.execute("DELETE FROM messages WHERE pair_key = ?", (pair_key,))
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run("DELETE FROM dc_files WHERE id IN (SELECT file_id FROM dc_messages WHERE pair_key = :pk AND file_id IS NOT NULL)", pk=pair_key)
                pg.run("DELETE FROM dc_friends WHERE pair_key = :pk", pk=pair_key)
                pg.run("DELETE FROM dc_messages WHERE pair_key = :pk", pk=pair_key)
            finally:
                pg.close()
        self._sync_json_mirror()

    def _row_to_message(self, r: dict[str, Any]) -> dict[str, Any]:
        msg: dict[str, Any] = {
            "id": r["id"],
            "from": r["from_id"],
            "to": r["to_id"],
            "type": r.get("msg_type") or "text",
            "text": r.get("text") or "",
            "createdAt": int(r["created_at"]),
        }
        if r.get("file_id"):
            msg["file"] = {
                "id": r["file_id"],
                "name": r.get("file_name") or "file",
                "mimeType": r.get("mime_type") or "application/octet-stream",
                "size": int(r.get("file_size") or 0),
                "durationSec": float(r.get("duration_sec") or 0),
                "url": f"/api/files/{r['file_id']}",
            }
        return msg

    def insert_message_if_missing(self, m: dict[str, Any]) -> None:
        pk = _pair(m["from"], m["to"])
        f = m.get("file") or {}
        with self._sqlite_conn() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO messages
                (id, pair_key, from_id, to_id, msg_type, text, file_id, file_name, mime_type, file_size, duration_sec, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    m["id"],
                    pk,
                    m["from"],
                    m["to"],
                    m.get("type", "text"),
                    m.get("text", ""),
                    f.get("id"),
                    f.get("name"),
                    f.get("mimeType"),
                    f.get("size"),
                    f.get("durationSec"),
                    int(m.get("createdAt") or int(time.time() * 1000)),
                ),
            )
        if self.use_pg:
            pg = self._pg_conn()
            try:
                pg.run(
                    """
                    INSERT INTO dc_messages
                    (id, pair_key, from_id, to_id, msg_type, text, file_id, file_name, mime_type, file_size, duration_sec, created_at)
                    VALUES (:id, :pk, :fi, :ti, :mt, :tx, :fid, :fn, :mm, :fs, :ds, :ca)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    id=m["id"],
                    pk=pk,
                    fi=m["from"],
                    ti=m["to"],
                    mt=m.get("type", "text"),
                    tx=m.get("text", ""),
                    fid=f.get("id"),
                    fn=f.get("name"),
                    mm=f.get("mimeType"),
                    fs=f.get("size"),
                    ds=f.get("durationSec"),
                    ca=int(m.get("createdAt") or int(time.time() * 1000)),
                )
            finally:
                pg.close()

    def save_message(self, m: dict[str, Any]) -> None:
        self.insert_message_if_missing(m)
        self._sync_json_mirror()

    def list_messages_for_pair(self, pair_key: str, limit: int = 300) -> list[dict[str, Any]]:
        if self.use_pg:
            pg = self._pg_conn()
            try:
                rows = pg.run(
                    """
                    SELECT id, pair_key, from_id, to_id, msg_type, text, file_id, file_name, mime_type, file_size, duration_sec, created_at
                    FROM dc_messages WHERE pair_key = :pk ORDER BY created_at DESC LIMIT :lim
                    """,
                    pk=pair_key,
                    lim=limit,
                )
                rows = list(reversed(rows))
                return [
                    self._row_to_message(
                        {
                            "id": r[0],
                            "pair_key": r[1],
                            "from_id": r[2],
                            "to_id": r[3],
                            "msg_type": r[4],
                            "text": r[5],
                            "file_id": r[6],
                            "file_name": r[7],
                            "mime_type": r[8],
                            "file_size": r[9],
                            "duration_sec": r[10],
                            "created_at": r[11],
                        }
                    )
                    for r in rows
                ]
            finally:
                pg.close()
        with self._sqlite_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, pair_key, from_id, to_id, msg_type, text, file_id, file_name, mime_type, file_size, duration_sec, created_at
                FROM messages WHERE pair_key = ? ORDER BY created_at DESC LIMIT ?
                """,
                (pair_key, limit),
            ).fetchall()
            return [self._row_to_message(dict(r)) for r in reversed(rows)]

    def list_all_messages(self) -> list[dict[str, Any]]:
        with self._sqlite_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, pair_key, from_id, to_id, msg_type, text, file_id, file_name, mime_type, file_size, duration_sec, created_at
                FROM messages ORDER BY created_at ASC
                """
            ).fetchall()
            return [self._row_to_message(dict(r)) for r in rows]

    def save_file(self, file_id: str, uploader_id: str, filename: str, mime_type: str, stored_name: str, data: bytes) -> None:
        now_ms = int(time.time() * 1000)
        blob = data if len(data) <= MAX_DB_BLOB_BYTES else None
        with self._sqlite_conn() as conn:
            conn.execute(
                """
                INSERT INTO files (id, uploader_id, filename, mime_type, file_size, stored_name, data, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (file_id, uploader_id, filename, mime_type, len(data), stored_name, blob, now_ms),
            )
        if self.use_pg and blob is not None:
            pg = self._pg_conn()
            try:
                pg.run(
                    """
                    INSERT INTO dc_files (id, uploader_id, filename, mime_type, file_size, stored_name, data, created_at)
                    VALUES (:id, :uid, :fn, :mm, :fs, :sn, :da, :ca)
                    """,
                    id=file_id,
                    uid=uploader_id,
                    fn=filename,
                    mm=mime_type,
                    fs=len(data),
                    sn=stored_name,
                    da=blob,
                    ca=now_ms,
                )
            finally:
                pg.close()

    def get_file_record(self, file_id: str) -> dict[str, Any] | None:
        if self.use_pg:
            pg = self._pg_conn()
            try:
                rows = pg.run(
                    """
                    SELECT f.id, f.uploader_id, f.filename, f.mime_type, f.file_size, f.stored_name, f.data, m.from_id, m.to_id
                    FROM dc_files f
                    LEFT JOIN dc_messages m ON m.file_id = f.id
                    WHERE f.id = :id LIMIT 1
                    """,
                    id=file_id,
                )
                if rows:
                    r = rows[0]
                    return {
                        "id": r[0],
                        "uploader_id": r[1],
                        "filename": r[2],
                        "mime_type": r[3],
                        "file_size": r[4],
                        "stored_name": r[5],
                        "data": bytes(r[6]) if r[6] is not None else None,
                        "from_id": r[7],
                        "to_id": r[8],
                    }
            finally:
                pg.close()
        with self._sqlite_conn() as conn:
            row = conn.execute(
                """
                SELECT f.id, f.uploader_id, f.filename, f.mime_type, f.file_size, f.stored_name, f.data, m.from_id, m.to_id
                FROM files f
                LEFT JOIN messages m ON m.file_id = f.id
                WHERE f.id = ? LIMIT 1
                """,
                (file_id,),
            ).fetchone()
            return dict(row) if row else None


def _pair(a: str, b: str) -> str:
    return ":".join(sorted([a, b]))


store = _ConnectStore()


def _hash_password(password: str, salt: str | None = None) -> dict[str, str]:
    salt_val = salt or secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt_val.encode("utf-8"),
        n=16384,
        r=8,
        p=1,
        dklen=64,
    ).hex()
    return {"salt": salt_val, "hash": derived}


def _valid_password(password: str, user: dict[str, Any]) -> bool:
    stored = user.get("hash") or user.get("passwordHash") or ""
    salt = user.get("salt") or ""
    if not stored or not salt:
        return False
    candidate = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=16384,
        r=8,
        p=1,
        dklen=64,
    ).hex()
    return hmac.compare_digest(candidate, stored)


def _username_ok(s: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9_]{3,22}", s))


def _sign_token(uid: str) -> str:
    payload = f"{uid}.{int(time.time()) + 30 * 86400}"
    sig = hmac.new(COOKIE_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_token(token: str | None) -> str | None:
    if not token or token in _revoked_tokens:
        return None
    if token in _sessions:
        return _sessions[token]
    parts = token.rsplit(".", 2)
    if len(parts) != 3:
        return None
    uid, exp_str, sig = parts
    try:
        if int(exp_str) < int(time.time()):
            return None
        payload = f"{uid}.{exp_str}"
        expected = hmac.new(COOKIE_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return uid
    except Exception:
        return None
    return None


def _get_user_by_token(token: str | None) -> dict[str, Any] | None:
    uid = _verify_token(token)
    if not uid:
        return None
    return store.get_user_by_id(uid)


def _require_user(request: Request) -> dict[str, Any]:
    u = _get_user_by_token(request.cookies.get(COOKIE_NAME))
    if not u:
        raise HTTPException(status_code=401, detail="Sign in to continue.")
    return u


def _public_user(u: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": u["id"],
        "username": u["username"],
        "displayName": u["displayName"],
        "showOnline": u.get("showOnline", True) is not False,
    }


def _are_friends(a: str, b: str) -> bool:
    return _pair(a, b) in set(store.list_friend_pairs())


def _visible_online(u: dict[str, Any]) -> bool:
    return u.get("showOnline", True) is not False and len(_user_sockets.get(u["id"], set())) > 0


def _presence_for(u: dict[str, Any]) -> dict[str, Any]:
    return {**_public_user(u), "online": _visible_online(u)}


def _set_session_cookie(response: Response, uid: str) -> None:
    token = _sign_token(uid)
    _sessions[token] = uid
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=30 * 86400,
        httponly=True,
        samesite="lax",
        path="/",
    )


async def _send_ws_event(ws: WebSocket, event: str, data: Any = None) -> None:
    await ws.send_text(json.dumps({"event": event, "data": data}))


async def _emit_to_user(uid: str, event: str, data: Any = None) -> None:
    dead: list[WebSocket] = []
    for ws in list(_user_sockets.get(uid, set())):
        try:
            await _send_ws_event(ws, event, data)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _user_sockets[uid].discard(ws)


async def _broadcast(event: str, data: Any = None) -> None:
    for uid in list(_user_sockets.keys()):
        await _emit_to_user(uid, event, data)


app = FastAPI(title="Daksh Connect", version="2.0.0")


class SignupIn(BaseModel):
    username: str = ""
    displayName: str = ""
    password: str = ""


class LoginIn(BaseModel):
    username: str = ""
    password: str = ""


class SettingsIn(BaseModel):
    displayName: str | None = None
    showOnline: bool = True


class PasswordIn(BaseModel):
    oldPassword: str = ""
    newPassword: str = ""


class RequestIn(BaseModel):
    username: str = ""


class MessageIn(BaseModel):
    text: str = ""


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "app": "Daksh Connect",
        "storage": "postgres" if store.use_pg else "sqlite",
        "users": len(store.list_users()),
    }


@app.get("/", response_class=HTMLResponse)
async def index():
    idx = PUBLIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="Daksh Connect UI not found")
    return FileResponse(idx, media_type="text/html")


@app.get("/api/me")
async def api_me(request: Request):
    u = _get_user_by_token(request.cookies.get(COOKIE_NAME))
    return {"user": _public_user(u) if u else None}


@app.post("/api/signup")
async def api_signup(payload: SignupIn, response: Response):
    username = payload.username.strip().lstrip("@").lower()
    display_name = payload.displayName.strip()[:40]
    password = payload.password
    if not _username_ok(username):
        return Response(
            content=json.dumps({"error": "Username must be 3–22 characters: letters, numbers, or underscores."}),
            status_code=400,
            media_type="application/json",
        )
    if len(display_name) < 2:
        return Response(
            content=json.dumps({"error": "Enter a display name with at least 2 characters."}),
            status_code=400,
            media_type="application/json",
        )
    if len(password) < 8 or len(password) > 128:
        return Response(
            content=json.dumps({"error": "Password must be at least 8 characters."}),
            status_code=400,
            media_type="application/json",
        )
    if store.get_user_by_username(username):
        return Response(
            content=json.dumps({"error": "That username is already taken."}),
            status_code=409,
            media_type="application/json",
        )
    creds = _hash_password(password)
    u = {
        "id": str(uuid.uuid4()),
        "username": username,
        "displayName": display_name,
        "salt": creds["salt"],
        "hash": creds["hash"],
        "showOnline": True,
        "createdAt": int(time.time() * 1000),
    }
    store.create_user(u)
    _set_session_cookie(response, u["id"])
    await _broadcast("members:changed")
    return {"user": _public_user(u)}


@app.post("/api/login")
async def api_login(payload: LoginIn, response: Response):
    username = payload.username.strip().lstrip("@").lower()
    u = store.get_user_by_username(username)
    if not u or not _valid_password(payload.password, u):
        return Response(
            content=json.dumps({"error": "Username or password is incorrect."}),
            status_code=401,
            media_type="application/json",
        )
    _set_session_cookie(response, u["id"])
    return {"user": _public_user(u)}


@app.post("/api/logout")
async def api_logout(request: Request, response: Response):
    _require_user(request)
    token = request.cookies.get(COOKIE_NAME)
    if token:
        _sessions.pop(token, None)
        _revoked_tokens.add(token)
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@app.patch("/api/settings")
async def api_settings(payload: SettingsIn, request: Request):
    u = _require_user(request)
    name = (payload.displayName if payload.displayName is not None else u["displayName"]).strip()[:40]
    if len(name) < 2:
        return Response(
            content=json.dumps({"error": "Display name must have at least 2 characters."}),
            status_code=400,
            media_type="application/json",
        )
    show_online = payload.showOnline is not False
    store.update_user_profile(u["id"], name, show_online)
    u["displayName"] = name
    u["showOnline"] = show_online
    await _broadcast("presence", {"userId": u["id"], "online": _visible_online(u)})
    await _broadcast("members:changed")
    return {"user": _public_user(u)}


@app.post("/api/settings/password")
async def api_settings_password(payload: PasswordIn, request: Request):
    u = _require_user(request)
    if not _valid_password(payload.oldPassword, u):
        return Response(
            content=json.dumps({"error": "Current password is incorrect."}),
            status_code=400,
            media_type="application/json",
        )
    if len(payload.newPassword) < 8 or len(payload.newPassword) > 128:
        return Response(
            content=json.dumps({"error": "New password must be at least 8 characters."}),
            status_code=400,
            media_type="application/json",
        )
    creds = _hash_password(payload.newPassword)
    store.update_user_password(u["id"], creds["salt"], creds["hash"])
    return {"ok": True}


@app.get("/api/members")
async def api_members(request: Request, username: str = ""):
    u = _require_user(request)
    q = username.strip().lstrip("@").lower()
    all_users = store.list_users()
    friend_pairs = set(store.list_friend_pairs())
    pending_reqs = [r for r in store.list_requests() if r.get("status") == "pending"]

    results = []
    for m in all_users:
        if m["id"] == u["id"]:
            continue
        if q and (q not in m["username"].lower() and q not in m["displayName"].lower()):
            continue
        is_friend = _pair(m["id"], u["id"]) in friend_pairs
        req_obj = next(
            (
                r for r in pending_reqs
                if (r["from"] == u["id"] and r["to"] == m["id"]) or (r["from"] == m["id"] and r["to"] == u["id"])
            ),
            None,
        )
        if is_friend:
            relation = "friend"
        elif req_obj:
            relation = "incoming" if req_obj["to"] == u["id"] else "outgoing"
        else:
            relation = "none"

        entry = _presence_for(m)
        entry["relation"] = relation
        if req_obj:
            entry["requestId"] = req_obj["id"]
        results.append(entry)

    # Sort: suggested non-friends first, online first, then displayName
    relation_rank = {"none": 0, "incoming": 1, "outgoing": 2, "friend": 3}
    results.sort(key=lambda x: (relation_rank.get(x["relation"], 9), not x["online"], x["displayName"].lower()))
    return {"members": results}


@app.get("/api/friends")
async def api_friends(request: Request):
    u = _require_user(request)
    all_users = {x["id"]: x for x in store.list_users()}
    friends = []
    for key in store.list_friend_pairs():
        parts = key.split(":")
        if len(parts) != 2:
            continue
        a, b = parts
        fid = b if a == u["id"] else (a if b == u["id"] else None)
        if fid and fid in all_users:
            friends.append(_presence_for(all_users[fid]))
    return {"friends": friends}


@app.get("/api/requests")
async def api_requests(request: Request):
    u = _require_user(request)
    all_users = {x["id"]: x for x in store.list_users()}
    out = []
    for r in store.list_requests():
        if r.get("status") != "pending":
            continue
        if r.get("to") != u["id"] and r.get("from") != u["id"]:
            continue
        other_id = r["from"] if r["to"] == u["id"] else r["to"]
        other = all_users.get(other_id)
        if other:
            out.append(
                {
                    "id": r["id"],
                    "direction": "incoming" if r["to"] == u["id"] else "outgoing",
                    "user": _public_user(other),
                }
            )
    return {"requests": out}


@app.post("/api/requests")
async def api_send_request(payload: RequestIn, request: Request):
    u = _require_user(request)
    username = payload.username.strip().lstrip("@").lower()
    to_user = store.get_user_by_username(username)
    if not to_user or to_user["id"] == u["id"]:
        return Response(
            content=json.dumps({"error": "No other member has that username."}),
            status_code=404,
            media_type="application/json",
        )
    if _are_friends(u["id"], to_user["id"]):
        return Response(
            content=json.dumps({"error": "You are already friends."}),
            status_code=409,
            media_type="application/json",
        )
    existing = next(
        (
            r for r in store.list_requests()
            if r.get("status") == "pending"
            and ((r.get("from") == u["id"] and r.get("to") == to_user["id"]) or (r.get("to") == u["id"] and r.get("from") == to_user["id"]))
        ),
        None,
    )
    if existing:
        msg = (
            "This person already sent you a request. Accept it in Requests."
            if existing.get("to") == u["id"]
            else "Friend request already sent."
        )
        return Response(content=json.dumps({"error": msg}), status_code=409, media_type="application/json")
    store.create_request(
        {
            "id": str(uuid.uuid4()),
            "from": u["id"],
            "to": to_user["id"],
            "status": "pending",
            "createdAt": int(time.time() * 1000),
        }
    )
    await _emit_to_user(to_user["id"], "requests:changed")
    return {"ok": True}


@app.post("/api/requests/{req_id}/accept")
async def api_accept_request(req_id: str, request: Request):
    u = _require_user(request)
    r = next(
        (x for x in store.list_requests() if x.get("id") == req_id and x.get("to") == u["id"] and x.get("status") == "pending"),
        None,
    )
    if not r:
        return Response(
            content=json.dumps({"error": "That request is no longer available."}),
            status_code=404,
            media_type="application/json",
        )
    store.accept_request(req_id, _pair(r["from"], r["to"]))
    await _emit_to_user(r["from"], "friends:changed")
    await _emit_to_user(u["id"], "friends:changed")
    return {"ok": True}


@app.delete("/api/requests/{req_id}")
async def api_delete_request(req_id: str, request: Request):
    u = _require_user(request)
    r = next(
        (
            x for x in store.list_requests()
            if x.get("id") == req_id
            and (x.get("to") == u["id"] or x.get("from") == u["id"])
            and x.get("status") == "pending"
        ),
        None,
    )
    if not r:
        return Response(
            content=json.dumps({"error": "That request is no longer available."}),
            status_code=404,
            media_type="application/json",
        )
    store.delete_request(req_id)
    await _emit_to_user(r["from"], "requests:changed")
    await _emit_to_user(r["to"], "requests:changed")
    return {"ok": True}


@app.delete("/api/friends/{friend_id}")
async def api_delete_friend(friend_id: str, request: Request):
    u = _require_user(request)
    if not _are_friends(u["id"], friend_id):
        return Response(content=json.dumps({"error": "Friend not found."}), status_code=404, media_type="application/json")
    store.remove_friend_and_messages(_pair(u["id"], friend_id))
    await _emit_to_user(friend_id, "friends:changed")
    return {"ok": True}


@app.get("/api/messages/{friend_id}")
async def api_get_messages(friend_id: str, request: Request):
    u = _require_user(request)
    if not _are_friends(u["id"], friend_id):
        return Response(
            content=json.dumps({"error": "You can message accepted friends only."}),
            status_code=403,
            media_type="application/json",
        )
    msgs = store.list_messages_for_pair(_pair(u["id"], friend_id), limit=300)
    return {"messages": msgs}


@app.post("/api/messages/{friend_id}")
async def api_send_message(friend_id: str, payload: MessageIn, request: Request):
    u = _require_user(request)
    if not _are_friends(u["id"], friend_id):
        return Response(
            content=json.dumps({"error": "You can message accepted friends only."}),
            status_code=403,
            media_type="application/json",
        )
    text = payload.text.strip()
    if not text or len(text) > 4000:
        return Response(
            content=json.dumps({"error": "Message must be 1–4000 characters."}),
            status_code=400,
            media_type="application/json",
        )
    message = {
        "id": str(uuid.uuid4()),
        "from": u["id"],
        "to": friend_id,
        "type": "text",
        "text": text,
        "createdAt": int(time.time() * 1000),
    }
    store.save_message(message)
    await _emit_to_user(friend_id, "message:new", message)
    return {"message": message}


@app.post("/api/messages/{friend_id}/file")
async def api_send_file_message(
    friend_id: str,
    request: Request,
    file: UploadFile = File(...),
    caption: str = Form(""),
    kind: str = Form("file"),
    duration: float = Form(0.0),
):
    u = _require_user(request)
    if not _are_friends(u["id"], friend_id):
        return Response(
            content=json.dumps({"error": "You can send files to accepted friends only."}),
            status_code=403,
            media_type="application/json",
        )

    data = await file.read()
    if not data:
        return Response(content=json.dumps({"error": "Cannot send an empty file."}), status_code=400, media_type="application/json")
    if len(data) > MAX_FILE_BYTES:
        return Response(
            content=json.dumps({"error": "File is too large. Maximum allowed size is 25 MB."}),
            status_code=413,
            media_type="application/json",
        )

    orig_name = Path(file.filename or "attachment").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", orig_name).strip("._") or "file"
    file_id = str(uuid.uuid4())
    stored_name = f"{file_id}_{safe_name}"
    (UPLOAD_DIR / stored_name).write_bytes(data)

    mime_type = (file.content_type or "").strip() or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
    if kind == "voice":
        msg_type = "voice"
    elif mime_type.startswith("image/"):
        msg_type = "image"
    elif mime_type.startswith("video/"):
        msg_type = "video"
    elif mime_type.startswith("audio/"):
        msg_type = "audio"
    else:
        msg_type = "file"

    store.save_file(file_id, u["id"], orig_name, mime_type, stored_name, data)

    message = {
        "id": str(uuid.uuid4()),
        "from": u["id"],
        "to": friend_id,
        "type": msg_type,
        "text": caption.strip()[:1000],
        "file": {
            "id": file_id,
            "name": orig_name,
            "mimeType": mime_type,
            "size": len(data),
            "durationSec": round(max(0.0, float(duration or 0.0)), 1),
            "url": f"/api/files/{file_id}",
        },
        "createdAt": int(time.time() * 1000),
    }
    store.save_message(message)
    await _emit_to_user(friend_id, "message:new", message)
    return {"message": message}


@app.get("/api/files/{file_id}")
async def api_get_file(file_id: str, request: Request, download: int = 0):
    u = _require_user(request)
    rec = store.get_file_record(file_id)
    if not rec:
        raise HTTPException(status_code=404, detail="File not found.")
    allowed_ids = {rec.get("uploader_id"), rec.get("from_id"), rec.get("to_id")}
    if u["id"] not in allowed_ids:
        raise HTTPException(status_code=403, detail="Access denied.")

    disk_path = UPLOAD_DIR / rec["stored_name"]
    if not disk_path.exists() and rec.get("data") is not None:
        disk_path.write_bytes(rec["data"])

    disp = "attachment" if download else "inline"
    safe_dl = rec["filename"].replace('"', "_")
    headers = {"Content-Disposition": f'{disp}; filename="{safe_dl}"'}

    if disk_path.exists():
        return FileResponse(disk_path, media_type=rec["mime_type"], headers=headers)
    if rec.get("data") is not None:
        return RawResponse(content=rec["data"], media_type=rec["mime_type"], headers=headers)
    raise HTTPException(status_code=404, detail="File content unavailable.")


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    token = websocket.cookies.get(COOKIE_NAME)
    u = _get_user_by_token(token)
    if not u:
        await websocket.close(code=4001)
        return
    await websocket.accept()
    uid = u["id"]
    was_empty = len(_user_sockets[uid]) == 0
    _user_sockets[uid].add(websocket)
    if was_empty:
        await _broadcast("presence", {"userId": uid, "online": _visible_online(u)})
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("event") == "call:signal":
                payload = msg.get("data") or {}
                to_uid = payload.get("to")
                signal_data = payload.get("data")
                if isinstance(to_uid, str) and _are_friends(uid, to_uid):
                    await _emit_to_user(to_uid, "call:signal", {"from": uid, "data": signal_data})
    except WebSocketDisconnect:
        pass
    finally:
        _user_sockets[uid].discard(websocket)
        if not _user_sockets[uid]:
            _user_sockets.pop(uid, None)
            await _broadcast("presence", {"userId": uid, "online": False})


if PUBLIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=PUBLIC_DIR), name="connect_static")
