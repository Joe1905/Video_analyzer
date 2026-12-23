import io
import json
import socketserver
import subprocess
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import jimeng_preflight as jimeng


def success(data, team_id=None):
    return 0, {"status": "success", "data": data, "error": None, "context": {"teamId": team_id}}


def auth_error(reason):
    return 1, {"status": "error", "data": None, "error": {
        "code": "AUTH_FAILED", "message": "secret", "details": {"auth": {"reason": reason}},
    }}


class JimengPreflightTests(unittest.TestCase):
    def test_status_preserves_legacy_json_and_redacts_pending_authorization(self):
        for payload, expected in [
            ({"logged_in": True, "status": "logged_in", "cli_token": "secret"},
             {"status": "ok", "data": {"loggedIn": True}}),
            ({"logged_in": False, "status": "not_logged_in", "nextCommand": "secret"},
             {"status": "not_logged_in"}),
            ({"logged_in": False, "status": "expired"}, {"status": "login_expired"}),
        ]:
            with self.subTest(expected=expected):
                self.assertEqual(jimeng.preflight("", Mock(return_value=(0, payload))), expected)

    def test_not_logged_in_expiration_and_upstream_failures_are_distinct(self):
        for reason, state in (("not_logged_in", "not_logged_in"), ("credential_expired", "login_expired"),
                              ("passport_server_error", "upstream_failure")):
            with self.subTest(reason=reason):
                self.assertEqual(jimeng.preflight("operation=credits", Mock(return_value=auth_error(reason))),
                                 {"status": state})

    def test_zero_balance_is_preserved_and_missing_values_fail(self):
        query = "operation=credits&team_id=123"
        run = Mock(return_value=success({"balance": 0, "project": {"private": 123}}, "123"))
        self.assertEqual(jimeng.preflight(query, run), {
            "status": "ok", "data": {"balance": 0}, "space": {"type": "team", "teamId": "123"},
        })
        run.assert_called_once_with("1", ["credit", "get", "--scope", "me", "--team-id", "123", "--json", "--full"])
        for value in (None, False, "0", float("nan")):
            run.return_value = success({"balance": value}, "123")
            self.assertEqual(jimeng.preflight(query, run), {"status": "upstream_failure"})
        run.return_value = success({"balance": 0}, "124")
        self.assertEqual(jimeng.preflight(query, run), {"status": "space_mismatch"})

    def test_account_and_model_results_are_projected(self):
        raw_account = success({"uid": "secret", "nickname": "secret", "avatar": "secret"})
        self.assertEqual(jimeng.preflight("operation=account", Mock(return_value=raw_account)), {
            "status": "ok", "data": {"accessible": True}, "space": {"type": "personal"},
        })
        model = {"modelId": "Seedance_2.5", "kind": "video"}
        run = Mock(return_value=success({"models": [{**model, "uid": "secret"}]}))
        self.assertEqual(jimeng.preflight("operation=models&type=video", run)["data"], {"models": [model]})
        duration = {"min": 4, "max": 30, "default": 10, "step": 1}
        run.return_value = success({**model, "type": "video", "durations": duration, "resolutions": ["720p"],
                                    "uid": "secret"})
        self.assertEqual(jimeng.preflight("operation=model&model_id=Seedance_2.5", run)["data"],
                         {**model, "type": "video", "durations": duration, "resolutions": ["720p"]})

    def test_quote_uses_model_only_and_rechecks_same_balance(self):
        run = Mock(side_effect=[success({"balance": 0}), success({"total": 12, "unknownCount": 0,
                                                                 "runCommand": "secret"}), success({"balance": 0})])
        result = jimeng.preflight("operation=quote", run)
        self.assertEqual(result["data"], {
            "estimatedCredits": 12, "unknownCount": 0, "modelId": "Seedance_2.5",
            "params": {"ratio": "9:16", "duration": 5, "resolution": "720p"},
            "balanceBefore": 0, "balanceAfter": 0, "balanceUnchanged": True,
        })
        before, quote, after = [call.args[1] for call in run.call_args_list]
        self.assertEqual(before, after)
        self.assertEqual(quote, ["credit", "estimate", "--team-id", "0", "--model-id", "Seedance_2.5", "--type",
                                 "video", "--param", "ratio=9:16", "--param", "duration=5", "--param",
                                 "resolution=720p", "--json", "--full"])

    def test_single_model_quote_uses_selected_profile_and_live_schema(self):
        run = Mock(side_effect=[success({"balance": 73}), success({"modelId": "Seedance_2.5",
                                                                 "estimatedCredits": 100,
                                                                 "priceStatus": "reference",
                                                                 "affordable": False}), success({"balance": 73})])
        result = jimeng.preflight("operation=quote&profile=2", run)
        self.assertEqual(result["profile"], "2")
        self.assertEqual(result["data"]["priceStatus"], "reference")
        self.assertEqual(result["data"]["estimatedCredits"], 100)
        self.assertIs(result["data"]["affordable"], False)
        self.assertIs(result["data"]["balanceUnchanged"], True)
        self.assertEqual([call.args[0] for call in run.call_args_list], ["2", "2", "2"])
        self.assertNotEqual(jimeng.PROFILE_HOMES["1"], jimeng.PROFILE_HOMES["2"])

    def test_invalid_queries_never_reach_cli(self):
        run = Mock()
        for query in ("operation=login", "operation=quote&project_id=1", "operation=model&model_id=--help",
                      "operation=credits&team_id=0&team_id=123", "operation=credits&scope=team",
                      "operation=credits&operation=quote", "operation=quote&model_id=any-model",
                      "profile=3", "profile=2&profile=1", "profile=../home"):
            with self.subTest(query=query):
                self.assertEqual(jimeng.preflight(query, run), {"status": "invalid_request"})
        run.assert_not_called()

    def test_process_timeout_and_invalid_json(self):
        program = Path("/opt/jimeng-novel")
        state_home = Path("/tmp/project-home")
        with patch.object(jimeng.subprocess, "run") as proc:
            proc.side_effect = [subprocess.TimeoutExpired([], 15), SimpleNamespace(stdout=b"invalid", returncode=0)]
            for status in ("timeout", "upstream_failure"):
                result = jimeng.preflight("", lambda profile, args: jimeng.run_cli(program, state_home, args))
                self.assertEqual(result, {"status": status})
            self.assertEqual(proc.call_args.args[0], [str(program), "status", "--json", "--full"])
            self.assertEqual(proc.call_args.kwargs["env"]["HOME"], str(state_home))
            self.assertEqual(proc.call_args.kwargs["stderr"], subprocess.DEVNULL)

    @unittest.skipUnless(hasattr(socketserver, "UnixStreamServer"), "host Unix socket required")
    def test_operator_http_to_host_socket(self):
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp)
            socket_path = data_dir / jimeng.SOCKET_FILE
            socket_path.parent.mkdir()
            with socketserver.UnixStreamServer(str(socket_path), jimeng.HostRequest) as server:
                server.run_cli = Mock(return_value=success({"balance": 0}))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    for address, headers, expected in [
                        ("192.168.1.10", {"Host": jimeng.OPERATOR_HOST, "X-Jimeng-Preflight": "1"}, 403),
                        ("127.0.0.1", {"Host": jimeng.OPERATOR_HOST}, 403),
                        ("127.0.0.1", {"Host": jimeng.OPERATOR_HOST, "X-Jimeng-Preflight": "1",
                                       "Forwarded": "for=127.0.0.1"}, 403),
                        ("127.0.0.1", {"Host": jimeng.OPERATOR_HOST, "X-Jimeng-Preflight": "1"}, 200),
                    ]:
                        handler = Mock(client_address=(address, 1234), headers=Message(), wfile=io.BytesIO())
                        for name, value in headers.items():
                            handler.headers[name] = value
                        jimeng.handle(handler, urlsplit(jimeng.API + "?operation=credits"), data_dir)
                        handler.send_response.assert_called_once_with(expected)
                        if expected == 200:
                            self.assertEqual(json.loads(handler.wfile.getvalue())["data"], {"balance": 0})
                    server.run_cli.assert_called_once()
                finally:
                    server.shutdown()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
