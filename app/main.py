from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Generator

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DATA_DIR = Path(os.environ.get("SCHEDULER_DATA", "/data"))
DB_PATH = DATA_DIR / "scheduler.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"
# Bootstrap env only used when DB has no admin yet / force reinit helper.
BOOTSTRAP_ADMIN_USER = os.environ.get("SCHEDULER_ADMIN_USER", "admin")
BOOTSTRAP_ADMIN_PASS = os.environ.get("SCHEDULER_ADMIN_PASS", "")
SESSION_SECRET = os.environ.get("SCHEDULER_SESSION_SECRET", secrets.token_hex(32))
PBKDF2_ROUNDS = 120_000

app = FastAPI(title="Grok Scheduler", version="0.3.0")
_worker_stop = threading.Event()
_worker_thread: threading.Thread | None = None
_lock = threading.Lock()


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def db() -> Generator[sqlite3.Connection, None, None]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def hash_password(password: str, salt: str | None = None) -> str:
    salt_b = (salt or secrets.token_hex(16)).encode("utf-8")
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_b,
        PBKDF2_ROUNDS,
    )
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt_b.decode('utf-8')}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, rounds_s, salt, digest_hex = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        rounds = int(rounds_s)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            rounds,
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


def is_initialized() -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='system_initialized'"
        ).fetchone()
        if row and str(row["value"]).lower() in {"1", "true", "yes"}:
            return True
        admin = conn.execute("SELECT id FROM admins LIMIT 1").fetchone()
        return admin is not None


def get_admin_row() -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(
            "SELECT id, username, password_hash, created_at FROM admins ORDER BY id ASC LIMIT 1"
        ).fetchone()


def create_admin(username: str, password: str) -> None:
    username = username.strip()
    if len(username) < 2:
        raise ValueError("用户名至少 2 个字符")
    if len(password) < 6:
        raise ValueError("密码至少 6 个字符")
    now = utcnow()
    pw_hash = hash_password(password)
    with db() as conn:
        exists = conn.execute("SELECT id FROM admins LIMIT 1").fetchone()
        if exists:
            raise ValueError("系统已初始化")
        conn.execute(
            "INSERT INTO admins(username, password_hash, created_at) VALUES (?, ?, ?)",
            (username, pw_hash, now),
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('system_initialized', 'true') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES('admin_username', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (username,),
        )


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL,
                password TEXT DEFAULT '',
                sso TEXT NOT NULL,
                access_token TEXT DEFAULT '',
                refresh_token TEXT DEFAULT '',
                status TEXT DEFAULT 'ready',
                probe_status INTEGER DEFAULT 200,
                probe_detail TEXT DEFAULT '',
                tags TEXT DEFAULT '[]',
                source TEXT DEFAULT 'import',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                pushed_at TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                UNIQUE(email, sso)
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT DEFAULT 'info',
                message TEXT NOT NULL,
                code TEXT DEFAULT '',
                params TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        defaults = {
            "g2a_base_url": "",
            "g2a_admin_user": "admin",
            "g2a_admin_pass": "",
            "g2a_target": "build",
            "auto_refill_enabled": "false",
            "auto_refill_min": "5",
            "auto_refill_batch": "3",
            "auto_refill_interval_sec": "60",
            "proxy": "",
            "system_initialized": "false",
            "site_name": "Grok Scheduler",
        }
        for k, v in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (k, v),
            )
        # optional: force-disable auto push to grok2api (manual Push still works).
        # only when SCHEDULER_FORCE_DISABLE_AUTO_REFILL=true (default off so UI toggle sticks)
        if os.environ.get("SCHEDULER_FORCE_DISABLE_AUTO_REFILL", "").lower() in {
            "1",
            "true",
            "yes",
        }:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES('auto_refill_enabled', 'false') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
        # existing DBs that still have auto on: leave as-is unless env force above
        # Optional bootstrap only when explicitly forced (for automation).
        # Normal first-run uses the setup wizard (like New API).
        admin = conn.execute("SELECT id FROM admins LIMIT 1").fetchone()
        force_bootstrap = os.environ.get("SCHEDULER_FORCE_BOOTSTRAP", "").lower() in {
            "1",
            "true",
            "yes",
        }
        if admin is None and BOOTSTRAP_ADMIN_PASS and force_bootstrap:
            conn.execute(
                "INSERT INTO admins(username, password_hash, created_at) VALUES (?, ?, ?)",
                (BOOTSTRAP_ADMIN_USER or "admin", hash_password(BOOTSTRAP_ADMIN_PASS), utcnow()),
            )
            conn.execute(
                "INSERT INTO settings(key, value) VALUES('system_initialized', 'true') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
        # migrate events for i18n (code + params)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
        if "code" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN code TEXT DEFAULT ''")
        if "params" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN params TEXT DEFAULT '{}'")
        # migrate accounts: optional id_token for g2a CPA export
        acols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        if "id_token" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN id_token TEXT DEFAULT ''")


def get_settings() -> dict[str, str]:
    with db() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


def set_settings(values: dict[str, Any]) -> dict[str, str]:
    with db() as conn:
        for k, v in values.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, str(v)),
            )
    return get_settings()


def add_event(
    message: str = "",
    level: str = "info",
    *,
    code: str = "",
    params: dict[str, Any] | None = None,
) -> None:
    """Store structured event for frontend i18n.

    Prefer code + params; message is Chinese fallback for old clients / logs.
    """
    p = params or {}
    try:
        params_s = json.dumps(p, ensure_ascii=False)
    except Exception:
        params_s = "{}"
    with db() as conn:
        conn.execute(
            "INSERT INTO events(level, message, code, params, created_at) VALUES (?, ?, ?, ?, ?)",
            (level, (message or code or "")[:1000], code or "", params_s[:2000], utcnow()),
        )
        conn.execute(
            "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 500)"
        )


def create_session() -> str:
    token = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions(token, created_at) VALUES (?, ?)",
            (token, utcnow()),
        )
    return token


def valid_session(token: str | None) -> bool:
    if not token:
        return False
    with db() as conn:
        row = conn.execute(
            "SELECT token FROM sessions WHERE token=?", (token,)
        ).fetchone()
    return row is not None


def require_auth(authorization: str | None = Header(default=None)) -> None:
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not valid_session(token):
        raise HTTPException(status_code=401, detail="未登录")


class LoginBody(BaseModel):
    username: str
    password: str


