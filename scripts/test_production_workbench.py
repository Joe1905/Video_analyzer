"""4003 acceptance with local test sessions and protected, zero-spend fixtures."""

import io
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import requests
from PIL import Image

import production_auth as auth
import production_platforms as platforms
from production_workbench import DEFAULT_SHOTS, FIELDS, N1_PRODUCT, Workbench, WorkbenchError, pack, template_shot, uid
from production_account_status import CONNECTED, STATES, PlatformStatus


ORIGIN = "http://127.0.0.1:4003"
FIXTURE = "/workspace/output/creation-smoke-20260910/test.mp4"


def png_fixture():
    image = io.BytesIO()
    Image.new("RGB", (720, 500), color="#547482").save(image, "PNG")
    return image.getvalue()


def image_upload(name):
    return {"name":name, "mimeType":"image/png", "buffer":png_fixture()}


def video_upload(name):
    return {"name":name, "mimeType":"video/mp4", "buffer":Path(FIXTURE).read_bytes()}


def choose_upload(page, files, visibility):
    page.locator("#open-upload").click()
    assert page.locator("#asset-visibility").input_value() == visibility
    assert not page.locator("#asset-file").is_visible()
    page.locator("#asset-file").set_input_files(files)
    page.locator("#asset-upload-submit").click()


def call(session, path, status=200, body=None, method=None, data=None, headers=None):
    url = ORIGIN + auth.API + path
    response = session.request(method or ("POST" if body is not None or data else "GET"), url,
                               json=body, data=data, headers=headers, timeout=40)
    assert response.status_code == status, (path, response.status_code,
                                            response.text[:250] if "json" in response.headers.get("Content-Type", "") else "")
    return response


def owner_session(store, tenant, subject, name):
    token = auth.issue_session(store.db, tenant, subject, name, age=600)
    session = requests.Session()
    session.cookies.set(auth.SESSION, token)
    session.headers["Origin"] = ORIGIN
    return session, token


def seed_legacy(store, project):
    """Use the pre-existing N1 data shape to exercise legacy project compatibility."""
    shots = [{"id": uid(), **dict(zip(FIELDS, values))} for values in DEFAULT_SHOTS]
    with store.db() as conn:
        conn.execute("UPDATE revisions SET script=? WHERE project=? AND number=1", (pack(shots), project["id"]))
    project["versions"][0]["shots"] = shots
    return project


def accept_local_contracts(store):
    from deepseek_postprocess import call_deepseek

    callback = "https://workbench.example.invalid" + auth.API + "/oauth/callback"
    config = {"client_id": "fixture", "client_secret": "fixture", "tenant": "fixture", "redirect_uri": callback}
    assert auth.oauth_settings(config)
    assert auth.oauth_settings({**config, "redirect_uri": callback.replace("https:", "http:")}) is None
    assert "Secure" in auth.cookie(auth.SESSION, "fixture", 1)
    rewrite = {"timing": "0–3 秒", "visual": "顾客核对收据", "dialogue": "", "prompt": "从顾客视线切到二号窗口"}
    completion = {"choices": [{"message": {"content": json.dumps(rewrite, ensure_ascii=False)}}]}
    with TemporaryDirectory() as directory, patch.dict(os.environ, {"DEEPSEEK_API_KEY": "synthetic"}), patch(
            call_deepseek.__module__ + ".call_deepseek", return_value=completion) as text_call:
        workspace = Workbench(Path(directory))
        operator = {"tenant": "fixture", "subject": "fixture", "verified": False, "team_live": True}
        original = seed_legacy(workspace, workspace.create(operator, {"title": "验收", "brief": "测试文本重写"}))
        first, *others = original["versions"][0]["shots"]
        body = {"base": 1, "shot": first["id"], "instruction": "改变画面", "mode": "deepseek",
                "confirm": True, "output_tokens": 800}
        with patch.object(workspace, "config", return_value={"text_live": True}):
            for user, request in (({**operator, "team_live": False}, body), (operator, {**body, "confirm": False})):
                try:
                    workspace.revise(user, original["id"], request, "rewrite")
                    raise AssertionError("unauthorized rewrite succeeded")
                except WorkbenchError as error:
                    assert error.status in {400, 403}
            detail = workspace.revise(operator, original["id"], body, "rewrite")
            assert detail["versions"][0]["shots"] == [{"id": first["id"], **rewrite}, *others]
            assert detail["versions"][1]["shots"] == [first, *others]
            try:
                workspace.revise(operator, original["id"], body, "rewrite")
                raise AssertionError("duplicate rewrite succeeded")
            except WorkbenchError as error:
                assert error.status == 409
    assert text_call.call_args.kwargs["max_tokens"] == 800
    assert text_call.call_count == 1 and "改变画面" in text_call.call_args.kwargs["prompt"]
    wrapped = SimpleNamespace(structured_content={"data": {"task_id": "task-example"}}, is_error=False)
    assert platforms.libtv_result(wrapped, "submit") == {"remote": ["task-example"]}
    known = ("jimeng", "42", False, None)
    zero = PlatformStatus._view("jimeng-42", known, {"state":"connected", "balance":0, "checked_at":1,
                                                    "balance_at":1, "attempted_at":1})
    assert zero["balance"] == 0 and zero["stale"] and not zero["generation"]
    assert PlatformStatus._view("jimeng-42", known, None)["balance"] is None
    directory = store.platform_status.entries({"platform_status_pending":{"jimeng":[42, 43]}})
    assert directory["jimeng-42"][2] and directory["jimeng-43"][2]
    with TemporaryDirectory() as directory:
        home = Path(directory)
        for name in ("jimeng", "vidu"):
            assert platforms.host_request({"platform": name, "profile": "1", "action": "submit"}, home, home) == {
                "error": "host_live_disabled"
            }
        marker = home / ".local/state/production-workbench/live-enabled"
        marker.parent.mkdir(parents=True)
        marker.touch()
        job = uuid.uuid4().hex
        payload = {"platform":"jimeng", "profile":"1", "action":"submit", "job":job,
                   "spec":{"model":"Seedance_2.6_flash", "ratio":"9:16", "size":"720p", "duration":5,
                           "count":1, "prompt":"隔离协议样例"}}
        finished = SimpleNamespace(returncode=0, stdout=b'{"status":"running","data":{"thread_id":"thread","run_id":"run"}}')
        with patch.object(platforms.subprocess, "run", return_value=finished) as run:
            assert platforms.host_request(payload, home, home) == {"remote":["thread", "run"]}
            assert platforms.host_request(payload, home, home) == {"error":"already_attempted"}
            assert platforms.host_request({**payload, "action":"recover"}, home, home) == {"remote":["thread", "run"]}
            assert platforms.host_request({**payload, "action":"recover", "profile":"2"}, home, home) == {"error":"invalid_account"}
            assert run.call_count == 1
    print("PASS secure OAuth settings, controlled text-rewrite response and host spend guard")


def accept_operator_jobs():
    with TemporaryDirectory() as directory:
        store = Workbench(Path(directory))
        operator = {"tenant":"fixture", "subject":"fixture", "verified":False, "team_live":True}
        ordinary = {**operator, "team_live":False}
        teammate = {**operator, "subject":"teammate"}
        config = {"live":True, "text_live":True}
        project = seed_legacy(store, store.create(operator, {"title":"模拟真实协议验收"}))
        shot = project["versions"][0]["shots"][0]["id"]
        def fake_provider(account, action, *args, **kwargs):
            return {"status":{"state":"connected", "balance":100}, "quote":{"credits":35},
                    "submit":{"remote":["synthetic-thread", "synthetic-run"]}, "poll":{"state":"succeeded"}}[action]

        spec = {"project":project["id"], "revision":1, "account":"real-jimeng-1", "model":"Seedance_2.6_flash",
                "ratio":"9:16", "size":"720p", "duration":5, "count":2, "shots":[shot], "refs":[]}
        with patch.object(platforms, "call", return_value={"state":"connected"}):
            store.platform_status.refresh("jimeng-1", config)
        with patch.object(store, "provider", side_effect=fake_provider) as provider, patch.object(store, "config", return_value=config):
            assert not store.can_manage(operator, {"asset_managers":{"fixture":["fixture"]}})
            assert all(account["mode"] == "mock" for account in store.accounts(ordinary, config).values())
            assert store.accounts(operator, config) == store.accounts(teammate, config)
            plan = store.plan(operator, spec)
            assert plan["price"] == 70 and plan["can_submit"]
            for user, budget in ((ordinary, 70), (operator, 69)):
                try:
                    store.confirm(user, {"plan":plan["id"], "confirm":True, "budget":budget})
                    raise AssertionError("invalid confirmation succeeded")
                except WorkbenchError as error:
                    assert error.status in {403, 409}
            assert not any(call.args[1] == "submit" for call in provider.call_args_list)
            body = {"plan":plan["id"], "confirm":True, "budget":70}
            confirmed = store.confirm(operator, body)
            assert store.confirm(operator, body)["id"] == confirmed["id"]
            for _ in range(50):
                job = store.jobs(operator, project["id"])[0]
                if all(item["state"] == "running" for item in job["items"]):
                    break
                time.sleep(0.01)
            assert all(item["state"] == "running" for item in job["items"])
            assert sum(call.args[1] == "submit" for call in provider.call_args_list) == 2
            for index in range(10):
                store.advance(operator, confirmed["id"])
                time.sleep(0.02)
            assert all(item["state"] == "succeeded" for item in store.jobs(operator, project["id"])[0]["items"])
            with store.db() as conn:
                row = store.job(conn, operator, confirmed["id"])
                entries = json.loads(row["items"])
                entries[0].update(state="queued", remote=[])
                conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(entries), row["id"]))
            assert store.advance(operator, confirmed["id"])["items"][0]["state"] == "failed"
            assert sum(call.args[1] == "submit" for call in provider.call_args_list) == 2
    print("PASS shared account pool, explicit budget, batch idempotency and old jobs never submitted")


