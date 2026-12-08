"""Offline checks for the shared chat model and legacy requests."""
import io
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import web_app


def handler_for(payload):
    body = json.dumps(payload).encode()
    return SimpleNamespace(headers={"Content-Length": str(len(body))}, rfile=io.BytesIO(body))


def test_model_catalog_and_rejection():
    with patch.dict(os.environ, {
        "DEEPSEEK_API_KEY": "fixture-deepseek-key",
        "DEEPSEEK_CHAT_MODEL": "deepseek-v4-flash",
        "OPENAI_API_KEY": "fixture-legacy-key",
        "OPENAI_CHAT_MODEL": "gpt-6.1-sol",
    }), patch("web_app.json_response") as reply, patch("web_app.chat_store_for_provider") as store, \
         patch("web_app.list_mcp_bridge_tools") as mcp, patch("requests.sessions.Session.request") as upstream:
        assert web_app.chat_model_options() == [
            {"id": "deepseek", "label": "DeepSeek", "model": "deepseek-v4-flash", "configured": True}
        ]
        for provider in ("home", "amazon", "fastmoss"):
            for model_field in (
                {"llmProvider": "openai"}, {"llmProvider": "gpt-6-astra"},
                {"model": "gpt-6.1-sol"}, {"llmProvider": "deepseek", "llmModel": "gpt-6-luna"},
            ):
                web_app.Handler.handle_chat_ask(handler_for({
                    "provider": provider, "sessionId": "legacy-session", "message": "继续", **model_field,
                }))
                assert reply.call_args.args[1] == 400
                assert "仅支持 DeepSeek" in reply.call_args.args[2]["error"]
        store.assert_not_called()
        mcp.assert_not_called()
        upstream.assert_not_called()


def test_default_request_continues_existing_session():
    session = SimpleNamespace(id="home__legacy-session", messages=[web_app.Message(
        id="old", role="assistant", content="历史消息",
    )], title="已有会话")
    store = Mock()
    store.get_or_create.return_value = session
    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture", "OPENAI_API_KEY": "legacy"}), \
         patch("web_app.chat_store_for_provider", return_value=store), \
         patch("web_app.list_mcp_bridge_tools", return_value=[]), \
         patch("web_app.threading.Thread") as thread, patch("web_app.json_response") as reply:
        web_app.Handler.handle_chat_ask(handler_for({"sessionId": "legacy-session", "message": "继续"}))
        assert reply.call_args.args[1] == 202
        store.get_or_create.assert_called_once_with("home__legacy-session")
        assert thread.call_args.kwargs["target"] is web_app.run_chat_deepseek
        assert thread.call_args.kwargs["args"][1] is session
        assert session.messages[0].content == "历史消息"


def test_full_sociavault_catalog_and_provider_isolation():
    tools = [{"name": f"social_tool_{i}", "inputSchema": {"type": "object", "properties": {}}} for i in range(107)]
    with patch("web_app.list_mcp_bridge_tools", side_effect=lambda domain: tools if domain == "sociavault" else []):
        selected = web_app.provider_default_enabled_tool_ids("home")
        expected = {"sociavault__" + tool["name"] for tool in tools}
        assert expected <= selected
        exposed = {tool["function"]["name"] for tool in web_app.build_prefixed_model_tools(selected)}
        assert expected <= exposed
        assert not expected & web_app.filter_locked_provider_tool_ids("amazon", selected)
        assert not expected & web_app.filter_locked_provider_tool_ids("fastmoss", selected)
        catalog = web_app.build_tool_catalog("home")
        assert set(catalog["toolRegistries"]["sociavault"]) == expected
    failure = web_app.normalize_prefixed_tool_result("sociavault__test", {
        "ok": False, "data": {"isError": True, "content": [{"type": "text", "text": "API failed"}]}})
    assert failure["data_state"] == "error" and not failure["evidence_observed"]


if __name__ == "__main__":
    test_model_catalog_and_rejection()
    test_default_request_continues_existing_session()
    test_full_sociavault_catalog_and_provider_isolation()
    print("DeepSeek chat model checks passed")
