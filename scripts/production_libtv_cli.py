"""Private host runner for the two development LibTV CLI account slots."""

import json
import os
from pathlib import Path
import re
import subprocess


STATE = Path(".local/state/video-analyzer-libtv-4003")
SLOTS = ("1", "2")


def environment(home, profile):
    root = home / STATE
    config = root / ("slot-" + profile)
    config.mkdir(mode=0o700, parents=True, exist_ok=True)
    if config.is_symlink() or config.stat().st_mode & 0o077:
        raise OSError("private profile permissions required")
    executable = root / "bin/libtv-1.2.1"
    if not executable.is_file():
        executable = home / ".local/bin/libtv"
    env = {name: value for name, value in os.environ.items() if not name.startswith("LIBTV_")}
    env.update(HOME=str(home), LIBTV_CONFIG_DIR=str(config))
    return executable, config, env


def invoke(executable, directory, env, arguments, timeout=20):
    return subprocess.run([str(executable), *arguments], cwd=directory, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)


def rows(raw):
    if len(raw) > 512 * 1024:
        return []
    try:
        whole = json.loads(raw)
        if isinstance(whole, dict):
            return [whole]
    except ValueError:
        pass
    result = []
    for line in raw.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            result.append(item)
    return result


def account_state(executable, directory, env):
    credentials = directory / "credentials.json"
    if not executable.is_file():
        return {"state":"unavailable", "detail":"宿主机 LibTV CLI 不可用"}
    if not credentials.is_file():
        return {"state":"unconnected", "detail":"该 CLI 账号位尚未登录"}
    if credentials.is_symlink() or credentials.stat().st_mode & 0o077:
        return {"state":"unavailable", "detail":"CLI 凭据文件需要仅账号所有者访问"}
    result = invoke(executable, directory, env, ["account", "info"])
    active = next((item for item in rows(result.stdout) if isinstance(item.get("activeAccount"), dict)), None)
    if result.returncode == 0 and active:
        team = str(active.get("teamId", ""))
        team_scope = team.isascii() and team.isdigit() and int(team) > 0
        return {"state":"connected", "team_scope":team_scope,
                "detail":"LibTV CLI 团队账户登录有效" if team_scope else "LibTV CLI 已登录，团队制作须核验有效团队空间"}
    output = (result.stderr + result.stdout)[:16384].decode("utf-8", errors="replace")
    if re.search(r"401|AUTH_|expired|未登录|过期|失效", output, re.I):
        return {"state":"expired", "detail":"LibTV CLI 登录已失效"}
    return {"state":"disconnected", "detail":"LibTV CLI 暂时无法核验账号"}


def run(message, home, data_dir):
    profile, action = message.get("profile"), message.get("action")
    if profile not in SLOTS:
        return {"error":"invalid_account"}
    try:
        executable, directory, env = environment(home, profile)
        if action in {"observe", "status"}:
            return account_state(executable, directory, env)
        if action == "quote":
            status = account_state(executable, directory, env)
            detail = ("当前官方 CLI 无可核对的生成报价命令。请在 LibTV 官方页面核对费用。"
                      if status.get("team_scope") else status["detail"])
            return {"state":status["state"], "credits":None, "detail":detail}
        if action in {"submit", "poll", "recover"}:
            return cli_task(message, executable, directory, env, home, data_dir)
        return {"error":"invalid_action"}
    except (OSError, subprocess.TimeoutExpired):
        return {"state":"disconnected", "detail":"LibTV CLI 响应超时或宿主通道暂不可用"}


def cli_task(message, executable, directory, env, home, data_dir):
    """Execute an explicitly confirmed CLI plan; status never creates or runs a node."""
    from production_platforms import remote_id, result_file, valid_id

    action, job = message["action"], message.get("job")
    project = remote_id(message.get("canvas"))
    if not project or not valid_id(job):
        return {"error":"missing_cli_canvas"}
    if action == "recover":
        return {"state":"unknown"}
    if action == "submit":
        if not (home / ".local/state/production-workbench/live-enabled").is_file():
            return {"error":"host_live_disabled"}
        # Official CLI 1.2.1 has no cost command with a verifiable per-parameter quote.
        # Do not create or run a provider node for an unpriced workbench request.
        return {"error":"cli_price_unavailable"}
    remote = message.get("remote", [])
    if not isinstance(remote, list) or len(remote) != 1 or not remote_id(remote[0]):
        return {"state":"unknown"}
    folder = data_dir / "jimeng-preflight/workbench-results" / job
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    output = folder / "result.mp4"
    if result_file(output):
        return {"state":"succeeded"}
    found = invoke(executable, directory, env, ["node", remote[0], "--project", project])
    if found.returncode:
        return {"error":"cli_lookup_failed"}
    node = next((item.get("data", {}) for item in rows(found.stdout) if item.get("nodeKey") == remote[0]), {})
    status = str(node.get("status", "")).lower() if isinstance(node, dict) else ""
    if status in {"failed", "error", "cancelled", "canceled"}:
        return {"state":"failed", "message":"LibTV CLI 原节点生成失败"}
    if status in {"success", "succeeded", "completed"}:
        watermark = message.get("watermark")
        if type(watermark) is not bool:
            return {"error":"cli_download_membership_unknown"}
        response = invoke(executable, directory, env, ["download", "--node", remote[0], "--project", project,
                                                       "--watermark", str(watermark).lower(), "--out", str(folder)], timeout=35)
        files = response.stdout.decode(errors="replace").splitlines()
        if response.returncode or len(files) != 1:
            return {"error":"cli_download_failed"}
        candidate = Path(files[0])
        if candidate.resolve().parent != folder.resolve() or not result_file(candidate):
            return {"error":"cli_download_failed"}
        candidate.replace(output)
        return {"state":"succeeded"}
    return {"state":"running"}
