"""Локальный FastAPI-сервер Shotex (127.0.0.1:8765): API для интерфейса + раздача web/."""
from __future__ import annotations

import html as html_lib
import io
import json
import logging
import re
import shutil
import threading
import time
import zipfile
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__, agent, ai, config, db

try:  # необязательная зависимость для текста из PDF
    from pypdf import PdfReader
except Exception:  # pragma: no cover
    PdfReader = None  # type: ignore

log = logging.getLogger("shotex")

app = FastAPI(title="Shotex", docs_url=None, redoc_url=None, openapi_url=None)


# =============================================================== ошибки
class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


@app.exception_handler(ApiError)
async def _api_error(_: Request, exc: ApiError):
    return JSONResponse({"detail": exc.message, "code": exc.code}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    return JSONResponse({"detail": "Некорректные данные запроса", "code": "validation"}, status_code=422)


@app.exception_handler(Exception)
async def _unhandled(_: Request, exc: Exception):
    log.exception("Unhandled error: %s", exc)
    return JSONResponse({"detail": "Внутренняя ошибка приложения", "code": "internal"}, status_code=500)


@app.middleware("http")
async def _guard(request: Request, call_next):
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
    if host not in ("127.0.0.1", "localhost"):
        return PlainTextResponse("Forbidden", status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# =============================================================== вспомогательное
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,24}$")
PLANS = ("free", "plus", "pro")
PROFILE_KEYS = ("avatar", "frame", "prefix", "style", "banner", "badges", "color", "bg_draw",
                "pet_at_avatar", "pinned_project", "bio")
IMAGE_KEYS = ("avatar", "banner", "bg_draw")
SETTING_KEYS = ("personalization", "ai", "tokens_ui", "ui", "agent")
DEFAULT_SYSTEM = ("Ты — Shotex, дружелюбный и точный ИИ-ассистент. Отвечай на языке пользователя, "
                  "структурно и по делу. Если не уверен — так и скажи.")
WORKSPACE_HINT = (
    "\n\nТы работаешь в рабочем пространстве пользователя. Когда нужно создать или изменить файл, "
    "выдай его ПОЛНОЕ содержимое в блоке кода с заголовком вида ```file:относительный/путь.ext "
    "(например ```file:src/main.py). Каждый файл — отдельный блок. Не используй абсолютные пути."
)
FILE_BLOCK_RE = re.compile(r"```file:([^\n`]+)\n(.*?)```", re.DOTALL)

_login_fails: dict[str, deque] = defaultdict(lambda: deque(maxlen=20))
_req_times: dict[int, deque] = defaultdict(lambda: deque(maxlen=500))
_rate_lock = threading.Lock()


def norm_username(raw: str) -> str:
    u = (raw or "").strip().lstrip("@")
    if not USERNAME_RE.match(u):
        raise ApiError(400, "Юзернейм: 3–24 символа, латиница, цифры и _")
    return u


def day_start(ts: float | None = None) -> float:
    d = datetime.fromtimestamp(ts if ts is not None else time.time())
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def parse_json(raw: Any, default: Any) -> Any:
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
        return v if v is not None else default
    except (TypeError, ValueError):
        return default


def public_user(u: dict, brief: bool = False) -> dict:
    prof = parse_json(u.get("profile"), {})
    clan = db.one("SELECT id, name, tag FROM clans WHERE id = ?", (u["clan_id"],)) if u.get("clan_id") else None
    base = {"id": u["id"], "name": u["name"], "username": u["username"], "created_at": u["created_at"],
            "plan": u.get("plan", "free"), "parent_id": u.get("parent_id"), "clan": clan}
    if brief:
        avatar = prof.get("avatar") or ""
        base["profile"] = {
            "avatar": avatar if len(avatar) < 150_000 else "",
            "frame": prof.get("frame"), "prefix": prof.get("prefix"),
            "style": prof.get("style"), "color": prof.get("color"),
        }
    else:
        base["profile"] = prof
    return base


def current_user(authorization: str = Header(default="")) -> dict:
    token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    user = db.user_by_token(token)
    if not user:
        raise ApiError(401, "Требуется вход", "auth")
    return user


def get_token(authorization: str = Header(default="")) -> str:
    return authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""


def own_chat(user: dict, chat_id: int) -> dict:
    chat = db.one("SELECT * FROM chats WHERE id = ? AND user_id = ?", (chat_id, user["id"]))
    if not chat:
        raise ApiError(404, "Чат не найден")
    return chat


def root_id(u: dict) -> int:
    return u.get("parent_id") or u["id"]


def seed_user(user_id: int) -> None:
    db.execute(
        "INSERT INTO connections(user_id, name, kind, config, is_active, created_at) VALUES (?,?,?,?,1,?)",
        (user_id, "Демо (без модели)", "demo", "{}", db.now()),
    )


# =============================================================== модели запросов
class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    username: str
    password: str = Field(min_length=6, max_length=200)


class LoginIn(BaseModel):
    username: str
    password: str


class SwitchIn(BaseModel):
    user_id: int


class MeIn(BaseModel):
    name: Optional[str] = None
    profile: Optional[dict] = None


class PlanIn(BaseModel):
    plan: str


class ChatCreate(BaseModel):
    title: Optional[str] = None
    folder_id: Optional[int] = None


class ChatPatch(BaseModel):
    title: Optional[str] = None
    color: Optional[str] = None
    pinned: Optional[bool] = None
    folder_id: Optional[int] = None


class FolderIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    color: Optional[str] = None


class AttachIn(BaseModel):
    name: str
    type: str = ""
    size: int = 0
    data: str = ""
    text: Optional[str] = None
    thumb: Optional[str] = None


class SendIn(BaseModel):
    chat_id: Optional[int] = None
    text: str = ""
    attachments: list[AttachIn] = []
    workspace: bool = False
    agent: bool = False


class ResumeIn(BaseModel):
    chat_id: int
    decisions: dict = {}


class StopIn(BaseModel):
    chat_id: int


class FileIn(BaseModel):
    path: str
    content: str = ""


class FolderPathIn(BaseModel):
    path: str


class ConnIn(BaseModel):
    id: Optional[int] = None
    name: str = "Подключение"
    kind: str
    config: dict = {}


class SettingsIn(BaseModel):
    values: dict


class DmIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class FriendIn(BaseModel):
    username: str


class ClanIn(BaseModel):
    name: str = Field(min_length=2, max_length=30)
    tag: str = Field(default="", max_length=5)


# =============================================================== служебные
@app.get("/api/ping")
def ping():
    return {"ok": True, "app": "shotex", "version": __version__}


@app.get("/api/state")
def state():
    return {"has_users": db.scalar("SELECT COUNT(*) FROM users") > 0, "version": __version__,
            "github": config.GITHUB_URL}


# =============================================================== аккаунты
@app.post("/api/register")
def register(body: RegisterIn):
    username = norm_username(body.username)
    if db.one("SELECT id FROM users WHERE username = ?", (username,)):
        raise ApiError(409, "Такой юзернейм уже занят")
    h, s = db.hash_password(body.password)
    uid = db.execute(
        "INSERT INTO users(name, username, pw_hash, pw_salt, created_at) VALUES (?,?,?,?,?)",
        (body.name.strip()[:60], username, h, s, db.now()),
    )
    seed_user(uid)
    token = db.create_session(uid)
    return {"token": token, "user": public_user(db.one("SELECT * FROM users WHERE id = ?", (uid,)))}


@app.post("/api/login")
def login(body: LoginIn):
    username = (body.username or "").strip().lstrip("@")
    key = username.lower()
    with _rate_lock:
        fails = _login_fails[key]
        recent = [t for t in fails if time.time() - t < 60]
        if len(recent) >= 8:
            raise ApiError(429, "Слишком много попыток. Подождите минуту.")
    user = db.one("SELECT * FROM users WHERE username = ?", (username,))
    if not user or not db.verify_password(body.password, user["pw_hash"], user["pw_salt"]):
        with _rate_lock:
            _login_fails[key].append(time.time())
        raise ApiError(401, "Неверный юзернейм или пароль", "bad_credentials")
    return {"token": db.create_session(user["id"]), "user": public_user(user)}


@app.post("/api/logout")
def logout(token: str = Depends(get_token)):
    db.drop_session(token)
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return {"user": public_user(user)}


@app.put("/api/me")
def update_me(body: MeIn, user: dict = Depends(current_user)):
    name = user["name"]
    if body.name is not None:
        name = body.name.strip()[:60] or name
    prof = parse_json(user.get("profile"), {})
    for key, val in (body.profile or {}).items():
        if key not in PROFILE_KEYS:
            continue
        if key in IMAGE_KEYS:
            if val in ("", None):
                prof.pop(key, None)
                continue
            if not (isinstance(val, str) and val.startswith("data:image/")):
                raise ApiError(400, "Неверный формат изображения")
            if len(val) > config.MAX_PROFILE_IMAGE:
                raise ApiError(413, "Изображение слишком большое (максимум ~3 МБ)")
            prof[key] = val
        elif key == "badges":
            prof[key] = [str(b)[:32] for b in (val or [])][:6] if isinstance(val, list) else []
        elif key == "pet_at_avatar":
            prof[key] = bool(val)
        else:
            prof[key] = str(val or "")[:200]
    db.execute("UPDATE users SET name = ?, profile = ? WHERE id = ?",
               (name, json.dumps(prof, ensure_ascii=False), user["id"]))
    return {"user": public_user(db.one("SELECT * FROM users WHERE id = ?", (user["id"],)))}


@app.put("/api/me/plan")
def set_plan(body: PlanIn, user: dict = Depends(current_user)):
    if body.plan not in PLANS:
        raise ApiError(400, "Неизвестный план")
    db.execute("UPDATE users SET plan = ? WHERE id = ?", (body.plan, user["id"]))
    return {"plan": body.plan}


@app.get("/api/me/stats")
def my_stats(user: dict = Depends(current_user)):
    uid = user["id"]
    ws = ws_root(uid)
    files = sum(1 for p in ws.rglob("*") if p.is_file()) if ws.exists() else 0
    return {
        "chats": db.scalar("SELECT COUNT(*) FROM chats WHERE user_id = ?", (uid,)),
        "messages": db.scalar("SELECT COUNT(*) FROM messages m JOIN chats c ON c.id = m.chat_id "
                              "WHERE c.user_id = ? AND m.role = 'user'", (uid,)),
        "tokens": db.scalar("SELECT SUM(total) FROM tokens WHERE user_id = ?", (uid,)),
        "files": files,
        "friends": db.scalar("SELECT COUNT(*) FROM friends WHERE user_id = ?", (uid,)),
        "clan": bool(user.get("clan_id")),
        "accounts": db.scalar("SELECT COUNT(*) FROM users WHERE id = ? OR parent_id = ?", (root_id(user), root_id(user))),
    }


@app.get("/api/accounts/local")
def local_accounts():
    rows = db.query("SELECT * FROM users ORDER BY id")
    return {"accounts": [public_user(u, brief=True) for u in rows]}


@app.post("/api/accounts/sub")
def create_sub(body: RegisterIn, user: dict = Depends(current_user)):
    username = norm_username(body.username)
    if db.one("SELECT id FROM users WHERE username = ?", (username,)):
        raise ApiError(409, "Такой юзернейм уже занят")
    if db.scalar("SELECT COUNT(*) FROM users WHERE parent_id = ?", (root_id(user),)) >= 10:
        raise ApiError(400, "Максимум 10 подаккаунтов")
    h, s = db.hash_password(body.password)
    uid = db.execute(
        "INSERT INTO users(name, username, pw_hash, pw_salt, created_at, parent_id) VALUES (?,?,?,?,?,?)",
        (body.name.strip()[:60], username, h, s, db.now(), root_id(user)),
    )
    seed_user(uid)
    return {"user": public_user(db.one("SELECT * FROM users WHERE id = ?", (uid,)), brief=True)}


@app.post("/api/accounts/switch")
def switch_account(body: SwitchIn, user: dict = Depends(current_user)):
    target = db.one("SELECT * FROM users WHERE id = ?", (body.user_id,))
    if not target:
        raise ApiError(404, "Аккаунт не найден")
    if root_id(target) != root_id(user):
        raise ApiError(403, "Для входа в этот аккаунт нужен пароль", "need_password")
    return {"token": db.create_session(target["id"]), "user": public_user(target)}


@app.get("/api/users/search")
def search_users(q: str = Query(default="", max_length=40), user: dict = Depends(current_user)):
    q = q.strip().lstrip("@")
    if not q:
        return {"users": []}
    pat = f"%{like_escape(q)}%"
    rows = db.query(
        "SELECT * FROM users WHERE (username LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\') AND id != ? "
        "ORDER BY username LIMIT 20", (pat, pat, user["id"]))
    return {"users": [public_user(u, brief=True) for u in rows]}


@app.get("/api/users/{username}")
def get_profile(username: str, user: dict = Depends(current_user)):
    u = db.one("SELECT * FROM users WHERE username = ?", (username.lstrip("@"),))
    if not u:
        raise ApiError(404, "Пользователь не найден")
    return {"user": public_user(u)}


# ---------------------------------------------------------------- друзья и сообщения
@app.get("/api/friends")
def list_friends(user: dict = Depends(current_user)):
    rows = db.query("SELECT u.* FROM friends f JOIN users u ON u.id = f.friend_id WHERE f.user_id = ? "
                    "ORDER BY u.username", (user["id"],))
    out = []
    for u in rows:
        last = db.one("SELECT text, created_at FROM dms WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?) "
                      "ORDER BY id DESC LIMIT 1", (user["id"], u["id"], u["id"], user["id"]))
        item = public_user(u, brief=True)
        item["last"] = last
        out.append(item)
    return {"friends": out}


@app.post("/api/friends")
def add_friend(body: FriendIn, user: dict = Depends(current_user)):
    other = db.one("SELECT * FROM users WHERE username = ?", (body.username.strip().lstrip("@"),))
    if not other:
        raise ApiError(404, "Пользователь не найден")
    if other["id"] == user["id"]:
        raise ApiError(400, "Нельзя добавить самого себя")
    t = db.now()
    db.execute_many([
        ("INSERT OR IGNORE INTO friends(user_id, friend_id, created_at) VALUES (?,?,?)", (user["id"], other["id"], t)),
        ("INSERT OR IGNORE INTO friends(user_id, friend_id, created_at) VALUES (?,?,?)", (other["id"], user["id"], t)),
    ])
    return {"ok": True}


@app.delete("/api/friends/{username}")
def remove_friend(username: str, user: dict = Depends(current_user)):
    other = db.one("SELECT id FROM users WHERE username = ?", (username.lstrip("@"),))
    if other:
        db.execute_many([
            ("DELETE FROM friends WHERE user_id = ? AND friend_id = ?", (user["id"], other["id"])),
            ("DELETE FROM friends WHERE user_id = ? AND friend_id = ?", (other["id"], user["id"])),
        ])
    return {"ok": True}


@app.get("/api/dm/{username}")
def get_dm(username: str, user: dict = Depends(current_user)):
    other = db.one("SELECT * FROM users WHERE username = ?", (username.lstrip("@"),))
    if not other:
        raise ApiError(404, "Пользователь не найден")
    rows = db.query("SELECT id, from_id, to_id, text, created_at FROM dms "
                    "WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?) ORDER BY id DESC LIMIT 200",
                    (user["id"], other["id"], other["id"], user["id"]))
    rows.reverse()
    return {"messages": rows, "user": public_user(other, brief=True)}


@app.post("/api/dm/{username}")
def send_dm(username: str, body: DmIn, user: dict = Depends(current_user)):
    other = db.one("SELECT * FROM users WHERE username = ?", (username.lstrip("@"),))
    if not other:
        raise ApiError(404, "Пользователь не найден")
    mid = db.execute("INSERT INTO dms(from_id, to_id, text, created_at) VALUES (?,?,?,?)",
                     (user["id"], other["id"], body.text.strip(), db.now()))
    return {"message": db.one("SELECT id, from_id, to_id, text, created_at FROM dms WHERE id = ?", (mid,))}


# ---------------------------------------------------------------- кланы (локально)
@app.get("/api/clans")
def list_clans(user: dict = Depends(current_user)):
    rows = db.query("SELECT c.id, c.name, c.tag, c.owner_id, (SELECT COUNT(*) FROM users u WHERE u.clan_id = c.id) "
                    "AS members FROM clans c ORDER BY members DESC, c.name LIMIT 100")
    return {"clans": rows, "mine": user.get("clan_id")}


@app.post("/api/clans")
def create_clan(body: ClanIn, user: dict = Depends(current_user)):
    if db.one("SELECT id FROM clans WHERE name = ?", (body.name.strip(),)):
        raise ApiError(409, "Клан с таким названием уже есть")
    cid = db.execute("INSERT INTO clans(name, tag, owner_id, created_at) VALUES (?,?,?,?)",
                     (body.name.strip(), body.tag.strip().upper(), user["id"], db.now()))
    db.execute("UPDATE users SET clan_id = ? WHERE id = ?", (cid, user["id"]))
    return {"id": cid}


@app.post("/api/clans/{clan_id}/join")
def join_clan(clan_id: int, user: dict = Depends(current_user)):
    if not db.one("SELECT id FROM clans WHERE id = ?", (clan_id,)):
        raise ApiError(404, "Клан не найден")
    db.execute("UPDATE users SET clan_id = ? WHERE id = ?", (clan_id, user["id"]))
    return {"ok": True}


@app.post("/api/clans/leave")
def leave_clan(user: dict = Depends(current_user)):
    cid = user.get("clan_id")
    db.execute("UPDATE users SET clan_id = NULL WHERE id = ?", (user["id"],))
    if cid and db.scalar("SELECT COUNT(*) FROM users WHERE clan_id = ?", (cid,)) == 0:
        db.execute("DELETE FROM clans WHERE id = ?", (cid,))
    return {"ok": True}


# =============================================================== настройки
@app.get("/api/settings")
def get_settings(user: dict = Depends(current_user)):
    return {"settings": db.get_settings(user["id"])}


@app.put("/api/settings")
def put_settings(body: SettingsIn, user: dict = Depends(current_user)):
    for key, val in body.values.items():
        if key not in SETTING_KEYS:
            continue
        if len(json.dumps(val)) > 9_000_000:
            raise ApiError(413, "Настройки слишком большие")
        db.set_setting(user["id"], key, val)
    return {"ok": True}


# =============================================================== папки и чаты
@app.get("/api/folders")
def list_folders(user: dict = Depends(current_user)):
    return {"folders": db.query("SELECT * FROM folders WHERE user_id = ? ORDER BY name", (user["id"],))}


@app.post("/api/folders")
def create_folder(body: FolderIn, user: dict = Depends(current_user)):
    fid = db.execute("INSERT INTO folders(user_id, name, color, created_at) VALUES (?,?,?,?)",
                     (user["id"], body.name.strip(), body.color or "", db.now()))
    return {"folder": db.one("SELECT * FROM folders WHERE id = ?", (fid,))}


@app.patch("/api/folders/{fid}")
def patch_folder(fid: int, body: FolderIn, user: dict = Depends(current_user)):
    db.execute("UPDATE folders SET name = ?, color = COALESCE(?, color) WHERE id = ? AND user_id = ?",
               (body.name.strip(), body.color, fid, user["id"]))
    return {"folder": db.one("SELECT * FROM folders WHERE id = ?", (fid,))}


@app.delete("/api/folders/{fid}")
def delete_folder(fid: int, user: dict = Depends(current_user)):
    db.execute_many([
        ("UPDATE chats SET folder_id = NULL WHERE folder_id = ? AND user_id = ?", (fid, user["id"])),
        ("DELETE FROM folders WHERE id = ? AND user_id = ?", (fid, user["id"])),
    ])
    return {"ok": True}


@app.get("/api/chats")
def list_chats(q: str = Query(default="", max_length=100), user: dict = Depends(current_user)):
    sql = ("SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.chat_id = c.id) AS msg_count, "
           "(SELECT substr(content, 1, 120) FROM messages m WHERE m.chat_id = c.id ORDER BY id DESC LIMIT 1) AS last "
           "FROM chats c WHERE c.user_id = ?")
    args: list[Any] = [user["id"]]
    if q.strip():
        pat = f"%{like_escape(q.strip())}%"
        sql += (" AND (c.title LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM messages m "
                "WHERE m.chat_id = c.id AND m.content LIKE ? ESCAPE '\\'))")
        args += [pat, pat]
    sql += " ORDER BY c.pinned DESC, c.updated_at DESC LIMIT 500"
    return {"chats": db.query(sql, args)}


@app.post("/api/chats")
def create_chat(body: ChatCreate, user: dict = Depends(current_user)):
    t = db.now()
    cid = db.execute(
        "INSERT INTO chats(user_id, title, folder_id, created_at, updated_at) VALUES (?,?,?,?,?)",
        (user["id"], (body.title or "Новый чат").strip()[:80], body.folder_id or None, t, t))
    return {"chat": db.one("SELECT * FROM chats WHERE id = ?", (cid,))}


@app.patch("/api/chats/{chat_id}")
def patch_chat(chat_id: int, body: ChatPatch, user: dict = Depends(current_user)):
    own_chat(user, chat_id)
    data = body.model_dump(exclude_unset=True)
    sets, args = [], []
    if "title" in data and data["title"] is not None:
        sets.append("title = ?"); args.append(data["title"].strip()[:80] or "Новый чат")
    if "color" in data:
        sets.append("color = ?"); args.append((data["color"] or "")[:20])
    if "pinned" in data:
        sets.append("pinned = ?"); args.append(1 if data["pinned"] else 0)
    if "folder_id" in data:
        sets.append("folder_id = ?"); args.append(data["folder_id"] or None)
    if sets:
        db.execute(f"UPDATE chats SET {', '.join(sets)} WHERE id = ?", args + [chat_id])
    return {"chat": db.one("SELECT * FROM chats WHERE id = ?", (chat_id,))}


@app.delete("/api/chats/{chat_id}")
def delete_chat(chat_id: int, user: dict = Depends(current_user)):
    own_chat(user, chat_id)
    db.execute_many([("DELETE FROM messages WHERE chat_id = ?", (chat_id,)),
                     ("DELETE FROM chats WHERE id = ?", (chat_id,))])
    return {"ok": True}


def _msg_out(row: dict) -> dict:
    atts = parse_json(row.get("attachments"), [])
    clean = [{k: v for k, v in a.items() if k != "text"} | {"has_text": bool(a.get("text"))} for a in atts]
    return {"id": row["id"], "chat_id": row["chat_id"], "role": row["role"], "content": row["content"],
            "attachments": clean, "tokens": row["tokens"], "created_at": row["created_at"]}


@app.get("/api/chats/{chat_id}/messages")
def chat_messages(chat_id: int, user: dict = Depends(current_user)):
    own_chat(user, chat_id)
    rows = db.query("SELECT * FROM messages WHERE chat_id = ? ORDER BY id", (chat_id,))
    return {"messages": [_msg_out(r) for r in rows]}


@app.delete("/api/chats/{chat_id}/messages")
def clear_chat(chat_id: int, user: dict = Depends(current_user)):
    own_chat(user, chat_id)
    db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
    return {"ok": True}


# =============================================================== вложения
def _docx_text(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    xml = xml.replace("</w:p>", "\n").replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
    return html_lib.unescape(re.sub(r"<[^>]+>", "", xml))


def _pdf_text(raw: bytes) -> str:
    if PdfReader is None:
        return ""
    reader = PdfReader(io.BytesIO(raw))
    parts, total = [], 0
    for page in reader.pages:
        t = page.extract_text() or ""
        parts.append(t)
        total += len(t)
        if total > config.MAX_ATTACH_TEXT:
            break
    return "\n".join(parts)


def _decode_b64(data: str) -> bytes:
    import base64
    if data.startswith("data:") and "," in data:
        data = data.split(",", 1)[1]
    try:
        return base64.b64decode(data, validate=False)
    except Exception:
        raise ApiError(400, "Не удалось прочитать вложение")


def process_attachment(a: AttachIn) -> tuple[dict, dict | None]:
    """Возвращает (meta для БД, картинка для модели | None)."""
    name = (a.name or "file")[:120]
    mime = (a.type or "").lower()
    meta: dict[str, Any] = {"name": name, "type": mime, "size": a.size}
    if a.thumb and len(a.thumb) <= config.MAX_THUMB and a.thumb.startswith("data:image/"):
        meta["thumb"] = a.thumb
    if mime.startswith("image/"):
        if len(a.data) * 3 // 4 > config.MAX_ATTACH_BYTES:
            raise ApiError(413, f"Файл «{name}» слишком большой")
        b64 = a.data.split(",", 1)[1] if a.data.startswith("data:") and "," in a.data else a.data
        return meta, {"mime": mime, "b64": b64}
    text = a.text
    if text is None and a.data:
        if len(a.data) * 3 // 4 > config.MAX_ATTACH_BYTES:
            raise ApiError(413, f"Файл «{name}» слишком большой")
        raw = _decode_b64(a.data)
        low = name.lower()
        try:
            if low.endswith(".docx"):
                text = _docx_text(raw)
            elif low.endswith(".pdf"):
                text = _pdf_text(raw)
            elif b"\x00" not in raw[:4096]:
                text = raw.decode("utf-8", "replace")
        except Exception:
            text = None
    if text:
        meta["text"] = text[:config.MAX_ATTACH_TEXT]
    else:
        meta["note"] = "содержимое не извлечено"
    return meta, None


# =============================================================== рабочее пространство
def ws_root(user_id: int) -> Path:
    p = config.WORKSPACE_DIR / str(user_id)
    p.mkdir(parents=True, exist_ok=True)
    return p


_BAD_PATH = re.compile(r'[<>:"|?*\x00-\x1f]')


def safe_path(root: Path, rel: str) -> Path:
    rel = (rel or "").replace("\\", "/").strip().strip("/")
    parts = rel.split("/") if rel else []
    if not parts or len(rel) > 200 or len(parts) > 8 or any(p in ("", ".", "..") for p in parts) or _BAD_PATH.search(rel):
        raise ApiError(400, "Некорректный путь к файлу")
    p = (root / rel).resolve()
    r = root.resolve()
    if r not in p.parents:
        raise ApiError(400, "Некорректный путь к файлу")
    return p


def ws_write(user_id: int, rel: str, content: str, overwrite: bool = True) -> Path:
    root = ws_root(user_id)
    p = safe_path(root, rel)
    if p.exists() and (p.is_dir() or not overwrite):
        raise ApiError(409, "Файл с таким именем уже существует")
    if len(content.encode("utf-8")) > config.MAX_FILE_BYTES:
        raise ApiError(413, "Файл слишком большой (максимум 2 МБ)")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="")
    return p


@app.get("/api/workspace/info")
def ws_info(user: dict = Depends(current_user)):
    return {"root": str(ws_root(user["id"]))}


@app.get("/api/workspace/files")
def ws_list(user: dict = Depends(current_user)):
    root = ws_root(user["id"])
    items = []
    for p in sorted(root.rglob("*"), key=lambda x: (not x.is_dir(), str(x).lower())):
        if len(items) >= 2000:
            break
        rel = p.relative_to(root).as_posix()
        st = p.stat()
        items.append({"path": rel, "name": p.name, "is_dir": p.is_dir(),
                      "size": 0 if p.is_dir() else st.st_size, "mtime": st.st_mtime})
    return {"files": items, "root": str(root)}


@app.get("/api/workspace/file")
def ws_read(path: str, user: dict = Depends(current_user)):
    p = safe_path(ws_root(user["id"]), path)
    if not p.is_file():
        raise ApiError(404, "Файл не найден")
    if p.stat().st_size > config.MAX_FILE_BYTES:
        raise ApiError(413, "Файл слишком большой для редактора")
    raw = p.read_bytes()
    if b"\x00" in raw[:4096]:
        raise ApiError(415, "Бинарный файл нельзя открыть в редакторе")
    return {"path": path, "content": raw.decode("utf-8", "replace"), "abs": str(p)}


@app.post("/api/workspace/file")
def ws_create(body: FileIn, user: dict = Depends(current_user)):
    p = ws_write(user["id"], body.path, body.content, overwrite=False)
    return {"path": body.path, "abs": str(p)}


@app.put("/api/workspace/file")
def ws_save(body: FileIn, user: dict = Depends(current_user)):
    p = ws_write(user["id"], body.path, body.content, overwrite=True)
    return {"path": body.path, "abs": str(p)}


@app.post("/api/workspace/folder")
def ws_mkdir(body: FolderPathIn, user: dict = Depends(current_user)):
    p = safe_path(ws_root(user["id"]), body.path)
    p.mkdir(parents=True, exist_ok=True)
    return {"path": body.path}


@app.delete("/api/workspace/file")
def ws_delete(path: str, user: dict = Depends(current_user)):
    p = safe_path(ws_root(user["id"]), path)
    if not p.exists():
        raise ApiError(404, "Файл не найден")
    shutil.rmtree(p) if p.is_dir() else p.unlink()
    return {"ok": True}


# =============================================================== подключения
SECRET_KEYS = ("api_key", "headers", "env")
CONFIG_KEYS = {
    "openai": ("base_url", "api_key", "model"),
    "ollama": ("base_url", "model"),
    "custom": ("url", "headers", "body_template", "response_path", "model", "method"),
    "mcp": ("transport", "url", "headers", "command", "args", "env", "note"),
    "demo": (),
}


def clean_config(kind: str, cfg: dict) -> dict:
    out = {}
    for k in CONFIG_KEYS.get(kind, ()):
        v = cfg.get(k)
        if isinstance(v, dict):
            v = json.dumps(v, ensure_ascii=False)
        if v is not None:
            out[k] = str(v).strip()[:6000]
    out["__clear"] = [k for k in (cfg.get("__clear") or []) if k in SECRET_KEYS]
    return out


def merge_config(old: dict, new: dict) -> dict:
    cleared = new.pop("__clear", [])
    merged = dict(new)
    for k in SECRET_KEYS:
        if k in cleared:
            merged.pop(k, None)
        elif not merged.get(k) and old.get(k):
            merged[k] = old[k]
    return merged


def conn_out(row: dict) -> dict:
    cfg = parse_json(row["config"], {})
    safe = {k: v for k, v in cfg.items() if k not in SECRET_KEYS}
    for k in SECRET_KEYS:
        if cfg.get(k):
            safe[k + "_set"] = True
            if k == "api_key":
                safe["api_key_hint"] = "…" + cfg[k][-4:] if len(cfg[k]) > 8 else "••••"
    return {"id": row["id"], "name": row["name"], "kind": row["kind"], "config": safe,
            "is_active": bool(row["is_active"]), "created_at": row["created_at"]}


def own_conn(user: dict, cid: int) -> dict:
    row = db.one("SELECT * FROM connections WHERE id = ? AND user_id = ?", (cid, user["id"]))
    if not row:
        raise ApiError(404, "Подключение не найдено")
    return row


@app.get("/api/connections")
def list_connections(user: dict = Depends(current_user)):
    rows = db.query("SELECT * FROM connections WHERE user_id = ? ORDER BY id", (user["id"],))
    return {"connections": [conn_out(r) for r in rows]}


@app.post("/api/connections")
def save_connection(body: ConnIn, user: dict = Depends(current_user)):
    if body.kind not in CONFIG_KEYS:
        raise ApiError(400, "Неизвестный тип подключения")
    name = (body.name or "Подключение").strip()[:60]
    new_cfg = clean_config(body.kind, body.config)
    if body.id:
        row = own_conn(user, body.id)
        cfg = merge_config(parse_json(row["config"], {}), new_cfg)
        db.execute("UPDATE connections SET name = ?, kind = ?, config = ? WHERE id = ?",
                   (name, body.kind, json.dumps(cfg, ensure_ascii=False), body.id))
        cid = body.id
    else:
        if db.scalar("SELECT COUNT(*) FROM connections WHERE user_id = ?", (user["id"],)) >= 30:
            raise ApiError(400, "Слишком много подключений (максимум 30)")
        cfg = merge_config({}, new_cfg)
        cid = db.execute("INSERT INTO connections(user_id, name, kind, config, is_active, created_at) VALUES (?,?,?,?,0,?)",
                         (user["id"], name, body.kind, json.dumps(cfg, ensure_ascii=False), db.now()))
    return {"connection": conn_out(db.one("SELECT * FROM connections WHERE id = ?", (cid,)))}


@app.post("/api/connections/{cid}/activate")
def activate_connection(cid: int, user: dict = Depends(current_user)):
    own_conn(user, cid)
    db.execute_many([("UPDATE connections SET is_active = 0 WHERE user_id = ?", (user["id"],)),
                     ("UPDATE connections SET is_active = 1 WHERE id = ?", (cid,))])
    return {"ok": True}


@app.delete("/api/connections/{cid}")
def delete_connection(cid: int, user: dict = Depends(current_user)):
    row = own_conn(user, cid)
    db.execute("DELETE FROM connections WHERE id = ?", (cid,))
    if row["is_active"]:
        fallback = db.one("SELECT id FROM connections WHERE user_id = ? ORDER BY id LIMIT 1", (user["id"],))
        if fallback:
            db.execute("UPDATE connections SET is_active = 1 WHERE id = ?", (fallback["id"],))
    return {"ok": True}


def _resolve(user: dict, body: ConnIn) -> tuple[str, dict]:
    if body.kind not in CONFIG_KEYS:
        raise ApiError(400, "Неизвестный тип подключения")
    cfg = clean_config(body.kind, body.config)
    old = parse_json(own_conn(user, body.id)["config"], {}) if body.id else {}
    return body.kind, merge_config(old, cfg)


@app.post("/api/connections/test")
def test_connection(body: ConnIn, user: dict = Depends(current_user)):
    kind, cfg = _resolve(user, body)
    return ai.test_connection(kind, cfg)


@app.post("/api/connections/models")
def connection_models(body: ConnIn, user: dict = Depends(current_user)):
    kind, cfg = _resolve(user, body)
    try:
        return {"models": ai.list_models(kind, cfg)}
    except ai.AIError as e:
        raise ApiError(502, e.message, "ai_error")


# =============================================================== отправка сообщений
def _check_limits(user: dict, ai_cfg: dict) -> None:
    rpm = int(ai_cfg.get("limit_rpm") or 0)
    if rpm > 0:
        with _rate_lock:
            times = _req_times[user["id"]]
            recent = [t for t in times if time.time() - t < 60]
            if len(recent) >= rpm:
                raise ApiError(429, f"Лимит запросов: {rpm} в минуту. Подождите немного.", "limit")
            times.append(time.time())
    daily = int(ai_cfg.get("limit_daily_tokens") or 0)
    if daily > 0:
        used = db.scalar("SELECT SUM(total) FROM tokens WHERE user_id = ? AND created_at >= ?",
                         (user["id"], day_start()))
        if used >= daily:
            raise ApiError(429, f"Дневной лимит токенов исчерпан ({used:,} из {daily:,}).".replace(",", " "), "limit")


def _build_messages(chat_id: int, system: str, history_n: int, images: list[dict]) -> list[dict]:
    rows = db.query("SELECT role, content, attachments FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                    (chat_id, max(1, history_n)))
    rows.reverse()
    msgs: list[dict] = []
    for r in rows:
        content = r["content"]
        for a in parse_json(r["attachments"], []):
            if a.get("text"):
                content += f"\n\n[Файл: {a['name']}]\n{a['text']}"
            elif (a.get("type") or "").startswith("image/"):
                content += f"\n[изображение: {a['name']}]"
        msgs.append({"role": "user" if r["role"] == "tool" else r["role"], "content": content})
    total = 0
    kept: list[dict] = []
    for m in reversed(msgs):
        total += len(m["content"])
        if total > config.HISTORY_CHAR_CAP and kept:
            break
        kept.append(m)
    kept.reverse()
    if images and kept and kept[-1]["role"] == "user":
        kept[-1]["images"] = images
    return [{"role": "system", "content": system}] + kept


def _agent_cfg(settings: dict) -> dict:
    d: dict = {"enabled": False, "mode": "ask", "allow_pc": False, "workspace_auto": True, "max_steps": 12, "timeout": 60}
    d.update({k: v for k, v in (settings.get("agent") or {}).items() if k in d})
    for k, lo, hi in (("max_steps", 1, 40), ("timeout", 5, 600)):
        try:
            d[k] = min(hi, max(lo, int(d[k])))
        except (TypeError, ValueError):
            d[k] = {"max_steps": 12, "timeout": 60}[k]
    return d


def _active_conn(user: dict) -> dict:
    conn = db.one("SELECT * FROM connections WHERE user_id = ? AND is_active = 1 LIMIT 1", (user["id"],))
    if not conn:
        raise ApiError(400, "Нет активного подключения. Откройте «Подключение» и выберите профиль.", "no_connection")
    return conn


def _model_turn(user: dict, chat: dict, conn: dict, settings: dict, images: list, write_files: bool, agent_on: bool) -> tuple[dict, dict, list]:
    """Один запрос к модели: сохраняет ответ, учитывает токены, создаёт файлы из блоков ```file:."""
    ai_cfg, ag = settings.get("ai") or {}, _agent_cfg(settings)
    system = (ai_cfg.get("system_prompt") or DEFAULT_SYSTEM).strip()
    if write_files:
        system += WORKSPACE_HINT
    if agent_on:
        system += agent.instructions(bool(ag["allow_pc"]), str(ws_root(user["id"])))
    history = max(int(ai_cfg.get("history") or 20), 40 if agent_on else 1)
    messages = _build_messages(chat["id"], system, history, images)
    t = ai_cfg.get("temperature")
    opts = {"temperature": float(t) if t not in (None, "") else None, "max_tokens": int(ai_cfg.get("max_tokens") or 0), "workspace": write_files}
    try:
        result = ai.chat(conn["kind"], parse_json(conn["config"], {}), messages, opts)
    except ai.AIError as e:
        raise ApiError(400 if e.status == 400 else 502, e.message, "ai_error")
    reply, usage, created = result["text"], result["usage"], []
    if write_files:
        for rel, content in FILE_BLOCK_RE.findall(reply):
            try:
                ws_write(user["id"], rel.strip(), content)
                created.append({"name": rel.strip(), "type": "workspace-file", "size": len(content.encode("utf-8"))})
            except ApiError:
                continue
    mid = db.execute("INSERT INTO messages(chat_id, role, content, attachments, tokens, created_at) VALUES (?,?,?,?,?,?)",
                     (chat["id"], "assistant", reply, json.dumps(created, ensure_ascii=False), usage["total"], db.now()))
    db.execute("INSERT INTO tokens(user_id, chat_id, conn_name, model, prompt, completion, total, estimated, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
               (user["id"], chat["id"], conn["name"], result.get("model", ""), usage["prompt"], usage["completion"], usage["total"], 1 if usage["estimated"] else 0, db.now()))
    db.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (db.now(), chat["id"]))
    return _msg_out(db.one("SELECT * FROM messages WHERE id = ?", (mid,))), usage, [c["name"] for c in created]


# ---------------------------------------------------------------- агент
_pending: dict[int, dict] = {}   # chat_id -> ожидающие подтверждения вызовы
_stop: set[int] = set()


def _note(chat_id: int, text: str, out: dict) -> None:
    mid = db.execute("INSERT INTO messages(chat_id, role, content, created_at) VALUES (?,?,?,?)", (chat_id, "tool", text, db.now()))
    out["messages"].append(_msg_out(db.one("SELECT * FROM messages WHERE id = ?", (mid,))))


def _exec_calls(user: dict, chat_id: int, calls: list, decisions: dict, ag: dict, out: dict) -> None:
    ws, parts = ws_root(user["id"]), []
    for c in calls:
        if c["approval"] and not decisions.get(c["id"]):
            res = "ОТКЛОНЕНО пользователем — действие не выполнялось."
        else:
            res = agent.run_tool(c["tool"], c["args"], ws, ag)
        parts.append(f"### {c['tool']} {agent.brief(c['args'], 160)}\n{res}")
    _note(chat_id, "[Результаты инструментов]\n" + "\n\n".join(parts), out)


def _agent_loop(user: dict, chat: dict, conn: dict, settings: dict, state: dict, images: list, out: dict) -> list | None:
    """Цикл «модель → инструменты → модель». Возвращает список вызовов, ждущих подтверждения, либо None."""
    ag, cid = _agent_cfg(settings), chat["id"]
    while True:
        if cid in _stop:
            _stop.discard(cid)
            _note(cid, "[Агент остановлен пользователем]", out)
            return None
        if state["steps"] >= ag["max_steps"]:
            _note(cid, f"[Достигнут лимит шагов агента: {ag['max_steps']}. Напишите «продолжай», чтобы продолжить]", out)
            return None
        msg, usage, files = _model_turn(user, chat, conn, settings, images, True, True)
        images = []
        out["messages"].append(msg)
        out["files"] += files
        for k in ("prompt", "completion", "total"):
            out["usage"][k] += usage[k]
        out["usage"]["estimated"] = out["usage"]["estimated"] or usage["estimated"]
        calls = agent.parse_calls(msg["content"])
        if not calls:
            return None
        state["steps"] += 1
        for c in calls:
            c["approval"] = agent.needs_approval(c, ag)
        if any(c["approval"] for c in calls):
            _pending[cid] = {"user_id": user["id"], "calls": calls, "state": state}
            return [{"id": c["id"], "tool": c["tool"], "args": c["args"], "summary": agent.summary(c), "approval": c["approval"],
                     "danger": agent.classify(c) == "danger"} for c in calls]
        _exec_calls(user, cid, calls, {}, ag, out)


def _response(chat_id: int, user_msg: dict | None, out: dict, pending: list | None) -> dict:
    last_ai = next((m for m in reversed(out["messages"]) if m["role"] == "assistant"), None)
    return {"chat": db.one("SELECT * FROM chats WHERE id = ?", (chat_id,)), "user_message": user_msg, "messages": out["messages"],
            "assistant_message": last_ai, "usage": out["usage"], "files": out["files"], "pending": pending}


def _new_out() -> dict:
    return {"messages": [], "files": [], "usage": {"prompt": 0, "completion": 0, "total": 0, "estimated": False}}


@app.post("/api/chat/send")
def chat_send(body: SendIn, user: dict = Depends(current_user)):
    text = (body.text or "").strip()
    if not text and not body.attachments:
        raise ApiError(400, "Пустое сообщение")
    if len(body.attachments) > 6:
        raise ApiError(400, "Не больше 6 вложений за раз")
    settings = db.get_settings(user["id"])
    ai_cfg, ag = settings.get("ai") or {}, _agent_cfg(settings)
    if body.agent and not ag["enabled"]:
        raise ApiError(400, "Режим агента выключен. Включите его в «Настройки → Агент и ПК».", "agent_off")
    conn = _active_conn(user)

    if body.chat_id:
        chat = own_chat(user, body.chat_id)
    else:
        t = db.now()
        cid = db.execute("INSERT INTO chats(user_id, title, created_at, updated_at) VALUES (?,?,?,?)", (user["id"], "Новый чат", t, t))
        chat = db.one("SELECT * FROM chats WHERE id = ?", (cid,))
    chat_id = chat["id"]
    metas, images = [], []
    for a in body.attachments:
        meta, img = process_attachment(a)
        metas.append(meta)
        if img:
            images.append(img)
    _check_limits(user, ai_cfg)
    _pending.pop(chat_id, None)
    _stop.discard(chat_id)

    umsg_id = db.execute("INSERT INTO messages(chat_id, role, content, attachments, created_at) VALUES (?,?,?,?,?)",
                         (chat_id, "user", text, json.dumps(metas, ensure_ascii=False), db.now()))
    if chat["title"] == "Новый чат":
        title = (text or (metas[0]["name"] if metas else "Новый чат")).replace("\n", " ")[:44]
        db.execute("UPDATE chats SET title = ? WHERE id = ?", (title, chat_id))
    db.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (db.now(), chat_id))
    user_msg = _msg_out(db.one("SELECT * FROM messages WHERE id = ?", (umsg_id,)))

    out, pending = _new_out(), None
    if body.agent:
        pending = _agent_loop(user, chat, conn, settings, {"steps": 0}, images, out)
    else:
        msg, usage, files = _model_turn(user, chat, conn, settings, images, body.workspace, False)
        out["messages"].append(msg)
        out["files"], out["usage"] = files, usage
    return _response(chat_id, user_msg, out, pending)