class SetupBody(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    confirm_password: str = Field(min_length=6, max_length=128)
    site_name: str = "Grok Scheduler"
    g2a_base_url: str = ""
    g2a_admin_user: str = "admin"
    g2a_admin_pass: str = ""
    g2a_target: str = "build"
    auto_refill_enabled: bool = False
    auto_refill_min: int = 5
    auto_refill_batch: int = 3
    auto_refill_interval_sec: int = 60
    proxy: str = ""


class AccountIn(BaseModel):
    email: str = ""
    password: str = ""
    sso: str
    access_token: str = ""
    refresh_token: str = ""
    id_token: str = ""
    probe_status: int = 200
    probe_detail: str = "import"
    tags: list[str] = Field(default_factory=list)
    source: str = "import"


class ImportBody(BaseModel):
    text: str = ""
    accounts: list[AccountIn] = Field(default_factory=list)


class SettingsBody(BaseModel):
    g2a_base_url: str | None = None
    g2a_admin_user: str | None = None
    g2a_admin_pass: str | None = None
    g2a_target: str | None = None
    auto_refill_enabled: bool | None = None
    auto_refill_min: int | None = None
    auto_refill_batch: int | None = None
    auto_refill_interval_sec: int | None = None
    proxy: str | None = None
    site_name: str | None = None


class PushBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    limit: int = 0
    all_ready: bool = False


class ProbeBody(BaseModel):
    ids: list[int] = Field(default_factory=list)
    all_stock: bool = False
    limit: int = 0
    status: str = ""  # optional filter when all_stock


class IdsBody(BaseModel):
    ids: list[int] = Field(default_factory=list)


# Process-wide grok2api admin session (avoid login thrash / 429 rate limit).
# grok2api: access JWT + refresh session (cookie grok2api_admin_refresh).
_g2a_auth_lock = threading.Lock()
_g2a_auth: dict[str, Any] = {
    "key": "",  # base|user fingerprint
    "access": "",
    "access_exp": 0.0,
    "refresh": "",  # opaque refresh token (from cookie or body)
}


def _g2a_auth_key(base: str, user: str) -> str:
    return f"{base.rstrip('/')}|{(user or 'admin').strip()}"


def _parse_exp_ts(value: Any, fallback_sec: float = 14 * 60) -> float:
    """Parse accessTokenExpiresAt (RFC3339) or fall back to now+fallback_sec."""
    if isinstance(value, (int, float)) and value > 1e9:
        return float(value)
    if isinstance(value, str) and value.strip():
        s = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(s).timestamp()
        except Exception:
            pass
    return time.time() + fallback_sec


def _extract_refresh_token(response: httpx.Response, tokens: dict[str, Any]) -> str:
    for k in ("refreshToken", "refresh_token"):
        v = tokens.get(k)
        if v:
            return str(v)
    # HttpOnly cookie from Set-Cookie: grok2api_admin_refresh=...
    for name, value in response.cookies.items():
        if name == "grok2api_admin_refresh" and value:
            return str(value)
    # some proxies surface set-cookie header only
    sc = response.headers.get("set-cookie") or ""
    if "grok2api_admin_refresh=" in sc:
        part = sc.split("grok2api_admin_refresh=", 1)[1]
        return part.split(";", 1)[0].strip()
    return ""


class G2AClient:
    def __init__(self, settings: dict[str, str]):
        self.base = settings.get("g2a_base_url", "").rstrip("/")
        self.user = settings.get("g2a_admin_user", "admin")
        self.password = settings.get("g2a_admin_pass", "")
        self.proxy = settings.get("proxy") or None
        self._auth_key = _g2a_auth_key(self.base, self.user)

    def _client(self, timeout: float = 30.0) -> httpx.Client:
        kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        if self.proxy:
            kwargs["proxy"] = self.proxy
        return httpx.Client(**kwargs)

    def _apply_tokens(self, response: httpx.Response, tokens: dict[str, Any]) -> str:
        access = str(tokens.get("accessToken") or tokens.get("access_token") or "")
        if not access:
            raise RuntimeError("认证成功但未返回 accessToken")
        exp = _parse_exp_ts(tokens.get("accessTokenExpiresAt") or tokens.get("access_token_expires_at"))
        refresh = _extract_refresh_token(response, tokens)
        with _g2a_auth_lock:
            if _g2a_auth.get("key") != self._auth_key:
                # endpoint/user changed — reset
                _g2a_auth["refresh"] = ""
            _g2a_auth["key"] = self._auth_key
            _g2a_auth["access"] = access
            _g2a_auth["access_exp"] = exp
            if refresh:
                _g2a_auth["refresh"] = refresh
        return access

    def _clear_auth(self) -> None:
        with _g2a_auth_lock:
            if _g2a_auth.get("key") == self._auth_key:
                _g2a_auth["access"] = ""
                _g2a_auth["access_exp"] = 0.0
                # keep refresh unless password/base changed

    def _cached_access(self) -> str:
        with _g2a_auth_lock:
            if (
                _g2a_auth.get("key") == self._auth_key
                and _g2a_auth.get("access")
                and time.time() < float(_g2a_auth.get("access_exp") or 0) - 30
            ):
                return str(_g2a_auth["access"])
        return ""

    def _cached_refresh(self) -> str:
        with _g2a_auth_lock:
            if _g2a_auth.get("key") == self._auth_key:
                return str(_g2a_auth.get("refresh") or "")
        return ""

    def refresh(self) -> str:
        """Renew access via /auth/refresh (no password login → avoids 429)."""
        refresh = self._cached_refresh()
        if not self.base or not refresh:
            raise RuntimeError("无可用 refresh token")
        with self._client() as c:
            r = c.post(
                f"{self.base}/api/admin/v1/auth/refresh",
                json={"refreshToken": refresh},
                cookies={"grok2api_admin_refresh": refresh},
            )
            if r.status_code >= 400:
                # session dead — drop refresh so next call re-logins once
                with _g2a_auth_lock:
                    if _g2a_auth.get("key") == self._auth_key:
                        _g2a_auth["refresh"] = ""
                        _g2a_auth["access"] = ""
                        _g2a_auth["access_exp"] = 0.0
                raise RuntimeError(f"refresh 失败 HTTP {r.status_code}: {r.text[:200]}")
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            data = body.get("data") or body
            tokens = data.get("tokens") or data
            if not isinstance(tokens, dict):
                tokens = {}
            return self._apply_tokens(r, tokens)

    def login(self, *, force: bool = False) -> str:
        """Get access token: cache → refresh → password login (last resort)."""
        if not force:
            cached = self._cached_access()
            if cached:
                return cached
            # try silent refresh before password login (prevents rate limit)
            if self._cached_refresh():
                try:
                    return self.refresh()
                except Exception:
                    pass
        if not self.base or not self.password:
            raise RuntimeError("未配置 grok2api 地址或管理员密码")
        with _g2a_auth_lock:
            # double-check after lock (another thread may have logged in)
            if (
                not force
                and _g2a_auth.get("key") == self._auth_key
                and _g2a_auth.get("access")
                and time.time() < float(_g2a_auth.get("access_exp") or 0) - 30
            ):
                return str(_g2a_auth["access"])
        with self._client() as c:
            r = c.post(
                f"{self.base}/api/admin/v1/auth/login",
                json={"username": self.user, "password": self.password},
            )
            if r.status_code == 429:
                # rate limited — if we still have refresh, keep using it
                if self._cached_refresh():
                    try:
                        return self.refresh()
                    except Exception:
                        pass
                raise RuntimeError(
                    "登录过于频繁 (HTTP 429)。已启用会话缓存；请稍后再试，或检查是否多实例同时登录。"
                )
            if r.status_code >= 400:
                raise RuntimeError(f"登录失败 HTTP {r.status_code}: {r.text[:200]}")
            data = (r.json().get("data") or {}) if r.content else {}
            tokens = data.get("tokens") or {}
            if not isinstance(tokens, dict):
                tokens = {}
            return self._apply_tokens(r, tokens)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.login()}"}

    def _authed_request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send request; on 401 try refresh once then re-login once."""
        headers = dict(kwargs.pop("headers", {}) or {})
        timeout = float(kwargs.pop("timeout", 30.0))
        url = f"{self.base}{path}"
        last: httpx.Response | None = None
        for attempt in range(2):
            headers["Authorization"] = f"Bearer {self.login()}"
            with self._client(timeout=timeout) as c:
                last = c.request(method, url, headers=headers, **kwargs)
            if last.status_code != 401 or attempt == 1:
                return last
            # access expired — drop access, prefer refresh, else password login
            self._clear_auth()
            try:
                if self._cached_refresh():
                    self.refresh()
                else:
                    self.login(force=True)
            except Exception:
                self.login(force=True)
        return last  # type: ignore[return-value]

    def health(self) -> dict[str, Any]:
        with self._client() as c:
            h = c.get(f"{self.base}/healthz")
            ready = c.get(f"{self.base}/readyz")
            return {
                "health": h.status_code,
                "ready_status": ready.status_code,
                "ready": ready.json() if ready.headers.get("content-type", "").startswith("application/json") else {},
            }

    def list_accounts(self, provider: str = "grok_build", limit: int = 100) -> dict[str, Any]:
        r = self._authed_request(
            "GET",
            "/api/admin/v1/accounts",
            params={"provider": provider, "limit": limit, "pageSize": limit},
        )
        if r.status_code >= 400:
            raise RuntimeError(f"list accounts HTTP {r.status_code}: {r.text[:200]}")
        return r.json()

    def count_active(self, provider: str) -> int:
        data = self.list_accounts(provider=provider, limit=200)
        payload = data.get("data") or data
        items = payload.get("items") or []
        total = payload.get("total")
        if isinstance(total, int):
            # prefer total when present
            return total
        # count enabled/active-ish
        n = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            enabled = it.get("enabled", True)
            status = str(it.get("authStatus") or it.get("auth_status") or "active")
            if enabled and status.lower() in {"active", "ok", "ready", ""}:
                n += 1
            elif enabled:
                n += 1
        return n if items else 0

    def import_build(self, accounts: list[dict[str, str]]) -> dict[str, Any]:
        # format from grok2api tests
        if len(accounts) == 1:
            body = {
                "provider": "grok_build",
                "name": accounts[0].get("name") or accounts[0].get("email") or "account",
                "access_token": accounts[0]["access_token"],
                "refresh_token": accounts[0].get("refresh_token") or "",
                "user_id": accounts[0].get("user_id") or accounts[0].get("email") or "",
            }
            raw = json.dumps(body, ensure_ascii=False).encode()
        else:
            body = {
                "provider": "grok_build",
                "accounts": [
                    {
                        "provider": "grok_build",
                        "name": a.get("name") or a.get("email") or "account",
                        "access_token": a["access_token"],
                        "refresh_token": a.get("refresh_token") or "",
                        "user_id": a.get("user_id") or a.get("email") or "",
                    }
                    for a in accounts
                ],
            }
            raw = json.dumps(body, ensure_ascii=False).encode()
        return self._import_file("/api/admin/v1/accounts/import", raw, "build.json")

    def import_web_sso(self, sso_list: list[str]) -> dict[str, Any]:
        raw = ("\n".join(sso_list) + "\n").encode()
        return self._import_file("/api/admin/v1/accounts/web/import", raw, "web_sso.txt")

    def _import_file(self, path: str, content: bytes, filename: str) -> dict[str, Any]:
        """chenyme/grok2api expects multipart form field file/files; response is SSE."""
        files = {"file": (filename, content, "application/octet-stream")}
        r = self._authed_request(
            "POST",
            path,
            headers={"Accept": "text/event-stream"},
            files=files,
            timeout=120.0,
        )
        text = r.text or ""
        if r.status_code >= 400:
            raise RuntimeError(f"import HTTP {r.status_code}: {text[:300]}")
        result: dict[str, Any] = {"status": r.status_code, "raw": text[:500]}
        event = ""
        for line in text.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_s = line[5:].strip()
                try:
                    payload = json.loads(data_s)
                except Exception:
                    payload = {"data": data_s}
                if event == "error" or (
                    isinstance(payload, dict) and payload.get("code") and event != "complete"
                ):
                    raise RuntimeError(f"import error: {payload.get('message') or payload}")
                if event == "complete" or (
                    isinstance(payload, dict)
                    and ("created" in payload or "updated" in payload)
                ):
                    if isinstance(payload, dict):
                        result.update(payload)
                    result["event"] = event or "complete"
        return result


def parse_import_text(text: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("sso"):
                    out.append(
                        {
                            "email": str(obj.get("email") or ""),
                            "password": str(obj.get("password") or ""),
                            "sso": str(obj.get("sso") or ""),
                            "access_token": str(obj.get("access_token") or ""),
                            "refresh_token": str(obj.get("refresh_token") or ""),
                        }
                    )
                    continue
            except Exception:
                pass
        if "----" in line:
            parts = line.split("----")
            email = parts[0].strip()
            password = parts[1].strip() if len(parts) > 2 else ""
            sso = parts[-1].strip()
            out.append({"email": email, "password": password, "sso": sso})
        else:
            out.append({"email": "", "password": "", "sso": line})
    return out


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        import base64

        seg = str(token or "").split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))
    except Exception:
        return {}


def account_to_g2a_json(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Build CPA-compatible single-account JSON for grok2api import."""
    if isinstance(row, sqlite3.Row):
        d = dict(row)
    else:
        d = dict(row)
    access = str(d.get("access_token") or "")
    refresh = str(d.get("refresh_token") or "")
    id_token = str(d.get("id_token") or "")
    sso = str(d.get("sso") or "")
    email = str(d.get("email") or "")
    payload = _decode_jwt_payload(access)
    id_payload = _decode_jwt_payload(id_token) if id_token else {}
    if not email:
        email = str(id_payload.get("email") or payload.get("email") or "")
    sub = str(payload.get("sub") or id_payload.get("sub") or "")
    expired = ""
    if "exp" in payload:
        try:
            expired = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        except Exception:
            expired = ""
    rec: dict[str, Any] = {
        "type": "xai",
        "auth_kind": "oauth",
        "email": email,
        "sub": sub,
        "access_token": access,
        "refresh_token": refresh,
        "id_token": id_token,
        "token_type": "Bearer",
        "expires_in": None,
        "expired": expired,
        "last_refresh": utcnow(),
        "redirect_uri": "http://127.0.0.1:56121/callback",
        "token_endpoint": "https://auth.x.ai/oauth2/token",
        "base_url": "https://cli-chat-proxy.grok.com/v1",
        "disabled": False,
        "headers": {
            "User-Agent": "grok-pager/0.2.93 grok-shell/0.2.93 (linux; x86_64)",
            "X-XAI-Token-Auth": "xai-grok-cli",
            "x-authenticateresponse": "authenticate-response",
            "x-grok-client-identifier": "grok-pager",
            "x-grok-client-version": "0.2.93",
        },
    }
    if sso:
        rec["sso"] = sso
    return rec


