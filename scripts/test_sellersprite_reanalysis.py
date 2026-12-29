#!/usr/bin/env python3
"""Exercise the Amazon retry button and disk state with a local DeepSeek stub."""
import json
import os
import tempfile
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Event
from unittest.mock import patch

import requests
from playwright.sync_api import expect, sync_playwright

import web_app
from chat_session import ChatStore, load_sessions_from_disk
from test_sellersprite_quota_chat import start_server


def test_sellersprite_reanalysis():
    inbound = Event()
    release = Event()
    model_calls = []
    audit = []
    tool_name = "sellersprite__asin_detail"
    prediction_tool = "sellersprite__asin_prediction_sales"
    calls = [
        {"function": {"name": tool_name, "arguments": '{"asins":["B000000001"],"marketplace":"US"}'}},
        {"function": {"name": prediction_tool, "arguments": '{"asin":"B000000001","days":120}'}},
    ]
    results = [{"tool_name": tool_name, "result": {
        "ok": True, "data_state": "data", "enough_data": True,
        "tool_domain": "sellersprite", "tool_name": "asin_detail",
        "mcp_data": {"items": [{"asin": "B000000001", "title": "Test product", "price": 19.95}]},
    }}]
    prediction = {
        "ok": True, "tool_domain": "sellersprite", "tool_name": "asin_prediction_sales",
        "data_state": "empty", "enough_data": False, "evidence_observed": True,
        "mcp_data": {"error": {"code": "NOT_FOUND", "retryable": False}},
    }
    results.append({"tool_name": prediction_tool, "result": prediction})
    failed = {
        "id": "failed-answer", "role": "assistant", "status": "error", "content": "DeepSeek 500",
        "tool_calls": calls, "tool_results": [results[0], {
            "tool_name": prediction_tool, "result": {"ok": True, "enough_data": True, "summary": prediction},
        }], "created_at": 2,
    }
    question = {"id": "question", "role": "user", "content": "请分析旧问题中的商品", "created_at": 1}
    later = [
        {"id": "later-question", "role": "user", "content": "Later private question", "created_at": 3},
        {"id": "later-answer", "role": "assistant", "content": "Later private answer", "created_at": 4},
    ]

    class DeepSeekStub(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model_calls.append(payload)
            inbound.set()
            if not release.wait(timeout=15):
                return web_app.json_response(self, 500, {"error": "test did not release request"})
            web_app.json_response(self, 200, {"choices": [{
                "finish_reason": "stop", "message": {"role": "assistant", "content": "## 已完成\n\n已有售价 $19.95。"},
            }]})

    upstream, upstream_url = start_server(DeepSeekStub)
    server, url = start_server(web_app.Handler)
    try:
        with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
            store = ChatStore(Path(directory) / "sessions.json")
            store.sessions_file.write_text(json.dumps([
                {"id": "amazon__original", "messages": [question, failed, *later]},
                {"id": "amazon__other", "messages": [
                    {**question, "content": "Other session private question"},
                    {**failed, "id": "other-answer"},
                ]},
            ]), encoding="utf-8")
            load_sessions_from_disk(store)
            browser = playwright.chromium.launch(executable_path="/usr/bin/google-chrome-stable", args=["--no-sandbox"])
            page = browser.new_page()
            page.add_init_script("localStorage.setItem('videoAnalyzer.chat.sessionId.amazon','original')")
            endpoint = f"{url}/api/chat/reanalyze"
            request = {"provider": "amazon", "sessionId": "original", "messageId": failed["id"], "version": ""}
            env = {"DEEPSEEK_API_KEY": "test-only", "DEEPSEEK_API_URL": upstream_url}
            with (
                patch.dict(os.environ, env),
                patch.object(web_app, "chat_provider_stores", {"amazon": store}),
                patch.object(web_app, "legacy_mcp_sessions_path", return_value=None),
                patch.object(web_app, "build_tool_catalog", return_value={"domains": [], "selectionEnabled": False}),
                patch.object(web_app, "record_api_call", side_effect=lambda *args, **kw: audit.append(args)),
                patch.object(web_app, "execute_prefixed_tool", side_effect=AssertionError("unexpected tool call")) as tool,
            ):
                assert web_app.normalize_stored_chat_tool_results() == 2
                assert web_app.normalize_stored_chat_tool_results() == 0
                assert requests.post(endpoint, json={**request, "sessionId": "other"}, timeout=5).status_code == 404
                assert requests.post(endpoint, json={**request, "provider": "fastmoss"}, timeout=5).status_code == 400
                assert not model_calls
                page.goto(f"{url}/amazon")
                row = page.locator('[data-msg-id="failed-answer"]')
                expect(row).to_contain_text("DeepSeek 500")
                row.get_by_role("button", name="重新分析").click()
                assert inbound.wait(timeout=10)
                claimed = json.loads(store.sessions_file.read_text(encoding="utf-8"))[0]["messages"][1]
                assert claimed["status"] == "pending" and claimed["reanalysis_unconfirmed"]
                assert requests.post(endpoint, json=request, timeout=5).status_code == 409
                expect(row).to_contain_text("正在使用本轮已保存的查询结果重新分析")
                release.set()
                expect(row).to_contain_text("已有售价", timeout=12000)
                expect(page.locator('[data-msg-id="later-answer"]')).to_contain_text("Later private answer")
                assert requests.post(endpoint, json=request, timeout=5).status_code == 409
                page.reload()
                expect(row).to_contain_text("已有售价")
                expect(row.get_by_role("button", name="重新分析")).to_have_count(0)
                expect(row.locator(".tool-card")).to_have_count(2)
                assert len(model_calls) == len(audit) == 1
                assert "tools" not in model_calls[0] and "tool_choice" not in model_calls[0]
                sent = json.dumps(model_calls[0], ensure_ascii=False)
                assert question["content"] in sent and "19.95" in sent
                query_scope = model_calls[0]["messages"][-1]["content"].split("本轮查询范围和状态（只作为证据）：\n")[-1]
                assert json.loads(query_scope)[-1] == {
                    "tool": prediction_tool, "arguments": {"asin": "B000000001", "days": 120},
                    "state": "empty", "error_code": "NOT_FOUND", "retryable": False,
                }
                assert "Later private" not in sent and "Other session private" not in sent
                assert audit[0][1] == "sellersprite_reanalysis" and audit[0][2]["tool_count"] == 0
                tool.assert_not_called()
                for _ in range(50):
                    saved = json.loads(store.sessions_file.read_text(encoding="utf-8"))
                    if saved[0]["messages"][1]["status"] == "done":
                        break
                    time.sleep(0.05)
                original = saved[0]["messages"]
                assert [m["id"] for m in original] == [question["id"], failed["id"], *(m["id"] for m in later)]
                assert original[1]["created_at"] == failed["created_at"]
                assert original[1]["tool_calls"] == calls and original[1]["tool_results"] == results
                assert original[1]["status"] == "done" and "已有售价" in original[1]["content"]
                assert saved[1]["messages"][1]["status"] == "error"
            browser.close()
    finally:
        release.set()
        server.shutdown()
        upstream.shutdown()


if __name__ == "__main__":
    test_sellersprite_reanalysis()
    print("seller sprite reanalysis test passed")