@app.post("/api/agent/resume")
def agent_resume(body: ResumeIn, user: dict = Depends(current_user)):
    chat = own_chat(user, body.chat_id)
    pend = _pending.pop(chat["id"], None)
    if not pend or pend["user_id"] != user["id"]:
        raise ApiError(410, "Нет ожидающих действий (возможно, приложение перезапускали). Повторите просьбу.", "no_pending")
    settings = db.get_settings(user["id"])
    ag = _agent_cfg(settings)
    if not ag["enabled"]:
        raise ApiError(400, "Режим агента выключен в настройках.", "agent_off")
    out = _new_out()
    _exec_calls(user, chat["id"], pend["calls"], {k: bool(v) for k, v in body.decisions.items()}, ag, out)
    pending = _agent_loop(user, chat, _active_conn(user), settings, pend["state"], [], out)
    return _response(chat["id"], None, out, pending)


@app.post("/api/agent/stop")
def agent_stop(body: StopIn, user: dict = Depends(current_user)):
    own_chat(user, body.chat_id)
    _pending.pop(body.chat_id, None)
    _stop.add(body.chat_id)
    return {"ok": True}


# =============================================================== токены
@app.get("/api/tokens/summary")
def tokens_summary(user: dict = Depends(current_user)):
    uid, t = user["id"], time.time()
    def total_since(ts: float) -> int:
        return db.scalar("SELECT SUM(total) FROM tokens WHERE user_id = ? AND created_at >= ?", (uid, ts))
    rows = db.query("SELECT total, created_at FROM tokens WHERE user_id = ? AND created_at >= ?",
                    (uid, day_start(t - 13 * 86400)))
    days: dict[str, int] = {}
    for i in range(13, -1, -1):
        days[datetime.fromtimestamp(t - i * 86400).strftime("%Y-%m-%d")] = 0
    for r in rows:
        key = datetime.fromtimestamp(r["created_at"]).strftime("%Y-%m-%d")
        if key in days:
            days[key] += r["total"]
    history = db.query(
        "SELECT k.id, k.conn_name, k.model, k.prompt, k.completion, k.total, k.estimated, k.created_at, "
        "c.title AS chat_title FROM tokens k LEFT JOIN chats c ON c.id = k.chat_id "
        "WHERE k.user_id = ? ORDER BY k.id DESC LIMIT 100", (uid,))
    return {
        "today": total_since(day_start()), "week": total_since(t - 7 * 86400),
        "month": total_since(t - 30 * 86400),
        "total": db.scalar("SELECT SUM(total) FROM tokens WHERE user_id = ?", (uid,)),
        "requests": db.scalar("SELECT COUNT(*) FROM tokens WHERE user_id = ?", (uid,)),
        "by_day": [{"date": k, "total": v} for k, v in days.items()],
        "history": history,
    }


@app.delete("/api/tokens/history")
def tokens_clear(user: dict = Depends(current_user)):
    db.execute("DELETE FROM tokens WHERE user_id = ?", (user["id"],))
    return {"ok": True}


# =============================================================== статика (после API!)
app.mount("/", StaticFiles(directory=str(config.WEB_DIR), html=True), name="web")
