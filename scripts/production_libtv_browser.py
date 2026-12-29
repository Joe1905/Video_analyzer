"""One isolated LibTV login browser, reachable only over the owner SSH transport."""

import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

from production_auth import WorkbenchError


DISPLAY = ":44173"
VNC_PORT = 44171
VIEW_PORT = 44172
TIMEOUT = 210
ORIGIN = "http://127.0.0.1:44003"
WINDOW_PATH = "/api/video-production/libtv-window/"


class LoginBrowser:
    def __init__(self):
        self.lock = threading.RLock()
        self.record = None
        self.recent = None

    def start(self, owner, key, launch_cli, poll_cli, stop_cli, session_active):
        with self.lock:
            if self.record:
                raise WorkbenchError("已有独立登录窗口正在使用，请结束该会话后重试", 409)
            if not all(shutil.which(name) for name in ("Xvfb", "x11vnc", "websockify")):
                raise WorkbenchError("服务器缺少独立浏览器运行组件", 503)
            temporary = tempfile.TemporaryDirectory(prefix="libtv-private-browser-")
            directory = Path(temporary.name)
            password = secrets.token_hex(4)
            password_file = directory / "vnc-pass"
            password_file.touch(mode=0o600)
            password_file.write_text(password + "\n", encoding="ascii")
            processes = []
            try:
                official = launch_cli()
                address = official.get("url")
                if not isinstance(address, str):
                    reason = {"identity_unavailable":"旧授权缺少可校验的账号标识，请保留旧授权并从空闲位置添加。",
                              "login_pending":"已有登录成果或正在授权，请返回账号页核对。",
                              "login_busy":"该账号正在授权，请完成或取消原登录窗口。"}.get(official.get("error"))
                    raise WorkbenchError(reason or "官方 CLI 暂时无法启动登录，请稍后重试", 502)
                common = {"stdout":subprocess.DEVNULL, "stderr":subprocess.DEVNULL}
                processes.append(subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", "1280x850x24", "-nolisten", "tcp"], **common))
                self.wait_display(processes[0])
                processes.append(subprocess.Popen(["x11vnc", "-display", DISPLAY, "-localhost", "-rfbport", str(VNC_PORT),
                                                   "-forever", "-passwdfile", str(password_file), "-noclipboard"], **common))
                self.wait_port(VNC_PORT, processes[-1])
                processes.append(subprocess.Popen(["websockify", "--web", "/usr/share/novnc", f"127.0.0.1:{VIEW_PORT}",
                                                   f"127.0.0.1:{VNC_PORT}"], **common))
                self.wait_port(VIEW_PORT, processes[-1])
                launcher = subprocess.Popen([sys.executable, __file__, "--browser"], stdin=subprocess.PIPE,
                                             env={**os.environ, "DISPLAY":DISPLAY}, **common)
                processes.append(launcher)
                with launcher.stdin:
                    launcher.stdin.write(address.encode() + b"\n")
            except Exception:
                stop_cli()
                self.stop_processes(processes)
                temporary.cleanup()
                raise
            record = {"owner":owner, "key":key, "password":password, "expires":time.monotonic() + TIMEOUT,
                      "status":"waiting", "processes":processes, "temporary":temporary, "stop_cli":stop_cli}
            self.record = record
            threading.Thread(target=self.watch, args=(record, poll_cli, session_active), daemon=True).start()
            return WINDOW_PATH + key + "/view"

    @staticmethod
    def wait_display(process):
        for _ in range(25):
            if process.poll() is not None:
                break
            if Path("/tmp/.X11-unix/X44173").exists():
                return
            time.sleep(.1)
        raise WorkbenchError("隔离显示器未能启动", 502)

    @staticmethod
    def wait_port(port, process):
        for _ in range(25):
            if process.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.15):
                    return
            except OSError:
                time.sleep(.1)
        raise WorkbenchError("独立登录窗口未能启动", 502)

    @staticmethod
    def stop_processes(processes):
        for process in reversed(processes):
            if process.poll() is not None:
                continue
            try:
                process.terminate()
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
            except ProcessLookupError:
                pass

    def authorized(self, owner, key):
        with self.lock:
            record = self.record
            if (record and record["owner"] == owner and record["key"] == key
                    and record["expires"] > time.monotonic()):
                return record
            return None

    def watch(self, record, poll_cli, session_active):
        try:
            while time.monotonic() < record["expires"] and session_active():
                result = poll_cli()
                if result.get("state") in {"connected", "personal_connected", "ended", "team_required", "wrong_team", "wrong_account",
                                           "verification_required", "callback_without_credentials"}:
                    record["status"] = result["state"]
                    break
                if any(process.poll() is not None for process in record["processes"]):
                    break
                time.sleep(1)
        finally:
            record["stop_cli"]()
            self.stop_processes(record["processes"])
            record["temporary"].cleanup()
            with self.lock:
                if self.record is record:
                    self.record = None
                    self.recent = (record["owner"], record["key"], record["status"], time.monotonic() + 60)

    def status(self, owner, key):
        with self.lock:
            if self.recent and self.recent[0:2] == (owner, key) and self.recent[3] > time.monotonic():
                return self.recent[2]
        return "waiting" if self.authorized(owner, key) else "ended"

    def cancel(self, owner, key):
        record = self.authorized(owner, key)
        if record:
            record["expires"] = time.monotonic()