def accept_libtv_cli_status():
    import production_libtv_cli as libtv_cli

    with TemporaryDirectory() as directory:
        home = Path(directory)
        executable = home / libtv_cli.STATE / "bin/libtv-1.2.1"
        executable.parent.mkdir(parents=True)
        executable.touch()
        workspace = Workbench(home)
        profile = home / libtv_cli.STATE / "slot-1"
        message = {"platform":"libtv", "profile":"1", "action":"observe"}
        with patch.object(libtv_cli, "invoke", side_effect=AssertionError("empty slot called the official service")):
            assert libtv_cli.run(message, home, home)["state"] == "unconnected"
        (profile / "credentials.json").touch(mode=0o600)
        account = SimpleNamespace(returncode=0, stdout=b'{"activeAccount":{"accountId":7},"teamId":5}', stderr=b'')
        with patch.object(libtv_cli, "invoke", return_value=account) as check:
            assert libtv_cli.run(message, home, home)["team_scope"]
            assert check.call_args.args[-1] == ["account", "info"]
            assert libtv_cli.run({**message, "action":"quote"}, home, home)["credits"] is None
            assert libtv_cli.run({**message, "profile":"2"}, home, home)["state"] == "unconnected"
        assert "libtv-cli-1" in workspace.platform_status.entries({})
        assert "libtv-1" not in workspace.platform_status.entries({})
    print("PASS LibTV CLI isolated accounts, empty-slot status, team selection and unknown fee guard")


def accept_personal_workbench():
    with TemporaryDirectory() as directory:
        store = Workbench(Path(directory))
        owner = {"tenant":"fixture", "subject":"owner", "verified":False, "team_live":True, "private_libtv":True}
        ordinary = {**owner, "private_libtv":False}
        other = {**owner, "subject":"other"}
        principal = auth.digest(pack(store.principal(owner)))
        config = {"live":True}
        project = seed_legacy(store, store.create(owner, {"title":"LibTV 隔离样例"}))
        ref = {"id":"a"*32, "blob":"b"*32, "kind":"image", "name":"fixture.png"}
        spec = {"project":project["id"], "revision":1, "model":"Seedance 2.5", "ratio":"9:16", "size":"720p",
                "duration":5, "count":1, "shots":[project["versions"][0]["shots"][0]["id"]], "refs":[ref["id"]]}
        submitted = []

        def provider(account, action, *args, **kwargs):
            if action == "personal_access":
                return {"state":"personal_connected"} if account["personal_owner"] == principal else {}
            if action == "quote":
                return {"state":"personal_connected", "credits":None}
            if action == "submit":
                assert args[0]["unknown_charge"] and args[0]["budget"] is None
                submitted.append(account["profile"])
                return {"state":"running", "remote":[kwargs["job"]]}
            return {"state":"succeeded"}

        with patch.object(platforms, "call", return_value={"state":"personal_connected"}):
            for slot in (1, 2):
                store.platform_status.refresh(f"libtv-cli-{slot}", config)
        with \
                patch.object(store, "config", return_value=config), \
                patch.object(store, "provider", side_effect=provider), \
                patch.object(store, "refs", return_value=[ref]):
            assert not any(key.startswith("real-libtv") for key in store.accounts(ordinary, config))
            assert not any(key.startswith("real-libtv") for key in store.accounts(other, config))
            for slot in (1, 2):
                plan = store.plan(owner, {**spec, "account":f"real-libtv-{slot}"})
                assert plan["can_submit"] and plan["price"] is None and plan["unknown_charge"]
                assert not plan["official_url"]
                approval = {"plan":plan["id"],"confirm":True,"budget":None}
                for actor, body in ((owner, approval), (ordinary, {**approval,"unknown_charge":True})):
                    try:
                        store.confirm(actor, body)
                        raise AssertionError("ineligible LibTV confirmation")
                    except WorkbenchError as exc:
                        assert exc.status in {400, 403}
                approval["unknown_charge"] = True
                job = store.confirm(owner, approval)
                assert store.confirm(owner, approval)["id"] == job["id"]
                for _ in range(120):
                    store.advance(owner, job["id"])
                    current = next(item for item in store.jobs(owner, project["id"]) if item["id"] == job["id"])
                    if current["items"][0]["state"] == "succeeded":
                        break
                    time.sleep(0.02)
                assert current["items"][0]["state"] == "succeeded"
                assert not store.jobs(ordinary, project["id"])
        assert submitted == ["1","2"]
    print("PASS personal workbench: both slots, independent confirmations, unknown price and LAN privacy")


def accept_libtv_retained_login():
    import production_libtv_cli as libtv_cli

    with TemporaryDirectory() as directory:
        home = Path(directory)
        executable, slot, env = libtv_cli.environment(home, "1")
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch()
        stage = TemporaryDirectory(dir=slot)
        staged = Path(stage.name)
        (staged / "credentials.json").write_text("isolated fixture", encoding="utf-8")
        process = SimpleNamespace(wait=lambda timeout: 0, poll=lambda: 0)
        login = {"process":process, "owner":"a" * 64, "expected_team":"", "state":"waiting"}
        has_team = False

        def cli(path, config, settings, args):
            nonlocal has_team
            if args == ["account", "list"]:
                output = {"data":{"accounts":[{"accountId":7,"teamId":41,"accountName":"隔离团队"}]}}
            elif args == ["account", "use", "7"]:
                has_team = True
                output = {"ok":True}
            else:
                assert args == ["account", "info"]
                output = {"data":{"activeAccount":{"accountId":7,"teamId":41 if has_team else 0}}}
            return SimpleNamespace(returncode=0, stdout=json.dumps(output).encode(), stderr=b"")

        message = {"profile":"1", "owner":"a" * 64}
        with patch.object(libtv_cli, "invoke", side_effect=cli):
            libtv_cli.finish_login(login, executable, slot, env, stage)
            assert login["state"] == "team_required" and not staged.exists()
            assert (slot / libtv_cli.PENDING / "credentials.json").stat().st_mode & 0o077 == 0
            assert libtv_cli.run({**message,"action":"observe"}, home, home)["state"] == "team_required"
            assert libtv_cli.run({**message,"action":"login_teams","owner":"b"*64}, home, home)["error"] == "pending_owner"
            options = libtv_cli.run({**message,"action":"login_teams"}, home, home)
            assert options["teams"][0]["label"] == "隔离团队"
            assert libtv_cli.run({**message,"action":"login_bind","team":options["teams"][0]["id"]}, home, home)["state"] == "connected"
            assert libtv_cli.run({**message,"action":"observe"}, home, home)["state"] == "connected"
            assert libtv_cli.run({"profile":"2","action":"observe"}, home, home)["state"] == "unconnected"

        executable, personal, env = libtv_cli.environment(home, "2")
        pending = personal / libtv_cli.PENDING
        pending.mkdir(mode=0o700)
        (pending / "credentials.json").touch(mode=0o600)
        (pending / "owner.json").write_text('{"owner":"' + "a" * 64 + '"}', encoding="utf-8")
        entries = SimpleNamespace(returncode=0, stdout=b'{"accounts":[{"accountId":9,"accountType":1,"isActive":true}]}', stderr=b"")
        with patch.object(libtv_cli, "invoke", return_value=entries) as official:
            profile = {**message, "profile":"2"}
            assert libtv_cli.run({**profile, "action":"observe"}, home, home)["state"] == "personal_connected"
            assert libtv_cli.run({**profile, "action":"login_teams"}, home, home)["state"] == "personal_connected"
            quote = libtv_cli.run({**profile, "action":"quote"}, home, home)
            assert quote["credits"] is None and libtv_cli.PRICE_UNAVAILABLE in quote["detail"]
            assert libtv_cli.run({**profile, "action":"observe", "team_id":"41"}, home, home)["state"] == "team_required"
            assert all(call.args[-1] == ["account", "list"] for call in official.call_args_list)
            assert (pending / "credentials.json").exists() and not (personal / "active-profile").exists()

        status = Workbench(home).platform_status
        with patch.object(platforms, "call", side_effect=[{"state":"unconnected"},{"state":"personal_connected"}]) as provider:
            status.refresh("libtv-cli-1", {})
            assert status.refresh("libtv-cli-1", {})["state"] == "unconnected"
            assert provider.call_count == 1
            status.refresh("libtv-cli-1", {}, force=True)
        libtv = next(item for item in status.snapshot({}) if item["id"] == "libtv")
        assert libtv["connected"] == len(libtv["accounts"]) == 1
        assert libtv["accounts"][0]["generation"] is False
    print("PASS LibTV team binding, personal login without team, no unverifiable charges, and 1/2 status sync")


