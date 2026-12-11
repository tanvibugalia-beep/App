import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_DIR = BASE_DIR / "data"
DATA_FILE = DATA_DIR / "daksh.json"
SECRET_FILE = DATA_DIR / ".connect_secret"
COOKIE_NAME = "daksh_session"

DATA_DIR.mkdir(parents=True, exist_ok=True)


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


def _load_db() -> dict[str, Any]:
    db: dict[str, Any] = {"users": [], "requests": [], "friends": [], "messages": []}
    if DATA_FILE.exists():
        try:
            loaded = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                db.update(loaded)
        except Exception:
            pass
    return db


_db: dict[str, Any] = _load_db()


def _save_db() -> None:
    tmp = DATA_DIR / "daksh.json.tmp"
    tmp.write_text(json.dumps(_db), encoding="utf-8")
    tmp.replace(DATA_FILE)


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
    import re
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
    return next((u for u in _db["users"] if u.get("id") == uid), None)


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


def _pair(a: str, b: str) -> str:
    return ":".join(sorted([a, b]))


def _are_friends(a: str, b: str) -> bool:
    return _pair(a, b) in _db["friends"]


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


app = FastAPI(title="Daksh Connect", version="1.0.0")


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
    return {"status": "ok", "app": "Daksh Connect"}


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
    if any(u.get("username") == username for u in _db["users"]):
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
    _db["users"].append(u)
    _save_db()
    _set_session_cookie(response, u["id"])
    return {"user": _public_user(u)}


@app.post("/api/login")
async def api_login(payload: LoginIn, response: Response):
    username = payload.username.strip().lstrip("@").lower()
    u = next((x for x in _db["users"] if x.get("username") == username), None)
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
    u["displayName"] = name
    u["showOnline"] = payload.showOnline is not False
    _save_db()
    await _broadcast("presence", {"userId": u["id"], "online": _visible_online(u)})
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
    u["salt"] = creds["salt"]
    u["hash"] = creds["hash"]
    u.pop("passwordHash", None)
    _save_db()
    return {"ok": True}


@app.get("/api/members")
async def api_members(request: Request, username: str = ""):
    u = _require_user(request)
    q = username.strip().lstrip("@").lower()
    if len(q) < 2:
        return {"members": []}
    results = []
    for m in _db["users"]:
        if m["id"] == u["id"]:
            continue
        if q not in m["username"]:
            continue
        if _are_friends(m["id"], u["id"]):
            continue
        has_pending = any(
            r.get("status") == "pending"
            and ((r.get("from") == u["id"] and r.get("to") == m["id"]) or (r.get("from") == m["id"] and r.get("to") == u["id"]))
            for r in _db["requests"]
        )
        if not has_pending:
            results.append(_presence_for(m))
    return {"members": results}


@app.get("/api/friends")
async def api_friends(request: Request):
    u = _require_user(request)
    friend_ids = []
    for key in _db["friends"]:
        parts = key.split(":")
        if len(parts) != 2:
            continue
        a, b = parts
        if a == u["id"]:
            friend_ids.append(b)
        elif b == u["id"]:
            friend_ids.append(a)
    friends = []
    for fid in friend_ids:
        f = next((x for x in _db["users"] if x["id"] == fid), None)
        if f:
            friends.append(_presence_for(f))
    return {"friends": friends}


@app.get("/api/requests")
async def api_requests(request: Request):
    u = _require_user(request)
    out = []
    for r in _db["requests"]:
        if r.get("status") != "pending":
            continue
        if r.get("to") != u["id"] and r.get("from") != u["id"]:
            continue
        other_id = r["from"] if r["to"] == u["id"] else r["to"]
        other = next((x for x in _db["users"] if x["id"] == other_id), None)
        if other:
            out.append({
                "id": r["id"],
                "direction": "incoming" if r["to"] == u["id"] else "outgoing",
                "user": _public_user(other),
            })
    return {"requests": out}


@app.post("/api/requests")
async def api_send_request(payload: RequestIn, request: Request):
    u = _require_user(request)
    username = payload.username.strip().lstrip("@").lower()
    to_user = next((x for x in _db["users"] if x["username"] == username), None)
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
            r for r in _db["requests"]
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
    _db["requests"].append({
        "id": str(uuid.uuid4()),
        "from": u["id"],
        "to": to_user["id"],
        "status": "pending",
        "createdAt": int(time.time() * 1000),
    })
    _save_db()
    await _emit_to_user(to_user["id"], "requests:changed")
    return {"ok": True}


@app.post("/api/requests/{req_id}/accept")
async def api_accept_request(req_id: str, request: Request):
    u = _require_user(request)
    r = next(
        (x for x in _db["requests"] if x.get("id") == req_id and x.get("to") == u["id"] and x.get("status") == "pending"),
        None,
    )
    if not r:
        return Response(
            content=json.dumps({"error": "That request is no longer available."}),
            status_code=404,
            media_type="application/json",
        )
    r["status"] = "accepted"
    p = _pair(r["from"], r["to"])
    if p not in _db["friends"]:
        _db["friends"].append(p)
    _save_db()
    await _emit_to_user(r["from"], "friends:changed")
    return {"ok": True}


@app.delete("/api/requests/{req_id}")
async def api_delete_request(req_id: str, request: Request):
    u = _require_user(request)
    idx = next(
        (
            i for i, x in enumerate(_db["requests"])
            if x.get("id") == req_id
            and (x.get("to") == u["id"] or x.get("from") == u["id"])
            and x.get("status") == "pending"
        ),
        -1,
    )
    if idx < 0:
        return Response(
            content=json.dumps({"error": "That request is no longer available."}),
            status_code=404,
            media_type="application/json",
        )
    r = _db["requests"].pop(idx)
    _save_db()
    await _emit_to_user(r["from"], "requests:changed")
    await _emit_to_user(r["to"], "requests:changed")
    return {"ok": True}


@app.delete("/api/friends/{friend_id}")
async def api_delete_friend(friend_id: str, request: Request):
    u = _require_user(request)
    if not _are_friends(u["id"], friend_id):
        return Response(content=json.dumps({"error": "Friend not found."}), status_code=404, media_type="application/json")
    target_pair = _pair(u["id"], friend_id)
    _db["friends"] = [k for k in _db["friends"] if k != target_pair]
    _db["messages"] = [m for m in _db["messages"] if _pair(m.get("from", ""), m.get("to", "")) != target_pair]
    _save_db()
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
    target_pair = _pair(u["id"], friend_id)
    msgs = [m for m in _db["messages"] if _pair(m.get("from", ""), m.get("to", "")) == target_pair][-300:]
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
        "text": text,
        "createdAt": int(time.time() * 1000),
    }
    _db["messages"].append(message)
    _save_db()
    await _emit_to_user(friend_id, "message:new", message)
    return {"message": message}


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
