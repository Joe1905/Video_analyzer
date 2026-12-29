"""Private host runner for the two development LibTV CLI account slots."""

import json
import hashlib
import os
from pathlib import Path
import re
import select
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit


STATE = Path(".local/state/video-analyzer-libtv-4003")
SLOTS = ("1", "2", "3")
LOGIN_SECONDS = 240
_login_guard = threading.Lock()
_logins = {}
PENDING = "pending-login"
PRICE_UNAVAILABLE = "LibTV CLI 不提供可核验的单次报价，工作台无法确认预算并提交。"
PERSONAL_ONLY = "个人空间已登录。供他人使用该账号需 LibTV 书面同意。"
UNKNOWN_CHARGE = "费用未知，可能扣费，无法保证积分上限。请由账号本人逐单确认。"
PERSONAL_MODELS = {"Seedance 2.5":"star-video2.5", "Seedance 2.5 Flash":"star-video2.5-flash"}


def active_config(directory):
    pointer = directory / "active-profile"
    if not pointer.is_file() or pointer.is_symlink():
        return directory
    name = pointer.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"grant-[a-f0-9]{32}", name):
        raise OSError("invalid active profile pointer")
    path = directory / name
    if path.is_symlink() or not path.is_dir() or path.stat().st_mode & 0o077:
        raise OSError("invalid private active profile")
    return path


def finish_login(login, executable, directory, env, stage):
    process = login["process"]
    try:
        if process.wait(timeout=LOGIN_SECONDS) != 0:
            login["state"] = "ended"
            return
        staged = Path(stage.name)
        credentials = staged / "credentials.json"
        if not credentials.is_file() or credentials.is_symlink():
            login["state"] = "callback_without_credentials"
            return
        credentials.chmod(0o600)
        with (staged / "owner.json").open("x", encoding="utf-8") as stream:
            json.dump({"owner": login["owner"]}, stream)
        pending = directory / PENDING
        if login.get("renewing_personal"):
            identity = personal_identity(executable, staged, env)
            if not identity or identity != login["renewing_personal"]:
                login["state"] = "wrong_account"
                return
            write_personal_identity(staged, identity)
            previous = directory / ("previous-" + os.urandom(16).hex())
            pending.rename(previous)
            try:
                staged.rename(pending)
            except OSError:
                previous.rename(pending)
                raise
        else:
            staged.rename(pending)
        # A provider login is retained before any network or team verification.
        status = pending_account(executable, pending, env)
        if status["state"] != "connected":
            login["state"] = "verification_required"
            return
        login["state"] = "team_required"
        if status.get("team_scope"):
            login["state"] = activate_team(executable, directory, env, status, login["expected_team"])
        elif not login["expected_team"] and has_only_personal_space(executable, pending, env):
            write_personal_identity(pending, personal_identity(executable, pending, env))
            login["state"] = "personal_connected"
    except (OSError, subprocess.TimeoutExpired):
        login["state"] = "verification_required" if (directory / PENDING / "credentials.json").is_file() else "ended"
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
        stage.cleanup()