def accept_libtv_personal_task():
    import production_libtv_cli as libtv_cli

    with TemporaryDirectory() as directory:
        home = Path(directory)
        marker = home / ".local/state/production-workbench/live-enabled"
        marker.parent.mkdir(parents=True)
        marker.touch()
        blobs = home / "production-workbench/blobs"
        blobs.mkdir(parents=True)
        blob = "c" * 32
        (blobs / (blob + ".png")).write_bytes(b"isolated reference")
        trace = []
        owners = {"1":"a" * 64, "2":"b" * 64}
        for profile, owner in owners.items():
            executable, slot, _ = libtv_cli.environment(home, profile)
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.touch()
            pending = slot / libtv_cli.PENDING
            pending.mkdir(mode=0o700)
            (pending / "credentials.json").touch(mode=0o600)
            (pending / "owner.json").write_text(json.dumps({"owner":owner}), encoding="utf-8")

        def cli(executable, pending, env, args, timeout):
            assert Path(env["LIBTV_CONFIG_DIR"]) == pending
            trace.append((pending.parent.name, args))
            if args[:2] == ["project", "create"]:
                assert args[-2:] == ["--team-id", "0"]
                output = {"uuid":"canvas-" + pending.parent.name}
            elif args[0] == "upload":
                assert args[-1] == str(blobs / (blob + ".png"))
                output = {"nodeKey":"reference-id"}
            elif args[:2] == ["node", "create"]:
                assert "--prompt=fixture prompt" in args and "modeType=mixed2video" in args
                assert "model=star-video2.5" in args and args[-2:] == ["--left","reference-id"]
                output = {"data":{"nodeKey":"video-id"}}
            elif args[0] == "node":
                assert args == ["node", "video-id", "--project", "canvas-" + pending.parent.name, "--run"]
                assert timeout is None
                output = {"status":2}
            else:
                assert args[:3] == ["download", "-n", "video-id"]
                target = Path(args[-1]) / "result.mp4"
                target.write_bytes(b"\0\0\0\x20ftyp" + b"fixture only")
                return SimpleNamespace(returncode=0, stdout=str(target).encode() + b"\n", stderr=b"")
            return SimpleNamespace(returncode=0, stdout=json.dumps(output).encode(), stderr=b"")

        spec = {"model":"Seedance 2.5", "ratio":"9:16", "size":"720p", "duration":5, "count":1,
                "unknown_charge":True, "unit_price":None, "prompt":"fixture prompt"}
        with patch.object(libtv_cli, "invoke", side_effect=cli):
            for profile, owner in owners.items():
                request = {"personal":True,"owner":owner,"profile":profile,"job":profile * 32,"action":"submit",
                           "spec":spec,"refs":[{"name":"test.png","blob":blob,"kind":"image"}]}
                assert libtv_cli.run({**request,"owner":"f" * 64}, home, home)["error"] == "personal_account_denied"
                assert libtv_cli.run({**request,"spec":{**spec,"unknown_charge":False}}, home, home)["state"] == "failed"
                assert libtv_cli.run(request, home, home)["state"] == "running"
                assert libtv_cli.run(request, home, home)["state"] == "running"
                for _ in range(120):
                    result = libtv_cli.run({**request,"action":"poll"}, home, home)
                    if result["state"] == "succeeded":
                        break
                    time.sleep(0.02)
                assert result["state"] == "succeeded", result
                assert libtv_cli.run({**request,"action":"poll","profile":"2" if profile == "1" else "1"},
                                     home, home)["error"] == "personal_account_denied"
        assert [slot for slot, args in trace if "--run" in args] == ["slot-1","slot-2"]
    print("PASS LibTV personal CLI: 01/02 ownership, unknown-fee guard, reference upload, dedup, original query and media")


def accept_source_draft():
    with TemporaryDirectory() as directory:
        store = Workbench(Path(directory))
        user = {"tenant":"fixture", "subject":"fixture", "verified":False}
        with store.db():
            pass
        (store.root / "runtime.json").touch(mode=0o600)
        (store.root / "runtime.json").write_text('{"test_simulation":true}', encoding="utf-8")
        original = seed_legacy(store, store.create(user, {"title":"拆镜验收", "source":"短"}))
        key = original["id"]
        context = {"base":1, "source_hash":original["source_hash"]}
        try:
            store.source(user, key, context, "source-preview")
            raise AssertionError("incomplete source accepted")
        except WorkbenchError as error:
            assert error.status == 409
        shot = original["versions"][0]["shots"][0]["id"]
        plan = {"project":key, "revision":1, "account":"mock-jimeng", "model":"Seedance_2.5",
                "ratio":"9:16", "size":"720p", "duration":5, "count":1, "shots":[shot]}
        assert store.plan(user, plan)["can_submit"]
        text = "镜头1：走向吧台并抬头查看指示牌。\n字幕：这里是哪里？\n\n镜头2：从侧面拍下关门和整理桌面的动作。"
        saved = store.source(user, key, {**context, "source":text}, "source")
        context["source_hash"] = saved["source_hash"]
        preview = store.source(user, key, context, "source-preview")
        assert len(preview["shots"]) == 2 and preview["shots"][0]["dialogue"] == "这里是哪里？"
        assert saved["head"] == 1 and store.project_details(user, key)["source"] == text
        applied = store.source(user, key, {**context, "confirm":True}, "source-apply")
        assert applied["head"] == 2 and applied["versions"][0]["shots"] == preview["shots"]
        assert applied["versions"][1]["shots"] == original["versions"][0]["shots"]
        assert store.plan(user, {**plan, "revision":2, "shots":[preview["shots"][0]["id"]]})["can_submit"]
        changed = store.source(user, key, {"base":2, "source_hash":saved["source_hash"], "source":text + "\n补充镜头说明"}, "source")
        assert changed["head"] == 2
        assert store.plan(user, {**plan, "revision":2, "shots":[preview["shots"][0]["id"]]})["can_submit"]
    print("PASS source editing, reversible history and optional split preview")


def accept_platform_totals():
    with TemporaryDirectory() as directory:
        workspace = Workbench(Path(directory))
        status = workspace.platform_status
        config = {"platform_status_pending":{"jimeng":[3]}}
        with patch.object(platforms, "call", return_value={"state":"connected", "balance":0}):
            status.refresh("jimeng-1", config)
            status.refresh("jimeng-2", config)
        before = next(item for item in status.snapshot(config) if item["id"] == "jimeng")
        assert before["connected"] == len(before["accounts"]) == 2
        assert "simulation" not in before and "total" not in before
        with workspace.db() as conn:
            conn.execute("UPDATE platform_account_status SET attempted_at=0 WHERE id=?", ("jimeng-2",))
        with patch.object(platforms, "call", return_value={"state":"expired"}):
            status.refresh("jimeng-2", config)
        after = next(item for item in status.snapshot(config) if item["id"] == "jimeng")
        assert after["connected"] == len(after["accounts"]) == 1
        assert all(row["id"] != "jimeng-2" for row in after["accounts"])
        assert workspace.account_authorizations("jimeng", config)[1]["state"] == "expired"
    print("PASS the main roster excludes pending and expired slots and simulations")