def upsert_account(item: dict[str, Any]) -> str:
    email = str(item.get("email") or "").strip() or "unknown"
    sso = str(item.get("sso") or "").strip()
    if not sso:
        return "skip"
    now = utcnow()
    tags = item.get("tags") or []
    if isinstance(tags, list):
        tags_s = json.dumps(tags, ensure_ascii=False)
    else:
        tags_s = "[]"
    id_token = str(item.get("id_token") or "")
    with db() as conn:
        row = conn.execute(
            "SELECT id, status FROM accounts WHERE email=? AND sso=?",
            (email, sso),
        ).fetchone()
        if row:
            conn.execute(
                """
                UPDATE accounts SET password=?, access_token=?, refresh_token=?, id_token=?,
                probe_status=?, probe_detail=?, tags=?, source=?, updated_at=?,
                status=CASE WHEN status='pushed' THEN status ELSE 'ready' END
                WHERE id=?
                """,
                (
                    str(item.get("password") or ""),
                    str(item.get("access_token") or ""),
                    str(item.get("refresh_token") or ""),
                    id_token,
                    int(item.get("probe_status") or 200),
                    str(item.get("probe_detail") or ""),
                    tags_s,
                    str(item.get("source") or "import"),
                    now,
                    row["id"],
                ),
            )
            return "updated"
        conn.execute(
            """
            INSERT INTO accounts(email, password, sso, access_token, refresh_token, id_token,
            status, probe_status, probe_detail, tags, source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?)
            """,
            (
                email,
                str(item.get("password") or ""),
                sso,
                str(item.get("access_token") or ""),
                str(item.get("refresh_token") or ""),
                id_token,
                int(item.get("probe_status") or 200),
                str(item.get("probe_detail") or "import"),
                tags_s,
                str(item.get("source") or "import"),
                now,
                now,
            ),
        )
        return "created"


