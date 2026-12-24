"""The developer LibTV account pool. Only the official account-read scope is used."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from html import escape
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx2
from mcp import Client, MCPError
from mcp.client.oauth import (
    AuthorizationFailedError,
    AuthorizationRequiredError,
    BearerAuth,
    OAuthError,
    OAuthSteps,
    ServerSettings,
    StepContext,
    Tokens,
    issuer_hash,
)
from mcp.client.streamable_http import streamable_http_client


PAGE = "/libtv-accounts"
API = "/api/libtv-accounts"
ISSUER = "https://mcp.liblib.tv/"
MCP_URL = ISSUER + "mcp"
READ_SCOPE = "libtv:account:read"
OPERATOR_HOST = "127.0.0.1:44003"
OPERATOR_ORIGIN = "http://" + OPERATOR_HOST
CALLBACK = f"{PAGE}/oauth/{issuer_hash(ISSUER)}/callback"
COOKIE = "libtv_operator"
SLOTS = (1, 2)


class PoolError(Exception):
    def __init__(self, message, status=HTTPStatus.BAD_REQUEST, *, stage=None, kind=None, upstream=None):
        super().__init__(message)
        self.status = status
        self.stage = stage
        self.kind = kind
        self.upstream = upstream


class IdentityRejected(AuthorizationRequiredError):
    def __init__(self, stage):
        super().__init__()
        self.stage = stage


TOKEN_REFUSALS = {"client_rejected", "token_request_refused", "invalid_response"}


def _upstream_failure(stage, exc):
    failure = exc
    while isinstance(failure, ExceptionGroup):
        failure = failure.exceptions[0]
    response = getattr(failure, "response", None)
    upstream = getattr(response, "status_code", None)
    reason = getattr(failure, "reason", None)
    if (
        isinstance(failure, (TimeoutError, httpx2.TimeoutException))
        or reason == "timeout"
    ):
        kind = "timeout"
    elif (
        isinstance(failure, httpx2.RequestError)
        or isinstance(failure.__cause__, httpx2.RequestError)
        or reason == "network_error"
    ):
        kind = "network"
    elif isinstance(failure, AuthorizationRequiredError):
        kind = "credential_rejected"
    elif reason in TOKEN_REFUSALS:
        kind = "token_refused"
    elif reason == "server_unavailable":
        kind = "provider_unavailable"
    elif isinstance(failure, MCPError):
        kind = "rpc"
    else:
        kind = "unexpected_response"
    message = {
        "token": "LibTV 令牌交换失败，请返回账号池重新连接",
        "mcp_init": "LibTV 授权已回跳，但账号服务连接失败，请返回账号池重新连接",
        "identity": "LibTV 只读账号身份查询失败，请返回账号池重新连接",
    }[stage]
    return PoolError(message, HTTPStatus.BAD_GATEWAY, stage=stage, kind=kind, upstream=upstream)


def _identity_payloads(result):
    if isinstance(result.structured_content, dict):
        yield result.structured_content
    for block in result.content:
        if block.type != "text":
            continue
        try:
            candidate = json.loads(block.text)
        except ValueError:
            continue
        if isinstance(candidate, dict):
            yield candidate


def _masked_identity(subject, profile, *, display_names=()):
    phones = [profile.get(key) for key in ("maskedPhone", "phoneMasked", "phoneMask", "masked_phone", "phone", "mobile")]
    for value in (*phones, *display_names):
        phone = str(value or "").strip().removeprefix("+86").strip()
        if re.fullmatch(r"[0-9]{3}\*{4}[0-9]{4}", phone):
            return phone
        if re.fullmatch(r"[0-9]{11}", phone):
            return phone[:3] + "****" + phone[-4:]
    return "账号 ····" + hashlib.sha256(subject.encode()).hexdigest()[:6]


def _active_doctor_identity(identity):
    """Bind the active LibTV account, which may differ from the signed-in user."""
    status = HTTPStatus.BAD_GATEWAY
    if not isinstance(identity, dict):
        raise PoolError("LibTV 未返回可用的只读账号身份", status, stage="identity", kind="profile_missing")
    active_id = identity.get("activeAccountId")
    if type(active_id) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", str(active_id)):
        raise PoolError("LibTV 未返回可用于绑定的活动账号 ID", status, stage="identity", kind="active_id_missing")
    subject = str(active_id)
    container = identity.get("accounts")
    accounts = container.get("accounts") if isinstance(container, dict) else None
    if not isinstance(accounts, list):
        accounts = []
    matches = [
        account for account in accounts
        if isinstance(account, dict) and type(account.get("accountId")) in (int, str)
        and str(account["accountId"]) == subject
    ]
    if len(matches) != 1:
        raise PoolError("LibTV 返回的活动账号无法唯一匹配账号列表", status, stage="identity", kind="active_account_unmatched")
    account = matches[0]
    return subject, _masked_identity(subject, account, display_names=(account.get("accountName"), identity.get("nickname")))


def _account_identity(result, *, from_doctor=False):
    """Only a provider account ID can establish or re-confirm a slot."""
    status = HTTPStatus.BAD_GATEWAY
    if result.is_error:
        raise PoolError("LibTV 未返回可用的只读账号身份", status, stage="identity", kind="tool_error")
    matched_profile = False
    for profile in _identity_payloads(result):
        for wrapper in ("result", "data"):
            if isinstance(profile.get(wrapper), dict):
                profile = profile[wrapper]
        if from_doctor and "identity" in profile:
            return _active_doctor_identity(profile["identity"])
        account = profile.get("account", profile.get("user"))
        if isinstance(account, dict) or from_doctor:
            profile = account
        if not isinstance(profile, dict):
            continue
        matched_profile = True
        subject = next(
            (str(profile[key]).strip() for key in ("userId", "user_id", "accountId", "account_id", "uid", "id", "sub", "subject")
             if type(profile.get(key)) in (int, str) and str(profile[key]).strip()),
            "",
        )
        if subject and len(subject) <= 256 and "*" not in subject:
            return subject, _masked_identity(subject, profile)
    if matched_profile:
        raise PoolError("LibTV 未返回可用于绑定的稳定账号 ID", status, stage="identity", kind="stable_id_missing")
    raise PoolError("LibTV 未返回可用的只读账号身份", status, stage="identity", kind="profile_missing")


def _require_read_tokens(tokens):
    if set(tokens.scopes) != {READ_SCOPE}:
        raise PoolError("LibTV 未授予预期的只读账号权限", HTTPStatus.BAD_GATEWAY, stage="token", kind="scope_mismatch")


class LibTVAccounts:
    def __init__(self, directory: Path, *, http_client_factory=None, page=PAGE, scopes=(READ_SCOPE,),
                 origin=OPERATOR_ORIGIN, expected_subject=None):
        self.directory = directory
        self.path = directory / "accounts.json"
        self.lock = threading.RLock()
        self.slot_locks = {slot: threading.Lock() for slot in SLOTS}
        self.pending = {}
        self.scopes = tuple(scopes)
        self.origin = origin
        self.expected_subject = expected_subject
        self.redirect_path = page + "/oauth/{issuer_hash}/callback"
        self.callback = self.redirect_path.format(issuer_hash=issuer_hash(ISSUER))
        self.steps = OAuthSteps()
        self.context = StepContext(
            server_url=MCP_URL,
            client_name="Video Analyzer 4003 - " + ("LibTV Accounts" if page == PAGE else "LibTV Production"),
            http_client_factory=http_client_factory,
            settings=ServerSettings(
                issuer=ISSUER,
                resource=MCP_URL,
                scopes=list(self.scopes),
                redirect_uri=origin + self.redirect_path,
                token_timeout=12,
            ),
        )

    def _read(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def _save(self, slot, account):
        # Match the project's private, atomic Buffer credential storage.
        with self.lock:
            accounts = self._read()
            accounts[str(slot)] = account
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.directory.chmod(0o700)
            fd, temporary = tempfile.mkstemp(dir=self.directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(accounts, stream, ensure_ascii=False)
                os.replace(temporary, self.path)
            finally:
                Path(temporary).unlink(missing_ok=True)

    @staticmethod
    def _status(account):
        if account is None:
            return "unconnected"
        if not account["tokens"] or account["status"] == "expired" or Tokens.model_validate(account["tokens"]).expired:
            return "expired"
        return account["status"]

    def _active_pending(self, slot):
        """Return the live attempt while holding self.lock."""
        current = self.pending.get(slot)
        if current and current[1].expires_at <= time.time():
            del self.pending[slot]
            return None
        return current

    def public_accounts(self, browser=None):
        with self.lock:
            accounts = self._read()
            result = []
            for slot in SLOTS:
                account = accounts.get(str(slot))
                current = self._active_pending(slot)
                authorization = None
                if current:
                    authorization = "in_progress" if current[0] == browser else "other_session"
                result.append({
                    "slot": slot,
                    "identity": account["identity"] if account else None,
                    "status": self._status(account),
                    "refreshed_at": account["refreshed_at"] if account else None,
                    "authorization": authorization,
                    "general_credits": None,
                    "video_credits": None,
                })
            return result

    async def begin(self, slot, browser, *, restart=False, origin=None):
        origin = origin or self.origin
        with self.slot_locks[slot]:
            with self.lock:
                account = self._read().get(str(slot))
                current = self._active_pending(slot)
                if current:
                    if restart:
                        del self.pending[slot]
                    elif current[0] == browser:
                        return current[1].url
                    else:
                        raise PoolError("该账号正在另一浏览器授权", HTTPStatus.CONFLICT)
            discovery = await self.steps.discover(self.context)
            server = discovery.authorization_server
            if (
                server.issuer.rstrip("/") != ISSUER.rstrip("/")
                or server.authorization_endpoint != ISSUER + "authorize"
                or server.token_endpoint != ISSUER + "token"
                or server.registration_endpoint != ISSUER + "register"
            ):
                raise PoolError("LibTV 官方 OAuth 元数据已变更，暂不能发起授权", HTTPStatus.BAD_GATEWAY)
            existing = Tokens.model_validate(account["tokens"]).client if account and account["tokens"] else None
            if origin != OPERATOR_ORIGIN:
                existing = None  # A registered client is reusable only with its original redirect URI.
            if existing and existing.client_secret_expires_at and existing.client_secret_expires_at <= time.time():
                existing = None
            settings = replace(self.context.settings, redirect_uri=origin + self.redirect_path)
            context = replace(self.context, settings=settings, reusable_client=existing)
            client = await self.steps.get_client(context, discovery, list(self.scopes))
            pending = await self.steps.start_authorization(context, discovery, client, list(self.scopes))
            with self.lock:
                self.pending[slot] = (browser, pending, context, origin)
            return pending.url

    def cancel(self, slot, browser):
        with self.slot_locks[slot], self.lock:
            current = self._active_pending(slot)
            if current is None:
                return False
            if current[0] != browser:
                raise PoolError("请在发起授权的浏览器中取消，或在此重新发起", HTTPStatus.CONFLICT)
            del self.pending[slot]
            return True

    async def complete(self, browser, callback_query):
        state = parse_qs(callback_query, max_num_fields=12).get("state", [])
        with self.lock:
            match = next(
                ((slot, current) for slot, current in self.pending.items()
                 if current[0] == browser and state == [current[1].state]),
                None,
            )
        if match is None:
            raise PoolError("此授权链接已失效，请返回账号池重新发起", stage="callback", kind="browser_or_state")
        slot, current = match
        with self.slot_locks[slot]:
            with self.lock:
                if self._active_pending(slot) is not current:
                    raise PoolError("此授权链接已失效，请返回账号池重新发起", stage="callback", kind="browser_or_state")
                del self.pending[slot]
            _, pending, context, origin = current
            try:
                tokens = await self.steps.finish_authorization(
                    context, pending, origin + self.callback + "?" + callback_query
                )
            except AuthorizationFailedError as exc:
                if exc.reason not in TOKEN_REFUSALS:
                    raise
                raise _upstream_failure("token", exc) from None
            except (OAuthError, httpx2.HTTPError) as exc:
                raise _upstream_failure("token", exc) from None
            self._require_tokens(tokens)
            try:
                subject, identity = await self._identity(tokens)
            except IdentityRejected as exc:
                raise _upstream_failure(exc.stage, exc) from None
            try:
                self._bind(slot, subject, identity, tokens)
            except (OSError, json.JSONDecodeError):
                raise PoolError(
                    "LibTV 身份已核验，但账号记录保存失败，请联系开发版管理员",
                    HTTPStatus.INTERNAL_SERVER_ERROR, stage="store", kind="storage_error",
                ) from None

    def _require_tokens(self, tokens):
        if self.scopes == (READ_SCOPE,):
            _require_read_tokens(tokens)
        elif set(tokens.scopes) != set(self.scopes):
            raise PoolError("LibTV 未授予所需制作权限，请检查授权页", HTTPStatus.BAD_GATEWAY,
                            stage="token", kind="scope_mismatch")

    def _bind(self, slot, subject, identity, tokens):
        expected = self.expected_subject(slot) if self.expected_subject else None
        if expected and subject != expected:
            raise PoolError("请在 LibTV 登录此账号位现有的官方账号", HTTPStatus.CONFLICT,
                            stage="identity", kind="binding_conflict")
        with self.lock:
            accounts = self._read()
            previous = accounts.get(str(slot))
            if previous and previous["subject"] != subject:
                raise PoolError("登录身份与该账号位不一致，请切换为原 LibTV 账号", HTTPStatus.CONFLICT)
            if any(key != str(slot) and item["subject"] == subject for key, item in accounts.items()):
                raise PoolError("此身份已授权，请在原账号位重新连接", HTTPStatus.CONFLICT)
            self._save(slot, {
                "subject": subject,
                "identity": identity,
                "grant_id": secrets.token_hex(16) if self.scopes != (READ_SCOPE,) else secrets.token_urlsafe(24),
                "status": "connected",
                "refreshed_at": datetime.now(timezone.utc).isoformat(),
                "tokens": tokens.model_dump(mode="json", exclude={"extra"}),
            })

    async def _identity(self, tokens):
        transport = self.context.http_client_factory
        stage = "mcp_init"
        tool = "doctor"
        try:
            async with asyncio.timeout(15):
                http = transport() if transport else httpx2.AsyncClient(timeout=10, trust_env=False)
                async with http:
                    http.auth = BearerAuth(tokens.access_token)
                    # LibTV uses the session-based initialize handshake.
                    async with Client(streamable_http_client(MCP_URL, http_client=http), mode="legacy") as client:
                        stage = "identity"
                        try:
                            result = await client.call_tool(tool, {})
                        except MCPError as exc:
                            if exc.code not in {-32601, -32602}:
                                raise
                            tool = "account_user"
                            result = await client.call_tool(tool, {})
            return _account_identity(result, from_doctor=tool == "doctor")
        except AuthorizationRequiredError:
            raise IdentityRejected(stage) from None
        except ExceptionGroup as exc:
            rejected, remainder = exc.split(AuthorizationRequiredError)
            if rejected and remainder is None:
                raise IdentityRejected(stage) from None
            raise _upstream_failure(stage, exc) from None
        except (MCPError, OAuthError, httpx2.HTTPError, TimeoutError, ValueError) as exc:
            raise _upstream_failure(stage, exc) from None

    async def refresh(self, slot):
        with self.slot_locks[slot]:
            with self.lock:
                account = self._read().get(str(slot))
            if not account or not account["tokens"]:
                raise PoolError("请先连接 LibTV 账号", HTTPStatus.CONFLICT)
            tokens = Tokens.model_validate(account["tokens"])
            try:
                if tokens.expires_soon and tokens.refresh_token:
                    tokens = await self.steps.refresh(self.context, tokens)
                    self._require_tokens(tokens)
                    # Save a rotated token before the read-only identity call, which may time out.
                    account.update(status="unknown", tokens=tokens.model_dump(mode="json", exclude={"extra"}))
                    self._save(slot, account)
                if tokens.expired:
                    raise AuthorizationRequiredError()
                subject, identity = await self._identity(tokens)
            except AuthorizationRequiredError:
                self._save(slot, {**account, "status": "expired"})
                return
            except Exception:
                self._save(slot, {**account, "status": "unknown"})
                raise
            if subject != account["subject"]:
                self._save(slot, {**account, "status": "expired", "tokens": None})
                raise PoolError("LibTV 返回的身份与已绑定账号不一致，请重新连接", HTTPStatus.CONFLICT)
            self._save(slot, {
                **account, "identity": identity, "status": "connected",
                "refreshed_at": datetime.now(timezone.utc).isoformat(),
            })

    def pin(self, slot):
        """Capture the grant at selection time. Job runners must persist this ID."""
        with self.lock:
            account = self._read().get(str(slot))
            if self._status(account) != "connected":
                raise PoolError("请先连接并刷新该账号", HTTPStatus.CONFLICT)
            return account["grant_id"]

    def subject_for_slot(self, slot):
        with self.lock:
            account = self._read().get(str(slot))
            return account["subject"] if account else None

    def tokens_for_binding(self, grant_id):
        """Resolve a job's captured grant without falling back to another grant or slot."""
        with self.lock:
            for account in self._read().values():
                if account["grant_id"] == grant_id and self._status(account) == "connected":
                    return Tokens.model_validate(account["tokens"])
        raise PoolError("原授权已失效，请重新选择账号", HTTPStatus.CONFLICT)


