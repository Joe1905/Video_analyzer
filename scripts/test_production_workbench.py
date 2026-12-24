"""4003 acceptance with local test sessions and protected, zero-spend fixtures."""

import io
import json
import os
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import requests
from PIL import Image

import production_auth as auth
import production_platforms as platforms
from production_workbench import Workbench


ORIGIN = "http://127.0.0.1:4003"
FIXTURE = "/workspace/output/creation-smoke-20260910/test.mp4"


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


def accept_local_contracts(store):
    from deepseek_postprocess import call_deepseek

    callback = "https://workbench.example.invalid" + auth.API + "/oauth/callback"
    config = {"client_id": "fixture", "client_secret": "fixture", "tenant": "fixture", "redirect_uri": callback}
    assert auth.oauth_settings(config)
    assert auth.oauth_settings({**config, "redirect_uri": callback.replace("https:", "http:")}) is None
    assert "Secure" in auth.cookie(auth.SESSION, "fixture", 1)
    source = {"source": "N1 取餐", "brief": "测试文本重写"}
    original = {"id": uuid.uuid4().hex, "timing": "0–3 秒", "visual": "两个窗口", "dialogue": "", "prompt": "收据"}
    rewrite = {"timing": "0–3 秒", "visual": "顾客核对收据", "dialogue": "", "prompt": "从顾客视线切到二号窗口"}
    completion = {"choices": [{"message": {"content": json.dumps(rewrite, ensure_ascii=False)}}]}
    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "synthetic"}), patch.object(
            store, "config", return_value={"text_live": True}), patch(
            call_deepseek.__module__ + ".call_deepseek", return_value=completion) as text_call:
        result = store.rewrite(source, [original], original, "改变画面", verified=True)
    assert result == {"id": original["id"], **rewrite}
    assert text_call.call_count == 1 and "改变画面" in text_call.call_args.kwargs["prompt"]
    wrapped = SimpleNamespace(structured_content={"data": {"task_id": "task-example"}}, is_error=False)
    assert platforms.libtv_result(wrapped, "submit") == {"remote": ["task-example"]}
    with TemporaryDirectory() as directory:
        home = Path(directory)
        for name in ("jimeng", "vidu"):
            assert platforms.host_request({"platform": name, "profile": "1", "action": "submit"}, home, home) == {
                "error": "host_live_disabled"
            }
    print("PASS secure OAuth settings, controlled text-rewrite response and host spend guard")


def project(session, title):
    return call(session, "/projects", body={"title": title, "brief": "只换开场字幕"}).json()


def accept_api(store, alice, bob, outsider):
    call(requests.Session(), "/bootstrap", 401)
    assert call(requests.Session(), "/auth").json() == {"oauth": False, "selection": True}
    first, other = project(alice, "验收 · N1 取餐"), project(bob, "验收 · N1 柜台")
    route = "/projects/" + first["id"]
    call(bob, route, 404)
    call(bob, route + "/save", 404, body={"base": 1, "shots": first["versions"][0]["shots"]})
    call(bob, route + "/jobs", 404)
    call(alice, "/account-status", 403, body={"account": "jimeng-operator"})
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
    call(bob, endpoint, 404)
    call(bob, endpoint + "/preview", 404)
    call(bob, "/assets?name=bad.png&basic=1", 403, data=image, headers=headers)
    foundation = call(alice, "/assets?name=N1-test.png&basic=1", data=image, headers=headers).json()
    assert foundation["basic"] and foundation["visibility"] == "shared"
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
    call(bob, endpoint + "/replace?name=spoof.png", 404, data=image, headers=headers)
    call(bob, endpoint + "/delete", 404, body={})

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
    call(bob, endpoint + "/preview", 404, headers={"Range": "bytes=0-100"})
    call(bob, endpoint + "/download", 404)
    assert not call(bob, bob_route).json()["assets"]
    call(bob, "/jobs", 404, body={"plan": ready["id"], "confirm": True, "budget": 0})
    call(alice, endpoint + "/replace?name=replaced.png", data=image, headers=headers)
    assert call(alice, endpoint).json()["name"] == "replaced.png"
    call(alice, endpoint + "/delete", body={})
    call(alice, endpoint + "/preview", 404)
    print("PASS private, preview, shared, N1 default, team, owner actions and revocation")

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