def stock_counts() -> dict[str, int]:
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"]
        ready = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE status='ready'"
        ).fetchone()["c"]
        pushed = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE status='pushed'"
        ).fetchone()["c"]
        failed = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE status='failed'"
        ).fetchone()["c"]
        wait_reset = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE status='wait_reset'"
        ).fetchone()["c"]
        unusable = conn.execute(
            "SELECT COUNT(*) c FROM accounts WHERE status='unusable'"
        ).fetchone()["c"]
    return {
        "total": total,
        "ready": ready,
        "pushed": pushed,
        "failed": failed,
        "wait_reset": wait_reset,
        "unusable": unusable,
    }


def pick_ready(limit: int = 0) -> list[sqlite3.Row]:
    """Pick ready accounts. limit<=0 means all ready."""
    with db() as conn:
        if int(limit or 0) <= 0:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE status='ready' ORDER BY id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE status='ready' ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return list(rows)


def mark_account(aid: int, status: str, error: str = "") -> None:
    with db() as conn:
        conn.execute(
            "UPDATE accounts SET status=?, last_error=?, updated_at=?, pushed_at=? WHERE id=?",
            (
                status,
                error[:500],
                utcnow(),
                utcnow() if status == "pushed" else "",
                aid,
            ),
        )


# Light Build probe: one POST /v1/chat/completions only (low memory/CPU)
CPA_GROK_BASE = "https://cli-chat-proxy.grok.com/v1"
CPA_GROK_HEADERS = {
    "User-Agent": "grok-pager/0.2.93 grok-shell/0.2.93 (linux; x86_64)",
    "X-XAI-Token-Auth": "xai-grok-cli",
    "x-authenticateresponse": "authenticate-response",
    "x-grok-client-identifier": "grok-pager",
    "x-grok-client-version": "0.2.93",
}
# probe status: ready=可用 wait_reset=等待重置 unusable=失效
STATUS_LABEL = {
    "ready": "可用",
    "wait_reset": "等待重置",
    "unusable": "失效",
}


def _probe_http(
    access_token: str,
    *,
    proxy: str = "",
    timeout: float = 45.0,
    model: str = "grok-4.5",
    retries: int = 2,
) -> dict[str, Any]:
    """Lightweight chat/completions probe. Retry network timeouts once/twice."""
    url = f"{CPA_GROK_BASE}/chat/completions"
    headers = {
        **CPA_GROK_HEADERS,
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "1"}],
        "max_tokens": 4,
        "stream": False,
    }
    last_err = ""
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        try:
            r = httpx.post(
                url,
                headers=headers,
                json=payload,
                timeout=httpx.Timeout(timeout, connect=15.0),
                proxy=proxy or None,
            )
        except Exception as exc:
            last_err = str(exc)[:200]
            # retry only transport/timeouts
            if attempt + 1 < attempts:
                time.sleep(1.0 + attempt)
                continue
            return {
                "ok": False,
                "status": 0,
                "code": "probe_timeout" if "timeout" in last_err.lower() else "probe_network",
                "error": last_err,
            }
        status = int(r.status_code)
        text = (r.text or "")[:400]
        low = text.lower()
        if status >= 400 or status == 0:
            code = f"probe_{status}" if status else "probe_network"
            if status == 429:
                code = "probe_429"
            elif "permission-denied" in low or "access to the chat" in low:
                code = "probe_permission"
            elif "free-usage-exhausted" in low or "usage-exhausted" in low:
                code = "probe_quota"
            # transient 5xx: one retry
            if status in {500, 502, 503, 504} and attempt + 1 < attempts:
                time.sleep(1.0 + attempt)
                continue
            return {
                "ok": False,
                "status": status,
                "code": code,
                "error": " ".join(text.split())[:200],
            }
        if "permission-denied" in low:
            return {
                "ok": False,
                "status": status,
                "code": "probe_permission",
                "error": text[:200],
            }
        return {"ok": True, "status": status, "code": "probe_ok", "detail": "ok"}
    return {
        "ok": False,
        "status": 0,
        "code": "probe_network",
        "error": last_err or "probe failed",
    }


