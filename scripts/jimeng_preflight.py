"""4003 operator API and host runner for the official Jimeng CLI."""

import json
import math
import os
import re
import socket
import socketserver
import subprocess
import sys
from functools import partial
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qsl


API = "/api/jimeng/preflight"
OPERATOR_HOST = "127.0.0.1:4003"
SOCKET_FILE = Path("jimeng-preflight/cli.sock")
CLI_RELEASE = ".local/share/jimeng-novel/releases/jimeng-novel-1.0.23-linux-amd64-2a7534d6c75a/jimeng-novel"
STATE_ROOT = Path(".local/state/video-analyzer-jimeng-4003")
PROFILE_HOMES = {"1": "home", "2": "home-2", "3": "home-3"}
COMMAND_TIMEOUT = 15
MAX_REPLY = 512 * 1024
COMMANDS = {
    "status": ("status",),
    "account": ("account", "get"),
    "models": ("model", "list"),
    "model": ("model", "describe"),
    "credits": ("credit", "get", "--scope", "me"),
    "quote": ("credit", "estimate"),
}
MODEL_TYPES = {"image", "video", "audio", "text"}
QUOTE_MODEL = "Seedance_2.5"
QUOTE_PARAMS = {"ratio": "9:16", "duration": 5, "resolution": "720p"}
EXPIRED_REASONS = {"credential_expired", "invalid_grant"}


class PreflightError(Exception):
    def __init__(self, status):
        self.status = status


def request_parameters(query):
    if not isinstance(query, str) or len(query) > 256:
        raise PreflightError("invalid_request")
    if not query:
        return "status", "0", "", None, "1"
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=5)
    except ValueError:
        raise PreflightError("invalid_request") from None
    params = dict(pairs)
    if len(params) != len(pairs):
        raise PreflightError("invalid_request")
    operation = params.pop("operation", "status")
    profile = params.pop("profile", "1")
    allowed = {"status": set(), "models": {"type", "team_id"}, "model": {"model_id", "team_id"}}
    if operation not in COMMANDS or profile not in PROFILE_HOMES or params.keys() - allowed.get(operation, {"team_id"}):
        raise PreflightError("invalid_request")
    team_id = params.get("team_id", "0")
    model_id = QUOTE_MODEL if operation == "quote" else params.get("model_id", "")
    model_type = params.get("type")
    if not re.fullmatch(r"0|[1-9][0-9]{0,19}", team_id):
        raise PreflightError("invalid_request")
    if operation == "model" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", model_id):
        raise PreflightError("invalid_request")
    if model_type is not None and model_type not in MODEL_TYPES:
        raise PreflightError("invalid_request")
    return operation, team_id, model_id, model_type, profile


def cli_args(operation, team_id, model_id, model_type):
    args = list(COMMANDS[operation])
    if operation != "status":
        args.extend(("--team-id", team_id))
    if model_type:
        args.extend(("--type", model_type))
    if model_id:
        args.extend(("--model-id", model_id))
    if operation == "quote":
        args.extend(("--type", "video"))
        for key, value in QUOTE_PARAMS.items():
            args.extend(("--param", f"{key}={value}"))
    return args + ["--json", "--full"]


def cli_environment(state_home):
    return {
        "HOME": str(state_home),
        "XDG_CONFIG_HOME": str(state_home / ".config"),
        "XDG_DATA_HOME": str(state_home / ".local/share"),
        "XDG_CACHE_HOME": str(state_home / ".cache"),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "METRICS_LOG_LEVEL": "none",
    }