def accept_browser(token, second_token, evidence=None):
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
        page.locator("#title").fill("浏览器验收 · N1")
        page.locator("#new-brief").fill("仅更换开头")
        page.get_by_role("button", name="建立草稿").click()
        page.locator("#project-title").get_by_text("浏览器验收 · N1").wait_for()
        page.locator("#shots article").first.get_by_role("button", name="重制此镜头").click()
        page.locator("#rewrite-note").fill("保留取餐窗口，开头改成顾客看收据。")
        page.get_by_role("button", name="重制并保存版本").click()
        page.locator("#revision-label").get_by_text("版本 2").wait_for()
        page.get_by_role("button", name="版本对照与恢复").click()
        page.locator("#comparison article[data-changed=true]").first.wait_for()
        page.get_by_role("button", name="恢复为新版本").click()
        page.locator("#revision-label").get_by_text("版本 3").wait_for()
        if evidence:
            page.evaluate("window.scrollTo(0, 0)")
            page.screenshot(path=evidence / "01-workbench.png")
            page.locator("#shots article").first.screenshot(path=evidence / "02-storyboard.png")
        image = io.BytesIO()
        Image.new("RGB", (720, 500), color="#547482").save(image, "PNG")
        page.locator("#asset-file").set_input_files({"name": "浏览器测试图.png", "mimeType": "image/png",
                                                    "buffer": image.getvalue()})
        page.locator("#asset-basic").check()
        assert page.locator("#asset-visibility").input_value() == "shared"
        page.get_by_role("button", name="上传到工作台").click()
        asset = page.locator("#asset-list .asset").filter(has_text="浏览器测试图.png")
        asset.get_by_text("N1 基础素材").wait_for()
        shared_page.goto(ORIGIN + auth.PAGE, wait_until="networkidle")
        peer_asset = shared_page.locator("#asset-list .asset").filter(has_text="浏览器测试图.png")
        peer_asset.get_by_role("button", name="引用到当前项目").click()
        peer_asset.get_by_role("button", name="从项目移除").wait_for()
        asset.get_by_label("浏览器测试图.png 共享范围").select_option("preview")
        asset.locator(".status-pill").filter(has_text="可查阅共享").wait_for()
        shared_page.get_by_role("button", name="刷新", exact=True).click()
        peer_asset.get_by_text("可查阅共享", exact=True).wait_for()
        assert not peer_asset.get_by_role("link", name="下载", exact=True).count()
        assert not peer_asset.get_by_role("button", name="引用到当前项目", exact=True).count()
        peer_asset.get_by_role("button", name="预览").click()
        shared_page.wait_for_function("document.querySelector('#image-preview').naturalWidth === 480")
        shared_page.locator("#media-dialog [data-close]").click()
        if evidence:
            shared_page.locator("#assets").screenshot(path=evidence / "03-assets.png")
        teammate.close()
        print("PASS browser asset upload, N1 default, reference, scope change and preview restriction")
        for platform in platforms.CONTRACTS:
            page.locator("#platform").select_option(platform)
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
                page.screenshot(path=evidence / "04-player.png")
            with page.expect_download() as download:
                page.locator("#download").click()
            assert download.value.suggested_filename.endswith(".mp4")
            page.locator("#media-dialog [data-close]").click()
            print("PASS browser", platform, "visual confirmation, original recovery, actual playback and download")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors, errors
        browser.close()
        print("PASS mobile layout and browser JavaScript")