def accept_asset_migration():
    with TemporaryDirectory() as directory:
        workspace = Workbench(Path(directory))
        workspace.root.mkdir()
        with closing(sqlite3.connect(workspace.root / "workbench.sqlite")) as conn, conn:
            conn.execute("""CREATE TABLE assets(id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, name TEXT, kind TEXT,
                         blob TEXT, visibility TEXT DEFAULT 'private', basic INTEGER DEFAULT 0, created REAL)""")
            for index, basic, visibility in ((1, 1, "shared"), (2, 1, "private"), (3, 0, "shared")):
                conn.execute("INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (str(index), "fixture", "owner", "fixture.png", "image", "blob", visibility, basic, 0))
        with workspace.db() as conn:
            rows = conn.execute("SELECT product_id,visibility FROM assets ORDER BY id").fetchall()
            assert [tuple(row) for row in rows] == [(N1_PRODUCT, "shared"), (N1_PRODUCT, "private"), (None, "shared")]
            conn.execute("UPDATE assets SET product_id=NULL WHERE id='1'")
        with Workbench(Path(directory)).db() as conn:
            assert conn.execute("SELECT product_id FROM assets WHERE id='1'").fetchone()[0] is None
        legacy_shot = dict(zip(FIELDS, (
            "20–25 秒", "顾客走向二号窗口取餐，镜头切回 N1 实机。片尾挂已核实商品页。",
            "字幕：Conoce NeuroBuddie N1", "跟拍取餐与自然反应，收尾拍真实 N1 和片尾文字。",
        )))
        assert template_shot(legacy_shot)
        assert not template_shot({**legacy_shot, "dialogue":"用户自由命名 N1"})
        owner = {"tenant":"fixture", "subject":"owner", "verified":False}
        default = workspace.create(owner, {})
        assert default["title"] == "NeuroBuddie 视频项目" and not default["versions"][0]["shots"]
        personal = workspace.create(owner, {"title":"个人命名 N1", "source":"用户原稿 NeuroBuddie N1"})
        assert personal["title"] == "个人命名 N1" and personal["source"] == "用户原稿 NeuroBuddie N1"
    print("PASS legacy migration preserves visibility and leaves unverified assets unfiled")


def project(store, session, title):
    return seed_legacy(store, call(session, "/projects", body={"title": title, "brief": "只换开场字幕"}).json())


def accept_api(store, alice, bob, outsider):
    call(requests.Session(), "/bootstrap", 401)
    call(requests.Session(), "/platform-status", 401)
    assert call(requests.Session(), "/auth").json() == {"oauth": False, "selection": True}
    first, other = project(store, alice, "验收 · N1 取餐"), project(store, bob, "验收 · N1 柜台")
    route = "/projects/" + first["id"]
    call(bob, route, 404)
    call(bob, route + "/save", 404, body={"base": 1, "shots": first["versions"][0]["shots"]})
    call(bob, route + "/jobs", 404)
    call(alice, "/account-status", 403, body={"account": "jimeng-operator"})
    directory = call(alice, "/platform-status").json()
    assert [platform["id"] for platform in directory] == ["libtv", "jimeng", "vidu"]
    assert all("simulation" not in platform for platform in directory)
    call(alice, "/platform-status/jimeng-99999/refresh", 404, body={})
    call(alice, "/projects", 403, body={"title": "跨站"}, headers={"Origin": "http://external.invalid"})
    original = first["versions"][0]["shots"]
    updated = call(alice, route + "/rewrite", body={"base": 1, "shot": original[0]["id"],
                                                    "instruction": "Dos ventanillas."}).json()
    assert updated["versions"][0]["shots"][1:] == original[1:]
    assert "Dos ventanillas." in updated["versions"][0]["shots"][0]["prompt"]
    call(alice, route + "/save", 409, body={"base": 1, "shots": original})
    restored = call(alice, route + "/restore", body={"number": 1, "base": 2}).json()
    assert restored["head"] == 3 and restored["versions"][0]["shots"] == original
    print("PASS project isolation, rewrite preservation, conflict and revision restore")

    image = io.BytesIO()
    Image.new("RGB", (720, 500), color="#5a7b8c").save(image, "PNG")
    image = image.getvalue()
    headers = {"Content-Type": "application/octet-stream"}
    asset = call(alice, "/assets?name=workbench-test.png", data=image, headers=headers).json()
    key = asset["id"]
    endpoint = "/assets/" + key
    assert asset["visibility"] == "private"
    assert asset["product_id"] is None
    call(bob, endpoint, 404)
    call(bob, endpoint + "/preview", 404)
    call(bob, endpoint + "/thumbnail", 404)
    call(bob, "/assets?name=bad.png&basic=1", 403, data=image, headers=headers)
    foundation = call(alice, "/assets?name=N1-test.png&basic=1", data=image, headers=headers).json()
    assert foundation["basic"] and foundation["visibility"] == "shared" and foundation["product_id"] == N1_PRODUCT
    call(bob, "/assets/" + foundation["id"] + "/original")
    call(outsider, "/assets/" + foundation["id"], 404)
    assert not call(outsider, "/assets").json()
    call(alice, endpoint + "/visibility", body={"visibility": "preview"})
    preview = call(bob, endpoint + "/preview")
    assert preview.headers["Content-Type"] == "image/jpeg" and Image.open(io.BytesIO(preview.content)).width == 480
    assert preview.headers["Cache-Control"] == "private, no-store"
    call(bob, endpoint + "/original", 404)
    call(bob, endpoint + "/download", 404)
    call(bob, endpoint + "/visibility", 404, body={"visibility": "shared"})
    call(bob, endpoint + "/product", 404, body={"product_id": N1_PRODUCT})
    call(bob, endpoint + "/replace?name=spoof.png", 404, data=image, headers=headers)
    call(bob, endpoint + "/delete", 404, body={})
    call(alice, endpoint + "/product", body={"product_id": N1_PRODUCT})
    moved = call(bob, endpoint).json()
    assert moved["product_id"] == N1_PRODUCT and moved["visibility"] == "preview"
    thumb = call(bob, endpoint + "/thumbnail")
    assert thumb.headers["Cache-Control"] == "private, no-store" and thumb.headers["Content-Type"] == "image/jpeg"
    encoded = urlencode({"product_id": N1_PRODUCT, "name": "same-file.png", "upload_id": uuid.uuid4().hex})
    first_upload = call(alice, "/assets?" + encoded, data=image, headers=headers).json()
    replayed = call(alice, "/assets?" + encoded, data=image, headers=headers).json()
    same_name = call(alice, "/assets?" + urlencode({"product_id": N1_PRODUCT, "name": "same-file.png"}),
                     data=image, headers=headers).json()
    assert first_upload["visibility"] == "shared" and first_upload["product_id"] == N1_PRODUCT
    assert first_upload["id"] == replayed["id"] and same_name["id"] != first_upload["id"]
    video = call(alice, "/assets?name=poster-test.mp4&product_id=" + N1_PRODUCT,
                 data=Path(FIXTURE).read_bytes(), headers=headers).json()
    video_path = "/assets/" + video["id"]
    poster = call(bob, video_path + "/thumbnail")
    assert poster.headers["Content-Type"] == "image/jpeg" and Image.open(io.BytesIO(poster.content)).height == 480
    call(alice, video_path + "/visibility", body={"visibility":"preview"})
    call(bob, video_path + "/thumbnail")
    call(bob, video_path + "/preview", 206, headers={"Range":"bytes=0-31"})
    call(bob, video_path + "/download", 404)
    call(alice, video_path + "/visibility", body={"visibility":"private"})
    call(bob, video_path + "/thumbnail", 404)
    call(bob, video_path + "/preview", 404, headers={"Range":"bytes=0-31"})

    bob_route = "/projects/" + other["id"]
    job_plan = {"project": other["id"], "revision": other["head"], "account": "mock-jimeng",
                "model": "Seedance_2.5", "ratio": "9:16", "duration": 5, "size": "720p", "count": 1,
                "shots": [other["versions"][0]["shots"][0]["id"]], "refs": [key]}
    call(bob, bob_route + "/assets", 404, body={"asset": key, "add": True})
    call(bob, "/plans", 404, body=job_plan)
    call(alice, endpoint + "/visibility", body={"visibility": "shared"})
    assert call(bob, endpoint + "/download").content == image
    call(bob, bob_route + "/assets", body={"asset": key, "add": True})
    ready = call(bob, "/plans", body=job_plan).json()
    call(alice, endpoint + "/visibility", body={"visibility": "private"})
    call(bob, endpoint + "/thumbnail", 404)
    call(bob, endpoint + "/preview", 404, headers={"Range": "bytes=0-100"})
    call(bob, endpoint + "/download", 404)
    assert not call(bob, bob_route).json()["assets"]
    call(bob, "/jobs", 404, body={"plan": ready["id"], "confirm": True, "budget": 0})
    call(alice, endpoint + "/replace?name=replaced.png", data=image, headers=headers)
    replaced = call(alice, endpoint).json()
    assert replaced["name"] == "replaced.png" and replaced["product_id"] == N1_PRODUCT and replaced["visibility"] == "private"
    call(alice, endpoint + "/delete", body={})
    call(alice, endpoint + "/preview", 404)
    print("PASS asset folders, team scopes, thumbnail revocation, moves, upload replay and same-name protection")

    for platform, contract in platforms.CONTRACTS.items():
        assert call(alice, "/account-status", body={"account": "mock-" + platform}).json()["state"] == "mock"
        spec = {"project": first["id"], "revision": 3, "account": "mock-" + platform,
                "model": contract["models"][0], "ratio": "9:16", "duration": 5, "size": "720p",
                "count": 1, "shots": [original[0]["id"]], "refs": [], "transient": True}
        plan = call(alice, "/plans", body=spec).json()
        assert plan["price"] == 0 and plan["quantity"] == 1 and plan["spec"]["mode"] == "mock"
        call(alice, "/jobs", 400, body={"plan": plan["id"], "confirm": False, "budget": 0})
        confirm = {"plan": plan["id"], "confirm": True, "budget": 0}
        call(bob, "/jobs", 404, body=confirm)
        job = call(alice, "/jobs", body=confirm).json()
        assert call(alice, "/jobs", body=confirm).json()["id"] == job["id"]
        duplicated = call(alice, "/plans", body=spec).json()
        assert call(alice, "/jobs", body={**confirm, "plan": duplicated["id"]}).json()["id"] == job["id"]
        path = "/jobs/" + job["id"]
        item = job["items"][0]["id"]
        media = path + "/media/" + item
        call(alice, media, 404)
        call(bob, path + "/advance", 404, body={})
        for state in ("running", "query_error", "succeeded"):
            response = call(alice, path + "/advance", body={}).json()
            assert response["items"][0]["id"] == item and response["items"][0]["state"] == state
        call(bob, media, 404, headers={"Range": "bytes=0-31"})
        data = call(alice, media, 206, headers={"Range": "bytes=0-31"})
        assert data.content[4:8] == b"ftyp" and data.headers["Cache-Control"] == "private, no-store"
        assert call(alice, media, method="HEAD").headers["Content-Type"] == "video/mp4"
        assert "attachment" in call(alice, media + "?download=1").headers["Content-Disposition"]
        print("PASS", platform, "quote, confirmation, dedup, timeout, original recovery, range and download")


def accept_browser(store, token, second_token, evidence=None):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1360, "height": 1000})
        context.add_cookies([{"name": auth.SESSION, "value": token, "url": ORIGIN}])
        teammate = browser.new_context()
        teammate.add_cookies([{"name": auth.SESSION, "value": second_token, "url": ORIGIN}])
        shared_page = teammate.new_page()
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(ORIGIN + auth.PAGE, wait_until="networkidle")
        page.get_by_role("heading", name="视频制作工作台").wait_for()
        page.get_by_role("button", name="新建", exact=True).click()
        assert page.locator("#title").input_value() == "NeuroBuddie 视频项目"
        page.locator("#title").fill("浏览器验收 · N1")
        page.locator("#new-brief").fill("仅更换开头")
        with page.expect_response(lambda response: response.url.endswith(auth.API + "/projects") and response.request.method == "POST") as created:
            page.get_by_role("button", name="建立草稿").click()
        page.locator("#production-context").get_by_text("浏览器验收 · N1", exact=False).wait_for()
        seed_legacy(store, created.value.json())
        page.reload()
        page.locator("#tab-story").click()
        page.locator("#legacy-editor > summary").click()
        page.get_by_role("button", name="镜头 2", exact=True).click()
        assert page.locator("#shot-heading").inner_text() == "镜头 2"
        assert page.locator("#shot-edit textarea").count() == 3
        page.locator("#shot-edit").get_by_label("画面与动作").fill("顾客查看收据后走向取餐窗口。")
        page.get_by_role("button", name="镜头 1", exact=True).click()
        page.get_by_role("button", name="镜头 2", exact=True).click()
        assert page.locator("#shot-edit").get_by_label("画面与动作").input_value() == "顾客查看收据后走向取餐窗口。"
        page.locator("#save").click()
        page.locator("#revision-label").get_by_text("版本 2").wait_for()
        page.get_by_role("button", name="镜头 1", exact=True).click()
        page.get_by_role("button", name="重制此镜头").click()
        if page.locator("#rewrite-real").is_visible():
            page.locator("#rewrite-real").uncheck()
        page.locator("#rewrite-note").fill("保留取餐窗口，开头改成顾客看收据。")
        page.get_by_role("button", name="记录重制要求").click()
        page.locator("#revision-label").get_by_text("版本 3").wait_for()
        page.get_by_role("button", name="版本记录").click()
        page.locator("#comparison article[data-changed=true]").first.wait_for()
        page.get_by_role("button", name="恢复为新版本").click()
        page.locator("#revision-label").get_by_text("版本 4").wait_for()
        if evidence:
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=evidence / "01-workbench.png")
            page.locator("#story-view").screenshot(path=evidence / "02-storyboard.png")
        page.locator("#tab-story").focus()
        page.locator("#tab-story").press("ArrowLeft")
        product_tab = page.locator("#asset-folders").get_by_role("button", name="NeuroBuddie", exact=True)
        private_tab = page.locator("#asset-folders").get_by_role("button", name="个人素材")
        assert product_tab.get_attribute("aria-pressed") == "true"
        foundation = page.locator("#asset-list .asset").filter(has_text="N1-test.png")
        foundation.get_by_text("NeuroBuddie 基础素材", exact=True).wait_for()
        name = "浏览器测试图-产品素材长文件名-画面与参考说明-网格截断测试.png"
        retry_name = "浏览器待重试图.png"
        video_name = "浏览器测试视频.mp4"
        activity = []

        def intermittent(route):
            params = parse_qs(urlsplit(route.request.url).query)
            activity.append(params)
            if params.get("name") == [retry_name] and sum(p.get("name") == [retry_name] for p in activity) == 1:
                route.fulfill(status=503, json={"error":"模拟网络暂时失联"})
            else:
                route.continue_()

        page.route("**/api/video-production/assets?*", intermittent)
        choose_upload(page, [image_upload(name), video_upload(video_name), image_upload(retry_name)], "shared")
        page.locator("#upload-retry").wait_for()
        assert "共 3 个 · 成功 2 · 失败 1" in page.locator("#upload-summary").inner_text()
        assert "模拟网络暂时失联" in page.locator("#upload-items").inner_text()
        asset = page.locator("#asset-list .asset").filter(has_text=name)
        video_card = page.locator("#asset-list .asset").filter(has_text=video_name)
        asset.locator("img[data-loaded=true]").wait_for()
        video_card.locator("img[data-loaded=true]").wait_for()
        assert asset.locator(".asset-title").get_attribute("title") == name
        assert asset.locator(".asset-title").evaluate("el => el.scrollWidth > el.clientWidth")
        assert video_card.locator(".asset-play").is_visible()
        if evidence:
            page.locator("#assets").screenshot(path=evidence / "03-assets-batch.png")
        page.locator("#upload-toggle").click()
        assert not page.locator("#upload-detail").is_visible()
        page.locator("#upload-toggle").click()
        assert page.locator("#upload-detail").is_visible()
        private_tab.click()
        assert not page.locator("#upload-batch").is_visible()
        assert "NeuroBuddie" in page.locator("#upload-other").inner_text()
        assert "NeuroBuddie N1" not in page.locator("#upload-other").inner_text()
        assert not asset.count() and not video_card.count()
        dropped = [image_upload("个人测试图.png"), video_upload("个人测试视频.mp4")]
        page.locator("#drop-assets").evaluate("""(target, files) => {
            const data = new DataTransfer();
            for (const file of files) data.items.add(new File([Uint8Array.from(file.buffer)], file.name, {type:file.mimeType}));
            target.dispatchEvent(new DragEvent("drop", {bubbles:true, cancelable:true, dataTransfer:data}));
        }""", [{**file, "buffer":list(file["buffer"])} for file in dropped])
        page.locator("#upload-dialog[open]").wait_for()
        assert page.locator("#asset-visibility").input_value() == "private"
        page.locator("#asset-upload-submit").click()
        page.locator("#upload-summary").get_by_text("成功 2 · 失败 0", exact=False).wait_for()
        personal = page.locator("#asset-list .asset").filter(has_text="个人测试视频.mp4")
        personal.get_by_text("仅自己可见", exact=True).wait_for()
        page.locator("#upload-other").click()
        page.get_by_role("button", name="重试 " + retry_name, exact=True).click()
        page.locator("#upload-summary").get_by_text("成功 3 · 失败 0", exact=False).wait_for()
        product_attempts = [item for item in activity if item.get("product_id") == [N1_PRODUCT]]
        assert len(product_attempts) == 4 and product_attempts[2] == product_attempts[3]
        assert all(p["visibility"] == ["shared"] for p in product_attempts)
        page.unroute("**/api/video-production/assets?*", intermittent)
        video_card.get_by_role("button", name="预览 " + video_name, exact=True).click()
        page.wait_for_function("document.querySelector('#player').readyState >= 2")
        page.locator("#player").evaluate("video => video.play()")
        page.wait_for_function("document.querySelector('#player').currentTime > 0")
        if evidence:
            page.screenshot(path=evidence / "04-asset-video.png")
        page.locator("#media-dialog [data-close]").click()
        video_card.get_by_role("button", name="更多操作").click()
        page.locator("#asset-actions-dialog").get_by_role("button", name="引用到当前项目").click()
        page.locator("#tab-story").click()
        page.wait_for_function("document.querySelector('#stage-player').readyState >= 2")
        page.locator("#stage-player").evaluate("video => video.play()")
        page.wait_for_function("document.querySelector('#stage-player').currentTime > 0")
        page.locator("#tab-library").click()
        assert page.locator("#stage-player").get_attribute("src") is None
        shared_page.goto(ORIGIN + auth.PAGE, wait_until="networkidle")
        peer_asset = shared_page.locator("#asset-list .asset").filter(has_text=name)
        peer_asset.get_by_role("button", name="更多操作").click()
        shared_page.locator("#asset-actions-dialog").get_by_role("button", name="引用到当前项目").click()
        peer_asset.get_by_role("button", name="更多操作").click()
        menu = shared_page.locator("#asset-actions-dialog")
        menu.get_by_role("button", name="从项目移除").wait_for()
        menu.locator("[data-close]").click()
        asset.get_by_role("button", name="更多操作").click()
        page.locator("#asset-actions-dialog").get_by_label("共享范围").select_option("preview")
        asset.locator(".status-pill").filter(has_text="可查阅共享").wait_for()
        shared_page.locator("#reload-assets").click()
        peer_asset.get_by_text("可查阅共享", exact=True).wait_for()
        assert not peer_asset.get_by_role("button", name="更多操作", exact=True).count()
        peer_asset.get_by_role("button", name="预览 " + name, exact=True).click()
        shared_page.wait_for_function("document.querySelector('#image-preview').naturalWidth === 480")
        assert shared_page.locator("#media-title").inner_text() == name
        if evidence:
            shared_page.screenshot(path=evidence / "05-asset-image.png")
        shared_page.locator("#media-dialog [data-close]").click()
        asset_id = asset.get_attribute("data-asset")
        cover_url = "**/api/video-production/assets/" + asset_id + "/thumbnail"
        page.route(cover_url, lambda route: route.abort())
        page.locator("#reload-assets").click()
        asset.get_by_text("缩略图暂不可用").wait_for()
        page.unroute(cover_url)
        page.locator("#reload-assets").click()
        asset.locator("img[data-loaded=true]").wait_for()
        teammate.close()
        print("PASS browser shot edit and recovery, inline player, drag-drop, isolated batch drawers and single-file retry")
        page.get_by_role("button", name="浏览器验收 · N1", exact=True).click()
        page.locator("#tab-story").click()
        if page.locator("#legacy-editor").get_attribute("open") is None:
            page.locator("#legacy-editor > summary").click()
        page.locator("#legacy-shot-transfer").click()
        page.locator("#platform").select_option("libtv")
        page.locator("#account").select_option("mock-libtv")
        plan_route = "**/api/video-production/plans"

        def unknown_libtv_price(route):
            result = route.fetch().json()
            result["spec"]["mode"] = "live"
            result.update(price=None, can_submit=False, official_url="https://www.libtv.com/")
            route.fulfill(json=result)

        page.route(plan_route, unknown_libtv_price)
        page.evaluate("""() => {
            Object.defineProperty(navigator, 'clipboard', {value:undefined, configurable:true});
            document.execCommand = command => {
                const field = document.activeElement;
                if (command !== 'copy' || field.tagName !== 'TEXTAREA') return false;
                window.acceptanceClipboard = field.value;
                return true;
            };
        }""")
        with page.expect_response(lambda response: response.url.endswith(auth.API + "/plans")) as quoted:
            page.get_by_role("button", name="查看报价与确认单").click()
        expected = "\n\n".join(shot["prompt"] if shot.get("raw") else "\n".join(
            (shot["prompt"], shot["visual"], shot["dialogue"])) for shot in quoted.value.json()["spec"]["shots"])
        page.locator("#plan-copy-prompts").click()
        assert page.evaluate("window.acceptanceClipboard") == expected
        assert page.locator("#plan-official").get_attribute("href") == "https://www.libtv.com/"
        assert page.locator("#confirm-submit").is_disabled()
        page.locator("#confirm-dialog [data-close]").click()
        page.unroute(plan_route)
        print("PASS browser LibTV unknown price, copy exact prompts, official link and disabled submission")
        for platform in platforms.CONTRACTS:
            page.locator("#platform").select_option(platform)
            page.locator("#account").select_option("mock-" + platform)
            page.get_by_role("button", name="检查账号授权").click()
            page.locator("#account-note").get_by_text("模拟账号", exact=False).wait_for()
            page.locator("#transient").check()
            page.get_by_role("button", name="查看报价与确认单").click()
            page.locator("#confirm-dialog[open]").wait_for()
            page.locator("#consent").check()
            with page.expect_response(lambda response: response.url.endswith(auth.API + "/jobs")
                                      and response.request.method == "POST") as submitted:
                page.get_by_role("button", name="确认提交").click()
            assert submitted.value.status == 200
            card = page.locator("#jobs .job").filter(has_text=platforms.CONTRACTS[platform]["label"]).first
            card.get_by_text("模拟状态查询超时", exact=False).wait_for(timeout=16000)
            card.get_by_role("button", name="回查原任务").click()
            card.get_by_role("button", name="预览成片").click()
            page.locator("#player").wait_for()
            page.wait_for_function("document.querySelector('#player').readyState >= 2")
            page.locator("#player").evaluate("video => video.play()")
            page.wait_for_function("document.querySelector('#player').currentTime > 0")
            if evidence and platform == "vidu":
                page.wait_for_function("document.querySelector('#player').currentTime >= 1")
                page.locator("#player").evaluate("video => { video.pause(); }")
                page.screenshot(path=evidence / "07-job-player.png")
            with page.expect_download() as download:
                page.locator("#download").click()
            assert download.value.suggested_filename.endswith(".mp4")
            page.locator("#media-dialog [data-close]").click()
            print("PASS browser", platform, "visual confirmation, original recovery, actual playback and download")
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator("#tab-library").click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator("#asset-list").evaluate("grid => getComputedStyle(grid).gridTemplateColumns.split(' ').length") >= 2
        assert page.locator(".studio-bar").evaluate("bar => getComputedStyle(bar).position") == "static"
        page.locator(".vp-nav summary").click()
        nav_bottom = page.locator(".vp-nav .app-nav").bounding_box()
        tabs_top = page.locator("#work-tabs").bounding_box()
        assert nav_bottom["y"] + nav_bottom["height"] <= tabs_top["y"]
        page.locator(".vp-nav summary").click()
        if evidence:
            page.locator("#assets").screenshot(path=evidence / "06-assets-mobile.png")
        assert not errors, errors
        browser.close()
        print("PASS mobile layout and browser JavaScript")


