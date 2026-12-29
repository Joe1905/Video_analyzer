"""No-network account authorization checks using an isolated workbench and fake CLI."""

import os
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import production_account_login as login
import production_auth as auth
import production_workbench as workbench
from test_production_happywan import serve


def browser_checks(evidence):
    store = workbench.Workbench(Path(tempfile.mkdtemp(prefix="isolated-", dir=evidence)))
    alice = auth.issue_session(store.db, "test", "alice", "隔离验收", verified=False)
    bob = auth.issue_session(store.db, "test", "bob", "隔离会话", verified=False)
    config = {"live":True}
    states = {("jimeng", "1"):"connected", ("jimeng", "2"):"connected",
              ("libtv", "1"):"personal_connected"}
    calls = []

    def provider(account, action, *, job="", **_):
        slot = (account["platform"], account["profile"])
        if action == "observe":
            return {"state":states.get(slot, "unconnected"), "balance":0}
        if action == "personal_access":
            return {"state":"personal_connected"}
        calls.append((slot, action, job))
        if action == "authorization_begin":
            assert slot == ("jimeng", "3") or slot[0] == "vidu"
            if slot[0] == "vidu":
                assert account["token"] == "synthetic-local-token"
                states[slot] = "connected"
                return {"state":"connected"}
            return {"state":"waiting", "url":"https://jimeng.jianying.com/novel-cli-fixture"}
        if action == "authorization_status":
            state = states.get(slot, "unconnected")
            return {"state":state if state in {"connected", "expired"} else "waiting"}
        if action == "authorization_cancel":
            return {"state":"cancelled"}
        if action == "login_teams":
            return {"state":"team_required", "teams":[{"id":"f"*32, "label":"隔离团队"}]}
        raise AssertionError(f"Unexpected provider action {action}")

    with serve(store) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        ordinary = f"http://localhost:{server.server_port}"
        protected = lambda handler: handler.headers.get("Host") == origin.removeprefix("http://")
        with (
            patch.dict(os.environ, {"WEB_PORT":"4003"}),
            patch.object(auth, "LAN_HOSTS", {value.removeprefix("http://") for value in (origin, ordinary)}),
            patch.object(workbench, "_operator", protected),
            patch.object(workbench.libtv_browser, "ORIGIN", origin),
            patch.object(store, "config", return_value=config),
            patch.object(store, "provider", side_effect=provider),
            patch.object(workbench.platforms, "call", side_effect=lambda _, __, *args, **kwargs: provider(*args, **kwargs)),
        ):
            for key in store.platform_status.entries(config):
                store.platform_status.refresh(key, config)
            runner = threading.Thread(target=server.serve_forever, daemon=True)
            runner.start()
            try:
                with sync_playwright() as playwright:
                    channel = os.getenv("HAPPYWAN_TEST_BROWSER")
                    chromium = playwright.chromium.launch(channel=channel, headless=True, args=["--no-sandbox"])
                    for name, dimensions, address in (("desktop", (1440, 940), origin), ("mobile", (390, 844), ordinary)):
                        context = chromium.new_context(viewport=dict(zip(("width", "height"), dimensions)))
                        context.add_cookies([{"name":auth.LAN_SESSION, "value":alice, "url":address}])
                        page = context.new_page()
                        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(address) else route.abort())
                        page.goto(address + auth.PAGE + "#jimeng-accounts")
                        expect(page.locator("#platform-name")).to_have_text("即梦 · CLI")
                        expect(page.locator("#platform-accounts .platform-account")).to_have_count(2)
                        expect(page.locator('[data-platform="jimeng"] .platform-count')).to_have_text("已连接 2 个账号")
                        expect(page.locator("#platform-accounts")).not_to_contain_text("未授权")
                        expect(page.locator("#platform-accounts")).not_to_contain_text("模拟")
                        page.screenshot(path=str(Path(evidence) / f"{name}-platform.png"), full_page=True)
                        page.locator("#platform-add-account").click()
                        modal = page.locator("#platform-authorization-dialog")
                        expect(modal).to_be_visible()
                        page.screenshot(path=str(Path(evidence) / f"{name}-authorize.png"), full_page=True)
                        if name == "mobile":
                            expect(modal.get_by_text("打开本机安全入口")).to_be_visible()
                            expect(modal.locator("#platform-authorization-slot")).not_to_be_visible()
                            modal.get_by_role("button", name="关闭").click()
                            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                            page.locator("#platform-summary [data-platform=vidu]").click()
                            expect(page.locator('[data-platform="vidu"] .platform-count')).to_have_text("已连接 1 个账号")
                        else:
                            expect(modal.locator("select")).to_have_value("jimeng-3")
                            modal.get_by_role("button", name="开始授权").click()
                            expect(modal.get_by_role("link", name="打开即梦官网授权")).to_be_visible()
                            modal.get_by_role("button", name="取消授权").click()
                            page.wait_for_timeout(400)
                            assert any(action == "authorization_cancel" for _, action, _ in calls)
                            page.locator("#platform-add-account").click()
                            modal.get_by_role("button", name="开始授权").click()
                            expect(modal.get_by_role("link", name="打开即梦官网授权")).to_be_visible()
                            flow = calls[-1][2]
                            second = chromium.new_context()
                            second.add_cookies([{"name":auth.LAN_SESSION, "value":bob, "url":origin}])
                            other = second.request.post(origin + auth.API + "/account-authorization/jimeng-3/status",
                                data={"flow":flow}, headers={"Origin":origin, "X-Workbench-Context":auth.digest(bob)})
                            assert other.status == 404, other.text()
                            second.close()
                            states[("jimeng", "3")] = "connected"
                            expect(modal).not_to_be_visible(timeout=7000)
                            expect(page.locator('[data-platform="jimeng"] .platform-count')).to_have_text("已连接 3 个账号")
                            page.locator("#platform-add-account").click()
                            expect(modal).to_contain_text("当前没有可用授权位置")
                            modal.get_by_role("button", name="关闭").click()
                            states[("jimeng", "3")] = "expired"
                            with store.db() as conn:
                                conn.execute("UPDATE platform_account_status SET attempted_at=0 WHERE id='jimeng-3'")
                            page.locator("#platform-refresh").click()
                            expect(page.locator('[data-platform="jimeng"] .platform-count')).to_have_text("已连接 2 个账号")
                            page.locator("#platform-add-account").click()
                            expect(modal.get_by_role("button", name="重新授权")).to_be_visible()
                            modal.get_by_role("button", name="重新授权").click()
                            expect(modal.get_by_role("link", name="打开即梦官网授权")).to_be_visible()
                            modal.get_by_role("button", name="取消授权").click()
                            page.locator("#platform-summary [data-platform=vidu]").click()
                            expect(page.locator('[data-platform="vidu"] .platform-count')).to_have_text("已连接 0 个账号")
                            page.locator("#platform-add-account").click()
                            modal.get_by_label("Vidu API Token").fill("synthetic-local-token")
                            modal.get_by_role("button", name="验证并添加").click()
                            expect(modal).not_to_be_visible()
                            expect(page.locator('[data-platform="vidu"] .platform-count')).to_have_text("已连接 1 个账号")
                            page.locator("#platform-summary [data-platform=libtv]").click()
                            expect(page.locator("#platform-accounts .platform-account")).to_have_count(1)
                            page.locator("#platform-add-account").click()
                            modal.get_by_role("button", name="开始授权").click()
                            expect(page.locator("#libtv-authorization-dialog")).to_be_visible()
                        context.close()
                    chromium.close()
            finally:
                server.shutdown()
                runner.join()