def run_cli(program, state_home, args):
    try:
        result = subprocess.run(
            [str(program), *args], cwd=state_home, env=cli_environment(state_home),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=COMMAND_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        raise PreflightError("timeout") from None
    except OSError:
        raise PreflightError("unavailable") from None
    try:
        if len(result.stdout) <= MAX_REPLY:
            payload = json.loads(result.stdout)
            if isinstance(payload, dict):
                return result.returncode, payload
    except (ValueError, RecursionError):
        pass
    raise PreflightError("upstream_failure")


def object_fields(value):
    return value if isinstance(value, dict) else {}


def auth_error(payload):
    error = object_fields(payload.get("error"))
    auth = object_fields(object_fields(error.get("details")).get("auth"))
    reason = auth.get("reason")
    if reason == "not_logged_in":
        return "not_logged_in"
    if isinstance(reason, str) and reason in EXPIRED_REASONS:
        return "login_expired"
    return "upstream_failure"


def balance(value):
    if type(value) in (int, float):
        try:
            if math.isfinite(value) and value >= 0:
                return value
        except OverflowError:
            pass
    raise PreflightError("upstream_failure")


def model_summary(value):
    if not isinstance(value, dict):
        raise PreflightError("upstream_failure")
    model = {key: value[key] for key in ("modelId", "name", "kind", "scene") if isinstance(value.get(key), str)}
    model.update({key: value[key] for key in ("isDefault", "supportsVideoEdit") if type(value.get(key)) is bool})
    return model


def read_result(operation, team_id, run, args):
    returncode, payload = run(args)
    if operation == "status" and returncode == 0:
        if payload.get("logged_in") is True:
            return {"loggedIn": True}
        if payload.get("logged_in") is False:
            status = payload.get("status")
            if status in ("expired", "credential_expired", "login_expired"):
                raise PreflightError("login_expired")
            if status in ("not_logged_in", "authorization_required", "pending"):
                raise PreflightError("not_logged_in")
    if returncode or payload.get("status") != "success":
        raise PreflightError(auth_error(payload))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise PreflightError("upstream_failure")
    context = object_fields(payload.get("context"))
    if str(context.get("teamId") or "0") != team_id:
        raise PreflightError("space_mismatch")
    if operation == "account":
        return {"accessible": True}
    if operation == "models" and isinstance(data.get("models"), list):
        return {"models": [model_summary(model) for model in data["models"]]}
    if operation == "model":
        model = model_summary(data)
        for key in ("type", "ratios", "resolutions", "defaultResolution", "durations", "referenceLimits",
                    "firstFrame", "lastFrame", "supportsGenerateAudio"):
            if key in data:
                model[key] = data[key]
        if model:
            return model
    if operation == "credits":
        return {"balance": balance(data.get("balance"))}
    if operation == "quote":
        if data.get("modelId") == QUOTE_MODEL:
            price_status = data.get("priceStatus")
            if isinstance(price_status, str) and re.fullmatch(r"[a-z_]{1,32}", price_status):
                unknown = price_status == "unknown"
                value = None if unknown else balance(data.get("estimatedCredits"))
                quote = {"estimatedCredits": value, "unknownCount": int(unknown), "priceStatus": price_status}
                if type(data.get("affordable")) is bool:
                    quote["affordable"] = data["affordable"]
                return quote
        unknown = data.get("unknownCount")
        if type(unknown) is int and unknown in (0, 1):
            return {"estimatedCredits": None if unknown else balance(data.get("total")), "unknownCount": unknown}
    raise PreflightError("upstream_failure")


def preflight(query, runner):
    try:
        operation, team_id, model_id, model_type, profile = request_parameters(query)
        run = partial(runner, profile)
        args = cli_args(operation, team_id, model_id, model_type)
        if operation == "quote":
            credit_args = cli_args("credits", team_id, "", None)
            before = read_result("credits", team_id, run, credit_args)["balance"]
            data = read_result(operation, team_id, run, args)
            after = read_result("credits", team_id, run, credit_args)["balance"]
            data.update(modelId=model_id, params=QUOTE_PARAMS, balanceBefore=before, balanceAfter=after,
                        balanceUnchanged=before == after)
        else:
            data = read_result(operation, team_id, run, args)
        result = {"status": "ok", "data": data}
        if profile != "1":
            result["profile"] = profile
        if operation != "status":
            result["space"] = {"type": "personal"} if team_id == "0" else {"type": "team", "teamId": team_id}
        return result
    except PreflightError as exc:
        return {"status": exc.status}


def operator_request(handler):
    return (
        handler.client_address[0] in {"127.0.0.1", "::1"}
        and handler.headers.get_all("Host") == [OPERATOR_HOST]
        and handler.headers.get_all("X-Jimeng-Preflight") == ["1"]
        and not any(name in handler.headers for name in
                    ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP"))
    )


def query_host(socket_path, query):
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(3 * COMMAND_TIMEOUT + 3)
            conn.connect(str(socket_path))
            conn.sendall(json.dumps(query).encode("ascii") + b"\n")
            with conn.makefile("rb") as stream:
                reply = stream.readline(MAX_REPLY + 1)
            if not reply.endswith(b"\n") or len(reply) > MAX_REPLY:
                return {"status": "upstream_failure"}
            return json.loads(reply)
    except TimeoutError:
        return {"status": "timeout"}
    except OSError:
        return {"status": "unavailable"}
    except ValueError:
        return {"status": "upstream_failure"}


HTTP_ERRORS = {
    "forbidden": HTTPStatus.FORBIDDEN,
    "invalid_request": HTTPStatus.BAD_REQUEST,
    "not_logged_in": HTTPStatus.UNAUTHORIZED,
    "login_expired": HTTPStatus.UNAUTHORIZED,
    "space_mismatch": HTTPStatus.BAD_GATEWAY,
    "upstream_failure": HTTPStatus.BAD_GATEWAY,
    "unavailable": HTTPStatus.SERVICE_UNAVAILABLE,
    "timeout": HTTPStatus.GATEWAY_TIMEOUT,
}


def handle(handler, parsed, data_dir):
    if not operator_request(handler):
        result = {"status": "forbidden"}
    else:
        try:
            request_parameters(parsed.query)
            result = query_host(data_dir / SOCKET_FILE, parsed.query)
        except PreflightError as exc:
            result = {"status": exc.status}
    body = json.dumps(result, ensure_ascii=True).encode("ascii")
    handler.send_response(HTTP_ERRORS.get(result["status"], HTTPStatus.OK))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class HostRequest(socketserver.StreamRequestHandler):
    timeout = 2

    def handle(self):
        try:
            line = self.rfile.readline(262145)
            if not line.endswith(b"\n"):
                return
            message = json.loads(line)
            if isinstance(message, dict) and message.get("workbench") is True:
                from production_platforms import host_request

                result = host_request(message, self.server.host_home, self.server.data_dir)
            else:
                result = preflight(message, self.server.run_cli)
            reply = json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n"
            self.wfile.write(reply if len(reply) <= MAX_REPLY else b'{"status":"upstream_failure"}\n')
        except (OSError, ValueError, RecursionError):
            return


def serve(host_home, data_dir):
    os.umask(0o077)
    program = host_home / CLI_RELEASE
    socket_path = data_dir / SOCKET_FILE
    with socketserver.UnixStreamServer(str(socket_path), HostRequest) as server:
        server.host_home = host_home
        server.data_dir = data_dir
        server.run_cli = lambda profile, args: run_cli(program, host_home / STATE_ROOT / PROFILE_HOMES[profile], args)
        server.serve_forever()


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]))
