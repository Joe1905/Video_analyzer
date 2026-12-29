"""Provider contracts for the video workbench and its private host runner."""

import asyncio
import json
import math
import os
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from jimeng_preflight import CLI_RELEASE, PROFILE_HOMES, SOCKET_FILE, STATE_ROOT
from jimeng_preflight import cli_environment, preflight, query_host, run_cli
import production_account_login as account_login


class PlatformError(Exception):
    pass


CONTRACTS = {
    "libtv": {"label": "LibTV", "models": ["Seedance 2.5", "Seedance 2.5 Flash"], "durations": list(range(4, 31)), "sizes": ["480p", "720p"],
              "refs": ["image"], "limit": 3, "note": "本人可使用已授权的个人空间，选择至少一张可用参考图。"},
    # Jimeng CLI 1.0.23 model describe reports 4–30 seconds in steps of one for both models.
    "jimeng": {"label": "即梦", "models": ["Seedance_2.6_flash", "Seedance_2.5"], "durations": list(range(4, 31)), "sizes": ["720p", "1080p"],
               "refs": ["image", "video"], "limit": 3, "note": "短剧 CLI。首次生成后用原 thread_id 和 run_id 续查。"},
    "vidu": {"label": "Vidu", "models": ["viduq2-drama-std", "viduq3.1-drama-std", "happywan", "3.4"],
             "sizes": ["480p", "720p", "1080p"], "refs": ["image"], "limit": 3,
             "model_durations": {"viduq2-drama-std": list(range(2, 31)), "viduq3.1-drama-std": list(range(4, 31)),
                                 "happywan": list(range(2, 46)), "3.4": list(range(1, 17))},
             "model_ref_limits": {"3.4": 9},
             "note": "宿主机 CLI。Vidu 使用正常积分档，预览输出采用 H.264。"},
}
RATIOS = ["9:16", "16:9", "1:1"]
OFFICIAL_WEB = {"libtv": "https://www.libtv.com/", "jimeng": "https://jimeng.jianying.com/", "vidu": "https://www.vidu.cn/"}
VIDU_PROFILE_HOMES = {"1": ".", "2": ".local/state/video-analyzer-vidu-4003/home-2",
                      "3": ".local/state/video-analyzer-vidu-4003/home-3"}
KEY = re.compile(r"[a-f0-9]{32}\Z")
REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")
MAX_BYTES = 128 * 1024 * 1024
MAX_DURATION_INPUT = 60


def valid_id(value):
    return isinstance(value, str) and KEY.fullmatch(value) is not None


def remote_id(value):
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and REMOTE.fullmatch(value) else ""


def model_durations(contract, model):
    return contract.get("model_durations", {}).get(model) or contract.get("durations", [])


def duration_label(choices):
    if len(choices) > 1 and choices == list(range(choices[0], choices[-1] + 1)):
        return f"{choices[0]}–{choices[-1]} 秒（每秒可调）"
    return "、".join(str(value) for value in choices) + " 秒"


def valid_duration_input(value):
    return type(value) is int and 1 <= value <= MAX_DURATION_INPUT


def parameters(platform, spec, *, draft_duration=False):
    contract = CONTRACTS.get(platform)
    if not contract or not isinstance(spec, dict):
        raise PlatformError("平台无效")
    if (spec.get("model") not in contract["models"] or spec.get("ratio") not in RATIOS
            or spec.get("size") not in contract["sizes"]
            or type(spec.get("count")) is not int
            or not 1 <= spec["count"] <= 3):
        raise PlatformError("模型、分辨率、比例或数量超出支持范围")
    duration = spec.get("duration")
    if not valid_duration_input(duration):
        raise PlatformError(f"时长须为 1–{MAX_DURATION_INPUT} 的整数秒")
    supported = model_durations(contract, spec["model"])
    if not draft_duration and duration not in supported:
        raise PlatformError(f"所选模型不支持 {duration} 秒，支持 {duration_label(supported)}")
    mode = spec.get("schedule_mode", "normal")
    if mode != "normal" and not (mode == "nopeak" and platform == "vidu" and spec["model"] == "3.4"):
        raise PlatformError("只有 Vidu Q4 支持工作台的普通闲时模式")
    return {key: spec[key] for key in ("model", "ratio", "size", "duration", "count")} | {"schedule_mode":mode}


