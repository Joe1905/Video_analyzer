#!/usr/bin/env python3
import json
import os
import socket
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import web_app
from chat_session import ChatStore


def start_server(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def free_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return str(reservation.getsockname()[1])


def test_quota_chat():
    quota_values = iter([72, 39, 0, {"isError": True, "structuredContent": {"remainingUnits": 0}},
                         {"structuredContent": {"billing": {"remainingUnits": 888}}}, 18, 17])
    tool_calls = []
    model_calls = []
    quota_listed = True
    release_first_quota = Event()
    business = {
        "查关键词 coffee maker 的搜索量": ("sellersprite__keyword_batch_info", "keyword.batch_info", {"keywords": ["coffee maker"]}),
        "查下额度，顺便查美区 ASIN B0FBVL7SG7 的商品详情": ("sellersprite__asin_detail", "asin.detail", {"asins": ["B0FBVL7SG7"]}),
        "MCP 还剩多少次": ("fastmoss__product_search", "product_search", {"keyword": "sample"}),
    }

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/chat/completions":
                question = [message["content"] for message in payload["messages"] if message["role"] == "user"][-1]
                model_calls.append(question)
                name, _, args = business[question]
                if any(message["role"] == "tool" for message in payload["messages"]):
                    message = {"role": "assistant", "content": "模拟业务查询完成。"}
                else:
                    allowed = {tool["function"]["name"] for tool in payload["tools"] or []}
                    assert name in allowed, (name, allowed)
                    message = {"role": "assistant", "tool_calls": [{
                        "id": "mock-call", "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
                    }]}
                return web_app.json_response(self, 200, {"choices": [{"message": message}]})

            seller = self.path == "/v2/mcp"
            method = payload["method"]
            assert self.headers.get("secret-key") == "test-only" if seller else "api_key=test-only" in self.path
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = {"protocolVersion": payload["params"]["protocolVersion"]}
            elif method == "tools/list":
                names = ["keyword.batch_info", "asin.detail"] if seller else ["product_search"]
                result = {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in names]}
                if seller and quota_listed:
                    result["tools"].append({"name": "quota_remaining", "description": "Free, no quota charged.",
                                            "inputSchema": {"type": "object", "properties": {}}})
            else:
                assert method == "tools/call"
                name = payload["params"]["name"]
                args = payload["params"]["arguments"]
                tool_calls.append((name, args))
                if name == "quota_remaining":
                    value = next(quota_values)
                    if value == 72:
                        assert release_first_quota.wait(timeout=10)
                    result = value if isinstance(value, dict) else {"structuredContent": {
                        "remainingUnits": value, "limitedByMainBalance": False, "billing": {"chargedUnits": 0},
                    }}
                else:
                    result = {"structuredContent": {"asin": "B0FBVL7SG7", "searchVolume": 200},
                              "content": [{"type": "text", "text": '{"items":[{"product_id":"1","title":"sample"}]}'}]}
            web_app.json_response(self, 200, {"jsonrpc": "2.0", "id": payload["id"], "result": result})

    upstream, upstream_url = start_server(Upstream)
    web, web_url = start_server(web_app.Handler)
    try:
        with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
            data = Path(directory)
            stores = {provider: ChatStore(data / f"{provider}.json") for provider in web_app.CHAT_PROVIDERS}
            env = {
                "SELLERSPRITE_MCP_URL": upstream_url + "/v2/mcp", "SELLERSPRITE_SECRET_KEY": "test-only",
                "FASTMOSS_MCP_URL": upstream_url + "/mcp", "FASTMOSS_MCP_API_KEY": "test-only",
                "SELLERSPRITE_CHAT_PORT": free_port(), "FASTMOSS_CHAT_PORT": free_port(),
                "SELLERSPRITE_CACHE_TTL_SECONDS": "3600", "MCP_TOOL_CACHE_DIR": str(data / "cache"),
                "API_CACHE_DB": str(data / "api_cache.sqlite"),
                "DEEPSEEK_API_URL": upstream_url, "DEEPSEEK_API_KEY": "",
                "SELLERSPRITE_OFFICIAL_SKILL_ENABLED": "1", "FASTMOSS_OFFICIAL_SKILL_ENABLED": "1",
            }
            configs = {name: {**config, "data_dir": data / name} for name, config in web_app.MCP_CHAT_CONFIGS.items()}
            with (patch.dict(os.environ, env), patch.object(web_app, "chat_provider_stores", stores),
                  patch.object(web_app, "MCP_CHAT_CONFIGS", configs), patch.object(web_app, "MCP_TOOL_CACHE", {}),
                  patch.object(web_app.sociavault_mcp, "request", return_value={"tools": []}),
                  patch.object(web_app, "load_official_sellersprite_skill_prompt", return_value="Test SellerSprite skills"),
                  patch.object(web_app, "load_official_fastmoss_skill_prompt", return_value="Test FastMoss skills"),
                  patch.object(web_app, "record_api_call")):
                browser = playwright.chromium.launch(args=["--no-sandbox"])
                page = browser.new_page()
                # Keep Chromium's requests local, including remote font and script URLs in the template.
                page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(web_url + "/") else route.abort())

                def ask(question):
                    page.locator("#input").fill(question)
                    with page.expect_response(lambda response: response.url == web_url + "/api/chat/ask") as pending:
                        page.locator("#sendBtn").click()
                    response = pending.value
                    assert response.status == 202, response.text()
                    return response.json()["message"]

                try:
                    page.goto(web_url + "/amazon")
                    bubbles = page.locator("#messages .msg.assistant .bubble")
                    page.locator("#input").fill("查下额度")
                    with page.expect_request(lambda request: request.url == web_url + "/api/chat/ask"):
                        page.locator("#sendBtn").click()
                    page.locator("#input").fill("MCP 还剩多少次")
                    page.locator("#sendBtn").click()
                    expect(page.locator("#pendingPreview")).to_contain_text("MCP 还剩多少次")
                    release_first_quota.set()
                    expect(bubbles.filter(has_text="72 次")).to_be_visible()
                    expect(bubbles.last).to_contain_text("39 次")
                    for phrase, suffix, status in [
                        ("卖家精灵剩余次数", "0 次", "done"), ("卖家精灵剩余次数", "额度查询失败", "error"),
                        ("查下额度", "额度查询失败", "error"),
                    ]:
                        assert ask(phrase)["status"] == status
                        expect(bubbles.last).to_contain_text(suffix)
                    for remaining in [18, 17]:
                        result = page.request.post(web_url + "/amazon/mcp", data={
                            "jsonrpc": "2.0", "id": remaining, "method": "tools/call",
                            "params": {"name": "quota_remaining", "arguments": {}},
                        }).json()["result"]
                        assert result["structuredContent"]["remainingUnits"] == remaining and "_cache" not in result
                    assert tool_calls == [("quota_remaining", {})] * 7 and not model_calls, (tool_calls, model_calls)

                    quota_listed = False
                    bridge = web_app.MCP_CHAT_PROCESSES.pop("sellersprite")
                    bridge.terminate()
                    bridge.wait(timeout=5)
                    assert ask("查下额度")["status"] == "error"
                    expect(bubbles.last).to_contain_text("额度查询失败")
                    assert len(tool_calls) == 7 and not model_calls
                    print("Amazon quota chat: 72, 39, 0, tool error, missing number, missing tool; bridge: 18, 17; only quota_remaining({}) called", flush=True)

                    os.environ["DEEPSEEK_API_KEY"] = "test-only"
                    for question, (_, upstream_name, _) in business.items():
                        page.goto(web_url + ("/fastmoss" if upstream_name == "product_search" else "/amazon"))
                        page.locator("#newSession").click()
                        message = ask(question)
                        assert message["status"] == "pending"
                        page.wait_for_function(
                            """async id => {
                                const response = await fetch(api(`/api/chat/sessions/${S.sessionId}/messages`));
                                if (!response.ok) return false;
                                const data = await response.json();
                                return data.messages.some(message => message.id === id && message.status === 'done');
                            }""", arg=message["id"], polling=150, timeout=10000,
                        )
                        assert tool_calls[-1][0] == upstream_name and question in model_calls, (tool_calls, model_calls)
                    assert [name for name, _ in tool_calls[7:]] == ["keyword.batch_info", "asin.detail", "product_search"]
                    print("Business chat: SellerSprite keyword and product tools, FastMoss product tool", flush=True)
                finally:
                    browser.close()
                    for process in web_app.MCP_CHAT_PROCESSES.values():
                        process.terminate()
                        process.wait(timeout=5)
    finally:
        web.shutdown()
        upstream.shutdown()


if __name__ == "__main__":
    test_quota_chat()