def _operator(handler):
    return (
        handler.client_address[0] in {"127.0.0.1", "::1"}
        and handler.headers.get_all("Host") == [OPERATOR_HOST]
        and not any(header in handler.headers for header in
                    ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP"))
    )


def _reply(handler, status, payload=None, *, location=None, cookie=None, html=False):
    if html:
        body = payload.encode("utf-8")
    else:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Security-Policy", "frame-ancestors 'none'")
    handler.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if location:
        handler.send_header("Location", location)
    if cookie:
        handler.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Lax")
    handler.end_headers()
    handler.wfile.write(body)


def handle(handler, parsed, pool, render_page):
    path = parsed.path
    if path != PAGE and path != API and not path.startswith((PAGE + "/", API + "/")):
        return False
    private = _operator(handler)
    try:
        cookies = SimpleCookie(handler.headers.get("Cookie", ""))
    except CookieError:
        cookies = {}
    browser = cookies[COOKIE].value if COOKIE in cookies else ""
    if path == PAGE and handler.command == "GET":
        _reply(handler, HTTPStatus.OK, render_page(private), html=True,
               cookie=secrets.token_urlsafe(32) if private and not browser else None)
        return True
    if not private or not browser or (
        handler.command == "POST" and handler.headers.get_all("Origin") != [OPERATOR_ORIGIN]
    ):
        _reply(handler, HTTPStatus.FORBIDDEN, {"error": "请通过开发版 SSH 转发入口操作"})
        return True
    try:
        if path == CALLBACK and handler.command == "GET":
            asyncio.run(pool.complete(browser, parsed.query))
            _reply(handler, HTTPStatus.SEE_OTHER, location=PAGE)
        elif path == API and handler.command == "GET":
            _reply(handler, HTTPStatus.OK, {"accounts": pool.public_accounts(browser)})
        elif handler.command == "POST" and (route := re.fullmatch(API + r"/([12])/(authorize|restart|cancel|refresh|select)", path)):
            slot, action = int(route[1]), route[2]
            if action in {"authorize", "restart"}:
                url = asyncio.run(pool.begin(slot, browser, restart=action == "restart"))
                result = {"authorization_url": url, "accounts": pool.public_accounts(browser)}
            elif action == "cancel":
                result = {"cancelled": pool.cancel(slot, browser), "accounts": pool.public_accounts(browser)}
            elif action == "refresh":
                asyncio.run(pool.refresh(slot))
                result = {"accounts": pool.public_accounts(browser)}
            else:
                result = {"binding": pool.pin(slot)}
            _reply(handler, HTTPStatus.OK, result)
        else:
            _reply(handler, HTTPStatus.NOT_FOUND, {"error": "未找到 LibTV 入口"})
    except (PoolError, OAuthError, MCPError, ValueError, OSError, ExceptionGroup, httpx2.HTTPError) as exc:
        if isinstance(exc, PoolError):
            status, message = exc.status, str(exc)
        elif isinstance(exc, AuthorizationFailedError) and exc.reason == "access_denied":
            status, message = HTTPStatus.BAD_REQUEST, "LibTV 授权已取消，请返回账号池重新连接"
        elif isinstance(exc, AuthorizationFailedError) or (path == CALLBACK and isinstance(exc, ValueError)):
            status, message = HTTPStatus.BAD_REQUEST, "授权未完成，请回到账号池重新连接"
        elif isinstance(exc, OAuthError) and exc.reason in {"registration_not_supported", "registration_refused"}:
            status, message = HTTPStatus.BAD_GATEWAY, "LibTV 拒绝注册项目 OAuth 客户端，请确认项目回调已获支持"
        else:
            status, message = HTTPStatus.BAD_GATEWAY, "LibTV 授权或状态检查失败，请稍后重试"
        if path == CALLBACK:
            # Only fixed categories and status codes enter the log. The callback query and upstream bodies are sensitive.
            stage = getattr(exc, "stage", None) or "callback"
            kind = getattr(exc, "kind", None) or (
                "provider_denied" if isinstance(exc, AuthorizationFailedError) and exc.reason == "access_denied"
                else "invalid_callback" if status == HTTPStatus.BAD_REQUEST
                else "binding_conflict" if status == HTTPStatus.CONFLICT
                else "unknown_error"
            )
            handler.log_message("LibTV callback failed stage=%s kind=%s status=%s upstream=%s",
                                stage, kind, status.value, getattr(exc, "upstream", None) or "-")
            _reply(handler, status, f'<meta charset="utf-8"><p>{escape(message)}</p><a href="{PAGE}">返回 LibTV 账号池</a>', html=True)
        else:
            _reply(handler, status, {"error": message})
    return True