def cli_args(platform, action, spec, refs=(), remote=(), output=None):
    if platform == "jimeng":
        if action == "status":
            return ["status", "--json"]
        if action == "poll":
            return ["query-result", "--thread-id", remote[0], "--run-id", remote[1], "--no-canvas",
                    "--team-id", "0", "--out", str(output), "--json", "--full"]
        if action == "quote":
            return ["credit", "estimate", "--model-id", spec["model"], "--type", "video", "--team-id", "0",
                    "--param", f"ratio={spec['ratio']}", "--param", f"duration={spec['duration']}",
                    "--param", f"resolution={spec['size']}", "--json", "--full"]
        args = ["generate-video", "--no-canvas", "--team-id", "0", "--model", spec["model"],
                "--ratio", spec["ratio"], "--duration", str(spec["duration"]), "--resolution", spec["size"],
                "--count", "1", "--wait", "0", "--prompt=" + spec["prompt"], "--json", "--full"]
    else:
        if action == "status":
            return ["quota", "credit", "--format", "json"]
        if action == "poll":
            return ["task", "get", remote[0], "--details", "--output", str(output), "--format", "json"]
        mode = spec.get("schedule_mode", "normal")
        args = ["task", "cost" if action == "quote" else "submit", "--type",
                "character2video" if refs or spec["model"] in {"happywan", "3.4"} else "text2video",
                "--model-version", spec["model"], "--aspect-ratio", spec["ratio"],
                "--duration", str(spec["duration"]), "--resolution", spec["size"],
                "--sample-count", "1", "--schedule-mode", mode, "--codec", "h264", "--format", "json"]
        if mode == "nopeak":
            args.extend(("--nopeak-accelerated", "false"))
        if action == "submit":
            args.append("--prompt=" + spec["prompt"])
    if action == "submit":
        for kind, path in refs:
            args.extend(("--" + kind, str(path)))
    return args


def quote_value(value):
    try:
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return value
    except OverflowError:
        pass
    return None


def unpack(platform, action, payload):
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if action == "status":
        if platform == "jimeng":
            status = "connected" if payload.get("logged_in") is True else str(payload.get("status", "unknown"))
            return {"state": status if status in {"connected", "expired", "not_logged_in"} else "unknown"}
        return {"state": "connected" if payload.get("ok") is True else "unknown"}
    if action == "quote":
        if platform == "jimeng" and data.get("priceStatus") != "available":
            return {"credits": None, "detail": "即梦只返回参考价或未返回有效报价"}
        if platform == "vidu" and (payload.get("ok") is False or data.get("can_submit") is False):
            return {"credits": None, "detail": "Vidu 当前账号或所选额度档不可提交，请核对官方状态"}
        for key in ("estimatedCredits", "total", "cost_credits", "credit_cost", "cost", "required_credits"):
            value = quote_value(data.get(key))
            if value is not None and not data.get("unknownCount") and data.get("priceStatus") != "unknown":
                return {"credits": value}
        return {"credits": None}
    if action == "submit":
        # Preserve task identifiers only. Raw CLI output can contain private links and identity data.
        if platform == "jimeng":
            items = data.get("items") or data.get("tasks") or data.get("results") or data.get("runs")
            if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
                data = items[0]
            ids = [remote_id(data.get("thread_id") or data.get("threadId")),
                   remote_id(data.get("run_id") or data.get("runId"))]
        else:
            ids = [remote_id(data.get("task_id") or data.get("taskId") or data.get("id"))]
        return {"remote": ids} if all(ids) else {"state": "unknown"}
    state = str(data.get("state") or data.get("status") or "").lower()
    if state in {"failed", "failure", "rejected", "canceled", "cancelled", "error"}:
        return {"state": "failed", "message": "平台将原任务标记为失败或取消"}
    return {"state": "running"}


def observe_cli(platform, profile, executable, account_home):
    if platform == "jimeng":
        def inspect(operation):
            return preflight(f"operation={operation}&profile={profile}",
                             lambda _, args: run_cli(executable, account_home, args))

        result = inspect("status")
        if result["status"] != "ok":
            return {"state": {"login_expired":"expired", "not_logged_in":"unconnected"}.get(
                result["status"], "disconnected")}
        result = inspect("credits")
        if result["status"] == "ok":
            return {"state": "connected", "balance": result["data"]["balance"]}
        state = {"login_expired":"expired", "not_logged_in":"unconnected"}.get(result["status"], "connected")
        return {"state": state, "balance": None}

    result = subprocess.run([str(executable), *cli_args(platform, "status", {})], cwd=account_home,
                            env=account_login.environment(account_home), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=16, check=False)
    if result.returncode == 0 and len(result.stdout) <= 512 * 1024:
        payload = json.loads(result.stdout)
        if isinstance(payload, dict) and payload.get("ok") is True:
            return {"state":"connected", "balance":quote_value(payload.get("credits"))}
    # Classify known auth errors without returning CLI output or identifiers.
    message = (result.stderr[:16384] + result.stdout[:16384]).decode("utf-8", errors="replace").lower()
    if re.search(r"expired (token|credential)|(token|credential) (is |has )?expired|\bhttp\s*401\b|\b401 unauthorized\b|invalid (api key|token)", message):
        return {"state":"expired"}
    if re.search(r"not logged in|missing (token|credential)|no (token|credential)|token not (found|configured)", message):
        return {"state":"unconnected"}
    return {"state":"disconnected"}


