"""Feishu website OAuth and server-side workbench sessions."""

import base64
import hashlib
import ipaddress
import secrets
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlencode, urlsplit

import requests
from libtv_accounts import OPERATOR_ORIGIN, _operator

PAGE = "/video-production"
API = "/api/video-production"
SESSION = "video_production_session"
LAN_SESSION = "video_production_lan"
STATE = "video_production_oauth"
LAN_HOSTS = {"127.0.0.1:4003", "localhost:4003", "192.168.1.254:4003", "tymy-beta.local"}


class WorkbenchError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def cookie_value(handler, name):
    try:
        jar = SimpleCookie(handler.headers.get("Cookie", ""))
        value = jar[name].value
        return value if 32 <= len(value) <= 128 else ""
    except (KeyError, CookieError):
        return ""


def cookie(name, value, age, path=API):
    return f"{name}={value}; Path={path}; Max-Age={age}; HttpOnly; Secure; SameSite=Lax"


def lan_cookie(value, age):
    return f"{LAN_SESSION}={value}; Path={API}; Max-Age={age}; HttpOnly; SameSite=Strict"


def is_lan(handler):
    peer = ipaddress.ip_address(handler.client_address[0])
    return _operator(handler) or (handler.headers.get("Host", "") in LAN_HOSTS and (peer.is_private or peer.is_loopback))


def issue_session(db, tenant, subject, name, age=8 * 3600, verified=True):
    token = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE expires <= ?", (time.time(),))
        conn.execute("INSERT INTO sessions(token, tenant, subject, name, expires, verified) VALUES (?, ?, ?, ?, ?, ?)",
                     (digest(token), tenant, subject, name, time.time() + age, int(verified)))
    return token


def authenticate(db, handler):
    token = current_token(handler)
    with db() as conn:
        row = conn.execute("SELECT tenant, subject, name, verified, operator_until FROM sessions WHERE token=? AND expires>?",
                           (digest(token), time.time())).fetchone() if token else None
    if not row:
        raise WorkbenchError("请选择要进入的工作区", 401)
    user = dict(row)
    user["verified"] = bool(user["verified"])
    if not user["verified"] and not is_lan(handler):
        raise WorkbenchError("内网选人会话只能在开发版内网入口使用", 403)
    context = handler.headers.get("X-Workbench-Context")
    current = digest(token)
    if context and not secrets.compare_digest(context.encode(), current.encode()):
        raise WorkbenchError("工作区已切换，请重新载入页面", 409)
    operator_until = user.pop("operator_until") or 0
    operator = _operator(handler) and operator_until > time.time()
    return {**user, "context": current, "operator": operator}


def enable_operator(db, handler, user):
    if not _operator(handler) or handler.headers.get("Origin") != OPERATOR_ORIGIN:
        raise WorkbenchError("请通过受保护的本机操作入口启用真实制作", 403)
    with db() as conn:
        conn.execute("UPDATE sessions SET operator_until=MIN(expires, ?) WHERE token=?",
                     (time.time() + 3600, user["context"]))


def current_token(handler):
    return cookie_value(handler, LAN_SESSION) or cookie_value(handler, SESSION)


def clear_session(db, handler):
    tokens = [cookie_value(handler, name) for name in (LAN_SESSION, SESSION)]
    with db() as conn:
        conn.executemany("DELETE FROM sessions WHERE token=?", [(digest(token),) for token in tokens if token])


def ensure_origin(handler, oauth, *, lan=False):
    configured = oauth_settings(oauth)
    origin = handler.headers.get("Origin", "")
    host = handler.headers.get("Host", "")
    if lan:
        allowed = is_lan(handler) and origin == f"http://{host}"
    elif configured:
        callback = urlsplit(configured["redirect_uri"])
        allowed = host == callback.netloc and origin in {"", f"{callback.scheme}://{callback.netloc}"}
    else:
        # OAuth is unconfigured. Only provisioned, local acceptance sessions may mutate.
        allowed = host in {"127.0.0.1:4003", "localhost:4003"} and origin in {"", f"http://{host}"}
    if not allowed or handler.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
        raise WorkbenchError("请求来源无效", 403)


def oauth_settings(config):
    if not isinstance(config, dict):
        return None
    fields = ("client_id", "client_secret", "redirect_uri", "tenant")
    if any(not isinstance(config.get(key), str) or not config[key] for key in fields):
        return None
    url = urlsplit(config["redirect_uri"])
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment
            or url.path != API + "/oauth/callback"):
        return None
    return config


def oauth_start(db, config):
    if not config:
        raise WorkbenchError("工作台尚未配置飞书应用和 HTTPS 回调，请联系管理员", 503)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with db() as conn:
        conn.execute("DELETE FROM oauth_states WHERE expires<=?", (time.time(),))
        conn.execute("INSERT INTO oauth_states VALUES (?, ?, ?)", (digest(state), verifier, time.time() + 600))
    uri = "https://accounts.feishu.cn/open-apis/authen/v1/authorize?" + urlencode({
        "client_id": config["client_id"], "redirect_uri": config["redirect_uri"], "response_type": "code",
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
    })
    return uri, cookie(STATE, state, 600, API + "/oauth/callback")


def oauth_identity(config, code, verifier):
    api = "https://open.feishu.cn/open-apis/authen/"
    try:
        with requests.Session() as session:
            response = session.post(api + "v2/oauth/token", json={
                "grant_type": "authorization_code", "client_id": config["client_id"],
                "client_secret": config["client_secret"], "code": code,
                "redirect_uri": config["redirect_uri"], "code_verifier": verifier,
            }, timeout=10, allow_redirects=False)
            response.raise_for_status()
            payload = response.json()
            access = payload.get("access_token")
            if payload.get("code") != 0 or not isinstance(access, str) or not access:
                raise WorkbenchError("飞书授权码无效或已使用", 401)
            response = session.get(api + "v1/user_info", headers={"Authorization": "Bearer " + access},
                                   timeout=10, allow_redirects=False)
            response.raise_for_status()
            payload = response.json()
            identity = payload.get("data") or {}
    except (requests.RequestException, ValueError, AttributeError) as exc:
        raise WorkbenchError("暂时无法核验飞书身份，请重新登录", 502) from exc
    tenant, subject, name = (identity.get(key) for key in ("tenant_key", "open_id", "name"))
    if (payload.get("code") != 0 or tenant != config["tenant"] or not isinstance(subject, str) or not subject):
        raise WorkbenchError("飞书身份不属于工作台团队", 403)
    return tenant, subject, name[:100] if isinstance(name, str) and name else "飞书成员"


def oauth_finish(db, handler, config, query):
    if not config:
        raise WorkbenchError("工作台尚未配置飞书登录", 503)
    expected = cookie_value(handler, STATE)
    states, codes = query.get("state", []), query.get("code", [])
    if (not expected or len(states) != 1 or not secrets.compare_digest(states[0].encode(), expected.encode())
            or len(codes) != 1 or not 1 <= len(codes[0]) <= 2048):
        raise WorkbenchError("授权已失效，请返回工作台重新登录", 401)
    with db() as conn:
        row = conn.execute("DELETE FROM oauth_states WHERE token=? AND expires>? RETURNING verifier",
                           (digest(expected), time.time())).fetchone()
    if not row:
        raise WorkbenchError("授权已失效，请返回工作台重新登录", 401)
    tenant, subject, name = oauth_identity(config, codes[0], row["verifier"])
    return cookie(SESSION, issue_session(db, tenant, subject, name), 8 * 3600)
