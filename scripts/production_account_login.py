"""Staged account provisioning over the private 4003 host socket."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from jimeng_preflight import cli_environment, run_cli


STATE = Path(".local/state/production-workbench/account-grants")
LOGIN_SECONDS = 600
LOCK = threading.RLock()
FLOWS = {}


def grant_directory(home, platform, profile):
    return home / STATE / platform / profile


def active_grant(home, platform, profile, legacy_home):
    root = grant_directory(home, platform, profile)
    marker = root / "active"
    if not marker.exists():
        return legacy_home, None
    grant = marker.read_text(encoding="ascii").strip()
    path = root / grant
    if not re.fullmatch(r"grant-[a-z0-9_]{6,32}", grant) or path.is_symlink() or path.stat().st_mode & 0o077:
        raise OSError("Invalid private profile")
    return path, grant


def environment(path):
    env = cli_environment(path)
    token = path / ".workbench-vidu-token"
    if token.is_file() and not token.is_symlink() and not token.stat().st_mode & 0o077:
        env["VIDU_TOKEN"] = token.read_text(encoding="ascii").strip()
    return env


def publish(root, stage):
    with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="ascii", delete=False) as marker:
        marker.write(stage.name + "\n")
    Path(marker.name).replace(root / "active")


def official_url(value):
    if not isinstance(value, str) or len(value) > 4096 or any(char.isspace() for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.port in (None, 443) and not url.username and not url.password and url.hostname in {
            "jimeng.jianying.com", "passport.jianying.com", "www.jianying.com", "open.douyin.com", "sso.douyin.com",
        }:
            return value
    except ValueError:
        pass
    return None


def stop(flow):
    if flow.get("process") and flow["process"].poll() is None:
        flow["process"].terminate()
    flow["state"] = "cancelled"


def finish_jimeng(flow, root, executable):
    process, stage = flow["process"], flow["stage"]
    try:
        process.communicate(timeout=LOGIN_SECONDS)
        with LOCK:
            if flow["state"] != "waiting":
                return
            if process.returncode:
                flow["state"] = "expired"
                return
            _, state = run_cli(executable, stage, ["status", "--json"])
            if state.get("logged_in") is not True:
                flow["state"] = "failed"
                return
            publish(root, stage)
            flow["state"] = "connected"
    except Exception:
        if process.poll() is None:
            process.kill()
            process.wait()
        with LOCK:
            if flow["state"] == "waiting":
                flow["state"] = "failed"
    finally:
        if flow["state"] != "connected":
            shutil.rmtree(stage, ignore_errors=True)


def perform(message, home, platform, profile, executable, current, observe):
    action, key = message["action"], message.get("job")
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
        return {"error":"invalid_login"}
    root = grant_directory(home, platform, profile)
    with LOCK:
        now = time.monotonic()
        for slot, flow in list(FLOWS.items()):
            if now >= flow["expires"]:
                stop(flow)
                del FLOWS[slot]
        slot = (platform, profile)
        flow = FLOWS.get(slot)
        if action in {"authorization_status", "authorization_cancel"}:
            if not flow or flow["key"] != key:
                return {"state":"expired"}
            if action == "authorization_cancel" and flow["state"] == "waiting":
                stop(flow)
            return {"state":flow["state"]}
        if flow and flow["state"] == "waiting":
            return {"error":"login_busy"}
        state = observe(current).get("state") if current.is_dir() else "unconnected"
        if state == "connected":
            return {"state":"already_connected"}
        if state not in {"expired", "unconnected"}:
            return {"error":"verify_before_login"}
        if (state == "expired") != (message.get("renew") is True):
            return {"error":"authorization_changed"}
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            return {"error":"unavailable"}
        if platform == "vidu":
            token = message.get("token")
            if not isinstance(token, str) or not re.fullmatch(r"[!-~]{12,1024}", token):
                return {"error":"invalid_token"}
        stage = Path(tempfile.mkdtemp(prefix="grant-", dir=root))
        if platform == "vidu":
            fd = os.open(stage / ".workbench-vidu-token", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(token + "\n")
            try:
                result = observe(stage)
                if result.get("state") != "connected":
                    return {"error":"invalid_token" if result.get("state") in {"expired", "unconnected"} else "unavailable"}
                publish(root, stage)
            finally:
                if not (root / "active").exists() or (root / "active").read_text(encoding="ascii").strip() != stage.name:
                    shutil.rmtree(stage, ignore_errors=True)
            return {"state":"connected"}
        try:
            code, result = run_cli(executable, stage, ["login", "--non-interactive", "--timeout", "10m", "--json", "--full"])
            data = result.get("data") or {}
            challenge = data.get("challenge") or {}
            url = official_url(challenge.get("verificationUriComplete"))
            if code or not url or data.get("status") != "authorization_required":
                shutil.rmtree(stage, ignore_errors=True)
                return {"error":"login_start_failed"}
            process = subprocess.Popen([str(executable), "login", "--wait", "--timeout", "10m", "--json"],
                                       cwd=stage, env=cli_environment(stage), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            return {"error":"login_start_failed"}
        flow = {"state":"waiting", "key":key, "process":process, "stage":stage, "expires":now + LOGIN_SECONDS}
        FLOWS[slot] = flow
        threading.Thread(target=finish_jimeng, args=(flow, root, executable), daemon=True).start()
        return {"state":"waiting", "url":url}