def run_browser():
    from playwright.sync_api import sync_playwright

    address = sys.stdin.readline(8192).strip()
    initial = urlsplit(address)
    callback = parse_qs(initial.query).get("callback_url", [""])[0]
    if initial.scheme != "https" or initial.hostname != "www.libtv.com" or not callback.startswith("http://127.0.0.1:"):
        return
    known = ("libtv.com", "liblib.tv", "liblib.art", "liblib.cloud", "liblibai.cloud", "geetest.com")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False, args=["--no-sandbox", "--window-size=1280,850", "--disable-dev-shm-usage"])
        try:
            context = browser.new_context(locale="zh-CN", no_viewport=True, accept_downloads=False)

            def request_allowed(route):
                target = urlsplit(route.request.url)
                host = target.hostname or ""
                if ((target.scheme == "https" and any(host == domain or host.endswith("." + domain) for domain in known))
                        or route.request.url.split("?", 1)[0] == callback):
                    route.continue_()
                else:
                    route.abort()

            context.route("**/*", request_allowed)
            context.add_init_script("document.addEventListener('DOMContentLoaded', () => { const css=document.createElement('style'); css.textContent='section[class*=wechatPanel] img{visibility:hidden!important}'; document.head.append(css); });")
            page = context.new_page()
            page.goto(address, wait_until="domcontentloaded", timeout=25000)
            page.get_by_role("button", name="注册/登录", exact=True).click(timeout=12000)
            phone = page.locator('button[title="手机号登录"],button[aria-label="手机号登录"]').or_(
                page.get_by_role("button", name="手机号登录", exact=True))
            phone.first.click(timeout=8000)
            page.wait_for_timeout(TIMEOUT * 1000)
        finally:
            browser.close()


def viewer(record):
    prefix = WINDOW_PATH + record["key"] + "/"
    key = json.dumps(record["password"])
    return f'''<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LibTV 独立登录窗口</title><style>body{{background:#172027;color:#fff;margin:0;font:14px system-ui}}header{{padding:9px}}#screen{{height:calc(100dvh - 43px)}}button{{margin-left:14px}}</style>
<header><span id="state">请在 LibTV 官网页面使用手机号或团队邮箱。窗口将在约 3 分钟后关闭。</span><button id="cancel">取消登录</button> <a id="return" href="/video-production#libtv-accounts" style="color:white" hidden>回账号页</a></header><div id="screen"></div>
<script type="module">
import RFB from "{prefix}core/rfb.js";
const rfb = new RFB(document.querySelector('#screen'), 'ws://' + location.host + '{prefix}websockify', {{credentials:{{password:{key}}}}});
rfb.scaleViewport = true;
rfb.addEventListener('connect', () => {{
  document.querySelector('#state').textContent = '隔离窗口已连接。请在 LibTV 官网页面使用手机号或团队邮箱。';
}});
rfb.addEventListener('disconnect', async () => {{
  const response = await fetch('{prefix}status'); const data = await response.json();
  const labels = {{connected:'团队 CLI 账号已登录，返回账号页可看到最新状态。', team_required:'登录成果已保留，请返回账号页确认团队。',
    personal_connected:'个人空间已登录并保存。请返回账号页查看制作状态。',
    wrong_team:'登录成果已保留，当前团队不匹配，请返回核对。',
    wrong_account:'本次登录不是原账号，旧授权未变更。请返回账号页重新核对。',
    verification_required:'登录成果已保留，暂时未能核验团队，请返回账号页重试。',
    callback_without_credentials:'官网流程已结束，CLI 未收到可保存的凭据。'}};
  document.querySelector('#state').textContent = labels[data.state] || '登录窗口已结束。请返回工作台刷新对应账号。';
  document.querySelector('#return').hidden = false;
  document.querySelector('#cancel').hidden = true;
}});
document.querySelector('#cancel').onclick = async () => {{ await fetch('{prefix}cancel', {{method:'POST'}}); rfb.disconnect(); }};
</script>'''


if __name__ == "__main__" and sys.argv[1:] == ["--browser"]:
    run_browser()