def classify_probe_result(pr: dict[str, Any]) -> str:
    """ready=可用 | wait_reset=等待重置 | unusable=失效."""
    if pr.get("ok"):
        return "ready"
    status = int(pr.get("status") or 0)
    code = str(pr.get("code") or "")
    err = str(pr.get("error") or "").lower()
    # 失效: 权限拒绝 / 明确 bot 拒绝
    if (
        code == "probe_permission"
        or "permission-denied" in err
        or "access to the chat" in err
    ):
        return "unusable"
    if status == 403 and "cloudflare" not in err and "just a moment" not in err:
        return "unusable"
    # 等待重置: 额度/限流/网络超时/无 token/5xx/CF（可再测）
    return "wait_reset"


def _probe_detail_text(pr: dict[str, Any]) -> str:
    """Human-readable short reason (not only raw code)."""
    code = str(pr.get("code") or "")
    err = str(pr.get("error") or "")
    status = int(pr.get("status") or 0)
    mapping = {
        "probe_ok": "ok",
        "probe_429": "额度/限流 429",
        "probe_quota": "免费额度用尽",
        "probe_permission": "权限拒绝",
        "probe_timeout": "网络超时",
        "probe_network": "网络错误",
        "no_token": "无 access_token",
    }
    if code in mapping:
        base = mapping[code]
        if code in {"probe_timeout", "probe_network"} and err:
            return f"{base}: {err[:80]}"
        if code in {"probe_429", "probe_quota"} and err:
            # keep short body hint
            short = err.replace("{", "").replace("}", "")[:80]
            return f"{base}"
        return base
    if status:
        return f"HTTP {status}"
    return (code or err or "unknown")[:120]


def apply_probe_to_account(aid: int, pr: dict[str, Any]) -> dict[str, Any]:
    # 测活结果: ready / wait_reset / unusable
    # 已推送(pushed) 保持不变，只更新 probe 字段
    verdict = classify_probe_result(pr)
    if verdict not in {"ready", "wait_reset", "unusable"}:
        verdict = "wait_reset"
    label = STATUS_LABEL.get(verdict, verdict)
    err = str(pr.get("error") or "")[:200]
    detail = _probe_detail_text(pr)
    http_status = int(pr.get("status") or 0)
    prev = ""
    new_status = verdict
    with db() as conn:
        row = conn.execute("SELECT status FROM accounts WHERE id=?", (aid,)).fetchone()
        prev = str(row["status"] or "") if row else ""
        # pushed 永不被测活改掉；其余写入测活三态
        new_status = "pushed" if prev == "pushed" else verdict
        conn.execute(
            """
            UPDATE accounts SET status=?, probe_status=?, probe_detail=?, last_error=?, updated_at=?
            WHERE id=?
            """,
            (
                new_status,
                http_status if http_status else (200 if pr.get("ok") else 0),
                detail[:200],
                "" if pr.get("ok") else err[:300],
                utcnow(),
                aid,
            ),
        )
    return {
        "id": aid,
        "ok": bool(pr.get("ok")),
        "verdict": verdict,
        "label": "已推送" if new_status == "pushed" else label,
        "status": http_status,
        "account_status": new_status,
        "code": pr.get("code"),
        "detail": detail,
        "kept_pushed": new_status == "pushed",
    }


def probe_account_row(row: sqlite3.Row | dict[str, Any], settings: dict[str, str]) -> dict[str, Any]:
    d = dict(row) if not isinstance(row, dict) else row
    aid = int(d["id"])
    email = str(d.get("email") or "")
    access = str(d.get("access_token") or "").strip()
    proxy = str(settings.get("proxy") or "").strip()
    if access:
        pr = _probe_http(access, proxy=proxy)
    else:
        pr = {
            "ok": False,
            "status": 0,
            "code": "no_token",
            "error": "无 access_token",
        }
    out = apply_probe_to_account(aid, pr)
    out["email"] = email
    return out


def probe_accounts(rows: list[sqlite3.Row], settings: dict[str, str]) -> dict[str, Any]:
    ready = wait_reset = unusable = 0
    details: list[dict[str, Any]] = []
    for row in rows:
        try:
            r = probe_account_row(row, settings)
        except Exception as exc:
            r = apply_probe_to_account(
                int(row["id"]),
                {"ok": False, "status": 0, "code": "probe_error", "error": str(exc)[:200]},
            )
            r["email"] = row["email"]
        v = r.get("verdict")
        if v == "ready":
            ready += 1
        elif v == "unusable":
            unusable += 1
        else:
            wait_reset += 1
        details.append(r)
    add_event(
        f"测活完成 可用={ready} 等待重置={wait_reset} 失效={unusable}",
        code="evt_probe_done",
        params={"ready": ready, "wait_reset": wait_reset, "unusable": unusable, "total": len(rows)},
    )
    return {
        "ok": True,
        "total": len(rows),
        "ready": ready,
        "wait_reset": wait_reset,
        "unusable": unusable,
        "details": details,
    }


def push_accounts(rows: list[sqlite3.Row], settings: dict[str, str]) -> dict[str, Any]:
    if not rows:
        return {"ok": True, "pushed": 0, "failed": 0}
    client = G2AClient(settings)
    target = (settings.get("g2a_target") or "build").lower()
    pushed = 0
    failed = 0
    details: list[dict[str, Any]] = []

    if target == "web":
        # push SSO one-by-one to isolate failures
        for row in rows:
            try:
                client.import_web_sso([row["sso"]])
                mark_account(row["id"], "pushed")
                pushed += 1
                details.append({"id": row["id"], "email": row["email"], "ok": True})
            except Exception as exc:
                mark_account(row["id"], "failed", str(exc))
                failed += 1
                details.append({"id": row["id"], "email": row["email"], "ok": False, "error": str(exc)[:200]})
    else:
        # build requires oauth tokens
        batch: list[dict[str, str]] = []
        batch_rows: list[sqlite3.Row] = []
        for row in rows:
            if not row["access_token"]:
                mark_account(row["id"], "failed", "missing access_token for build import")
                failed += 1
                details.append(
                    {
                        "id": row["id"],
                        "email": row["email"],
                        "ok": False,
                        "error": "missing access_token",
                    }
                )
                continue
            batch.append(
                {
                    "email": row["email"],
                    "name": row["email"],
                    "access_token": row["access_token"],
                    "refresh_token": row["refresh_token"] or "",
                    "user_id": row["email"],
                }
            )
            batch_rows.append(row)
        if batch:
            try:
                client.import_build(batch)
                for row in batch_rows:
                    mark_account(row["id"], "pushed")
                    pushed += 1
                    details.append({"id": row["id"], "email": row["email"], "ok": True})
            except Exception as exc:
                # fallback one by one
                for row, acc in zip(batch_rows, batch):
                    try:
                        client.import_build([acc])
                        mark_account(row["id"], "pushed")
                        pushed += 1
                        details.append({"id": row["id"], "email": row["email"], "ok": True})
                    except Exception as e2:
                        mark_account(row["id"], "failed", str(e2))
                        failed += 1
                        details.append(
                            {
                                "id": row["id"],
                                "email": row["email"],
                                "ok": False,
                                "error": str(e2)[:200],
                            }
                        )
                if not details:
                    raise
    add_event(
        f"推送完成 pushed={pushed} failed={failed} target={target}",
        code="evt_push_done",
        params={"pushed": pushed, "failed": failed, "target": target},
    )
    return {"ok": True, "pushed": pushed, "failed": failed, "details": details}