def accept_lan_directory(store):
    from playwright.sync_api import sync_playwright

    stamp = uuid.uuid4().hex[:12]
    title = "内网选人验收 " + stamp
    name = "内网素材验收-" + stamp + ".png"
    stopped = [stamp + "-paused.png", stamp + "-queued.mp4"]
    actor_tenant = "feishu-lan"
    selected_tokens = set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        context = browser.new_context()
        page = context.new_page()
        try:
            people = page.request.get(ORIGIN + auth.API + "/directory").json()
            first = people[0]["name"]
            second = next(person["name"] for person in people if person["name"] != first)
            page.goto(ORIGIN + auth.PAGE, wait_until="networkidle")

            def select(container, label):
                with page.expect_response(lambda response: response.url.endswith(auth.API + "/select")) as selected:
                    page.locator(container).get_by_role("button", name=label, exact=True).first.click()
                assert selected.value.status == 200
                page.locator("#identity").get_by_text(label, exact=True).wait_for()
                selected_tokens.update(auth.digest(item["value"]) for item in context.cookies(ORIGIN + auth.API)
                                       if item["name"] == auth.LAN_SESSION)

            select("#signin-people", first)
            boot_a = page.request.get(ORIGIN + auth.API + "/bootstrap").json()
            assert boot_a["selection"] and not boot_a["manage"]
            real_accounts = [item["id"] for item in boot_a["accounts"] if item["mode"] == "live"]
            if store.config().get("live"):
                assert {"real-jimeng-1", "real-jimeng-2", "real-vidu-1"} <= set(real_accounts)
                libtv = next(item for item in page.request.get(ORIGIN + auth.API + "/platform-status").json()
                             if item["id"] == "libtv")
                for account in libtv["accounts"]:
                    key = "real-libtv-" + account["id"].rsplit("-", 1)[-1]
                    assert key not in real_accounts
                assert not any(item.get("personal") for item in boot_a["accounts"])
            page.locator("#tab-platforms").click()
            page.locator("#platform-summary [data-platform=vidu]").wait_for()
            page.locator("#tab-library").click()
            page.get_by_role("button", name="新建", exact=True).click()
            page.locator("#title").fill(title)
            page.get_by_role("button", name="建立草稿").click()
            page.locator("#production-context").get_by_text(title, exact=False).wait_for()
            detail = next(item for item in page.request.get(ORIGIN + auth.API + "/bootstrap").json()["projects"]
                          if item["title"] == title)
            page.locator("#tab-library").click()
            folders = page.locator("#asset-folders")
            product_tab = folders.get_by_role("button", name="NeuroBuddie", exact=True)
            private_tab = folders.get_by_role("button", name="个人素材")
            assert product_tab.get_attribute("aria-pressed") == "true"
            private_tab.click()
            choose_upload(page, image_upload(name), "private")
            asset = page.locator("#asset-list .asset").filter(has_text=name)
            asset.locator(".status-pill").filter(has_text="仅自己可见").wait_for()
            asset_id = next(item["id"] for item in page.request.get(ORIGIN + auth.API + "/assets").json()
                            if item["name"] == name)

            def switch(label):
                page.get_by_role("button", name="切换人员").click()
                page.locator("#people-dialog[open]").wait_for()
                select("#switch-people", label)
                page.wait_for_load_state("networkidle")

            switch(second)
            boot_b = page.request.get(ORIGIN + auth.API + "/bootstrap").json()
            assert [item["id"] for item in boot_b["accounts"] if item["mode"] == "live"] == real_accounts
            assert not page.get_by_role("button", name=title, exact=True).count()
            private_tab.click()
            assert not asset.count()
            assert page.request.get(ORIGIN + auth.API + "/projects/" + detail["id"]).status == 404
            assert page.request.get(ORIGIN + auth.API + "/assets/" + asset_id + "/thumbnail").status == 404
            assert page.request.post(ORIGIN + auth.API + "/projects", data={"title": title}, headers={
                "Origin": ORIGIN, "X-Workbench-Context": boot_a["context"]
            }).status == 409

            switch(first)
            page.get_by_role("button", name=title, exact=True).wait_for()
            private_tab.click()
            asset.get_by_role("button", name="更多操作").click()
            menu = page.locator("#asset-actions-dialog")
            menu.get_by_label("素材归属").select_option(N1_PRODUCT)
            asset.wait_for(state="detached")
            product_tab.click()
            asset.locator(".status-pill").filter(has_text="仅自己可见").wait_for()
            asset.get_by_role("button", name="更多操作").click()
            menu.get_by_label("共享范围").select_option("shared")
            asset.locator(".status-pill").filter(has_text="完全共享").wait_for()
            switch(second)
            asset.locator(".status-pill").filter(has_text="完全共享").wait_for()
            asset.get_by_role("button", name="更多操作").click()
            assert menu.get_by_role("link", name="下载原件", exact=True).is_visible()
            assert not menu.get_by_role("button", name="删除", exact=True).count()
            menu.locator("[data-close]").click()
            asset.get_by_role("button", name="预览 " + name, exact=True).click()
            page.wait_for_function("document.querySelector('#image-preview').naturalWidth === 720")
            page.locator("#media-dialog [data-close]").click()
            page.evaluate("""(files) => {
                const send = window.fetch.bind(window);
                window.fetch = (url, options) => {
                    const name = new URL(url, location.href).searchParams.get("name");
                    if (!files.includes(name)) return send(url, options);
                    const count = Number(sessionStorage.getItem("test-uploads") || "0") + 1;
                    sessionStorage.setItem("test-uploads", count);
                    return new Promise((_, reject) => options.signal.addEventListener("abort", () => {
                        sessionStorage.setItem("test-upload-aborted", "1");
                        reject(new DOMException("测试上传已取消", "AbortError"));
                    }, {once:true}));
                };
            }""", stopped)
            choose_upload(page, [image_upload(stopped[0]), video_upload(stopped[1])], "shared")
            page.wait_for_function("sessionStorage.getItem('test-uploads') === '1'")
            switch(first)
            assert not page.locator("#upload-batch").is_visible()
            assert page.evaluate("sessionStorage.getItem('test-uploads')") == "1"
            assert page.evaluate("sessionStorage.getItem('test-upload-aborted')") == "1"
            assert all(item["name"] not in stopped for item in page.request.get(ORIGIN + auth.API + "/assets").json())
            print("PASS ordinary LAN browser A/B, asset moves, shared and private scopes, stale requests, and queued switch")
        finally:
            context.close()
            browser.close()
            with store.db() as conn:
                asset_keys = (actor_tenant, name, *stopped)
                assets = conn.execute("SELECT * FROM assets WHERE tenant=? AND name IN (?,?,?)", asset_keys).fetchall()
                conn.executemany("DELETE FROM asset_uploads WHERE tenant=? AND asset=?",
                                 [(actor_tenant, row["id"]) for row in assets])
                conn.execute("DELETE FROM assets WHERE tenant=? AND name IN (?,?,?)", asset_keys)
                for table, column in (("revisions", "project"), ("project_assets", "project")):
                    conn.execute(f"DELETE FROM {table} WHERE {column} IN (SELECT id FROM projects WHERE tenant=? AND title=?)",
                                 (actor_tenant, title))
                conn.execute("DELETE FROM projects WHERE tenant=? AND title=?", (actor_tenant, title))
                conn.executemany("DELETE FROM sessions WHERE token=?", [(token,) for token in selected_tokens])
            for row in assets:
                store.remove_blob(row)


