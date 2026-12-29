"""Run blocking analytics browser calls in a driver that can be stopped."""

import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.request import urlopen


class DetailFailure(RuntimeError):
    def __init__(self, message, *, interrupted=False):
        super().__init__(message)
        self.interrupted = interrupted


class DetailWorker:
    def __init__(self, debug_port, idle_seconds, *, clock=time.monotonic):
        self.debug_port = int(debug_port)
        self.idle_seconds = idle_seconds
        self.clock = clock
        self.messages = queue.Queue()
        self.tab_id = ""

    def __enter__(self):
        self.process = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-u", str(Path(__file__).resolve()), str(self.debug_port)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
        )
        threading.Thread(target=self._read_messages, daemon=True).start()
        return self

    def _read_messages(self):
        try:
            for line in self.process.stdout:
                self.messages.put(json.loads(line))
        finally:
            self.messages.put({"error": "视频分析浏览器进程已退出", "interrupted": True})

    def collect(self, job, source, log_dir, progress):
        # Only browser-facing fields are needed; the child has no Feishu calls.
        keys = ("id", "account_id", "username", "proxy_profile_id", "observed_ip", "session_id",
                "trigger_type", "publish_date_start", "publish_date_end")
        request = {"job": {key: job[key] for key in keys}, "source": source, "log_dir": str(log_dir)}
        try:
            self.process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise DetailFailure("视频分析浏览器连接中断", interrupted=True) from exc
        last_progress = self.clock()
        while True:
            remaining = self.idle_seconds - (self.clock() - last_progress)
            if remaining <= 0:
                raise DetailFailure(f"逐条采集连续 {self.idle_seconds} 秒无有效进展", interrupted=True)
            try:
                message = self.messages.get(timeout=min(remaining, 2))
            except queue.Empty:
                continue
            if "tab" in message:
                self.tab_id = message["tab"]
            elif "progress" in message:
                last_progress = self.clock()
                progress(message["progress"])
            else:
                # The worker closes the analytics tab before returning a result.
                if not message.get("interrupted"):
                    self.tab_id = ""
                if "error" in message:
                    raise DetailFailure(message["error"], interrupted=bool(message.get("interrupted")))
                return message["payload"]

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()
        if self.tab_id:
            # Chrome belongs to the account session. Close only this worker's
            # temporary analytics tab if its driver had to be killed.
            try:
                with urlopen(f"http://127.0.0.1:{self.debug_port}/json/close/{self.tab_id}", timeout=3):
                    pass
            except OSError:
                pass


def _work(debug_port):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

    from tiktok_studio_collect import AccountReviewRequired, _collect_video

    def emit(**message):
        print(json.dumps(message, ensure_ascii=False), flush=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{debug_port}")
        context = browser.contexts[0]
        for line in sys.stdin:
            request = json.loads(line)
            job = request["job"]
            job["_detail_progress"] = lambda detail: emit(progress=detail)
            page = context.new_page()
            try:
                cdp = context.new_cdp_session(page)
                emit(tab=cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"])
                cdp.detach()
                payload = _collect_video(page, job, request["source"], Path(request["log_dir"]))
                result = {"payload": payload}
            except Exception as exc:
                result = {
                    "error": str(exc),
                    "interrupted": isinstance(exc, (AccountReviewRequired, PlaywrightTimeout)) or not browser.is_connected(),
                }
            finally:
                page.close()
            emit(**result)


if __name__ == "__main__":
    _work(int(sys.argv[1]))