def host_checks():
    assert login.official_url("https://jimeng.jianying.com/ai-tool/novel?fixture=1")
    assert login.official_url("https://jimeng.jianying.com.evil.invalid/") is None
    assert login.official_url("https://jimeng.jianying.com@other.invalid/") is None
    if os.name != "posix":
        return
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        old = home / "legacy"
        old.mkdir()
        message = {"action":"authorization_begin", "job":"a"*32, "token":"synthetic-token-only", "renew":True}
        root = login.grant_directory(home, "vidu", "1")

        def observe(path):
            if path == old:
                return {"state":"expired"}
            assert login.environment(path)["VIDU_TOKEN"] == message["token"]
            return {"state":"connected"}

        assert login.perform(message, home, "vidu", "1", Path("unused"), old, observe) == {"state":"connected"}
        active, grant = login.active_grant(home, "vidu", "1", old)
        assert active.parent == root and active.name == grant and old.is_dir()
        assert login.perform(message, home, "vidu", "1", Path("unused"), active, lambda _: {"state":"connected"}) == {
            "state":"already_connected"}
        assert login.active_grant(home, "vidu", "1", old) == (active, grant)


if __name__ == "__main__":
    host_checks()
    if location := os.getenv("WORKBENCH_ACCOUNT_EVIDENCE"):
        browser_checks(Path(location))
    else:
        with tempfile.TemporaryDirectory() as temporary:
            browser_checks(Path(temporary))
    print("PASS isolated account authorization, cancellation, expiry, and connected-only desktop/mobile views")