def cleanup_tenant(store, tenant):
    with store.db() as conn:
        rows = conn.execute("SELECT * FROM assets WHERE tenant=?", (tenant,)).fetchall()
        conn.execute("DELETE FROM asset_uploads WHERE tenant=?", (tenant,))
        conn.execute("DELETE FROM assets WHERE tenant=?", (tenant,))
        for table, column in (("revisions", "project"), ("project_assets", "project")):
            conn.execute(f"DELETE FROM {table} WHERE {column} IN (SELECT id FROM projects WHERE tenant=?)", (tenant,))
        for table in ("projects", "plans", "jobs", "sessions"):
            conn.execute(f"DELETE FROM {table} WHERE tenant=?", (tenant,))
    for row in rows:
        store.remove_blob(row)


def capture_studio(store, media, evidence):
    from playwright.sync_api import sync_playwright

    media = media.resolve()
    assert media.is_relative_to("/workspace/output")
    samples = sorted(file for file in media.iterdir() if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".mp4"})
    portraits = [file.name for file in samples if file.suffix == ".mp4"]
    assert len(samples) >= 4 and portraits
    tenant = "visual-review-" + uuid.uuid4().hex
    _, token = owner_session(store, tenant, "visual", "素材验收")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1440, "height": 930})
            context.add_cookies([{"name":auth.SESSION, "value":token, "url":ORIGIN}])
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(ORIGIN + auth.PAGE, wait_until="networkidle")
            page.get_by_role("heading", name="此处暂无素材").wait_for()
            page.screenshot(path=evidence / "studio-desktop-empty.png")
            page.set_viewport_size({"width":390, "height":844})
            page.screenshot(path=evidence / "studio-mobile-empty.png")
            page.set_viewport_size({"width":1440, "height":930})
            page.locator("#tab-story").click()
            page.get_by_role("heading", name="还没有脚本项目").wait_for()
            page.locator("#story-empty").get_by_role("button", name="新建项目", exact=True).click()
            page.locator("#title").fill("N1 取餐柜台短片")
            page.locator("#new-brief").fill("西语顾客在美国餐厅取餐。保留真实英西播报与等待。")
            with page.expect_response(lambda response: response.url.endswith(auth.API + "/projects") and response.request.method == "POST") as created:
                page.get_by_role("button", name="建立草稿").click()
            page.locator("#project-title").get_by_text("N1 取餐柜台短片").wait_for()
            seed_legacy(store, created.value.json())
            page.reload()
            page.locator("#tab-story").click()
            page.locator("#legacy-editor > summary").click()
            page.locator("#shot-heading").get_by_text("镜头 1", exact=True).wait_for()
            page.locator("#tab-library").click()
            page.locator("#open-upload").click()
            page.locator("#asset-file").set_input_files([str(file) for file in samples])
            page.screenshot(path=evidence / "studio-upload.png")
            page.locator("#asset-upload-submit").click()
            page.locator("#upload-summary").get_by_text(f"成功 {len(samples)} · 失败 0", exact=False).wait_for()
            page.wait_for_function("(count) => document.querySelectorAll('#asset-list img[data-loaded=true]').length === count",
                                   arg=len(samples))
            page.locator("#upload-toggle").click()
            page.screenshot(path=evidence / "studio-desktop-library.png")
            video = page.locator("#asset-list .asset").filter(has_text=portraits[0])
            video.get_by_role("button", name="更多操作").click()
            page.locator("#asset-actions-dialog").get_by_role("button", name="引用到当前项目").click()
            page.locator("#tab-story").click()
            page.wait_for_function("document.querySelector('#stage-player').readyState >= 2")
            page.locator("#stage-player").evaluate("video => { video.currentTime = 2; video.pause(); }")
            page.wait_for_function("document.querySelector('#stage-player').seeking === false")
            page.screenshot(path=evidence / "studio-desktop-story.png")
            page.set_viewport_size({"width":390, "height":844})
            page.locator("#stage-player").evaluate("async video => { await video.play(); video.pause(); }")
            page.mouse.move(5, 145)
            page.screenshot(path=evidence / "studio-mobile-story.png")
            page.locator("#tab-library").click()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=evidence / "studio-mobile-library.png")
            video.get_by_role("button", name="预览 " + portraits[0], exact=True).click()
            page.wait_for_function("document.querySelector('#player').readyState >= 2")
            assert page.locator("#player").evaluate("video => video.videoHeight > video.videoWidth")
            page.locator("#player").evaluate("video => { video.currentTime = 2; video.pause(); }")
            page.wait_for_function("document.querySelector('#player').seeking === false")
            page.screenshot(path=evidence / "studio-mobile-player.png")
            assert not errors, errors
            browser.close()
        print("PASS desktop and mobile real-media visual proof, empty and populated")
    finally:
        cleanup_tenant(store, tenant)


