"""Link a LibTV account to the 4003 team pool through official loopback OAuth."""

from getpass import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import sys
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import webbrowser


WORKBENCH = "http://192.168.1.254:4003"
API = "/api/video-production/libtv-production/native/"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = 44013


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


LAN_HTTP = build_opener(ProxyHandler({}), NoRedirect())


def request(action, code, **payload):
    data = json.dumps({"connection_code": code, **payload}).encode()
    call = Request(WORKBENCH + API + action, data=data,
                   headers={"Content-Type": "application/json", "X-Workbench-LibTV-Native": "1"})
    try:
        with LAN_HTTP.open(call, timeout=45) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            detail = json.load(exc).get("error")
        except (ValueError, AttributeError):
            detail = None
        raise RuntimeError(detail or "工作台授权请求未成功。") from None


def run(code):
    completed = False
    succeeded = False

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal completed, succeeded
            target = urlsplit(self.path)
            try:
                state = parse_qs(target.query, max_num_fields=12).get("state") if len(target.query) <= 6144 else None
            except ValueError:
                state = None
            if (self.headers.get_all("Host") != [f"{CALLBACK_HOST}:{CALLBACK_PORT}"]
                    or target.path != callback_path or state != [expected_state]):
                self.send_error(404)
                return
            try:
                succeeded = request("complete", code, callback=target.query).get("ok") is True
            except (OSError, RuntimeError, ValueError) as exc:
                print("授权未完成。", exc)
            completed = True
            text = ("已保存团队授权。" if succeeded else "授权未完成，请在助手中查看原因。")
            url = WORKBENCH + "/video-production" + ("?libtv=connected" if succeeded else "")
            body = f'<meta charset="utf-8"><p>{text}</p><p><a href="{url}">返回视频制作工作台</a></p>'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # OAuth callback queries contain a temporary authorization code.

    with HTTPServer((CALLBACK_HOST, CALLBACK_PORT), Callback) as server:
        response = request("start", code)
        url = response["url"]
        target = urlsplit(url)
        callback_path = response["callback_path"]
        expected_callback = f"http://{CALLBACK_HOST}:{CALLBACK_PORT}{callback_path}"
        params = parse_qs(target.query)
        states = params.get("state", [])
        if ((target.scheme, target.netloc, target.path) != ("https", "mcp.liblib.tv", "/authorize")
                or params.get("redirect_uri") != [expected_callback] or len(states) != 1):
            raise RuntimeError("返回的地址与 LibTV 官方授权入口不符。")
        expected_state = states[0]
        if not webbrowser.open(url):
            raise RuntimeError("未能打开浏览器，请设置本机默认浏览器后重新发起。")
        print("已打开 LibTV 官方授权页，请用对应的平台账号完成授权。")
        server.timeout = 1
        deadline = time.monotonic() + 570
        while not completed and time.monotonic() < deadline:
            server.handle_request()
    if not completed:
        print("本次授权已超时，请回到工作台重新获取连接码。")
    return succeeded


def main():
    code = getpass("粘贴视频制作工作台提供的十分钟连接码：").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", code):
        print("连接码格式无效，请回到工作台重新获取。")
        return 1
    try:
        return 0 if run(code) else 1
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        print("授权助手未完成。", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