def host_request(message, home, data_dir):
    """JSON RPC over the existing mode-0600 socket. Never accepts arbitrary CLI arguments."""
    if message.get("platform") == "libtv":
        import production_libtv_cli
        return production_libtv_cli.run(message, home, data_dir)
    try:
        platform, action, profile = (message[key] for key in ("platform", "action", "profile"))
        if action not in {"observe", "status", "quote", "submit", "poll", "recover",
                          "authorization_begin", "authorization_status", "authorization_cancel"}:
            raise PlatformError("invalid_action")
        if platform == "jimeng" and profile in PROFILE_HOMES:
            executable = home / CLI_RELEASE
            account_home = home / STATE_ROOT / PROFILE_HOMES[profile]
        elif platform == "vidu" and profile in VIDU_PROFILE_HOMES:
            executable = home / ".local/bin/vidu-cli"
            account_home = home / VIDU_PROFILE_HOMES[profile]
        else:
            raise PlatformError("invalid_account")
        account_home, grant = account_login.active_grant(home, platform, profile, account_home)
        if action.startswith("authorization_"):
            return account_login.perform(message, home, platform, profile, executable, account_home,
                                         lambda path: observe_cli(platform, profile, executable, path))
        if action in {"observe", "status"}:
            result = observe_cli(platform, profile, executable, account_home) if account_home.is_dir() else {"state":"unconnected"}
            return {**result, "grant":grant} if action == "observe" else result
        if action in {"quote", "submit", "poll"} and message.get("grant") != grant:
            raise PlatformError("authorization_changed")
        job = message.get("job")
        claims = data_dir / SOCKET_FILE.parent / "workbench-submit-claims"
        if action == "recover":
            if not valid_id(job):
                raise PlatformError("invalid_task")
            receipt = claims / (job + ".json")
            if not receipt.is_file() or receipt.is_symlink():
                return {"state": "unknown"}
            stored = json.loads(receipt.read_text(encoding="utf-8"))
            if stored.get("platform") != platform or stored.get("profile") != profile:
                raise PlatformError("invalid_account")
            return {"remote": stored["remote"]}
        # A separate host switch protects commands with external side effects.
        if action == "submit" and not (home / ".local/state/production-workbench/live-enabled").is_file():
            raise PlatformError("host_live_disabled")
        spec = parameters(platform, message.get("spec")) if action in {"quote", "submit"} else {}
        refs = message.get("refs", [])
        contract = CONTRACTS[platform]
        if not isinstance(refs, list) or len(refs) > contract.get("model_ref_limits", {}).get(spec.get("model"), contract["limit"]):
            raise PlatformError("invalid_refs")
        files = []
        for ref in refs:
            kind = ref.get("kind")
            if kind not in CONTRACTS[platform]["refs"] or not valid_id(ref.get("blob")):
                raise PlatformError("invalid_refs")
            extension = str(ref.get("name", "")).rsplit(".", 1)[-1].lower()
            if extension not in ({"jpg", "jpeg", "png"} if kind == "image" else {"mp4"}):
                raise PlatformError("invalid_refs")
            path = data_dir / "production-workbench" / "blobs" / (ref["blob"] + "." + extension)
            if action == "submit" and (path.is_symlink() or not path.is_file()):
                raise PlatformError("missing_ref")
            files.append((kind, path))
        if action == "submit":
            prompt = message.get("spec", {}).get("prompt")
            if not isinstance(prompt, str) or not 1 <= len(prompt) <= 10000 or "\x00" in prompt:
                raise PlatformError("invalid_prompt")
            if not valid_id(job) or spec["count"] != 1:
                raise PlatformError("invalid_task")
            spec["prompt"] = prompt
        output = None
        remote = message.get("remote", [])
        if action == "poll":
            if (not isinstance(remote, list) or len(remote) != (2 if platform == "jimeng" else 1)
                    or not all(remote_id(value) == value for value in remote) or not valid_id(job)):
                raise PlatformError("invalid_task")
            folder = data_dir / SOCKET_FILE.parent / "workbench-results" / job
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            output = folder / "result.mp4"
            if result_file(output):
                return {"state": "succeeded"}
        args = cli_args(platform, action, spec, files, remote, output)
        if action == "submit":
            claims.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                (claims / job).touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                raise PlatformError("already_attempted") from None
        result = subprocess.run([str(executable), *args], cwd=account_home, env=account_login.environment(account_home),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=35 if action == "poll" else 20, check=False)
        if output and result_file(output):
            return {"state": "succeeded"}
        if len(result.stdout) > 512 * 1024:
            raise PlatformError("invalid_response")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise PlatformError("invalid_response")
        value = unpack(platform, action, payload)
        if action == "submit" and value.get("remote"):
            # Save the provider's original identifier before replying to the web process.
            fd, temporary = tempfile.mkstemp(dir=claims)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump({"platform": platform, "profile": profile, **value}, stream)
                os.replace(temporary, claims / (job + ".json"))
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        if result.returncode and not value.get("remote") and value.get("state") != "failed":
            raise PlatformError("upstream_failure")
        return value
    except PlatformError as error:
        return {"error": str(error)}
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"error": "unavailable"}