def accept_platform_accounts(store, evidence):
    from playwright.sync_api import expect, sync_playwright

    tenant = "visual-review-" + uuid.uuid4().hex
    token = auth.issue_session(store.db, tenant, "observer", "账号状态验收", age=600, verified=False)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width":1440, "height":930})
            context.add_cookies([{"name":auth.LAN_SESSION, "value":token, "url":ORIGIN}])
            page = context.new_page()
            errs = []
            page.on("pageerror", lambda error: errs.append(str(error)))
            page.goto(ORIGIN + auth.PAGE, wait_until="networkidle")
            assert page.locator("#projects").inner_text() == "暂无项目"
            assert page.locator("#platform-at-a-glance [data-platform]").count() == 3
            page.locator("#tab-platforms").click()
            snapshots = page.request.get(ORIGIN + auth.API + "/platform-status").json()
            def check_connections(platform):
                key = platform["id"]
                label = f'已连接 {platform["connected"]} 个账号'
                assert platform["connected"] == len(platform["accounts"])
                assert all(account["mode"] == "real" for account in platform["accounts"])
                assert platform["connected"] == sum(account["state"] in CONNECTED for account in platform["accounts"])
                expect(page.locator(f"#platform-summary [data-platform={key}] .platform-count")).to_have_text(label)
                expect(page.locator(f"#platform-at-a-glance [data-platform={key}] small")).to_have_text(label)

            for platform in snapshots:
                check_connections(platform)
            allowed = {"id", "label", "platform", "method", "mode", "configured", "state", "balance", "checked_at",
                       "balance_at", "attempted_at", "stale", "capability", "generation", "reason"}
            updated = page.request.get(ORIGIN + auth.API + "/platform-status").json()
            for platform in updated:
                identifier = platform["id"]
                check_connections(platform)
                page.locator(f"#platform-summary [data-platform={identifier}]").click()
                for account in platform["accounts"]:
                    row = page.locator(f'.platform-account[data-account="{account["id"]}"]')
                    with page.expect_response(lambda response: response.url.endswith("/" + account["id"] + "/refresh")) as refreshed:
                        row.get_by_role("button", name=f'刷新 {platform["label"]} {account["label"]}', exact=True).click()
                    response = refreshed.value
                    assert response.ok
                    result = response.json()
                    assert set(result) <= allowed | {"cached"}
                    assert result["state"] in STATES and isinstance(result["generation"], bool)
                    if not account["configured"]:
                        assert result["state"] == "unconnected" and result["balance"] is None
                    print("READ_ONLY", identifier, account["label"], result["state"], result["balance"], result["checked_at"])
                    page.get_by_role("button", name=f'刷新 {platform["label"]} {account["label"]}', exact=True).wait_for()
                assert page.locator("#platform-add-account").is_visible()
            for platform in snapshots:
                identifier = platform["id"]
                page.locator(f"#platform-summary [data-platform={identifier}]").click()
                if evidence:
                    page.screenshot(path=evidence / f"studio-platform-{identifier}.png")
            headers = {"Origin":ORIGIN, "X-Workbench-Context":page.request.get(ORIGIN + auth.API + "/bootstrap").json()["context"]}
            response = page.request.post(ORIGIN + auth.API + "/account-status", data={"account":"jimeng-1"}, headers=headers)
            assert response.status == 403
            page.set_viewport_size({"width":390, "height":844})
            page.locator("#platform-summary [data-platform=jimeng]").click()
            page.evaluate("window.scrollTo(0, 0)")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for platform in updated:
                check_connections(platform)
            assert not errs, errs
            if evidence:
                page.screenshot(path=evidence / "studio-mobile-platform.png")

            fixture = page.request.get(ORIGIN + auth.API + "/platform-status").json()
            jimeng = next(platform for platform in fixture if platform["id"] == "jimeng")
            connected = jimeng["accounts"][0]
            connected["state"] = "connected"
            jimeng["connected"] = sum(account["state"] in CONNECTED for account in jimeng["accounts"])
            page.route("**/api/video-production/platform-status", lambda route: route.fulfill(json=fixture))
            page.reload()
            page.locator("#tab-platforms").click()
            page.locator("#platform-summary [data-platform=jimeng]").click()
            check_connections(jimeng)
            connected["state"] = "expired"
            jimeng["accounts"].remove(connected)
            jimeng["connected"] -= 1
            page.route(f'**/platform-status/{connected["id"]}/refresh', lambda route: route.fulfill(json=connected))
            page.locator(f'.platform-account[data-account="{connected["id"]}"] button').click()
            check_connections(jimeng)
            expect(page.locator(f'.platform-account[data-account="{connected["id"]}"]')).to_have_count(0)
            jimeng["accounts"] = []
            jimeng["connected"] = 0
            page.route("**/platform-status/jimeng/refresh-all", lambda route: route.fulfill(json=fixture))
            page.locator("#platform-refresh").click()
            check_connections(jimeng)
            browser.close()
        print("PASS connected counts on desktop and mobile, read-only refresh, expiry and zero accounts")
    finally:
        cleanup_tenant(store, tenant)