def accept_lan_directory(store):
    from playwright.sync_api import sync_playwright

    stamp = uuid.uuid4().hex[:12]
    title = "内网选人验收 " + stamp
    name = "内网素材验收-" + stamp + ".png"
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
            assert boot_a["selection"] and not boot_a["manage"] and not boot_a["live"] and not boot_a["text_live"]
            assert all(item["mode"] == "mock" for item in boot_a["accounts"])
            page.get_by_role("button", name="新建", exact=True).click()
            page.locator("#title").fill(title)
            page.get_by_role("button", name="建立草稿").click()
            page.locator("#project-title").get_by_text(title).wait_for()
            detail = next(item for item in page.request.get(ORIGIN + auth.API + "/bootstrap").json()["projects"]
                          if item["title"] == title)
            image = io.BytesIO()
            Image.new("RGB", (720, 500), color="#795f50").save(image, "PNG")
            page.locator("#asset-file").set_input_files({"name": name, "mimeType": "image/png",
                                                        "buffer": image.getvalue()})
            page.get_by_role("button", name="上传到工作台").click()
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
            assert not page.get_by_role("button", name=title, exact=True).count()
            assert not asset.count()
            assert page.request.get(ORIGIN + auth.API + "/projects/" + detail["id"]).status == 404
            assert page.request.get(ORIGIN + auth.API + "/assets/" + asset_id + "/preview").status == 404
            assert page.request.post(ORIGIN + auth.API + "/projects", data={"title": title}, headers={
                "Origin": ORIGIN, "X-Workbench-Context": boot_a["context"]
            }).status == 409

            switch(first)
            page.get_by_role("button", name=title, exact=True).wait_for()
            asset.get_by_label(name + " 共享范围").select_option("shared")
            asset.locator(".status-pill").filter(has_text="完全共享").wait_for()
            switch(second)
            asset.locator(".status-pill").filter(has_text="完全共享").wait_for()
            assert asset.get_by_role("link", name="下载", exact=True).is_visible()
            assert not asset.get_by_role("button", name="删除", exact=True).count()
            asset.get_by_role("button", name="预览", exact=True).click()
            page.wait_for_function("document.querySelector('#image-preview').naturalWidth === 720")
            page.locator("#media-dialog [data-close]").click()
            print("PASS ordinary LAN browser actual directory selection, A/B switch, stale requests and asset scopes")
        finally:
            context.close()
            browser.close()
            with store.db() as conn:
                assets = conn.execute("SELECT * FROM assets WHERE tenant=? AND name=?", (actor_tenant, name)).fetchall()
                conn.execute("DELETE FROM assets WHERE tenant=? AND name=?", (actor_tenant, name))
                for table, column in (("revisions", "project"), ("project_assets", "project")):
                    conn.execute(f"DELETE FROM {table} WHERE {column} IN (SELECT id FROM projects WHERE tenant=? AND title=?)",
                                 (actor_tenant, title))
                conn.execute("DELETE FROM projects WHERE tenant=? AND title=?", (actor_tenant, title))
                conn.executemany("DELETE FROM sessions WHERE token=?", [(token,) for token in selected_tokens])
            for row in assets:
                store.remove_blob(row)


def main():
    assert os.getenv("WEB_PORT") == "4003", "This acceptance only runs on 4003"
    assert platforms.result_file(Path(FIXTURE)), "Existing synthetic test video missing"
    store = Workbench(Path("/workspace/data"))
    acceptance_tenant = "acceptance-" + uuid.uuid4().hex
    other_tenant = acceptance_tenant + "-other"
    config_path = store.root / "runtime.json"
    original = store.config()
    assert not original.get("live") and not original.get("text_live") and not original.get("oauth")
    with store.db():
        pass
    config = {**original, "mock_fixture": FIXTURE, "asset_managers": {acceptance_tenant: ["alice"]}}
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
        accept_local_contracts(store)
        accept_api(store, alice, bob, outsider)
        accept_browser(token, second_token, evidence)
        accept_lan_directory(store)
        if evidence:
            print("EVIDENCE", evidence)
    finally:
        with store.db() as conn:
            rows = conn.execute("SELECT * FROM assets WHERE tenant=?", (acceptance_tenant,)).fetchall()
            conn.execute("DELETE FROM assets WHERE tenant=?", (acceptance_tenant,))
            for table, column in (("revisions", "project"), ("project_assets", "project")):
                conn.execute(f"DELETE FROM {table} WHERE {column} IN (SELECT id FROM projects WHERE tenant=?)",
                             (acceptance_tenant,))
            for table in ("projects", "plans", "jobs", "sessions"):
                conn.execute(f"DELETE FROM {table} WHERE tenant IN (?, ?)", (acceptance_tenant, other_tenant))
        for row in rows:
            store.remove_blob(row)
        config_path.write_text(json.dumps({**original, "mock_fixture": FIXTURE}), encoding="utf-8")


if __name__ == "__main__":
    main()