def auto_refill_once() -> dict[str, Any] | None:
    settings = get_settings()
    if settings.get("auto_refill_enabled", "false").lower() not in {"1", "true", "yes"}:
        return None
    min_n = max(0, int(settings.get("auto_refill_min") or 5))
    batch = max(1, int(settings.get("auto_refill_batch") or 3))
    target = (settings.get("g2a_target") or "build").lower()
    provider = "grok_build" if target == "build" else "grok_web"
    try:
        client = G2AClient(settings)
        current = client.count_active(provider)
    except Exception as exc:
        add_event(
            f"自动补号检查失败: {exc}",
            "error",
            code="evt_refill_check_fail",
            params={"error": str(exc)[:200]},
        )
        return {"ok": False, "error": str(exc)}
    if current >= min_n:
        return {"ok": True, "current": current, "min": min_n, "action": "noop"}
    need = min(batch, min_n - current)
    rows = pick_ready(need)
    if not rows:
        add_event(
            f"号池不足需补 {need}，但本地 ready=0 (g2a={current})",
            "warn",
            code="evt_refill_no_stock",
            params={"need": need, "g2a": current},
        )
        return {"ok": True, "current": current, "need": need, "action": "no_stock"}
    add_event(
        f"自动补号: g2a={current} < min={min_n}, 推送 {len(rows)} 个",
        code="evt_refill_run",
        params={"g2a": current, "min": min_n, "count": len(rows)},
    )
    result = push_accounts(rows, settings)
    result["current_before"] = current
    result["need"] = need
    return result


def worker_loop() -> None:
    while not _worker_stop.is_set():
        try:
            settings = get_settings()
            interval = max(15, int(settings.get("auto_refill_interval_sec") or 60))
            with _lock:
                auto_refill_once()
            _worker_stop.wait(interval)
        except Exception as exc:
            add_event(
                f"worker 异常: {exc}",
                "error",
                code="evt_worker_error",
                params={"error": str(exc)[:200]},
            )
            _worker_stop.wait(30)


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    global _worker_thread
    _worker_stop.clear()
    _worker_thread = threading.Thread(target=worker_loop, name="refill-worker", daemon=True)
    _worker_thread.start()
    add_event("scheduler started", code="evt_started")


@app.on_event("shutdown")
def on_shutdown() -> None:
    _worker_stop.set()


@app.get("/api/setup/status")
def api_setup_status():
    initialized = is_initialized()
    settings = get_settings()
    return {
        "initialized": initialized,
        "site_name": settings.get("site_name") or "Grok Scheduler",
        "need_setup": not initialized,
    }


@app.post("/api/setup/init")
def api_setup_init(body: SetupBody):
    if is_initialized():
        raise HTTPException(status_code=400, detail="系统已初始化，请直接登录")
    if body.password != body.confirm_password:
        raise HTTPException(status_code=400, detail="两次输入的密码不一致")
    try:
        create_admin(body.username, body.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    payload: dict[str, Any] = {
        "site_name": (body.site_name or "Grok Scheduler").strip() or "Grok Scheduler",
        "g2a_base_url": (body.g2a_base_url or "").strip(),
        "g2a_admin_user": (body.g2a_admin_user or "admin").strip() or "admin",
        "g2a_target": (body.g2a_target or "build").strip() or "build",
        "auto_refill_enabled": "true" if body.auto_refill_enabled else "false",
        "auto_refill_min": str(max(0, int(body.auto_refill_min))),
        "auto_refill_batch": str(max(1, int(body.auto_refill_batch))),
        "auto_refill_interval_sec": str(max(15, int(body.auto_refill_interval_sec))),
        "proxy": (body.proxy or "").strip(),
    }
    if body.g2a_admin_pass:
        payload["g2a_admin_pass"] = body.g2a_admin_pass
    set_settings(payload)
    add_event(
        f"系统初始化完成，管理员={body.username.strip()}",
        code="evt_setup_done",
        params={"username": body.username.strip()},
    )
    token = create_session()
    return {
        "ok": True,
        "token": token,
        "username": body.username.strip(),
        "message": "初始化成功",
    }


@app.post("/api/auth/login")
def api_login(body: LoginBody):
    if not is_initialized():
        raise HTTPException(status_code=403, detail="系统未初始化，请先完成初始化")
    admin = get_admin_row()
    if admin is None:
        raise HTTPException(status_code=403, detail="系统未初始化，请先完成初始化")
    username = body.username.strip()
    if not hmac.compare_digest(username, str(admin["username"])):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not verify_password(body.password, str(admin["password_hash"])):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = create_session()
    return {"token": token, "username": str(admin["username"])}


@app.get("/api/dashboard")
def api_dashboard(_: None = Depends(require_auth)):
    counts = stock_counts()
    settings = get_settings()
    g2a_info: dict[str, Any] = {"configured": bool(settings.get("g2a_admin_pass"))}
    if settings.get("g2a_admin_pass") and settings.get("g2a_base_url"):
        try:
            client = G2AClient(settings)
            health = client.health()
            target = (settings.get("g2a_target") or "build").lower()
            provider = "grok_build" if target == "build" else "grok_web"
            g2a_count = client.count_active(provider)
            g2a_info.update(
                {
                    "ok": True,
                    "health": health,
                    "provider": provider,
                    "count": g2a_count,
                    "min": int(settings.get("auto_refill_min") or 5),
                    "auto": settings.get("auto_refill_enabled"),
                }
            )
        except Exception as exc:
            g2a_info.update({"ok": False, "error": str(exc)[:300]})
    with db() as conn:
        events = []
        for r in conn.execute(
            "SELECT id, level, message, code, params, created_at FROM events ORDER BY id DESC LIMIT 30"
        ).fetchall():
            item = dict(r)
            raw = item.get("params") or "{}"
            try:
                item["params"] = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:
                item["params"] = {}
            if not item.get("code"):
                item["code"] = ""
            events.append(item)
    # human-friendly g2a summary fields for UI
    if g2a_info.get("ok"):
        g2a_info["status"] = "online"
        g2a_info["target"] = (settings.get("g2a_target") or "build").lower()
        g2a_info["base_url"] = settings.get("g2a_base_url") or ""
        g2a_info["auto_enabled"] = settings.get("auto_refill_enabled", "false").lower() in {
            "1",
            "true",
            "yes",
        }
    elif g2a_info.get("configured"):
        g2a_info["status"] = "error"
    else:
        g2a_info["status"] = "unset"
    return {"stock": counts, "g2a": g2a_info, "settings": _public_settings(settings), "events": events}


def _public_settings(s: dict[str, str]) -> dict[str, Any]:
    return {
        "site_name": s.get("site_name") or "Grok Scheduler",
        "g2a_base_url": s.get("g2a_base_url", ""),
        "g2a_admin_user": s.get("g2a_admin_user", "admin"),
        "g2a_admin_pass_set": bool(s.get("g2a_admin_pass")),
        "g2a_target": s.get("g2a_target", "build"),
        "auto_refill_enabled": s.get("auto_refill_enabled", "false").lower() in {"1", "true", "yes"},
        "auto_refill_min": int(s.get("auto_refill_min") or 5),
        "auto_refill_batch": int(s.get("auto_refill_batch") or 3),
        "auto_refill_interval_sec": int(s.get("auto_refill_interval_sec") or 60),
        "proxy": s.get("proxy", ""),
        "initialized": is_initialized(),
    }


@app.get("/api/settings")
def api_get_settings(_: None = Depends(require_auth)):
    return _public_settings(get_settings())


@app.put("/api/settings")
def api_put_settings(body: SettingsBody, _: None = Depends(require_auth)):
    payload = body.model_dump(exclude_none=True)
    if "auto_refill_enabled" in payload:
        payload["auto_refill_enabled"] = "true" if payload["auto_refill_enabled"] else "false"
    # empty pass means keep old
    if payload.get("g2a_admin_pass") == "":
        payload.pop("g2a_admin_pass", None)
    if "site_name" in payload:
        payload["site_name"] = str(payload["site_name"] or "Grok Scheduler").strip() or "Grok Scheduler"
    s = set_settings(payload)
    add_event("设置已更新", code="evt_settings_updated")
    return _public_settings(s)


@app.get("/api/accounts")
def api_accounts(
    status: str = "",
    q: str = "",
    page: int = 1,
    page_size: int = 20,
    _: None = Depends(require_auth),
):
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    where = ["1=1"]
    args: list[Any] = []
    if status:
        where.append("status=?")
        args.append(status)
    if q:
        where.append("(email LIKE ? OR sso LIKE ?)")
        args.extend([f"%{q}%", f"%{q}%"])
    sql_where = " AND ".join(where)
    with db() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) c FROM accounts WHERE {sql_where}", args
        ).fetchone()["c"]
        rows = conn.execute(
            f"SELECT id,email,password,status,probe_status,probe_detail,source,"
            f"created_at,updated_at,pushed_at,last_error,"
            f"CASE WHEN access_token!='' THEN 1 ELSE 0 END AS has_oauth,"
            f"substr(sso,1,16)||'...' AS sso_preview "
            f"FROM accounts WHERE {sql_where} ORDER BY id DESC "
            f"LIMIT ? OFFSET ?",
            [*args, page_size, (page - 1) * page_size],
        ).fetchall()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [dict(r) for r in rows],
    }