def result_file(path):
    try:
        if path.is_symlink() or not 16 <= path.stat().st_size <= MAX_BYTES:
            return False
        with path.open("rb") as stream:
            return stream.read(8)[4:8] == b"ftyp"
    except OSError:
        return False


def libtv_slot(pool, slot, refresh):
    if pool is None:
        return {"state": "unavailable", "scope": "只读账号池未启用"}
    if refresh:
        try:
            asyncio.run(pool.refresh(slot))
        except Exception as exc:
            return {"state": "unknown", "scope": "仅账号读取", "detail": getattr(exc, "kind", None) or "刷新失败"}
    account = next(item for item in pool.public_accounts() if item["slot"] == slot)
    return {"state": account["status"], "scope": "libtv:account:read", "checked": account["refreshed_at"]}


def libtv_action(account, action, spec, remote, job, root, *, tokens=None):
    """Separate operator-provisioned generation grant. The read-only pool is never used here."""
    from libtv_accounts import BearerAuth, Client, MCP_URL, Tokens, httpx2, streamable_http_client

    async def invoke():
        grant = tokens
        if grant is None:
            path = root / "grants" / (account["binding"] + ".json")
            if path.is_symlink() or (os.name == "posix" and path.stat().st_mode & 0o077):
                return {"state": "scope_limited", "detail": "生成授权文件权限无效"}
            with path.open(encoding="utf-8") as stream:
                grant = Tokens.model_validate(json.load(stream))
        if grant.expired or "libtv:task:write" not in grant.scopes:
            return {"state": "expired" if grant.expired else "scope_limited"}
        project = remote_id(account.get("project_id"))
        async with asyncio.timeout(30):
            async with httpx2.AsyncClient(timeout=20, trust_env=False, auth=BearerAuth(grant.access_token)) as http:
                async with Client(streamable_http_client(MCP_URL, http_client=http), mode="legacy") as client:
                    tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
                    find = lambda name: tools.get(name, {}).get("properties", {})
                    if action == "status":
                        ready = {"generation_submit", "task_status"} <= tools.keys()
                        return {"state": "connected" if ready else "scope_limited", "can_quote": "request" in find("generation_quote"),
                                "detail": "官方 MCP 未提供免费报价" if not find("generation_quote") else
                                "制作项目尚待绑定" if not project else "使用制作授权"}
                    if action in {"quote", "submit"}:
                        if action == "quote" and "request" not in find("generation_quote"):
                            return {"credits": None, "detail": "官方 LibTV MCP 未提供免费报价，未知积分时无法提交"}
                        if not project:
                            return {"credits": None, "detail": "该制作授权尚未绑定 LibTV 项目"}
                        model = account.get("model")
                        if not project or not isinstance(model, str) or not model:
                            raise PlatformError("missing_model_contract")
                        definition = libtv_payload(await client.call_tool("get_model", {"model": model}))
                        contract = definition.get("inputContract", {})
                        schema = contract.get("parameterSchemas", {})
                        names = account.get("model_params", {})
                        if (not contract.get("model") or not isinstance(schema, dict)
                                or any(names.get(key) not in schema for key in ("duration", "ratio", "size"))):
                            raise PlatformError("missing_model_contract")
                        request = {"model": contract["model"], "prompt": spec.get("prompt", ""),
                                   "params": {names[key]: spec[key] for key in ("duration", "ratio", "size")}}
                        if action == "quote":
                            args = {"request": request, "project_id": project, "kind": "video"}
                            args = {key: value for key, value in args.items() if key in find("generation_quote")}
                            return libtv_result(await client.call_tool("generation_quote", args), action)
                        if not {"request", "idempotency_key", "project_id", "kind"} <= find("generation_submit").keys():
                            raise PlatformError("missing_idempotency_contract")
                        return libtv_result(await client.call_tool("generation_submit", {
                            "request": request, "idempotency_key": job, "project_id": project, "kind": "video",
                        }), action)
                    field = "task_id" if remote else "idempotency_key"
                    if field not in find("task_status"):
                        return {"state": "unknown", "message": "平台没有提供原任务号，需核对平台任务记录"}
                    args = {field: remote[0] if remote else job}
                    if project and "project_id" in find("task_status"):
                        args["project_id"] = project
                    return libtv_result(await client.call_tool("task_status", args), action)
    try:
        return asyncio.run(invoke())
    except Exception:
        return {"error": "libtv_unavailable"}


