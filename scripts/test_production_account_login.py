"""No-network account authorization checks using an isolated workbench and fake CLI."""

import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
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
        completed = threading.Event()

        class WaitProcess:
            returncode = 0

            def communicate(self, timeout):
                assert timeout == login.LOGIN_SECONDS
                completed.wait(5)

            def poll(self):
                return self.returncode if completed.is_set() else None

        def fake_cli(_, stage, arguments):
            assert stage.parent == login.grant_directory(home, "jimeng", "3")
            if arguments[0] == "login":
                assert "--non-interactive" in arguments
                return 0, {"data":{"status":"authorization_required",
                                   "challenge":{"verificationUriComplete":"https://jimeng.jianying.com/fixture"}}}
            assert arguments[0] == "status"
            return 0, {"logged_in":True}

        def fake_wait(arguments, **kwargs):
            assert arguments[1:3] == ["login", "--wait"]
            assert "--device-code" not in arguments and kwargs["cwd"].parent.name == "3"
            return WaitProcess()

        begin = {"action":"authorization_begin", "job":"b"*32}
        disconnected = home / "unused-jimeng-profile"
        with patch.object(login, "run_cli", side_effect=fake_cli), patch.object(login.subprocess, "Popen", side_effect=fake_wait):
            assert login.perform(begin, home, "jimeng", "3", Path("fixture-cli"), disconnected, None)["state"] == "waiting"
            completed.set()
            status = {**begin, "action":"authorization_status"}
            ready = threading.Event()
            for _ in range(50):
                if login.perform(status, home, "jimeng", "3", Path("fixture-cli"), disconnected, None)["state"] == "connected":
                    break
                ready.wait(0.02)
            else:
                raise AssertionError("the test authorization never published")
        assert login.active_grant(home, "jimeng", "3", disconnected)[1]


def capture_live(evidence):
    """A short-lived empty workspace on the deployed development service."""
    assert os.getenv("WEB_PORT") == "4003"
    address = "http://192.168.1.254:4003"
    store = workbench.Workbench(Path("/workspace/data"))
    token = secrets.token_urlsafe(32)
    with store.db() as conn:
        conn.execute("INSERT INTO sessions(token, tenant, subject, name, expires, verified) VALUES (?, ?, ?, ?, ?, 0)",
                     (auth.digest(token), "account-screenshot", workbench.uid(), "账号验收", time.time() + 180))
    evidence.mkdir(exist_ok=True)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            for name, dimensions in (("desktop", (1440, 940)), ("mobile", (390, 844))):
                context = browser.new_context(viewport=dict(zip(("width", "height"), dimensions)))
                context.add_cookies([{"name":auth.LAN_SESSION, "value":token, "url":address}])
                page = context.new_page()
                page.goto(address + auth.PAGE + "#jimeng-accounts")
                expect(page.locator("#platform-name")).to_have_text("即梦 · CLI")
                expect(page.locator("#projects")).to_have_text("暂无项目")
                for platform in page.request.get(address + auth.API + "/platform-status").json():
                    expect(page.locator(f'[data-platform="{platform["id"]}"] .platform-count')).to_have_text(
                        f'已连接 {platform["connected"]} 个账号')
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=evidence / f"4003-{name}-accounts.png", full_page=True)
                page.locator("#platform-add-account").click()
                expect(page.locator("#platform-authorization-dialog")).to_contain_text("打开本机安全入口")
                page.screenshot(path=evidence / f"4003-{name}-authorization.png", full_page=True)
                page.get_by_role("button", name="关闭", exact=True).click()
                context.close()
            browser.close()
    finally:
        with store.db() as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (auth.digest(token),))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--capture-4003":
        capture_live(Path(sys.argv[2]))
        sys.exit(0)
    host_checks()
    if location := os.getenv("WORKBENCH_ACCOUNT_EVIDENCE"):
        browser_checks(Path(location))
    else:
        with tempfile.TemporaryDirectory() as temporary:
            browser_checks(Path(temporary))
    print("PASS isolated account authorization, cancellation, expiry, and connected-only desktop/mobile views")