@app.post("/api/accounts/import")
def api_import(body: ImportBody, _: None = Depends(require_auth)):
    items: list[dict[str, Any]] = []
    if body.text.strip():
        # whole json file?
        text = body.text.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                obj = json.loads(text)
                if isinstance(obj, list):
                    for x in obj:
                        if isinstance(x, dict):
                            items.append(x)
                elif isinstance(obj, dict):
                    if "accounts" in obj and isinstance(obj["accounts"], list):
                        items.extend([x for x in obj["accounts"] if isinstance(x, dict)])
                    elif obj.get("sso") or obj.get("access_token"):
                        items.append(obj)
            except Exception:
                items.extend(parse_import_text(text))
        else:
            items.extend(parse_import_text(text))
    for a in body.accounts:
        items.append(a.model_dump())
    created = updated = skipped = 0
    for it in items:
        # map probe result style
        if "token" in it and isinstance(it["token"], dict):
            it["access_token"] = it["token"].get("access_token") or it.get("access_token")
            it["refresh_token"] = it["token"].get("refresh_token") or it.get("refresh_token")
            it["id_token"] = it["token"].get("id_token") or it.get("id_token") or ""
        act = upsert_account(it)
        if act == "created":
            created += 1
        elif act == "updated":
            updated += 1
        else:
            skipped += 1
    add_event(
        f"导入账号 created={created} updated={updated} skipped={skipped}",
        code="evt_import_done",
        params={"created": created, "updated": updated, "skipped": skipped},
    )
    return {"created": created, "updated": updated, "skipped": skipped, "total": created + updated}


@app.post("/api/accounts/push")
def api_push(body: PushBody, _: None = Depends(require_auth)):
    settings = get_settings()
    with _lock:
        if body.all_ready:
            # limit<=0 (or omitted as 0) => push ALL ready accounts
            # positive limit still supported for auto-refill batching
            limit = int(body.limit or 0)
            rows = pick_ready(limit)
        elif body.ids:
            with db() as conn:
                qmarks = ",".join("?" * len(body.ids))
                rows = list(
                    conn.execute(
                        f"SELECT * FROM accounts WHERE id IN ({qmarks})",
                        body.ids,
                    ).fetchall()
                )
        else:
            rows = pick_ready(body.limit if body.limit else 1)
        result = push_accounts(rows, settings)
    return result


@app.post("/api/accounts/probe")
def api_probe(body: ProbeBody, _: None = Depends(require_auth)):
    """轻量测活。状态: ready=可用 wait_reset=等待重置 unusable=失效."""
    settings = get_settings()
    # 不占用全局 push 锁；单账号串行在进程内靠 GIL + 短请求即可
    if body.ids:
        with db() as conn:
            qmarks = ",".join("?" * len(body.ids))
            rows = list(
                conn.execute(
                    f"SELECT * FROM accounts WHERE id IN ({qmarks}) ORDER BY id ASC",
                    body.ids,
                ).fetchall()
            )
    elif body.all_stock:
        where = "1=1"
        args: list[Any] = []
        if body.status:
            where = "status=?"
            args.append(body.status)
        limit = body.limit or 20
        limit = max(1, min(50, int(limit)))
        with db() as conn:
            rows = list(
                conn.execute(
                    f"SELECT * FROM accounts WHERE {where} ORDER BY id ASC LIMIT ?",
                    [*args, limit],
                ).fetchall()
            )
    else:
        raise HTTPException(status_code=400, detail="ids or all_stock required")
    return probe_accounts(rows, settings)


@app.post("/api/accounts/{aid}/probe")
def api_probe_one(aid: int, _: None = Depends(require_auth)):
    settings = get_settings()
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="account not found")
    return probe_account_row(row, settings)


@app.post("/api/refill/run")
def api_refill_run(_: None = Depends(require_auth)):
    with _lock:
        result = auto_refill_once()
    return result or {"ok": True, "action": "disabled"}