def libtv_payload(result):
    if getattr(result, "is_error", False):
        return {}
    data = getattr(result, "structured_content", None)
    if not data:
        for block in getattr(result, "content", []):
            if getattr(block, "type", "") == "text":
                try:
                    data = json.loads(block.text)
                except ValueError:
                    continue
                break
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("data"), dict):
        data = data["data"]
    return data


def libtv_result(result, action):
    data = libtv_payload(result)
    if not data:
        return {"error": "invalid_response"}
    if action == "quote":
        return unpack("libtv", action, data)
    task = data.get("task") if isinstance(data.get("task"), dict) else data
    task_id = remote_id(task.get("task_id") or task.get("taskId") or task.get("id"))
    ids = {"remote": [task_id]} if task_id else {}
    if action == "submit":
        return ids or {"state": "unknown"}
    state = str(task.get("status") or task.get("state") or "").lower()
    if state in {"failed", "cancelled", "canceled", "error"}:
        return {"state": "failed", "message": "LibTV 原任务失败", **ids}
    media = task.get("output") or task.get("result")
    if isinstance(media, dict):
        media = media.get("video_url") or media.get("url")
    if state in {"success", "succeeded", "completed"} and isinstance(media, str):
        return {"state": "succeeded", "media": media, **ids}
    return {"state": "running", **ids}


def call(root, pool, account, action, spec=None, refs=(), remote=(), job="", refresh=False, owner=None, team=None):
    platform = account["platform"]
    if platform == "libtv" and account.get("transport") == "cli":
        personal = bool(account.get("personal_owner"))
        if personal and spec is not None:
            fields = ("model", "ratio", "size", "duration", "count", "prompt", "unit_price", "unknown_charge")
            spec = {field: spec[field] for field in fields if field in spec}
        return query_host(root.parent / SOCKET_FILE, {"workbench":True, "platform":platform,
                          "profile":account["profile"], "action":action, "spec":spec, "refs":refs,
                          "remote":remote, "job":job, "canvas":account.get("project_id"),
                          "watermark":account.get("watermark"), "team_id":account.get("team_id"),
                          "owner":owner or account.get("personal_owner"), "personal":personal, "team":team,
                          "renew":account.get("renew")})
    if platform == "libtv":
        if account["profile"] != "generation":
            return libtv_slot(pool, int(account["profile"]), refresh) if action == "status" else {"credits": None}
        return libtv_action(account, action, spec, remote, job, root)
    return query_host(root.parent / SOCKET_FILE, {"workbench": True, "platform": platform,
                      "profile": account["profile"], "action": action, "spec": spec, "refs": refs,
                      "remote": remote, "job": job, "grant":account.get("grant"),
                      "renew":account.get("renew"), "token":account.get("token")})


def fetch_libtv_media(url, path, domains):
    """Download only HTTPS media on an explicitly configured provider CDN."""
    import requests

    target = urlsplit(url)
    host = target.hostname or ""
    if (target.scheme != "https" or target.username or target.password or target.port not in (None, 443)
            or not any(host == domain or host.endswith("." + domain) for domain in domains)):
        raise PlatformError("LibTV 成片 CDN 未配置或地址不符合范围")
    temporary = path.with_suffix(".part")
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(url, stream=True, allow_redirects=False, timeout=(8, 25)) as response:
                if response.status_code != 200 or int(response.headers.get("Content-Length") or 0) > MAX_BYTES:
                    raise PlatformError("LibTV 成片下载失败")
                with temporary.open("wb") as stream:
                    for chunk in response.iter_content(128 * 1024):
                        stream.write(chunk)
                        if stream.tell() > MAX_BYTES:
                            raise PlatformError("成片超出大小限制")
        if not result_file(temporary):
            raise PlatformError("成片格式无效")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