def main():
    assert os.getenv("WEB_PORT") == "4003", "This acceptance only runs on 4003"
    assert platforms.result_file(Path(FIXTURE)), "Existing synthetic test video missing"
    store = Workbench(Path("/workspace/data"))
    acceptance_tenant = "acceptance-" + uuid.uuid4().hex
    other_tenant = acceptance_tenant + "-other"
    config_path = store.root / "runtime.json"
    original = store.config()
    assert not original.get("oauth"), "This suite exercises the 4003 LAN test sessions"
    with store.db():
        pass
    config = {**original, "mock_fixture": FIXTURE, "test_simulation":True,
              "asset_managers": {**original.get("asset_managers", {}), acceptance_tenant: ["alice"]}}
    temp = config_path.with_suffix(".acceptance")
    temp.touch(mode=0o600, exist_ok=False)
    temp.write_text(json.dumps(config), encoding="utf-8")
    temp.replace(config_path)
    evidence = None
    if os.getenv("WORKBENCH_EVIDENCE") == "1":
        evidence = Path("/workspace/output") / ("workbench-evidence-" + uuid.uuid4().hex[:8])
        evidence.mkdir()
    alice, token = owner_session(store, acceptance_tenant, "alice", "验收成员 A")
    bob, second_token = owner_session(store, acceptance_tenant, "bob", "验收成员 B")
    outsider, _ = owner_session(store, other_tenant, "outside", "外部团队")
    try:
        accept_asset_migration()
        accept_local_contracts(store)
        accept_operator_jobs()
        accept_libtv_cli_status()
        accept_personal_workbench()
        accept_libtv_retained_login()
        accept_libtv_personal_task()
        accept_source_draft()
        accept_platform_totals()
        accept_api(store, alice, bob, outsider)
        accept_browser(store, token, second_token, evidence)
        accept_lan_directory(store)
        if os.getenv("WORKBENCH_PLATFORM_PROOF") == "1":
            accept_platform_accounts(store, evidence)
        if evidence and os.getenv("WORKBENCH_VISUAL_DIR"):
            capture_studio(store, Path(os.environ["WORKBENCH_VISUAL_DIR"]), evidence)
        if evidence:
            print("EVIDENCE", evidence)
    finally:
        cleanup_tenant(store, acceptance_tenant)
        cleanup_tenant(store, other_tenant)
        temp.touch(mode=0o600, exist_ok=False)
        temp.write_text(json.dumps(original), encoding="utf-8")
        temp.replace(config_path)


if __name__ == "__main__":
    main()