def start_login(message, executable, directory, env):
    profile, key = message["profile"], message.get("job")
    owner = message.get("owner")
    if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key)
            or not isinstance(owner, str) or not re.fullmatch(r"[a-f0-9]{64}", owner)):
        return {"error":"invalid_login"}
    with _login_guard:
        renewing = None
        if (directory / PENDING / "credentials.json").is_file():
            pending = directory / PENDING
            if (message.get("renew") is not True or pending_account(executable, pending, env)["state"] != "expired"
                    or json.loads((pending / "owner.json").read_text(encoding="utf-8"))["owner"] != owner):
                return {"error":"login_pending"}
            marker = pending / "personal-identity"
            if not marker.is_file():
                return {"error":"identity_unavailable"}
            renewing = marker.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[a-f0-9]{64}", renewing):
                return {"error":"identity_unavailable"}
        original = _logins.get(profile)
        if original and original["state"] == "waiting":
            return {"error":"login_busy"}
        stage = tempfile.TemporaryDirectory(prefix="login-", dir=directory)
        private_env = {**env, "LIBTV_CONFIG_DIR":stage.name}
        try:
            process = subprocess.Popen([str(executable), "login", "web"], cwd=stage.name, env=private_env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError:
            stage.cleanup()
            raise
        login = {"process":process, "key":key, "owner":owner, "state":"waiting",
                 "renewing_personal":renewing, "expected_team":str(message.get("team_id") or "")}
        _logins[profile] = login
    threading.Thread(target=finish_login, args=(login, executable, directory, private_env, stage), daemon=True).start()

    deadline = time.monotonic() + 9
    while time.monotonic() < deadline and process.poll() is None:
        if not select.select([process.stderr], [], [], 0.25)[0]:
            continue
        line = process.stderr.readline().decode(errors="replace")
        for candidate in re.findall(r"https://[^\s<>\x1b]+", line):
            url = urlsplit(candidate)
            if url.hostname != "www.libtv.com" or url.username or url.password or url.port not in (443, None):
                continue
            callback = urlsplit(parse_qs(url.query).get("callback_url", [""])[0])
            if callback.scheme == "http" and callback.hostname == "127.0.0.1" and callback.port and callback.path == "/callback":
                return {"state":"waiting", "url":candidate}
    if process.poll() is None:
        process.terminate()
    return {"error":"login_start_failed"}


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
    env.update(HOME=str(home), LIBTV_CONFIG_DIR=str(active_config(config)))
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
    directory = Path(env.get("LIBTV_CONFIG_DIR", directory))
    credentials = directory / "credentials.json"
    if not executable.is_file():
        return {"state":"unavailable", "detail":"宿主机 LibTV CLI 不可用"}
    if not credentials.is_file():
        return {"state":"unconnected", "detail":"该 CLI 账号位尚未登录"}
    if credentials.is_symlink() or credentials.stat().st_mode & 0o077:
        return {"state":"unavailable", "detail":"CLI 凭据文件需要仅账号所有者访问"}
    result = invoke(executable, directory, env, ["account", "info"])
    items = [item.get("data", item) for item in rows(result.stdout)]
    active = next((item for item in items if isinstance(item, dict) and isinstance(item.get("activeAccount"), dict)), None)
    if result.returncode == 0 and active:
        team = team_id(active) or team_id(active["activeAccount"])
        return {"state":"connected", "team_scope":bool(team), "team_id":team,
                "detail":"LibTV CLI 团队账户登录有效" if team else "LibTV CLI 已登录，团队制作须核验有效团队空间"}
    output = (result.stderr + result.stdout)[:16384].decode("utf-8", errors="replace")
    if re.search(r"401|AUTH_|expired|未登录|过期|失效", output, re.I):
        return {"state":"expired", "detail":"LibTV CLI 登录已失效"}
    return {"state":"disconnected", "detail":"LibTV CLI 暂时无法核验账号"}


def team_id(value):
    team = str(value.get("teamId", ""))
    return team if re.fullmatch(r"[1-9][0-9]{0,23}", team) else None


def pending_account(executable, pending, env):
    return account_state(executable, pending, {**env, "LIBTV_CONFIG_DIR":str(pending)})


def listed_accounts(result):
    for row in rows(result.stdout):
        data = row.get("data", row)
        entries = data.get("accounts", []) if isinstance(data, dict) else data
        if isinstance(entries, list):
            yield from (entry for entry in entries if isinstance(entry, dict))


def only_personal_space(entries):
    return len(entries) == 1 and str(entries[0].get("accountType")) == "1" and not team_id(entries[0])


def has_only_personal_space(executable, pending, env):
    credentials = pending / "credentials.json"
    if not credentials.is_file() or credentials.is_symlink() or credentials.stat().st_mode & 0o077:
        return False
    result = invoke(executable, pending, {**env, "LIBTV_CONFIG_DIR":str(pending)}, ["account", "list"])
    return result.returncode == 0 and only_personal_space(list(listed_accounts(result)))


def personal_identity(executable, pending, env):
    result = invoke(executable, pending, {**env, "LIBTV_CONFIG_DIR":str(pending)}, ["account", "list"])
    entries = list(listed_accounts(result))
    if result.returncode == 0 and only_personal_space(entries):
        account = str(entries[0].get("accountId", ""))
        if re.fullmatch(r"[1-9][0-9]{0,23}", account):
            return hashlib.sha256(account.encode()).hexdigest()
    return None


def write_personal_identity(path, identity):
    marker = path / "personal-identity"
    if identity and not marker.exists():
        with marker.open("x", encoding="ascii") as stream:
            stream.write(identity + "\n")


def observed_account(message, executable, directory, env):
    status = account_state(executable, directory, env)
    pending = directory / PENDING
    if status.get("team_scope") or not (pending / "credentials.json").is_file():
        return status
    if not message.get("team_id"):
        identity = personal_identity(executable, pending, env)
        if identity:
            write_personal_identity(pending, identity)
            return {"state":"personal_connected", "pending_login":True, "detail":PERSONAL_ONLY}
        pending_state = pending_account(executable, pending, env)
        if pending_state["state"] != "connected":
            return pending_state
    return {"state":"team_required", "pending_login":True, "detail":"LibTV 登录已保留，请从安全入口查看可用空间"}


def activate_team(executable, directory, env, status, wanted):
    current_config = active_config(directory)
    previous = current_config / "credentials.json"
    if previous.exists():
        current = account_state(executable, current_config, {**env, "LIBTV_CONFIG_DIR":str(current_config)})
        if not current.get("team_id") and not wanted:
            return "wrong_team"
        if current.get("team_id") and current["team_id"] != status.get("team_id"):
            return "wrong_team"
    if not status.get("team_id") or wanted and wanted != status["team_id"]:
        return "wrong_team"
    pending = directory / PENDING
    target = directory / ("grant-" + os.urandom(16).hex())
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", encoding="ascii", delete=False) as pointer:
        pointer.write(target.name + "\n")
    temporary = Path(pointer.name)
    try:
        pending.rename(target)
        try:
            temporary.replace(directory / "active-profile")
        except OSError:
            target.rename(pending)
            raise
    finally:
        temporary.unlink(missing_ok=True)
    return "connected"


def pending_teams(message, executable, directory, env):
    pending = directory / PENDING
    credentials = pending / "credentials.json"
    if not credentials.is_file():
        return {"state":"unconnected"}
    owner = json.loads((pending / "owner.json").read_text(encoding="utf-8"))["owner"]
    if message.get("owner") != owner:
        return {"error":"pending_owner"}
    private_env = {**env, "LIBTV_CONFIG_DIR":str(pending)}
    result = invoke(executable, pending, private_env, ["account", "list"])
    if result.returncode:
        return {"state":"verification_required", "detail":"登录成果已保留，暂时无法查询 LibTV 团队列表"}
    entries = list(listed_accounts(result))
    if message["action"] == "login_teams" and not message.get("team_id") and only_personal_space(entries):
        return {"state":"personal_connected", "detail":PERSONAL_ONLY + PRICE_UNAVAILABLE}
    allowed = {}
    for entry in entries:
        team = team_id(entry)
        account = str(entry.get("accountId", ""))
        if not team or not re.fullmatch(r"[1-9][0-9]{0,23}", account):
            continue
        if message.get("team_id") and str(message["team_id"]) != team:
            continue
        value = hashlib.sha256(f"{owner}:{account}:{team}".encode()).hexdigest()[:32]
        label = str(entry.get("accountName") or "")[:60]
        if not label or re.search(r"@|\b\d{7,}\b", label):
            label = f"团队选项 {len(allowed) + 1}"
        allowed[value] = (account, team, label)
    if message["action"] == "login_teams":
        return {"state":"team_required", "teams":[{"id":key, "label":data[2]} for key, data in allowed.items()]}
    selected = allowed.get(message.get("team"))
    if not selected:
        return {"error":"invalid_team"}
    changed = invoke(executable, pending, private_env, ["account", "use", selected[0]])
    if changed.returncode:
        return {"state":"verification_required", "detail":"LibTV 团队切换未完成，已保留登录，可重试"}
    active = pending_account(executable, pending, env)
    if active.get("team_id") != selected[1]:
        return {"state":"verification_required", "detail":"LibTV 尚未确认选定团队，已保留登录"}
    return {"state":activate_team(executable, directory, env, active, str(message.get("team_id") or ""))}


def run(message, home, data_dir):
    profile, action = message.get("profile"), message.get("action")
    if profile not in SLOTS:
        return {"error":"invalid_account"}
    try:
        executable, directory, env = environment(home, profile)
        if message.get("personal"):
            pending = directory / PENDING
            owner_file = pending / "owner.json"
            credentials = pending / "credentials.json"
            if (not owner_file.is_file() or owner_file.is_symlink() or not credentials.is_file()
                    or credentials.is_symlink() or credentials.stat().st_mode & 0o077 or message.get("team_id")
                    or json.loads(owner_file.read_text(encoding="utf-8"))["owner"] != message.get("owner")):
                return {"error":"personal_account_denied"}
            private_env = {**env, "LIBTV_CONFIG_DIR":str(pending)}
            if action == "personal_access":
                return {"state":"personal_connected"} if executable.is_file() else {"error":"cli_unavailable"}
            if action in {"status", "quote"}:
                if has_only_personal_space(executable, pending, private_env):
                    return {"state":"personal_connected", "credits":None, "detail":UNKNOWN_CHARGE}
                return {"state":"disconnected", "credits":None, "detail":"当前无法核验个人空间登录"}
            if action in {"submit", "poll"}:
                return personal_task(message, executable, pending, private_env, home, data_dir)
            return {"error":"invalid_action"}
        if action == "login_begin":
            return start_login(message, executable, directory, env)
        if action in {"login_teams", "login_bind"}:
            with _login_guard:
                return pending_teams(message, executable, directory, env)
        if action in {"login_state", "login_cancel"}:
            with _login_guard:
                login = _logins.get(profile)
                if not login or login["key"] != message.get("job"):
                    return {"state":"ended"}
                if action == "login_cancel" and login["process"].poll() is None:
                    login["process"].terminate()
                    return {"state":"ended"}
                return {"state":login["state"]}
        if action in {"observe", "status"}:
            status = observed_account(message, executable, directory, env)
            status.pop("team_id", None)
            return status
        if action == "quote":
            status = observed_account(message, executable, directory, env)
            detail = PRICE_UNAVAILABLE if status.get("team_scope") else status["detail"]
            if status["state"] == "personal_connected":
                detail += PRICE_UNAVAILABLE
            return {"state":status["state"], "credits":None, "detail":detail}
        if action in {"submit", "poll", "recover"}:
            return cli_task(message, executable, directory, env, home, data_dir)
        return {"error":"invalid_action"}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {"state":"disconnected", "detail":"LibTV CLI 响应超时或宿主通道暂不可用"}


def save_task(folder, state):
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as stream:
        json.dump(state, stream)
    Path(stream.name).replace(folder / "receipt.json")


def receipt_field(result, *keys):
    from production_platforms import remote_id

    for row in reversed(rows(result.stdout)):
        data = row.get("data", row)
        if not isinstance(data, dict):
            continue
        for key in keys:
            if value := remote_id(data.get(key)):
                return value
    return ""


def generate_personal(executable, pending, env, folder, state, spec, model, images, prompt):
    running = False
    try:
        def call(*args, timeout=30):
            return invoke(executable, pending, env, list(args), timeout=timeout)

        project = call("project", "create", "Video Workbench " + folder.name, "--team-id", "0")
        canvas = receipt_field(project, "uuid", "projectUuid")
        if project.returncode or not canvas:
            raise ValueError("canvas")
        state["canvas"] = canvas
        save_task(folder, state)
        links = []
        for index, path in enumerate(images, start=1):
            uploaded = call("upload", f"Reference {index}", "--project", canvas, "-f", str(path))
            key = receipt_field(uploaded, "nodeKey")
            if uploaded.returncode or not key:
                raise ValueError("reference")
            links.extend(("--left", key))
        name = "Video " + folder.name
        created = call("node", "create", name, "-t", "video", "--project", canvas, "--prompt=" + prompt,
                       "-s", "model=" + model, "-s", "modeType=mixed2video",
                       "-s", "ratio=" + spec["ratio"], "-s", "resolution=" + spec["size"],
                       "-s", "duration=" + str(spec["duration"]), "-s", "count=1", *links)
        if created.returncode:
            raise ValueError("node")
        state.update(node=receipt_field(created, "nodeKey", "id") or name, phase="submitted")
        save_task(folder, state)
        running = True
        # The official command handles provider polling and canvas writeback.
        generated = call("node", state["node"], "--project", canvas, "--run", timeout=None)
        statuses = [str(item.get("status", "")) for item in rows(generated.stdout)]
        state["phase"] = "completed" if generated.returncode == 0 else (
            "failed" if any(status in {"3", "4"} for status in statuses) else "uncertain")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        state["phase"] = "uncertain" if running else "setup_failed"
    finally:
        save_task(folder, state)


def personal_task(message, executable, pending, env, home, data_dir):
    from production_platforms import PlatformError, parameters, result_file, valid_id

    job = message.get("job")
    if not valid_id(job):
        return {"error":"invalid_task"}
    folder = data_dir / "jimeng-preflight/workbench-results" / job
    access = {"owner":message["owner"], "profile":message["profile"]}
    receipt = folder / "receipt.json"
    response = {"state":"running", "remote":[job]}
    if message["action"] == "submit":
        if not (home / ".local/state/production-workbench/live-enabled").is_file():
            return {"error":"host_live_disabled"}
        spec = message.get("spec") or {}
        inputs, prompt = message.get("refs"), spec.get("prompt")
        try:
            params = parameters("libtv", spec)
        except PlatformError:
            return {"state":"failed", "message":"LibTV 模型或参数无效"}
        if (spec.get("unknown_charge") is not True or spec.get("unit_price") is not None or params["count"] != 1
                or not isinstance(prompt, str) or not 1 <= len(prompt) <= 10000 or "\x00" in prompt
                or not isinstance(inputs, list) or not 1 <= len(inputs) <= 3):
            return {"state":"failed", "message":"LibTV 参数不完整或缺少未知费用确认"}
        images = []
        for item in inputs:
            ext = str(item.get("name", "")).rsplit(".", 1)[-1].lower()
            if item.get("kind") != "image" or not valid_id(item.get("blob")) or ext not in {"png", "jpg", "jpeg"}:
                return {"state":"failed", "message":"LibTV 参考图必须为 PNG 或 JPEG"}
            image = data_dir / "production-workbench/blobs" / (item["blob"] + "." + ext)
            if image.is_symlink() or not image.is_file():
                return {"state":"failed", "message":"参考图已不可用"}
            images.append(image)
        try:
            folder.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            if receipt.is_file() and not receipt.is_symlink():
                stored = json.loads(receipt.read_text(encoding="utf-8"))
                if all(stored.get(key) == value for key, value in access.items()):
                    return response
            return {"state":"unknown"}
        state = {**access, "phase":"preparing", "worker":os.getpid()}
        save_task(folder, state)
        threading.Thread(target=generate_personal,
                         args=(executable, pending, env, folder, state, params, PERSONAL_MODELS[params["model"]], images, prompt),
                         daemon=True, name="libtv-personal").start()
        return response

    if not receipt.is_file() or receipt.is_symlink():
        return {"state":"unknown"}
    state = json.loads(receipt.read_text(encoding="utf-8"))
    if any(state.get(key) != value for key, value in access.items()):
        return {"error":"personal_account_denied"}
    output = folder / "result.mp4"
    if result_file(output):
        return {**response, "state":"succeeded"}
    phase = state["phase"]
    if phase in {"setup_failed", "failed"}:
        return {**response, "state":"failed", "message":"LibTV 未完成本次制作，请核对原任务"}
    interrupted = state.get("worker") != os.getpid()
    if phase == "preparing" and interrupted:
        return {**response, "state":"unknown", "message":"原准备过程已中断，未自动重提"}
    if phase == "uncertain" or phase == "submitted" and interrupted:
        checked = invoke(executable, pending, env, ["node", state["node"], "--project", state["canvas"]])
        status = receipt_field(checked, "status").lower()
        if status in {"failed", "error", "3", "4"}:
            return {**response, "state":"failed", "message":"LibTV 原节点未生成成功"}
        if status not in {"success", "succeeded", "completed", "2"}:
            return {**response, "state":"unknown", "message":"等待原任务结果，工作台不会重复提交"}
    elif phase != "completed":
        return response
    with tempfile.TemporaryDirectory(dir=folder) as output_dir:
        result = invoke(executable, pending, env, ["download", "-n", state["node"], "--project", state["canvas"],
                        "--watermark", "true", "--out", output_dir], timeout=35)
        files = result.stdout.decode(errors="replace").splitlines()
        if result.returncode or len(files) != 1:
            return {"error":"cli_download_failed"}
        candidate = Path(files[0])
        if candidate.resolve().parent != Path(output_dir).resolve() or not result_file(candidate):
            return {"error":"cli_download_failed"}
        candidate.replace(output)
    return {**response, "state":"succeeded"}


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