@app.delete("/api/accounts/{aid}")
def api_delete_account(aid: int, _: None = Depends(require_auth)):
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id=?", (aid,))
    return {"ok": True}


@app.post("/api/accounts/delete")
def api_delete_accounts(body: IdsBody, _: None = Depends(require_auth)):
    """Bulk delete by ids."""
    ids = [int(x) for x in (body.ids or []) if int(x) > 0]
    if not ids:
        raise HTTPException(status_code=400, detail="ids required")
    with db() as conn:
        qmarks = ",".join("?" * len(ids))
        cur = conn.execute(f"DELETE FROM accounts WHERE id IN ({qmarks})", ids)
        deleted = cur.rowcount if cur.rowcount is not None else 0
    add_event(
        f"批量删除 {deleted} 个账号",
        code="evt_bulk_delete",
        params={"deleted": deleted, "requested": len(ids)},
    )
    return {"ok": True, "deleted": deleted, "requested": len(ids)}


@app.post("/api/accounts/{aid}/reset")
def api_reset_account(aid: int, _: None = Depends(require_auth)):
    """Wait-reset / failed -> ready for another try or push."""
    mark_account(aid, "ready")
    return {"ok": True}


@app.post("/api/accounts/reset")
def api_reset_accounts(body: IdsBody, _: None = Depends(require_auth)):
    """Bulk reset selected accounts to ready (可用待再测/可推送)."""
    ids = [int(x) for x in (body.ids or []) if int(x) > 0]
    if not ids:
        raise HTTPException(status_code=400, detail="ids required")
    n = 0
    with db() as conn:
        for aid in ids:
            conn.execute(
                "UPDATE accounts SET status='ready', last_error='', updated_at=? WHERE id=?",
                (utcnow(), aid),
            )
            n += 1
    add_event(
        f"批量重置 {n} 个账号 → ready",
        code="evt_bulk_reset",
        params={"reset": n},
    )
    return {"ok": True, "reset": n}


@app.get("/api/accounts/{aid}/g2a.json")
def api_account_g2a_json(aid: int, _: None = Depends(require_auth)):
    """Download CPA-compatible JSON for grok2api import (one account)."""
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="account not found")
    rec = account_to_g2a_json(row)
    if not rec.get("access_token"):
        raise HTTPException(status_code=400, detail="account has no access_token (cannot export g2a json)")
    email = str(rec.get("email") or f"id{aid}").replace("@", "_")
    filename = f"xai-{email}.json"
    return JSONResponse(
        content=rec,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@app.post("/api/accounts/g2a-bundle")
def api_accounts_g2a_bundle(body: IdsBody, _: None = Depends(require_auth)):
    """Bulk download selected accounts as ZIP of xai-*.json files."""
    ids = [int(x) for x in (body.ids or []) if int(x) > 0]
    if not ids:
        raise HTTPException(status_code=400, detail="ids required")
    with db() as conn:
        qmarks = ",".join("?" * len(ids))
        rows = list(
            conn.execute(
                f"SELECT * FROM accounts WHERE id IN ({qmarks}) ORDER BY id ASC",
                ids,
            ).fetchall()
        )
    if not rows:
        raise HTTPException(status_code=404, detail="no accounts found")
    buf = BytesIO()
    packed = 0
    skipped = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        used_names: set[str] = set()
        for row in rows:
            rec = account_to_g2a_json(row)
            if not rec.get("access_token"):
                skipped += 1
                continue
            email = str(rec.get("email") or f"id{row['id']}").replace("@", "_")
            safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in email)
            name = f"xai-{safe}.json"
            if name in used_names:
                name = f"xai-{safe}-{row['id']}.json"
            used_names.add(name)
            zf.writestr(name, json.dumps(rec, ensure_ascii=False, indent=2) + "\n")
            packed += 1
    if packed == 0:
        raise HTTPException(status_code=400, detail="no account has access_token to export")
    data = buf.getvalue()
    fname = f"g2a-bundle-{packed}.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "X-Packed-Count": str(packed),
            "X-Skipped-Count": str(skipped),
        },
    )


@app.get("/api/accounts/{aid}/export")
def api_account_export(aid: int, _: None = Depends(require_auth)):
    """Full account row (secrets) for backup / re-import."""
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="account not found")
    d = dict(row)
    try:
        d["tags"] = json.loads(d.get("tags") or "[]")
    except Exception:
        d["tags"] = []
    return d


@app.get("/api/health")
def api_health():
    return {"ok": True, "time": utcnow()}


@app.get("/api/public/status")
def api_public_status():
    """Public landing/status page payload (no secrets)."""
    counts = stock_counts()
    settings = get_settings()
    g2a_info: dict[str, Any] = {
        "configured": bool(settings.get("g2a_admin_pass") and settings.get("g2a_base_url")),
    }
    if g2a_info["configured"]:
        try:
            client = G2AClient(settings)
            health = client.health()
            target = (settings.get("g2a_target") or "build").lower()
            provider = "grok_build" if target == "build" else "grok_web"
            g2a_count = client.count_active(provider)
            g2a_info.update(
                {
                    "ok": True,
                    "health_code": health.get("health"),
                    "ready_status": health.get("ready_status"),
                    "provider": provider,
                    "count": g2a_count,
                    "min": int(settings.get("auto_refill_min") or 5),
                    "auto": settings.get("auto_refill_enabled"),
                }
            )
        except Exception as exc:
            g2a_info.update({"ok": False, "error": str(exc)[:200]})
    else:
        g2a_info.update({"ok": False, "error": "未配置 grok2api"})
    return {
        "ok": True,
        "time": utcnow(),
        "initialized": is_initialized(),
        "need_setup": not is_initialized(),
        "stock": {
            "total": counts["total"],
            "ready": counts["ready"],
            "pushed": counts["pushed"],
            "failed": counts["failed"],
            "wait_reset": counts.get("wait_reset", 0),
            "unusable": counts.get("unusable", 0),
        },
        "g2a": g2a_info,
        "product": {
            "name": settings.get("site_name") or "Grok Scheduler",
            "version": "0.3.1",
            "features": [
                "local-stock",
                "auto-refill",
                "grok2api-import",
                "setup-wizard",
                "build-probe",
            ],
        },
    }


# static frontend
if STATIC_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")


@app.get("/")
def index():
    index_path = STATIC_DIR / "index.html"
    if index_path.is_file():
        return FileResponse(index_path)
    return JSONResponse({"message": "scheduler api", "ui": "missing"})


@app.get("/{full_path:path}")
def spa_fallback(full_path: str):
    # avoid swallowing api
    if full_path.startswith("api/"):
        raise HTTPException(404)
    index_path = STATIC_DIR / "index.html"
    if index_path.is_file():
        return FileResponse(index_path)
    raise HTTPException(404)
