"""Exercise the official MCP OAuth client against a local in-memory provider."""

import asyncio
import base64
import hashlib
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
from mcp.client.oauth import AuthorizationFailedError

import libtv_accounts as libtv


class Provider:
    def __init__(self):
        self.clients = {}
        self.codes = {}
        self.access = {}
        self.revoked = set()
        self.tool_calls = []
        self.reject_discover = False
        self.token_failure = None
        self.initialize_failure = False
        self.account_available = True
        self.doctor_has_id = True
        self.doctor_layout = "legacy"
        self.doctor_available = True
        self.invalid_active_accounts = None

    def http(self):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.respond))

    def respond(self, request):
        assert request.url.host == "mcp.liblib.tv"
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx2.Response(200, json={"resource": libtv.MCP_URL, "authorization_servers": [libtv.ISSUER]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx2.Response(200, json={
                "issuer": libtv.ISSUER,
                "authorization_endpoint": libtv.ISSUER + "authorize",
                "token_endpoint": libtv.ISSUER + "token",
                "registration_endpoint": libtv.ISSUER + "register",
                "token_endpoint_auth_methods_supported": ["none"],
                "code_challenge_methods_supported": ["S256"],
                "scopes_supported": [libtv.READ_SCOPE, "libtv:task:write"],
            })
        if path == "/register":
            metadata = json.loads(request.content)
            assert metadata["scope"] == libtv.READ_SCOPE
            assert metadata["redirect_uris"] == [libtv.OPERATOR_ORIGIN + libtv.CALLBACK]
            client_id = f"mock-client-{len(self.clients) + 1}"
            self.clients[client_id] = metadata
            return httpx2.Response(201, json={"client_id": client_id, "token_endpoint_auth_method": "none"})
        if path == "/token":
            form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
            assert form["client_id"] in self.clients
            assert form["resource"] == libtv.MCP_URL
            if self.token_failure == "network":
                raise httpx2.ConnectError("private upstream network detail")
            if self.token_failure == "refused":
                return httpx2.Response(400, json={"error": "invalid_grant", "error_description": "private token detail"})
            if form["grant_type"] == "authorization_code":
                subject, challenge = self.codes.pop(form["code"])
                digest = hashlib.sha256(form["code_verifier"].encode()).digest()
                assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == challenge
                assert form["redirect_uri"] == libtv.OPERATOR_ORIGIN + libtv.CALLBACK
            else:
                assert form["grant_type"] == "refresh_token"
                subject = form["refresh_token"].removeprefix("refresh-")
                if subject in self.revoked:
                    return httpx2.Response(400, json={"error": "invalid_grant"})
            token = f"access-{subject}-{len(self.access)}"
            self.access[token] = subject
            return httpx2.Response(200, json={
                "access_token": token, "refresh_token": "refresh-" + subject,
                "token_type": "Bearer", "expires_in": 3600, "scope": libtv.READ_SCOPE,
            })
        assert path == "/mcp"
        subject = self.access.get(request.headers.get("Authorization", "").removeprefix("Bearer "))
        if not subject or subject in self.revoked:
            return httpx2.Response(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token", '
                 f'resource_metadata="{libtv.ISSUER}.well-known/oauth-protected-resource/mcp"'})
        assert request.method == "POST"
        rpc = json.loads(request.content)
        method = rpc["method"]
        if method == "server/discover":
            if self.reject_discover:
                raise httpx2.RemoteProtocolError("legacy gateway closed the unsupported probe")
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"],
                 "error": {"code": -32601, "message": "Method not found"}})
        if method == "initialize":
            if self.initialize_failure:
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"],
                     "error": {"code": -32603, "message": "private initialization detail"}})
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "LibTV fixture", "version": "1"}}
        elif method == "notifications/initialized":
            return httpx2.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": name, "inputSchema": {"type": "object"}}
                                for name in ("account_user", "doctor")]}
        else:
            assert method == "tools/call"
            name = rpc["params"]["name"]
            assert name in {"account_user", "doctor"}
            self.tool_calls.append(subject)
            profile = {"userId": subject, "phone": "18001234567"}
            if name == "doctor":
                if not self.doctor_available:
                    return httpx2.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"],
                         "error": {"code": -32601, "message": "private tool detail"}})
                result = self.doctor_reply(subject, profile)
            elif self.account_available:
                result = {"content": [], "structuredContent": profile}
            else:
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"],
                     "error": {"code": -32601, "message": "private tool detail"}})
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": result})

    def doctor_reply(self, subject, profile):
        if self.doctor_layout == "legacy":
            if not self.doctor_has_id:
                del profile["userId"]
            return {"content": [], "structuredContent": {"status": "ready", "account": profile}}
        active_id = {"first": 101, "second": 102}[subject]
        selected = {"accountId": active_id, "accountName": "180****4567", "accountType": 1, "isActive": True}
        entries = [{"accountId": 90, "accountName": "181****0000", "isActive": False}]
        if self.invalid_active_accounts != "missing":
            entries.append(selected)
        if self.invalid_active_accounts == "duplicate":
            entries.append({**selected, "accountName": "182****5555"})
        payload = {
            "status": "ready", "executionAdmission": {},
            "identity": {
                "userId": 450, "nickname": "fixture display name", "activeAccountId": active_id,
                "activeTeamId": 0, "accounts": {"accounts": entries},
            },
        }
        result = {"content": [{"type": "text", "text": "doctor succeeded"},
                              {"type": "text", "text": json.dumps(payload)}]}
        if self.doctor_layout != "text":
            result["structuredContent"] = payload
        return result


class AccountTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.provider = Provider()
        self.pool = libtv.LibTVAccounts(Path(directory) / "private", http_client_factory=self.provider.http)

    def prepare(self, slot, subject, browser="operator"):
        url = asyncio.run(self.pool.begin(slot, browser))
        parameters = parse_qs(urlsplit(url).query)
        self.assertEqual(parameters["scope"], [libtv.READ_SCOPE])
        self.assertEqual(parameters["resource"], [libtv.MCP_URL])
        self.assertEqual(parameters["code_challenge_method"], ["S256"])
        code = "code-" + parameters["state"][0]
        self.provider.codes[code] = (subject, parameters["code_challenge"][0])
        return urlencode({"code": code, "state": parameters["state"][0]})

    def authorize(self, slot, subject):
        query = self.prepare(slot, subject)
        asyncio.run(self.pool.complete("operator", query))

    def test_two_slots_selection_and_reauthorization(self):
        query_first = self.prepare(1, "first")
        query_second = self.prepare(2, "second", browser="second-browser")
        asyncio.run(self.pool.complete("operator", query_first))
        first = self.pool.pin(1)
        asyncio.run(self.pool.complete("second-browser", query_second))
        second = self.pool.pin(2)
        self.assertEqual(len(self.provider.clients), 2)
        self.assertEqual(self.pool.tokens_for_binding(first).refresh_token, "refresh-first")
        self.assertEqual(self.pool.tokens_for_binding(second).refresh_token, "refresh-second")
        with self.assertRaisesRegex(libtv.PoolError, "身份"):
            self.authorize(1, "second")
        self.assertEqual(self.pool.pin(1), first)
        self.authorize(1, "first")
        self.assertEqual(len(self.provider.clients), 2)
        self.assertNotEqual(self.pool.pin(1), first)
        with self.assertRaises(libtv.PoolError):
            self.pool.tokens_for_binding(first)
        self.assertEqual(self.pool.pin(2), second)
        accounts = self.pool.public_accounts()
        self.assertEqual([account["identity"] for account in accounts], ["180****4567", "180****4567"])
        for account in accounts:
            self.assertIsNone(account["general_credits"])
            self.assertIsNone(account["video_credits"])
            self.assertTrue(account["refreshed_at"])
            self.assertNotIn("tokens", account)
        self.assertNotIn("18001234567", self.pool.path.read_text(encoding="utf-8"))
        self.assertEqual(self.pool.path.stat().st_mode & 0o777, 0o600)

    def test_rotate_expire_and_reconnect_only_one_slot(self):
        self.authorize(1, "first")
        self.authorize(2, "second")
        first = self.pool.pin(1)
        second = self.pool.pin(2)
        original = self.pool.tokens_for_binding(first).access_token
        account = self.pool._read()["1"]
        account["tokens"]["expires_at"] = time.time() - 1
        self.pool._save(1, account)
        asyncio.run(self.pool.refresh(1))
        self.assertNotEqual(self.pool.tokens_for_binding(first).access_token, original)
        self.provider.revoked.add("first")
        asyncio.run(self.pool.refresh(1))
        self.assertEqual(self.pool.public_accounts()[0]["status"], "expired")
        self.assertEqual(self.pool.pin(2), second)
        self.provider.revoked.clear()
        self.authorize(1, "first")
        self.assertEqual(self.pool.public_accounts()[0]["status"], "connected")

    def test_duplicate_account_does_not_fill_second_slot(self):
        self.authorize(1, "first")
        first = self.pool.pin(1)
        with self.assertRaisesRegex(libtv.PoolError, "已授权"):
            self.authorize(2, "first")
        self.assertEqual(self.pool.public_accounts()[1]["status"], "unconnected")
        self.assertEqual(self.pool.pin(1), first)

    def test_callback_needs_matching_browser_state_and_single_use(self):
        query = self.prepare(1, "first")
        with self.assertRaises(libtv.PoolError):
            asyncio.run(self.pool.complete("different-browser", query))
        with self.assertRaises(libtv.PoolError):
            asyncio.run(self.pool.complete("operator", "code=ignored&state=bad"))
        with self.assertRaises(AuthorizationFailedError):
            asyncio.run(self.pool.complete("operator", query + "&iss=https%3A%2F%2Fexample.org"))
        self.assertFalse(self.pool.path.exists())
        query = self.prepare(1, "first")
        asyncio.run(self.pool.complete("operator", query))
        with self.assertRaises(libtv.PoolError):
            asyncio.run(self.pool.complete("operator", query))

    def test_pending_http_actions_isolate_sessions_and_preserve_existing_account(self):
        self.authorize(1, "first")
        binding = self.pool.pin(1)
        request, _ = self.http_gateway()
        host = {"Host": libtv.OPERATOR_HOST}
        own = {**host, "Cookie": libtv.COOKIE + "=owner", "Origin": libtv.OPERATOR_ORIGIN}
        other = {**host, "Cookie": libtv.COOKIE + "=other", "Origin": libtv.OPERATOR_ORIGIN}

        def act(action, headers=own, expected=200):
            status, body, _ = request("POST", libtv.API + "/2/" + action, **headers)
            self.assertEqual(status, expected)
            return json.loads(body)

        def attempt(query):
            state = query["state"][0]
            return libtv.CALLBACK + "?" + urlencode({"state": state, "code": "synthetic"})

        def parameters(result):
            return parse_qs(urlsplit(result["authorization_url"]).query)

        first = act("authorize")
        self.assertEqual(first["accounts"][1]["authorization"], "in_progress")
        self.assertEqual(parameters(first), parameters(act("authorize")))
        status, body, _ = request("GET", libtv.API, **other)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["accounts"][1]["authorization"], "other_session")
        self.assertNotIn("authorization_url", act("authorize", other, 409))
        self.assertEqual(act("restart", {**other, "Origin": "https://example.org"}, 403)["error"],
                         "请通过开发版 SSH 转发入口操作")
        act("cancel", other, 409)

        restarted = parameters(act("restart"))
        self.assertNotEqual(restarted["state"], parameters(first)["state"])
        self.assertNotEqual(restarted["code_challenge"], parameters(first)["code_challenge"])
        self.assertEqual(request("GET", attempt(parameters(first)), **own)[0], 400)

        takeover = parameters(act("restart", other))
        self.assertNotEqual(takeover["state"], restarted["state"])
        self.assertEqual(request("GET", attempt(restarted), **own)[0], 400)
        self.assertEqual(request("GET", attempt(takeover), **own)[0], 400)
        self.assertEqual(parameters(act("authorize", other)), takeover)
        self.assertTrue(act("cancel", other)["cancelled"])
        self.assertFalse(act("cancel", other)["cancelled"])
        self.assertEqual(request("GET", attempt(takeover), **other)[0], 400)
        self.assertEqual(self.pool.pin(1), binding)
        self.assertEqual(self.pool.public_accounts()[1]["status"], "unconnected")

    def test_expired_pending_link_is_rejected_and_does_not_block_other_session(self):
        self.authorize(1, "first")
        binding = self.pool.pin(1)
        query = self.prepare(1, "first")
        owner, pending = self.pool.pending[1]
        self.pool.pending[1] = (owner, pending.model_copy(update={"expires_at": time.time() - 1}))
        with self.assertRaises(libtv.PoolError):
            asyncio.run(self.pool.complete(owner, query))
        self.assertEqual(self.pool.pin(1), binding)
        new_query = self.prepare(1, "first", browser="new-session")
        self.assertNotEqual(parse_qs(query)["state"], parse_qs(new_query)["state"])
        self.assertEqual(self.pool.public_accounts("new-session")[0]["authorization"], "in_progress")
        self.assertEqual(self.pool.public_accounts()[0]["status"], "connected")

    def http_gateway(self):
        pool = self.pool
        logs = []

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                libtv.handle(self, urlsplit(self.path), pool, lambda private: str(private))

            do_GET = do_POST = handle_request

            def log_request(self, *args):
                pass

            def log_message(self, message, *args):
                logs.append(message % args)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        connection = HTTPConnection(*server.server_address, timeout=2)
        self.addCleanup(connection.close)

        def request(method, path, **headers):
            connection.request(method, path, headers=headers)
            response = connection.getresponse()
            return response.status, response.read(), response.headers

        return request, logs

    def test_http_rejects_lan_forwarded_and_cross_origin_requests(self):
        request, _ = self.http_gateway()
        self.assertEqual(request("GET", libtv.PAGE)[1], b"False")
        self.assertEqual(request("GET", libtv.API)[0], 403)
        host = {"Host": libtv.OPERATOR_HOST}
        status, body, headers = request("GET", libtv.PAGE, **host)
        self.assertEqual((status, body), (200, b"True"))
        host["Cookie"] = headers["Set-Cookie"].split(";")[0]
        self.assertEqual(request("GET", libtv.API, **host)[0], 200)
        self.assertEqual(request("GET", libtv.API, **host, **{"X-Forwarded-For": "127.0.0.1"})[0], 403)
        self.assertEqual(request("POST", libtv.API + "/1/authorize", **host, Origin="https://example.org")[0], 403)
        self.assertEqual(request("POST", libtv.API + "/1/select", **host, Origin=libtv.OPERATOR_ORIGIN)[0], 409)
        self.assertFalse(self.provider.clients)

    def test_normal_http_callback_on_legacy_remote(self):
        self.provider.reject_discover = True
        request, logs = self.http_gateway()
        host = {"Host": libtv.OPERATOR_HOST, "Cookie": libtv.COOKIE + "=operator"}
        query = self.prepare(1, "first")
        status, _, headers = request("GET", libtv.CALLBACK + "?" + query, **host)
        self.assertEqual((status, headers["Location"]), (303, libtv.PAGE))
        self.assertEqual(self.pool.public_accounts()[0]["status"], "connected")
        self.assertEqual(self.pool.public_accounts()[1]["status"], "unconnected")
        self.assertFalse(logs)

    def test_doctor_binds_the_active_account_from_structured_and_text_results(self):
        self.provider.account_available = False
        self.provider.doctor_layout = "structured"
        self.authorize(1, "first")
        self.provider.doctor_layout = "text"
        self.authorize(2, "second")
        self.assertEqual([self.pool._read()[str(slot)]["subject"] for slot in libtv.SLOTS], ["101", "102"])
        self.assertEqual([slot["identity"] for slot in self.pool.public_accounts()], ["180****4567", "180****4567"])
        self.authorize(1, "first")
        self.assertEqual(self.pool._read()["2"]["subject"], "102")

    def test_doctor_rejects_missing_or_ambiguous_active_account(self):
        self.provider.doctor_layout = "structured"
        for shape in ("missing", "duplicate"):
            with self.subTest(shape=shape):
                self.provider.invalid_active_accounts = shape
                with self.assertRaises(libtv.PoolError) as caught:
                    self.authorize(1, "first")
                self.assertEqual(caught.exception.kind, "active_account_unmatched")
                self.assertFalse(self.pool.path.exists())

    def test_legacy_account_tool_is_used_only_if_doctor_is_unavailable(self):
        self.provider.doctor_available = False
        self.authorize(1, "first")
        self.assertEqual(self.pool._read()["1"]["subject"], "first")

    def test_callback_failures_distinguish_stage_and_hide_sensitive_details(self):
        request, logs = self.http_gateway()
        host = {"Host": libtv.OPERATOR_HOST, "Cookie": libtv.COOKIE + "=operator"}

        def callback(kind, stage, response_status):
            query = self.prepare(1, "first")
            status, body, _ = request("GET", libtv.CALLBACK + "?" + query, **host)
            self.assertEqual(status, response_status)
            self.assertIn(f"stage={stage} kind={kind}", logs[-1])
            self.assertNotIn("private", logs[-1])
            self.assertNotIn(b"private", body)
            for value in parse_qs(query).values():
                self.assertNotIn(value[0], logs[-1])
                self.assertNotIn(value[0].encode(), body)
            self.assertFalse(self.pool.path.exists())

        self.provider.token_failure = "refused"
        callback("token_refused", "token", 502)
        self.provider.token_failure = "network"
        callback("network", "token", 502)
        self.provider.token_failure = None
        self.provider.initialize_failure = True
        callback("rpc", "mcp_init", 502)
        self.provider.initialize_failure = False
        self.provider.doctor_has_id = False
        callback("stable_id_missing", "identity", 502)
        self.provider.doctor_has_id = True
        with patch.object(self.pool, "_save", side_effect=PermissionError("private storage path")):
            callback("storage_error", "store", 500)


if __name__ == "__main__":
    unittest.main()
