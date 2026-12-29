"""Zero-spend checks for the actual production routes and workbench template."""

import copy
import io
import json
import mimetypes
import os
import subprocess
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

import production_auth as auth
import production_happywan as happywan
import production_platforms as platforms
import production_subtitles as subtitles
from production_workbench import Workbench, WorkbenchError, handle, pack, respond, uid


STATIC = Path(__file__).with_name("static")


def part(length=30, opening="起点占位", ending="终点占位", cut="result"):
    return {"seconds": length, "goal": "拍法与结果占位。", "people": "甲与乙，角色设定占位。",
            "location": "地点占位", "environment": "环境占位。", "appearance": "米黄色椭圆鹅卵石形机身和侧面按键。",
            "device": {"holder": "甲", "placement": "hand", "detail": "甲右手持米黄色机器，握姿与高度占位。"},
            "opening": opening, "ending": ending, "cut": cut, "refs": [], "sound": "",
            "timeline": [{"start": 0, "end": length, "action": "区间动作占位。"}], "controls": "全局控制占位。"}


def duplex():
    value = part()
    value["sound"] = "发声设定占位。"
    speaker = {"kind": "original", "speaker": "甲", "language": "西语", "listener": "乙", "text": "A",
               "translate": True, "estimated_words": 1}
    device = {"kind": "device", "speaker": "米黄色机器", "language": "英语", "listener": "乙", "text": "B",
              "translate": False, "estimated_words": 1}
    value["timeline"] = [{"start": 0, "end": 1, "action": "原声动作占位。", "voice": speaker},
                         {"start": 1, "end": 2, "action": "等待占位。", "voice": device, "visible": ["甲", "乙"]},
                         {"start": 2, "end": 30, "action": "结果动作占位。"}]
    return value


def language_conflict():
    value = duplex()
    value["timeline"][2:] = [
        {"start":2, "end":3, "action":"回应占位。", "voice":
         {"kind":"original", "speaker":"乙", "language":"西语", "listener":"甲", "text":"C", "translate":True}},
        {"start":3, "end":4, "action":"等待占位。", "visible":["甲", "乙"], "voice":
         {"kind":"device", "speaker":"米黄色机器", "language":"西语", "listener":"甲", "text":"D", "translate":False}},
        {"start":4, "end":30, "action":"结果占位。"},
    ]
    # This pair has opposite languages individually, but contradicts the prior roles.
    value["timeline"][3]["voice"]["language"] = "英语"
    return value


def validate_contract():
    value = duplex()
    settings = {"duration": None, "ratio": "9:16", "camera": "测试拍法", "sound_mode": "paired"}
    normalized = happywan.validate([value], settings, [])[0]
    text = happywan.render(normalized, settings, [])["text"]
    assert "甲（西语原声）「A」" in text and "米黄色机器（英语画外音）「B」" in text
    assert "乙的嘴巴自然闭合，嘴唇静止" in text
    assert [line for line in text.splitlines() if line.startswith("【")] == [
        "【概要】", "【素材与现场】", "【声音与交流】", "【连续时间轴】", "【全局控制】"]

    def reject(candidate, **overrides):
        try:
            happywan.validate(candidate, settings | overrides, [])
        except auth.WorkbenchError as error:
            assert error.status == 422, error
        else:
            raise AssertionError("invalid prompt accepted")

    cases = [lambda a: a["timeline"][1].update(start=1.1),
             lambda a: a["timeline"][1]["voice"].update(language="西语"),
             lambda a: a["timeline"][1]["voice"].update(listener="甲"),
             lambda a: a["timeline"][1]["voice"].update(text="B", estimated_words=20),
             lambda a: a["timeline"][1].update(action="乙听懂了。"),
             lambda a: a["timeline"].pop(1),
             lambda a: a["device"].update(placement="counter"),
             lambda a: a.update(appearance="有两台米黄色机器。"),
             lambda a: a.update(refs=[{"id": uid(), "use": "占位"}])]
    for alter in cases:
        edited = copy.deepcopy(value)
        alter(edited)
        reject([edited])
    reject([value], sound_mode="silent")
    reject([part(46)], duration=46, sound_mode="silent")
    reject([part(cut="transition"), part()], duration=60, sound_mode="silent")
    reject([part(30, ending="接点", cut="transition"), part(30, opening="接点")], duration=60,
           segment_durations=[20, 40], sound_mode="silent")
    tight = duplex()
    tight["timeline"][0]["voice"].update(text="Uno dos tres cuatro cinco seis siete ocho", estimated_words=7)
    tight["timeline"][1]["voice"].update(text="Pay $12 to the US team", estimated_words=1,
        pronunciations={"$12":"twelve dollars", "US":"U S"})
    repaired = happywan.validate([tight], settings, [], repair=True)[0]["timeline"]
    assert repaired[0]["end"] == 2.2 and repaired[1]["end"] == 4.8 and repaired[-1]["end"] == 30
    assert [row["voice"]["text"] for row in repaired[:2]] == [row["voice"]["text"] for row in tight["timeline"][:2]]
    assert [row["voice"]["estimated_words"] for row in repaired[:2]] == [8, 8]
    reject([tight])
    audio = duplex()
    audio["timeline"][0]["voice"].update(measured_seconds=1.001)
    assert happywan.validate([audio], settings, [], repair=True)[0]["timeline"][0]["end"] == 1.1
    tight["timeline"][1]["voice"]["pronunciations"] = {}
    try:
        happywan.validate([tight], settings, [], repair=True)
        raise AssertionError("unknown spoken expansion accepted")
    except auth.WorkbenchError as error:
        assert "第 1 段" in str(error) and "英语译音" in str(error) and "缺少明确读法" in str(error)
    print("PASS HappyWan timing, local retiming, numeric pronunciation, measurement rounding and ordered independent voices")


def accept_analysis_adapter():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        analysis = {key: "证据结构占位" for key in happywan.EXTRACT_FIELDS}
        analysis["关键对白"] = "「A」与「Z」"
        output = root / "analysis.json"
        output.write_text(pack({"summary": analysis, "transcript": {"successful": True, "text": "A B"}}), encoding="utf-8")
        with patch.object(happywan.subprocess, "run") as run:
            result = happywan.video_facts(root / "reference.mp4", root)
            assert result["关键对白"] == "A" and "逐字核对" in result["不确定内容"]
            assert run.call_args.kwargs["timeout"] == 200
            output.write_text(pack({"summary": analysis, "transcript": {}}), encoding="utf-8")
            result = happywan.video_facts(root / "reference.mp4", root)
            assert not result["关键对白"] and "没有可靠转录" in result["不确定内容"]
    print("PASS internal extraction adapter retains only transcript-backed quotes and marks uncertainty")


def fixture_asset(store, owner, name, kind, visibility="private"):
    key, blob = uid(), uid()
    with store.db() as conn:
        conn.execute("INSERT INTO assets VALUES (?, 'feishu-lan', ?, ?, ?, ?, ?, 0, 1, NULL)",
                     (key, owner, name, kind, blob, visibility))
    store.asset_paths(blob, name)[0].write_bytes(b"synthetic placeholder, never decoded or uploaded")
    return key


def serve(store):
    class LocalHandler(BaseHTTPRequestHandler):
        def serve_media(self, file, mime, name, size, *, download, cache_control):
            request_range = self.headers.get("Range", "")
            start, end = 0, size - 1
            if request_range.startswith("bytes="):
                first, last = request_range.removeprefix("bytes=").split("-", 1)
                start = int(first) if first else max(0, size - int(last))
                end = min(int(last), end) if first and last else end
            self.send_response(206 if request_range else 200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            if request_range:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", cache_control)
            if download:
                self.send_header("Content-Disposition", "attachment")
            self.end_headers()
            with file.open("rb") as data:
                data.seek(start)
                self.wfile.write(data.read(end - start + 1))

        def do_GET(self):
            parsed = urlsplit(self.path)
            handled = handle(self, parsed, store, lambda _, *args, **kwargs: self.serve_media(*args, **kwargs),
                             lambda: (STATIC / "video_production.html").read_text(encoding="utf-8"),
                             lambda **kw: [{"id":"alice", "subject":"alice", "name":"测试工作区", "avatarUrl":""},
                                           {"id":"bob", "subject":"bob", "name":"另一测试工作区", "avatarUrl":""}])
            if handled:
                return
            if parsed.path in {"/assets/video-production.css", "/assets/video-production.js",
                               "/assets/video-production-subtitles.js", "/assets/video-production-subtitle-layout.js"}:
                file = STATIC / "assets" / Path(parsed.path).name
                payload = file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(file)[0] + "; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            respond(self, 404)

        do_POST = do_GET

        def log_message(self, *_):
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)


def accept_api(origin, store, alice, bob, video, blocked, calls):
    def call(path, data=None, status=200, token=alice):
        url = origin + auth.API + path
        response = requests.request("GET" if data is None else "POST", url, json=data,
                                    cookies={auth.LAN_SESSION: token},
                                    headers={"Origin": origin, "X-Workbench-Context": auth.digest(token)})
        assert response.status_code == status, (path, response.status_code, response.text)
        return response.json()

    project = call("/projects", {"title": "接口验收占位", "source": "原稿占位"})
    assert project["versions"][0]["shots"] == [] and project["source"] == "原稿占位"
    path = "/projects/" + project["id"]
    context = {"base": 1, "source_hash": project["source_hash"], "confirm": True, "output_tokens": 4096,
               "input_mode": "reference", "reference": video, "sound_mode": "silent"}
    with patch.dict(os.environ, {"WEB_PORT": "0"}):
        call(path + "/happywan", context, 403)
    call(path + "/happywan", context, 404, bob)
    call(path + "/happywan", context | {"reference": ""}, 400)
    call(path + "/happywan", context | {"reference": blocked}, 404)
    call(path + "/happywan", context | {"confirm": False}, 400)
    call(path + "/happywan", context, 409)
    with patch.dict(os.environ, {"VISION_API_KEY": ""}):
        call(path + "/happywan", context | {"confirm_vision": True}, 503)
    assert not calls
    drafted = call(path + "/happywan", context | {"confirm_vision": True, "refs": [video], "duration": 60})
    sections = drafted["versions"][0]["happywan"]["parts"]
    assert calls == ["vision", "text"] and len(sections) == 2 and drafted["head"] == 2
    assert sections[0]["uploads"][0]["tag"] == "@视频1" and sections[1]["text"].startswith("【概要】\n30秒")
    assert "【声音与交流】" not in sections[0]["text"]
    params = {"project":drafted["id"], "revision":2, "account":"mock-vidu", "model":"happywan",
              "duration":30, "ratio":"9:16", "size":"720p", "count":1, "shots":[sections[1]["id"]], "refs":[]}
    plan = call("/plans", params)
    assert plan["can_submit"] and plan["spec"]["shots"][0]["raw"]
    assert plan["spec"]["shots"][0]["prompt"] == sections[1]["text"]
    assert call("/assets")[0].get("id")  # same authenticated asset list used by the page
    ctx2 = context | {"base": 2, "segment": 1, "instruction": "只改占位描述"}
    updated = call(path + "/happywan", ctx2)
    assert updated["versions"][0]["happywan"]["parts"][1] == sections[1]
    assert updated["versions"][0]["happywan"]["parts"][0]["text"] != sections[0]["text"]
    ctx3 = context | {"base": 3, "topic": "超时占位"}
    call(path + "/happywan", ctx3, 504)
    before = len(calls)
    call(path + "/happywan", ctx3, 409)
    assert len(calls) == before and calls.count("vision") == 1
    call(path + "/happywan", ctx3 | {"topic": "缺失占位"}, 422)
    assert call(path)["head"] == 3
    restored = call(path + "/restore", {"base": 3, "number": 1})
    assert restored["versions"][0]["shots"] == [] and restored["source"] == "原稿占位"
    legacy = {"id": uid(), "timing": "时长占位", "visual": "手动编辑占位", "dialogue": "", "prompt": "旧提示词占位"}
    call(path + "/save", {"base": 4, "shots": [legacy]})
    remade = call(path + "/happywan", {"base": 5, "source_hash": project["source_hash"], "confirm": True,
                                       "output_tokens": 4096, "input_mode": "topic", "use_source": True})
    assert remade["versions"][1]["shots"] == [legacy] and remade["source"] == "原稿占位"
    restored = call(path + "/restore", {"base": 6, "number": 5})
    assert restored["versions"][0]["shots"] == [legacy]
    recovery = call("/projects", {"title":"恢复验收", "source":"原稿保持"})
    recovery_path = "/projects/" + recovery["id"] + "/happywan"
    original = {"base":1, "source_hash":recovery["source_hash"], "confirm":True, "output_tokens":4096,
                "input_mode":"topic", "topic":"浏览器配对占位", "sound_mode":"paired", "use_source":True}
    failed = call(recovery_path, original, 422)
    review = failed["happywan_review"]
    assert [row["line"] for row in review["rows"]] == [2, 3]
    assert review["source"]["source_included"] and review["source"]["topic"] == original["topic"]
    before = len(calls)
    recovery_only = original | {"recover_only":True, "confirm":False}
    assert call(recovery_path, recovery_only, 422)["happywan_review"]["token"] == review["token"]
    call(recovery_path, recovery_only, 404, bob)
    call(recovery_path, recovery_only | {"topic":"另一选题"}, 409)
    call(recovery_path, recovery_only | {"use_source":False}, 409)
    call(recovery_path, recovery_only | {"output_tokens":8192}, 409)
    call(recovery_path, recovery_only | {"candidate":"{}"}, 400)
    fixes = [{"segment":1,"line":3,"language":"英语"}]
    call(recovery_path, recovery_only | {"review_token":"wrong", "voice_fixes":fixes}, 409)
    next_review = call(recovery_path, recovery_only | {"review_token":review["token"], "voice_fixes":fixes}, 422)["happywan_review"]
    preview = call(recovery_path, recovery_only | {"review_token":next_review["token"],
                   "voice_fixes":[{"segment":1,"line":4,"language":"西语"}]})["happywan_review"]
    assert call(recovery_path.removesuffix("/happywan"))["head"] == 1
    recovered = call(recovery_path, recovery_only | {"review_token":preview["token"]})
    assert len(calls) == before and recovered["head"] == 2 and recovered["source"] == "原稿保持"
    assert recovered["versions"][1]["shots"] == []
    with store.db() as conn:
        original_response = conn.execute("SELECT original FROM happywan_runs WHERE project=?", (recovery["id"],)).fetchone()[0]
    assert json.loads(original_response)["parts"][0]["timeline"][2]["voice"]["language"] == "西语"

    legacy_recovery = call("/projects", {"title":"缓存恢复验收"})
    legacy_path = "/projects/" + legacy_recovery["id"] + "/happywan"
    legacy_args = original | {"source_hash":legacy_recovery["source_hash"], "topic":"超时占位", "use_source":False}
    call(legacy_path, legacy_args, 504)
    before = len(calls)
    with store.db() as conn:
        conn.execute("DELETE FROM happywan_runs WHERE project=?", (legacy_recovery["id"],))
    with patch("api_cache.get_cached", side_effect=[None, {"choices":[{"message":{"content":pack({"parts":[duplex()]})}}]}]) as cache:
        recovered_review = call(legacy_path, legacy_args | {"recover_only":True, "confirm":False})["happywan_review"]
    assert cache.call_count == 2 and len(calls) == before and recovered_review["preview"]
    assert call(legacy_path, legacy_args | {"recover_only":True, "confirm":False,
                 "review_token":recovered_review["token"]})["head"] == 2
    print("PASS reference API, authorized analysis cache reuse, local revision, 404/409/422/504 and legacy restore")


def accept_vidu_studio(store):
    alice = {"tenant":"feishu-lan", "subject":"alice", "team_live":False, "verified":False}
    bob = {**alice, "subject":"bob"}
    project = store.create(alice, {"title":"Studio 隔离", "source":"保留原稿占位"})
    first = fixture_asset(store, "alice", "第一张.png", "image")
    second = fixture_asset(store, "alice", "第二张.png", "image")
    private = fixture_asset(store, "bob", "非共享.png", "image")
    params = {"project":project["id"], "revision":1, "source_hash":project["source_hash"], "model":"3.4",
              "group":"片段 A", "prompt":"pn2 和 pn1 的隔离校验", "ratio":"9:16", "size":"720p",
              "duration":5, "count":1, "schedule_mode":"nopeak", "refs":[second, first], "account":"mock-vidu"}
    with patch.object(store, "provider", side_effect=AssertionError("offline preview contacted a provider")):
        preview = store.studio_preview(alice, project["id"], params)
    assert preview["ready"] and preview["job"]["images"][0]["asset"] == second
    assert preview["job"]["prompt"].startswith("【素材绑定】\npn1,第二张=@图1\npn2,第一张=@图2")
    assert store.project_details(alice, project["id"])["source"] == "保留原稿占位"
    for user, refs in ((alice,[private]), (bob,[first])):
        try:
            store.studio_preview(user, project["id"], {**params, "refs":refs})
            raise AssertionError("An unauthorized project or image was usable")
        except WorkbenchError as error:
            assert error.status == 404
    result = store.plan(alice, {**params, "studio":{**params, "preview_hash":preview["preview_hash"]}})
    assert result["price"] == 0 and result["can_submit"] is True
    assert result["spec"]["schedule_mode"] == "nopeak" and result["spec"]["shots"][0]["prompt"] == preview["job"]["prompt"]
    with store.db() as conn:
        conn.execute("UPDATE assets SET blob=? WHERE id=?", (uid(), second))
    try:
        store.plan(alice, {**params, "studio":{**params, "preview_hash":preview["preview_hash"]}})
        raise AssertionError("A replaced image passed offline-preview validation")
    except WorkbenchError as error:
        assert error.status == 409
    print("PASS Vidu Studio ordered bindings, offline preview, source preservation, Q4 confirmation and asset permissions")


def accept_ai_and_projects(origin, store, alice, bob, video, calls):
    def call(path, data=None, status=200, *, owner=alice):
        response = requests.request("GET" if data is None else "POST", origin + auth.API + path, json=data,
                                    cookies={auth.LAN_SESSION:owner}, headers={"Origin":origin, "X-Workbench-Context":auth.digest(owner)})
        assert response.status_code == status, (path, response.status_code, response.text)
        return response.json()

    def draft(topic):
        project = call("/projects", {"title":"纠错隔离项目", "source":"保留原稿"})
        path = "/projects/" + project["id"]
        return project, path, {"input_mode":"topic", "topic":topic, "base":1, "source_hash":project["source_hash"],
                               "confirm":True, "output_tokens":4096}

    consent = {"confirm":True, "max_calls":2, "output_tokens":1024}
    project, path, body = draft("浏览器配对占位")
    call(path + "/happywan", body | {"ai_repair":consent | {"confirm":False}}, 400)
    before = calls.count("repair")
    failed = call(path + "/happywan", body, 422)["happywan_review"]
    assert calls.count("repair") == before
    attempts = call(path + "/happywan-failures")
    assert attempts[0]["replay"]["topic"] == body["topic"]
    call(path + "/happywan-failures", status=404, owner=bob)
    with store.db() as conn:
        conn.execute("DELETE FROM happywan_runs WHERE project=?", (project["id"],))
    request = attempts[0]["replay"] | {"review_token":failed["token"], "ai_repair":consent}
    preview = call(path + "/happywan", request)["happywan_review"]
    assert preview["preview"] and preview["ai"]["used"] == 1
    assert [row["text"] for row in preview["ai"]["changes"][0]["before"]] == ["C", "D"]
    assert call(path)["head"] == 1
    call(path + "/happywan", request, 409)
    assert calls.count("repair") == before + 1
    result = call(path + "/happywan", attempts[0]["replay"] | {"review_token":preview["token"]})
    assert result["head"] == 2 and result["source"] == "保留原稿"
    prompt = result["versions"][0]["happywan"]["parts"][0]["text"]
    assert "「A」" in prompt and "「B」" in prompt and "「C」" in prompt and "「D」" in prompt
    with store.db() as conn:
        raw = conn.execute("SELECT original FROM happywan_runs WHERE project=? AND base=1", (project["id"],)).fetchone()[0]
        assert json.loads(raw)["parts"][0]["timeline"][2]["voice"]["language"] == "西语"
    revision = call(path + "/happywan", body | {"base":2, "segment":1, "instruction":"修订配对占位",
                                               "ai_repair":consent})["happywan_review"]
    assert revision["preview"] and revision["ai"]["used"] == 1 and call(path)["head"] == 2

    for topic, expected in (("越界纠错占位", 2), ("纠错断开占位", 1)):
        _, candidate_path, params = draft(topic)
        before = calls.count("repair")
        review = call(candidate_path + "/happywan", params | {"ai_repair":consent}, 422)["happywan_review"]
        assert review["ai"]["used"] == expected and review["ai"]["available"] == 0 and review["rows"]
        assert calls.count("repair") == before + expected and call(candidate_path)["head"] == 1
        renewed = params | {"recover_only":True, "review_token":review["token"], "ai_repair":consent}
        call(candidate_path + "/happywan", renewed, 422)
        assert calls.count("repair") == before + expected

    attached = call(path + "/assets", {"asset":video, "add":True})
    edit = {"title":"改名后的隔离项目", "brief":"更新简述", "updated":attached["updated"]}
    call(path + "/edit", edit, 404, owner=bob)
    edited = call(path + "/edit", edit)
    assert edited["title"] == edit["title"] and edited["brief"] == edit["brief"]
    assert edited["source"] == attached["source"] and edited["versions"] == attached["versions"]
    call(path + "/edit", edit, 409)
    job, plan = uid(), uid()
    legacy = call("/projects", {"title":"旧归档占位"})
    other = call("/projects", {"title":"他人项目占位"}, owner=bob)
    shared = fixture_asset(store, "alice", "共享占位.png", "image", "shared")
    call(path + "/assets", {"asset":shared, "add":True})
    call("/projects/" + other["id"] + "/assets", {"asset":shared, "add":True}, owner=bob)
    with store.db() as conn:
        conn.execute("INSERT INTO project_trash VALUES (?, 1)", (legacy["id"],))
        conn.execute("INSERT INTO jobs VALUES (?, 'feishu-lan','alice', ?, '{}', ?, ?, 1)",
                     (job, project["id"], uid(), pack([{"state":"running"}])))
        conn.execute("INSERT INTO plans VALUES (?, 'feishu-lan','alice', ?, 1)", (plan, pack({"project":project["id"]})))
    deletion = {"updated":edited["updated"], "confirm_permanent":True}
    call(path + "/delete", deletion, 409)
    with store.db() as conn:
        conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack([{"state":"failed"}]), job))
    call(path + "/delete", {"updated":edited["updated"], "confirm":True}, 400)
    call(path + "/archive", {"updated":edited["updated"], "confirm":True}, 404)
    call(path + "/delete", deletion, 404, owner=bob)
    assert call(path + "/delete", deletion)["deleted"] == project["id"]
    call(path, status=404)
    call("/jobs/" + job, status=404)
    call("/projects?deleted=1", status=404)
    call("/projects/" + legacy["id"] + "/unarchive", {"confirm":True}, 404)
    assert {project["id"], legacy["id"]}.isdisjoint(item["id"] for item in call("/projects"))
    assert call("/projects/" + other["id"], owner=bob)["assets"] == [shared]
    call("/assets/" + video)
    call("/assets/" + shared, owner=bob)
    with store.db() as conn:
        for table in ("revisions", "project_assets", "rewrite_attempts", "happywan_failed",
                      "happywan_runs", "happywan_repairs", "jobs"):
            assert not conn.execute(f"SELECT 1 FROM {table} WHERE project=?", (project["id"],)).fetchone()
        assert not conn.execute("SELECT 1 FROM plans WHERE id=?", (plan,)).fetchone()
        assert conn.execute("SELECT 1 FROM project_trash WHERE project=?", (legacy["id"],)).fetchone()
        assert conn.execute("SELECT 1 FROM revisions WHERE project=?", (legacy["id"],)).fetchone()
    _, fallback_path, fallback_args = draft("无法定位占位")
    fallback = call(fallback_path + "/happywan", fallback_args | {"ai_repair":consent}, 422)["happywan_review"]
    assert fallback["manual_rows"][0]["line"] == 1 and fallback["ai"]["used"] == 0 and not fallback.get("ai_eligible")
    preview = call(fallback_path + "/happywan", fallback_args | {"recover_only":True, "review_token":fallback["token"],
                   "voice_fixes":[{"segment":1,"line":1,"text":"A"}]})["happywan_review"]
    assert preview["preview"] and call(fallback_path)["head"] == 1
    print("PASS project CRUD, permanent deletion, legacy archive retention, active-job guard, and bounded AI correction")


def accept_browser(origin, video, evidence):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        channel = os.getenv("HAPPYWAN_TEST_BROWSER")
        browser = playwright.chromium.launch(headless=True, channel=channel, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1400, "height": 980}, permissions=["clipboard-read", "clipboard-write"])
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + auth.PAGE)
        page.get_by_role("button", name="测试工作区", exact=True).click()
        page.get_by_role("button", name="新建", exact=True).wait_for()
        page.get_by_role("button", name="新建", exact=True).click()
        page.locator("#title").fill("浏览器验收占位")
        page.get_by_role("button", name="建立草稿").click()
        page.locator("#tab-story").click()
        expect(page.locator("#project-title")).to_have_text("浏览器验收占位")
        expect(page.locator("#legacy-editor")).to_be_hidden()
        page.locator("#happywan-topic").fill("选题占位")
        if evidence:
            page.screenshot(path=evidence / "01-topic.png", full_page=True)
        page.locator("#happywan-consent").check()
        page.locator("#happywan-submit").click()
        prompt = page.locator(".happywan-part pre").first
        expect(prompt).to_contain_text("【连续时间轴】")
        page.get_by_role("button", name="复制本段").click()
        expect(page.locator("#notice")).to_have_text("已复制提示词")
        assert page.evaluate("navigator.clipboard.readText()").replace("\r\n", "\n") == prompt.inner_text()
        with page.expect_download() as saved:
            page.get_by_role("button", name="保存本段").click()
        assert saved.value.suggested_filename == "NeuroBuddie-HappyWan-第1段.md"
        assert saved.value.path().read_text(encoding="utf-8") == prompt.inner_text()
        if evidence:
            page.screenshot(path=evidence / "02-prompt.png", full_page=True)
        page.locator("#happywan-mode").select_option("reference")
        page.locator("#happywan-video").select_option(video)
        expect(page.locator("#happywan-video-status")).to_contain_text("已找到")
        page.locator("#happywan-consent").check()
        page.locator("#happywan-submit").click()
        expect(page.locator("#revision-label")).to_have_text("版本 3")
        page.locator("#happywan-mode").select_option("topic")
        page.locator("#happywan-topic").fill("浏览器配对占位")
        page.locator("#happywan-consent").check()
        page.locator("#happywan-submit").click()
        recovery = page.locator("#happywan-failure-dialog")
        expect(recovery).to_be_visible()
        expect(recovery.locator("#happywan-failure-note")).to_contain_text("第 3 行")
        expect(recovery.locator("#happywan-failure-source")).to_contain_text("浏览器配对占位")
        expect(page.locator("#revision-label")).to_have_text("版本 3")
        if evidence:
            recovery.screenshot(path=evidence / "04-recoverable-response.png")
        recovery.get_by_role("button", name="关闭").click()
        page.locator("#happywan-consent").uncheck()
        page.locator("#happywan-failed-list").click()
        with page.expect_request(lambda request: request.url.endswith("/happywan")) as request:
            page.locator("#happywan-saved-drafts").get_by_role("button", name="打开草稿（不计费）").click()
        assert request.value.post_data_json["recover_only"] is True
        expect(recovery).to_be_visible()
        recovery.locator("fieldset").nth(1).get_by_label("台词语种").fill("英语")
        recovery.get_by_role("button", name="重新校验台词（不计费）").click()
        expect(recovery.locator("#happywan-failure-note")).to_contain_text("第 4 行")
        recovery.locator("fieldset").nth(1).get_by_label("台词语种").fill("西语")
        recovery.get_by_role("button", name="重新校验台词（不计费）").click()
        expect(recovery.locator("#happywan-failure-title")).to_have_text("核对恢复来源与内容")
        expect(page.locator("#revision-label")).to_have_text("版本 3")
        recovery.get_by_role("button", name="确认并另存新版本（不计费）").click()
        expect(recovery).to_be_hidden()
        expect(page.locator("#revision-label")).to_have_text("版本 4")
        page.locator("#happywan-topic").fill("浏览器配对占位")
        page.locator("#happywan-consent").check()
        page.locator("#happywan-ai").check()
        if evidence:
            page.locator("#project-panel").screenshot(path=evidence / "04-desktop-projects.png")
        page.locator("#happywan-submit").click()
        expect(recovery.locator("#happywan-failure-title")).to_have_text("核对恢复来源与内容")
        recovery.get_by_text("AI 纠错前后对照", exact=True).click()
        expect(recovery.get_by_text("改前（西语）：C")).to_be_visible()
        expect(recovery.get_by_text("改后（英语）：C")).to_be_visible()
        expect(page.locator("#revision-label")).to_have_text("版本 4")
        if evidence:
            recovery.screenshot(path=evidence / "05-ai-review.png")
        recovery.get_by_role("button", name="确认并另存新版本（不计费）").click()
        expect(page.locator("#revision-label")).to_have_text("版本 5")
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator("#project-toggle").click()
        expect(page.locator("#revision-label")).to_have_text("版本 5")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if evidence:
            page.screenshot(path=evidence / "03-reference-mobile.png", full_page=True)
        assert not errors, errors
        browser.close()
    print("PASS browser workbench directory, topic and reference submissions, clipboard, Markdown and mobile layout")


def accept_project_icons(origin, evidence):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            context = browser.new_context(viewport={"width":390 if mobile else 1280, "height":844},
                                          is_mobile=mobile, has_touch=mobile)
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            press = lambda locator: locator.tap() if mobile else locator.click()
            page.goto(origin + auth.PAGE)
            press(page.get_by_role("button", name="测试工作区", exact=True))
            press(page.locator("#new-project"))
            title = "手机图标验收" if mobile else "桌面图标验收"
            page.locator("#title").fill(title)
            press(page.get_by_role("button", name="建立草稿"))
            expect(page.locator("#production-context")).to_contain_text(title)
            if mobile:
                press(page.locator("#project-toggle"))
            page.locator("#project-search").fill(title)
            commands = page.locator(".project-commands")
            expect(commands.locator("button")).to_have_count(2)
            edit = commands.get_by_role("button", name="编辑项目", exact=True)
            delete = commands.get_by_role("button", name="删除项目", exact=True)
            for button, label in ((edit, "编辑项目"), (delete, "删除项目")):
                expect(button).to_be_enabled()
                expect(button).to_have_attribute("title", label)
                expect(button).to_have_text("")
                expect(button.locator("svg[aria-hidden=true]")).to_have_count(1)
            one, two = edit.bounding_box(), delete.bounding_box()
            assert one["y"] == two["y"] and min(one["width"], two["width"], one["height"], two["height"]) >= 44
            if evidence:
                page.locator("#project-panel").screenshot(path=evidence / f"{device}-project-icons.png")
            press(edit)
            expect(page.locator("#edit-project-dialog")).to_be_visible()
            page.locator("#edit-project-title").fill(title + "改名")
            press(page.get_by_role("button", name="保存资料", exact=True))
            expect(page.locator("#production-context")).to_contain_text(title + "改名")
            if not mobile:
                edit.focus()
                page.keyboard.press("Tab")
                expect(delete).to_be_focused()
                page.keyboard.press("Enter")
            else:
                press(delete)
            dialog = page.locator("#delete-project-dialog")
            expect(dialog).to_contain_text("无法在工作台恢复")
            expect(dialog).to_contain_text(title + "改名")
            if evidence:
                dialog.screenshot(path=evidence / f"{device}-project-delete.png")
            press(dialog.get_by_role("button", name="取消", exact=True))
            expect(page.locator("#projects button")).to_have_text(title + "改名")
            press(delete)
            with page.expect_response(lambda response: response.url.endswith("/delete") and response.ok):
                press(dialog.get_by_role("button", name="确认删除", exact=True))
            expect(page.locator("#projects button")).to_have_count(0)
            page.reload()
            expect(page.locator("#new-project")).to_be_visible()
            if mobile:
                press(page.locator("#project-toggle"))
            page.locator("#project-search").fill(title)
            expect(page.locator("#projects button")).to_have_count(0)
            assert page.locator("#project-trash, #project-trash-dialog").count() == 0
            context.close()
        browser.close()
    print("PASS desktop keyboard and mobile tap: edit, cancel deletion, confirm deletion and reload")


def accept_dialog_icons(origin, store, evidence):
    from PIL import Image
    from playwright.sync_api import expect, sync_playwright

    name = "关闭按钮测试.png"
    asset = fixture_asset(store, "alice", name, "image")
    with store.db() as conn:
        blob = conn.execute("SELECT blob FROM assets WHERE id=?", (asset,)).fetchone()[0]
    for file in store.asset_paths(blob, name):
        Image.new("RGB", (320, 200), "#6d8782").save(file)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, channel=os.getenv("HAPPYWAN_TEST_BROWSER"), args=["--no-sandbox"])
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            context = browser.new_context(viewport={"width":390 if mobile else 1440, "height":900},
                                          is_mobile=mobile, has_touch=mobile)
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            page.route("**/account-authorization/libtv", lambda route: route.fulfill(
                json={"slots":[{"id":"libtv-cli-1", "label":"账号 01", "state":"unconnected"}]}))
            page.route("**/libtv-production/*/authorize", lambda route: route.fulfill(
                json={"secure_entry":"/video-production#libtv-accounts", "detail":"隔离授权弹窗验收"}))
            press = lambda locator: locator.tap() if mobile else locator.click()
            page.goto(origin + auth.PAGE)
            press(page.get_by_role("button", name="测试工作区", exact=True))
            expect(page.locator("#open-upload")).to_be_visible()
            ids = page.locator("dialog:has(button.dialog-close)").evaluate_all("(dialogs) => dialogs.map(dialog => dialog.id)")
            assert len(ids) == 17 and page.locator("button[data-close]").count() == len(ids) + 3
            for key in ids:
                dialog = page.locator("#" + key)
                dialog.evaluate("(dialog) => dialog.showModal()")
                close = dialog.get_by_role("button", name="关闭", exact=True)
                expect(close).to_have_attribute("title", "关闭")
                expect(close).to_have_text("")
                expect(close.locator(":scope > svg[aria-hidden=true] path")).to_have_count(1)
                expected = 44 if key == "media-dialog" else 36
                size = close.bounding_box()
                assert size["width"] == size["height"] == expected
                appearance = """button => {
                    const style = getComputedStyle(button);
                    const icon = button.firstElementChild.getBoundingClientRect();
                    const {x, y, width, height} = button.getBoundingClientRect();
                    return [style.backgroundColor, style.borderTopWidth, style.boxShadow,
                            icon.x + icon.width / 2 - x - width / 2, icon.y + icon.height / 2 - y - height / 2];
                }"""
                assert close.evaluate(appearance) == ["rgba(0, 0, 0, 0)", "0px", "none", 0, 0]
                press(close)
                expect(dialog).to_be_hidden()

            press(page.locator("#open-upload"))
            upload = page.locator("#upload-dialog")
            expect(upload).to_be_visible()
            if evidence:
                upload.screenshot(path=evidence / f"{device}-upload-close.png")
            if mobile:
                press(upload.get_by_role("button", name="关闭", exact=True))
            else:
                close = upload.get_by_role("button", name="关闭", exact=True)
                close.focus()
                page.keyboard.press("Tab")
                page.keyboard.press("Shift+Tab")
                expect(close).to_be_focused()
                assert close.evaluate("(button) => getComputedStyle(button).outlineWidth") == "2px"
                page.keyboard.press("Enter")
            expect(upload).to_be_hidden()

            press(page.locator("#asset-folders").get_by_role("button", name="个人素材"))
            press(page.get_by_role("button", name=f"预览 {name}"))
            image = page.locator("#image-preview")
            page.wait_for_function("document.getElementById('image-preview').naturalWidth > 0")
            press(page.locator("#media-dialog").get_by_role("button", name="关闭"))
            expect(image).not_to_have_attribute("src", f"{auth.API}/assets/{asset}/preview")

            press(page.locator("#tab-platforms"))
            press(page.get_by_role("button", name="添加账号", exact=True))
            press(page.get_by_role("button", name="开始授权", exact=True))
            authorization = page.locator("#libtv-authorization-dialog")
            expect(authorization).to_contain_text("隔离授权弹窗验收")
            if evidence:
                authorization.screenshot(path=evidence / f"{device}-authorization-close.png")
            page.keyboard.press("Escape")
            expect(authorization).to_be_hidden()
            for key in ("delete-project-dialog", "happywan-edit-dialog"):
                expect(page.locator(f"#{key} button[data-close]")).to_have_text("取消")
            expect(page.locator("#logout")).to_have_text("退出")
            context.close()
        browser.close()
    print("PASS 17 SVG close controls at original sizes, desktop keyboard, mobile taps, upload, image and mock authorization")


def review_portrait_subtitles(page, press, cover, device, evidence):
    from playwright.sync_api import expect

    editor = page.locator("#subtitle-editor")
    dialog = page.locator("#media-dialog")
    overlay = page.locator("#subtitle-overlay")
    box = page.locator("#subtitle-paint")
    player = page.locator("#player")
    press(page.get_by_role("button", name="字幕", exact=True))
    first = editor.get_by_role("textbox", name="第 1 条字幕正文")
    second = editor.get_by_role("textbox", name="第 2 条字幕正文")
    expect(first).to_have_value("A")
    expect(page.locator("#subtitle-x")).to_have_value("367")
    expect(page.locator("#subtitle-y")).to_have_value("913")
    expect(page.locator("#subtitle-size")).to_have_value("38")
    expect(editor.locator("li").first).to_contain_text("西语")
    expect(editor.locator("li").nth(1)).to_contain_text("英语")
    expect(editor.get_by_role("combobox", name="第 2 条字幕声源")).to_have_value("inferred")
    first.fill("¿Dónde está la parada?")
    second.fill("The next bus leaves at five.\nPlease wait here.")
    editor.get_by_role("combobox", name="第 2 条字幕声源").select_option("machine")

    def verify(t, color, lines, label):
        player.evaluate("(video, time) => { video.pause(); video.currentTime = time; }", t)
        expect(overlay).to_have_text("\n".join(lines), use_inner_text=True)
        expect(overlay).to_have_css("color", color)
        expect(overlay).to_have_css("font-weight", "700")
        picture, wordbox = box.bounding_box(), overlay.bounding_box()
        assert abs(wordbox["x"] + wordbox["width"] / 2 - picture["x"] - picture["width"] * 367 / 720) <= 1
        assert abs(wordbox["y"] + wordbox["height"] / 2 - picture["y"] - picture["height"] * 913 / 1280) <= 1
        assert (wordbox["width"] + 5 * picture["width"] / 720) <= picture["width"] * 500 / 720 + 1
        if evidence:
            page.locator("#player-frame").screenshot(path=evidence / f"{device}-subtitle-{label}.png")

    verify(.5, "rgb(255, 255, 255)", ["¿Dónde está la parada?"], "one-line")
    verify(1.5, "rgb(255, 241, 175)", ["The next bus leaves at five.", "Please wait here."], "two-lines")
    if device == "desktop":
        press(page.get_by_role("button", name="全屏", exact=True))
        page.wait_for_function("document.fullscreenElement?.id === 'player-frame'")
        verify(1.5, "rgb(255, 241, 175)", ["The next bus leaves at five.", "Please wait here."], "fullscreen")
        page.evaluate("document.exitFullscreen()")
    split = page.evaluate(r"""() => {
        const layout = window.productionSubtitleLayout;
        const text = "¿Puedes decirme dónde está la parada del autobús? El servicio sale cada 15 minutos, pero hoy hay obras cerca de la plaza. Cuando llegues a la esquina, gira a la izquierda y sigue las señales hasta el puente.";
        const stamps = text.match(/[\p{L}\p{N}]+/gu).map((_, i) => [i * 110, i * 110 + 90]);
        const end = stamps.at(-1)[1];
        const output = layout.format([{start:0, end, words:stamps, text, timing:"audio"}], layout.PORTRAIT, end);
        const withoutWords = layout.format([{start:0, end, text, timing:"audio"}], layout.PORTRAIT, end);
        return {text, output, withoutWords, measured:output.map(cue => cue.text.split("\n").map(line => layout.measure(line, 38)))};
    }""")
    assert len(split["output"]) >= 3
    assert " ".join(cue["text"].replace("\n", " ") for cue in split["output"]) == split["text"]
    assert all(len(widths) <= 2 and max(widths) <= 500 for widths in split["measured"])
    assert split["output"] == split["withoutWords"]
    assert all(a["end"] == b["start"] for a, b in zip(split["output"], split["output"][1:]))
    assert all(cue["timing"] == "audio" and cue["estimated"] for cue in split["output"])
    with page.expect_download() as ready:
        press(editor.get_by_role("button", name="导出 ASS"))
    ass = ready.value.path().read_text(encoding="utf-8")
    assert "PlayResX: 720\nPlayResY: 1280\nWrapStyle: 2" in ass
    assert "Human,Arial,38,&H00FFFFFF" in ass and "Machine,Arial,38,&H00AFF1FF" in ass
    assert r"{\an5\pos(367,913)}The next bus leaves at five.\NPlease wait here." in ass
    if device == "desktop":
        render_portrait_ass(ass, evidence)
    press(editor.get_by_role("button", name="保存字幕"))
    expect(page.locator("#subtitle-state")).to_contain_text("已保存")
    press(dialog.get_by_role("button", name="关闭"))
    press(cover)
    press(page.get_by_role("button", name="字幕", exact=True))
    expect(second).to_have_value("The next bus leaves at five.\nPlease wait here.")
    expect(editor.get_by_role("combobox", name="第 2 条字幕声源")).to_have_value("machine")
    press(dialog.get_by_role("button", name="关闭"))


def render_portrait_ass(text, evidence):
    import io
    from PIL import Image

    with TemporaryDirectory() as root:
        file = Path(root) / "portrait.ass"
        file.write_text(text, encoding="utf-8")
        for width, height in ((720, 1280), (1080, 1920)):
            rendered = []
            for moment, code, label in ((5, (255, 255, 255), "human"), (15, (255, 241, 175), "machine")):
                cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=0x606060:s={width}x{height}:r=10:d=2.1",
                       "-vf", f"ass={file},select=eq(n\\,{moment})", "-frames:v", "1", "-threads", "1",
                       "-f", "image2pipe", "-vcodec", "png", "-"]
                image = Image.open(io.BytesIO(subprocess.check_output(cmd))).convert("RGB")
                region = image.crop((0, height // 2, width, height))
                palette = list(region.getdata())
                matching = Image.new("L", region.size)
                matching.putdata([255 if max(abs(left - right) for left, right in zip(pixel, code)) < 22 else 0 for pixel in palette])
                ink = matching.getbbox()
                assert ink, (width, code)
                x0, y0, x1, y1 = ink
                scale = width / 720
                rendered.append((y0 + y1) / 2)
                assert abs((x0 + x1) / 2 - 367 * scale) <= 6 * scale, ink
                assert abs((y0 + y1) / 2 + height / 2 - 913 * scale) <= 9 * scale, ink
                assert x1 - x0 <= 500 * scale
                if evidence:
                    image.save(evidence / f"ass-{width}-{label}.png")
            assert abs(rendered[1] - rendered[0]) <= 9 * width / 720


def review_subtitles(page, press, cover, device, evidence):
    from playwright.sync_api import expect

    modal = page.locator("#media-dialog")
    player = page.locator("#player")
    editor = page.locator("#subtitle-editor")
    toggle = page.get_by_role("button", name="字幕", exact=True)
    press(toggle)
    first = editor.get_by_role("textbox", name="第 1 条字幕正文")
    second = editor.get_by_role("textbox", name="第 2 条字幕正文")
    expect(first).to_have_value("A")
    expect(second).to_have_value("B")
    expect(page.locator("#subtitle-extract")).to_have_attribute("title", "脚本版本 2 · 第 1 段")
    expect(editor.locator("li").nth(1)).to_contain_text("历史保存时码")
    press(editor.get_by_role("button", name="跳转第 1 条字幕"))
    assert player.evaluate("(video) => video.currentTime < .05")
    press(editor.get_by_role("button", name="开始延后 0.1 秒"))
    expect(page.locator("#subtitle-start")).to_have_value("0.1")
    page.locator("#subtitle-end").fill("0.05")
    expect(page.locator("#subtitle-message")).to_contain_text("开始时间早于结束时间")
    page.locator("#subtitle-end").fill("1.2")
    slider = editor.get_by_role("slider", name="拖动开始时间")
    slider.press("ArrowRight")
    expect(page.locator("#subtitle-start")).to_have_value("0.101")
    press(editor.get_by_role("button", name="整轨延后"))
    expect(page.locator("#subtitle-start")).to_have_value("0.201")
    press(editor.get_by_role("button", name="整轨提前"))
    expect(page.locator("#subtitle-start")).to_have_value("0.101")
    title = "你好\nHello & <mundo>\n\n¡Gracias! 🌍"
    first.fill(title)
    press(editor.get_by_role("button", name="添加字幕"))
    assert editor.get_by_role("textbox").count() == 3
    removable = next(row for row in editor.locator("#subtitle-cues li").all() if not row.locator("textarea").input_value())
    press(removable.get_by_role("button", name="删除第"))
    expect(editor.get_by_role("textbox")).to_have_count(2)
    player.evaluate("(video) => { video.pause(); video.currentTime = .5; }")
    try:
        page.wait_for_function("""() => Array.from(document.getElementById("player").textTracks[0].activeCues)
                               .some(cue => cue.getCueAsHTML().textContent.includes("Hello & <mundo>"))""", timeout=5000)
    except AssertionError:
        raise
    except Exception as error:
        raise AssertionError(player.evaluate("""video => ({time:video.currentTime, seeking:video.seeking, ready:video.readyState,
            mode:video.textTracks[0].mode, cues:Array.from(video.textTracks[0].cues).map(c => [c.startTime,c.endTime,c.text,c.getCueAsHTML().textContent]),
            active:Array.from(video.textTracks[0].activeCues).map(c => c.text)})""")) from error
    display = page.get_by_role("checkbox", name="显示字幕")
    display.uncheck()
    assert player.evaluate("(video) => video.textTracks[0].mode") == "disabled"
    display.check()
    page.wait_for_function("!document.getElementById('subtitle-paint').hidden")
    overlay = page.locator("#subtitle-overlay")
    frame = page.locator("#subtitle-paint")
    assert overlay.text_content() == title
    expect(overlay).to_have_css("font-weight", "400")
    expect(overlay).to_have_css("color", "rgb(255, 255, 255)")
    def verify_position(x, y, size):
        picture = frame.bounding_box()
        caption = overlay.bounding_box()
        assert abs((caption["y"] + caption["height"] - picture["y"]) - picture["height"] * y / 1920) < 2
        assert abs((caption["x"] + caption["width"] / 2 - picture["x"]) - picture["width"] * x / 1080) < 2
        expected_size = min(picture["width"] / 1080, picture["height"] / 1920) * size
        assert abs(overlay.evaluate("(element) => parseFloat(getComputedStyle(element).fontSize)") - expected_size) < 0.1

    verify_position(540, 1560, 60)
    expect(page.locator("#subtitle-y")).to_have_value("1560")
    first.fill("Una línea")
    verify_position(540, 1560, 60)
    if evidence:
        page.locator("#player-frame").screenshot(path=evidence / f"{device}-subtitles-default.png")
    first.fill(title)
    press(page.locator("#subtitle-style summary"))
    page.locator("#subtitle-size").fill("84")
    page.locator("#subtitle-x").fill("600")
    page.locator("#subtitle-y").fill("1450")
    page.locator("#subtitle-color").fill("#ffee44")
    verify_position(600, 1450, 84)
    expect(overlay).to_have_css("color", "rgb(255, 238, 68)")
    if device == "desktop":
        press(page.get_by_role("button", name="全屏", exact=True))
        page.wait_for_function("document.fullscreenElement?.id === 'player-frame'")
        verify_position(600, 1450, 84)
        page.evaluate("document.exitFullscreen()")
    if evidence:
        modal.screenshot(path=evidence / f"{device}-subtitles-style.png")
    if evidence:
        editor.locator("#subtitle-cues").screenshot(path=evidence / f"{device}-subtitles-editor.png")

    expect(page.locator("#subtitle-import, #subtitle-file")).to_have_count(0)
    press(editor.get_by_role("button", name="保存字幕"))
    expect(page.locator("#subtitle-state")).to_contain_text("已保存")
    with page.expect_download() as ready:
        press(editor.get_by_role("button", name="导出 ASS"))
    ass = ready.value.path().read_text(encoding="utf-8")
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    assert "Caption,Arial Unicode MS,84,&H0044EEFF" in ass and r"\pos(600,1450)" in ass
    for extension in ("SRT", "VTT"):
        with page.expect_download() as ready:
            press(editor.get_by_role("button", name="导出 " + extension))
        exported = ready.value.path().read_bytes()
        assert "¡Gracias! 🌍" in exported.decode("utf-8") and b"00:00:00" in exported
    first.fill("未保存的修改")
    page.once("dialog", lambda confirmation: confirmation.dismiss())
    press(modal.get_by_role("button", name="关闭"))
    expect(first).to_have_value("未保存的修改")
    page.once("dialog", lambda confirmation: confirmation.accept())
    page.keyboard.press("Escape")
    expect(modal).to_be_hidden()
    assert player.evaluate("(video) => video.paused && !video.hasAttribute('src')")
    press(cover)
    press(toggle)
    expect(first).to_have_value(title)
    expect(page.locator("#subtitle-x")).to_have_value("600")
    expect(page.locator("#subtitle-y")).to_have_value("1450")
    expect(page.locator("#subtitle-size")).to_have_value("84")
    expect(page.locator("#subtitle-color")).to_have_value("#ffee44")
    page.once("dialog", lambda confirmation: confirmation.dismiss())
    press(editor.get_by_role("button", name="从脚本提取"))
    expect(first).to_have_value(title)
    page.once("dialog", lambda confirmation: confirmation.accept())
    press(editor.get_by_role("button", name="从脚本提取"))
    expect(first).to_have_value("A")
    expect(editor.locator("li").first).to_contain_text("脚本预估")
    if evidence:
        editor.screenshot(path=evidence / f"{device}-script-only-subtitles.png")
    page.once("dialog", lambda confirmation: confirmation.accept())
    press(modal.get_by_role("button", name="关闭"))
    press(cover)
    press(toggle)
    expect(first).to_have_value(title)
    press(page.locator("#subtitle-style summary"))
    page.once("dialog", lambda confirmation: confirmation.accept())
    press(editor.get_by_role("button", name="应用新版竖屏规范"))
    expect(page.locator("#subtitle-y")).to_have_value("913")
    expect(first).to_have_value(title)
    page.once("dialog", lambda confirmation: confirmation.accept())
    press(modal.get_by_role("button", name="关闭"))
    press(cover)
    press(toggle)
    expect(page.locator("#subtitle-y")).to_have_value("1450")
    press(toggle)
    return title


def accept_manual_and_results(origin, store, alice, bob, evidence, calls):
    from playwright.sync_api import expect, sync_playwright

    before = list(calls)
    request_url = origin + auth.API
    user = {"tenant":"feishu-lan", "subject":"alice"}
    project = store.create(user, {"title":"手动编辑与成片验收", "source":"隔离原稿保持"})
    key = project["id"]
    source_hash = project["source_hash"]
    path = "/projects/" + key
    settings = {"duration":60, "segment_durations":[30,30], "ratio":"9:16", "camera":"单机位", "sound_mode":"paired"}
    first = duplex()
    first.update(cut="transition", ending="测试接点")
    second = duplex()
    second["opening"] = first["ending"]
    second["timeline"][0]["voice"]["text"] = "C"
    second["timeline"][1]["voice"]["text"] = "D"
    script = {"format":happywan.FORMAT, "settings":settings, "manifest":[],
              "input":{"topic":"隔离验收", "mode":"topic", "use_source":False},
              "parts":happywan.validate([first, second], settings, [])}
    rendered = store.render_happywan(key, script)
    job, portrait, landscape, broken = uid(), uid(), uid(), uid()
    results = store.root.parent / platforms.SOCKET_FILE.parent / "workbench-results"
    for item, dimensions in [(portrait, "1080x1920"), (landscape, "320x180")]:
        folder = results / item
        folder.mkdir(parents=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={dimensions}:rate=4",
                        "-t", "38" if item == portrait else "4", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(folder / "result.mp4")], check=True)
    shots = [{"id":item["id"], "timing":f"第 {item['number']} 段 · 38 秒", "raw":True, "prompt":item["text"]}
             for item in rendered]
    untimed = {"id":uid(), "timing":"旧原稿", "raw":True, "prompt":"她介绍产品。Ana（西语原声）「Hola」"}
    spec = {"project":key, "title":project["title"], "platform":"vidu", "account_label":"隔离账号",
            "mode":"live", "revision":2, "model":"happywan", "duration":38, "budget":0, "shots":shots + [untimed], "refs":[]}
    with store.db() as conn:
        conn.execute("INSERT INTO revisions VALUES (?, 2, ?, '旧版测试提示词', 0, ?)", (key, pack(script), source_hash))
        conn.execute("UPDATE projects SET head=2 WHERE id=?", (key,))
        conn.execute("INSERT INTO jobs VALUES (?, 'feishu-lan', 'alice', ?, ?, ?, ?, 0)",
                     (job, key, pack(spec), uid(), pack([
                         {"id":item, "state":"succeeded", "shot":entry["id"], "sample":1}
                         for item, entry in zip([portrait, landscape, broken], [shots[0], untimed, shots[1]])])))

    def call(path, data=None, status=200, token=alice):
        response = requests.request("GET" if data is None else "POST", request_url + path, json=data,
                                    cookies={auth.LAN_SESSION:token},
                                    headers={"Origin":origin, "X-Workbench-Context":auth.digest(token)})
        assert response.status_code == status, (path, response.status_code, response.text)
        return response

    thumb = f"/jobs/{job}/thumbnail/"
    frame = call(thumb + portrait)
    assert frame.headers["Content-Type"] == "image/jpeg" and frame.content.startswith(b"\xff\xd8")
    with patch.object(store, "extract_poster", side_effect=AssertionError("cover should be cached")):
        assert call(thumb + portrait).content == frame.content
    call(thumb + portrait, status=404, token=bob)
    call(thumb + broken, status=404)
    captions = f"/jobs/{job}/subtitles/"
    with patch.object(store, "job_media", side_effect=AssertionError("caption lookup must not open media")):
        assert [cue["text"] for cue in call(captions + broken).json()["source"]["cues"]] == ["C", "D"]
        assert "手动添加" in call(captions + landscape).json()["source"]["reason"]
        call(f"/jobs/{job}/subtitle-align/{portrait}", {}, status=404)
    call(captions + portrait, status=404, token=bob)
    call(captions + portrait, {"revision":0, "cues":[]}, 404, bob)
    call(captions + portrait, {"revision":0, "cues":[{"start":0, "end":39000, "text":"超出片尾"}]}, 422)
    payload = {"base":2, "source_hash":source_hash, "segment":1, "text":rendered[0]["text"].replace("「A」", "「Hola」")}
    call(path + "/happywan-edit", payload, 404, bob)
    call(path + "/happywan-edit", payload | {"source_hash":"other"}, 409)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, channel=os.getenv("HAPPYWAN_TEST_BROWSER"), args=["--no-sandbox"])
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            context = browser.new_context(viewport={"width":390 if mobile else 1440, "height":900},
                                          is_mobile=mobile, has_touch=mobile,
                                          permissions=["clipboard-read", "clipboard-write"])
            token = auth.issue_session(store.db, "feishu-lan", "alice", "测试操作员", verified=False)
            context.add_cookies([{"name":auth.LAN_SESSION, "value":token, "domain":urlsplit(origin).hostname,
                                  "path":auth.API, "httpOnly":True, "sameSite":"Strict"}])
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            media_requests = []
            subtitle_posts = []
            page.on("request", lambda request: media_requests.append(request.url) if "/media/" in request.url else None)
            page.on("request", lambda request: subtitle_posts.append(request.url)
                    if request.method == "POST" and "/subtitle" in request.url else None)
            press = lambda locator: locator.tap() if mobile else locator.click()
            page.goto(origin + auth.PAGE)
            if mobile:
                press(page.locator("#project-toggle"))
            press(page.locator("#projects").get_by_role("button", name=project["title"]))
            press(page.locator("#tab-story"))
            cards = page.locator(".happywan-part")
            original = rendered[0]["text"]
            updated = original.replace("「A」", "「Hola」")
            expect(cards).to_have_count(2)
            labels = ["用于生成", "复制本段", "保存本段", "修订本段", "手动编辑"]
            for part in cards.all():
                controls = part.locator(".happywan-actions button")
                assert controls.evaluate_all("(buttons) => buttons.map(button => button.getAttribute('aria-label'))") == labels
                for label, control in zip(labels, controls.all()):
                    expect(control).to_have_attribute("title", label)
                    expect(control).to_have_text("")
                    expect(control.locator(":scope > svg[aria-hidden=true] path")).to_have_count(1)
                dimensions, appearances, paths = part.evaluate("""card => {
                    const controls = [...card.querySelectorAll(".happywan-action")];
                    const boundary = card.getBoundingClientRect();
                    return [controls.map(button => {
                        const {width, height, y, left, right} = button.getBoundingClientRect();
                        return [width, height, y, left >= boundary.left && right <= boundary.right];
                    }), controls.map(button => {
                        const style = getComputedStyle(button);
                        return [style.backgroundColor, style.borderTopWidth, style.boxShadow];
                    }), controls.map(button => button.querySelector("path").getAttribute("d"))];
                }""")
                assert len({row[2] for row in dimensions}) == 1
                assert all(width == height == 44 and within for width, height, _, within in dimensions)
                assert appearances == [["rgba(0, 0, 0, 0)", "0px", "none"]] * len(labels)
                assert len(set(paths)) == len(labels)
            if evidence:
                cards.first.locator(".section-heading").screenshot(path=evidence / f"{device}-segment-toolbar.png")
            pencil = cards.first.get_by_role("button", name="手动编辑")
            revise = cards.first.get_by_role("button", name="修订本段")
            if mobile:
                press(revise)
                press(page.locator("#happywan-revision-manual"))
            else:
                revise.focus()
                expect(revise).to_be_focused()
                page.keyboard.press("Enter")
                expect(page.locator("#happywan-revision-dialog")).to_be_visible()
                page.keyboard.press("Escape")
                revise.focus()
                page.keyboard.press("Tab")
                expect(pencil).to_be_focused()
                assert pencil.evaluate("(control) => getComputedStyle(control).outlineWidth") == "2px"
                page.keyboard.press("Enter")
            editor = page.locator("#happywan-edit-dialog")
            textarea = editor.locator("textarea")
            expect(textarea).to_have_value(original)
            textarea.fill("破坏标题的测试正文")
            press(editor.get_by_role("button", name="取消"))
            assert cards.first.locator("pre").text_content() == original
            press(pencil)
            textarea.fill("破坏标题的测试正文")
            press(editor.get_by_role("button", name="保存新版本"))
            expect(editor.get_by_role("alert")).to_contain_text("小节标题")
            expect(textarea).to_have_value("破坏标题的测试正文")
            textarea.fill(updated)
            if evidence:
                textarea.evaluate("(input) => { input.scrollTop = 0; }")
                editor.screenshot(path=evidence / f"{device}-manual-editor.png")
            press(editor.get_by_role("button", name="保存新版本"))
            expect(editor).to_be_hidden()
            expect(pencil).to_be_focused()
            assert cards.first.locator("pre").text_content() == updated
            assert cards.nth(1).locator("pre").text_content() == rendered[1]["text"]
            call(path + "/happywan-edit", payload, 409)
            with page.expect_download() as saved:
                press(cards.first.get_by_role("button", name="保存本段"))
            assert saved.value.path().read_text(encoding="utf-8") == updated
            press(cards.first.get_by_role("button", name="复制本段"))
            expect(page.locator("#notice")).to_have_text("已复制提示词")
            assert page.evaluate("navigator.clipboard.readText()") == updated
            page.reload()
            press(page.locator("#tab-story"))
            expect(cards.first.locator("pre")).to_contain_text("「Hola」")
            press(cards.first.get_by_role("button", name="用于生成"))
            page.locator("#platform").select_option("vidu")
            page.locator("#model").select_option("happywan")
            page.locator("#account").select_option("mock-vidu")
            page.locator("#generation-batch-rows input[type=checkbox]").first.uncheck()
            press(page.get_by_role("button", name="查看报价与确认单"))
            plan = page.locator("#confirm-dialog")
            expect(plan).to_be_visible()
            assert plan.locator("#plan-prompts").text_content() == updated
            press(plan.get_by_role("button", name="关闭"))

            covers = page.locator(".result-cover")
            expect(covers).to_have_count(3)
            covers.first.scroll_into_view_if_needed()
            expect(covers.first.locator("img")).to_be_visible()
            expect(covers.nth(1).locator("img")).to_be_visible()
            expect(covers.last).to_contain_text("封面暂不可用")
            assert not media_requests and not page.locator("#player").get_attribute("src")
            if evidence:
                page.locator("#job-panel").screenshot(path=evidence / f"{device}-result-covers.png")
            modal = page.locator("#media-dialog")
            player = page.locator("#player")
            press(covers.first)
            expect(modal).to_be_visible()
            page.wait_for_function("document.getElementById('player').videoHeight > 0")
            assert player.evaluate("(video) => video.videoHeight > video.videoWidth && !video.paused && video.playsInline")
            assert page.evaluate("!document.fullscreenElement")
            expect(modal.get_by_role("link", name="下载成片")).to_have_attribute(
                "href", f"{request_url}/jobs/{job}/media/{portrait}?download=1")
            if evidence:
                modal.screenshot(path=evidence / f"{device}-result-player.png")
            review_portrait_subtitles(page, press, covers.first, device, evidence)
            stored = call(captions + portrait).json()
            assert stored["style"]["layout"] == "portrait" and stored["cues"][1]["speaker_checked"]
            with store.db() as conn:
                historical = [{"start":0, "end":1000, "text":"A"},
                              {"start":1000, "end":2000, "text":"B", "timing":"audio", "words":[[1300, 1700]]}]
                conn.execute("INSERT OR REPLACE INTO job_subtitles VALUES (?, ?, 1, ?, ?)",
                             (job, portrait, pack(historical), pack({"x":540, "y":1560, "size":60, "color":"#FFFFFF"})))
            press(covers.first)
            caption_text = review_subtitles(page, press, covers.first, device, evidence)
            result = call(captions + portrait).json()
            assert {key:result["cues"][0][key] for key in ("start", "end", "text", "timing")} == {
                "start":101, "end":1200, "text":caption_text, "timing":"manual"}
            assert result["style"] == {"layout":"legacy", "x":600, "y":1450, "size":84,
                                       "color":"#FFEE44", "machine_color":"#FFFFFF"}
            assert not call(captions + landscape).json()["cues"]
            call(captions + portrait, {"revision":0, "cues":[]}, 409)
            if mobile:
                press(modal.get_by_role("button", name="关闭"))
            else:
                page.keyboard.press("Escape")
            assert player.evaluate("(video) => video.paused && !video.hasAttribute('src')")
            expect(covers.first).to_be_focused()
            press(page.get_by_role("button", name="预览成片", exact=True).nth(1))
            page.wait_for_function("document.getElementById('player').videoWidth > 0")
            assert player.evaluate("(video) => video.videoWidth > video.videoHeight")
            assert player.evaluate("(video) => video.textTracks[0].mode") == "disabled"
            if evidence:
                modal.screenshot(path=evidence / f"{device}-result-landscape.png")
            press(page.get_by_role("button", name="字幕", exact=True))
            expect(page.locator("#subtitle-source")).to_contain_text("手动添加")
            expect(page.locator("#subtitle-extract")).to_be_disabled()
            expect(page.locator("#subtitle-add")).to_be_enabled()
            expect(page.locator("#subtitle-import")).to_have_count(0)
            expect(page.locator("#subtitle-align")).to_have_count(0)
            if evidence:
                page.locator("#subtitle-editor").screenshot(path=evidence / f"{device}-script-only-no-timecodes.png")
            press(modal.get_by_role("button", name="关闭"))
            press(page.locator("#tab-story"))
            press(page.locator("#history-button"))
            page.locator("#history-select").select_option("2")
            press(page.locator("#restore"))
            expect(cards.first.locator("pre")).to_contain_text("「A」")
            assert call(path).json()["source"] == "隔离原稿保持"
            if not mobile:
                peer = context.new_page()
                peer.goto(origin + auth.PAGE)
                press(page.locator("#projects").get_by_role("button", name=project["title"]))
                press(covers.first)
                expect(modal).to_be_visible()
                press(peer.locator("#switch-person"))
                press(peer.get_by_role("button", name="另一测试工作区"))
                expect(page.locator("#identity")).to_have_text("另一测试工作区")
                expect(modal).to_be_hidden()
                assert player.evaluate("(video) => video.paused && !video.hasAttribute('src')")
                expect(page.locator("#jobs .result-cover")).to_have_count(0)
            assert subtitle_posts and all(f"/jobs/{job}/subtitles/" in url for url in subtitle_posts)
            context.close()
            with store.db() as conn:
                conn.execute("DELETE FROM job_subtitles WHERE job=? AND item=?", (job, portrait))
        browser.close()
    assert calls == before, calls[len(before):]
    print("PASS desktop/mobile script-only subtitles, re-extract, legacy tracks, missing timecodes, exports and zero audio requests")


def accept_source_files_and_direct(origin, store, alice, bob, evidence, calls):
    from playwright.sync_api import expect, sync_playwright

    before = list(calls)
    user = {"tenant":"feishu-lan", "subject":"alice"}
    original = "  Escena inicial.\n0-1秒 Ana（西语原声）「¿Dónde está?」\n1-2秒 米黄色机器（英语播报）「Where is it?」\n原稿。  \n"
    long_titles = ["Isolation project " + "ExtraordinarilyLongTitle" * 3, "很长很长的中文视频项目" * 5]
    old = store.create(user, {"title":long_titles[0], "source":original})
    store.create(user, {"title":long_titles[1]})

    def request(path, body=None, token=alice, status=200, filename=None):
        headers = {"Origin":origin, "X-Workbench-Context":auth.digest(token)}
        args = {"json":body}
        if filename:
            headers["Content-Type"] = "application/octet-stream"
            from urllib.parse import quote
            path += "?name=" + quote(filename)
            args = {"data":body}
        response = requests.request("GET" if body is None else "POST", origin + auth.API + path,
                                    cookies={auth.LAN_SESSION:token}, headers=headers, **args)
        assert response.status_code == status, (path, response.status_code, response.text)
        return response.json()

    file_api = "/source-file"
    assert request(file_api, original.encode(), filename="原稿.txt")["source"] == original
    assert request(file_api, original.encode("utf-16"), filename="原稿.md")["source"] == original
    request(file_api, b"opaque", filename="fake.docx", status=422)
    request(file_api, b"a" * 16001, filename="long.txt", status=422)
    request(file_api, b"hidden", filename="draft.txt", token="0" * 40, status=401)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
            <w:body><w:p><w:r><w:t>中文</w:t><w:br/><w:t>English</w:t></w:r></w:p>
            <w:p><w:r><w:t>¿Español?</w:t></w:r></w:p></w:body></w:document>""")
    docx = buffer.getvalue()
    assert request(file_api, docx, filename="隔离原稿.docx")["source"] == "中文\nEnglish\n¿Español?"

    session = {"project":old["id"], "revision":old["head"], "source_hash":old["source_hash"], "input_mode":"source",
               "ratio":"9:16", "duration":5, "size":"720p", "count":1, "refs":[]}
    provider_plans = {}
    for key in ("libtv", "jimeng", "vidu"):
        model = platforms.CONTRACTS[key]["models"][0]
        plan = request("/plans", session | {"account":"mock-" + key, "model":model})
        assert plan["spec"]["shots"][0]["prompt"] == original and plan["quantity"] == 1
        provider_plans[key] = plan
        spec = plan["spec"] | {"prompt":store.prompt(plan["spec"]["shots"][0])}
        if key == "libtv":
            with patch.object(platforms, "query_host") as bridge:
                account = {"platform":key, "profile":"1", "transport":"cli", "personal_owner":"isolated"}
                platforms.call(store.root, None, account, "submit", spec=spec)
                assert bridge.call_args.args[1]["spec"]["prompt"] == original
        else:
            assert "--prompt=" + original in platforms.cli_args(key, "submit", spec)
    request("/plans", session | {"account":"mock-jimeng", "model":"Seedance_2.5"}, token=bob, status=404)
    plan = provider_plans["jimeng"]
    job = request("/jobs", {"plan":plan["id"], "budget":0, "confirm":True})
    assert request("/jobs", {"plan":plan["id"], "budget":0, "confirm":True})["id"] == job["id"]
    with store.db() as conn:
        items = [{**item, "state":"succeeded"} for item in job["items"]]
        conn.execute("UPDATE jobs SET items=? WHERE id=?", (pack(items), job["id"]))
    detail = request("/projects/" + old["id"] + "/source", {"base":old["head"], "source_hash":old["source_hash"], "source":"Edited later"})
    assert detail["source"] == "Edited later"
    stale = provider_plans["vidu"]
    request("/jobs", {"plan":stale["id"], "budget":0, "confirm":True}, status=409)
    with patch.object(store, "job_media", side_effect=AssertionError("raw subtitle lookup must use the frozen manuscript")):
        captions = request(f"/jobs/{job['id']}/subtitles/{items[0]['id']}")
    assert [cue["speaker"] for cue in captions["source"]["cues"]] == ["person", "machine"]
    assert [cue["language"] for cue in captions["source"]["cues"]] == ["西语", "英语"]
    assert all(cue["timing"] == "script" for cue in captions["source"]["cues"])
    assert captions["source"]["source_version"] == old["source_hash"][:10]
    oversize = store.create(user, {"title":"Length limit isolated", "source":"x" * 10001})
    error = request("/plans", session | {"account":"mock-jimeng", "model":"Seedance_2.5", "project":oversize["id"],
                                         "source_hash":oversize["source_hash"]}, status=422)
    assert "10000" in error["error"] and "10001" in error["error"]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        document = browser.new_page()
        document.set_content("<p>Extractable PDF manuscript</p><p>Spanish: Hola.</p>")
        pdf = document.pdf()
        document.close()
        assert "Extractable PDF manuscript" in request(file_api, pdf, filename="原稿.pdf")["source"]
        from PIL import Image
        scanned = io.BytesIO()
        Image.new("RGB", (40, 40), "#666").save(scanned, format="PDF")
        empty = request(file_api, scanned.getvalue(), filename="扫描件.pdf", status=422)
        assert "扫描件" in empty["error"]
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            context = browser.new_context(viewport={"width":390 if mobile else 1280, "height":844},
                                          is_mobile=mobile, has_touch=mobile)
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            press = lambda locator: locator.tap() if mobile else locator.click()
            page.goto(origin + auth.PAGE)
            press(page.get_by_role("button", name="测试工作区", exact=True))
            if mobile:
                press(page.locator("#project-toggle"))
            geometry = """() => {
                const pane = document.querySelector(".sidebar").getBoundingClientRect();
                const main = document.querySelector(".studio-main").getBoundingClientRect();
                const buttons = [...document.querySelectorAll("#projects .project-button")].map(button => button.getBoundingClientRect());
                if (buttons.some(rect => rect.right > pane.right || rect.left < pane.left)) throw new Error("Project overflow");
                return [main.x, main.width, ...buttons.map(rect => rect.width)];
            }"""
            first = page.get_by_role("button", name=long_titles[0], exact=True)
            expect(first).to_be_visible()
            dimensions = page.evaluate(geometry)
            assert len(set(dimensions[2:])) == 1
            press(first)
            expect(first).to_have_attribute("aria-current", "true")
            assert page.evaluate(geometry) == dimensions
            expect(first).to_have_attribute("title", long_titles[0])
            assert first.locator("span").evaluate("(label) => label.scrollWidth > label.clientWidth")
            second = page.get_by_role("button", name=long_titles[1], exact=True)
            press(second)
            expect(second).to_have_attribute("aria-current", "true")
            assert page.evaluate(geometry) == dimensions
            if evidence:
                page.locator(".sidebar").screenshot(path=evidence / f"{device}-project-tabs.png")
            press(page.locator("#new-project"))
            creator = page.locator("#create-dialog")
            assert page.evaluate(geometry) == dimensions
            page.locator("#new-source").fill("之前粘贴的原稿")
            page.once("dialog", lambda prompt: prompt.dismiss())
            page.locator("#new-source-file").set_input_files({"name":"稿件.docx", "mimeType":"application/octet-stream", "buffer":docx})
            expect(page.locator("#new-source-status")).to_have_text("已保留当前正文。")
            expect(page.locator("#new-source")).to_have_value("之前粘贴的原稿")
            page.once("dialog", lambda prompt: prompt.accept())
            page.locator("#new-source-file").set_input_files({"name":"稿件.docx", "mimeType":"application/octet-stream", "buffer":docx})
            expect(page.locator("#new-source")).to_have_value("中文\nEnglish\n¿Español?")
            expect(page.locator("#new-source-status")).to_contain_text("稿件.docx")
            if evidence:
                creator.screenshot(path=evidence / f"{device}-manuscript-import.png")
            press(creator.get_by_role("button", name="关闭"))
            assert page.evaluate(geometry) == dimensions
            press(page.locator("#new-project"))
            page.locator("#title").fill("浏览器导入原稿 " + device)
            press(creator.get_by_role("button", name="建立草稿"))
            press(page.locator("#tab-story"))
            press(page.get_by_role("button", name="用原稿生成"))
            expect(page.get_by_role("textbox", name="文案 1", exact=True)).to_have_value("中文\nEnglish\n¿Español?")
            press(page.get_by_role("button", name="查看报价与确认单"))
            confirm = page.locator("#confirm-dialog")
            expect(confirm).to_be_visible()
            assert confirm.locator("#plan-prompts").text_content() == "中文\nEnglish\n¿Español?"
            if evidence:
                confirm.screenshot(path=evidence / f"{device}-manuscript-confirm.png")
            press(confirm.get_by_role("button", name="关闭"))
            press(page.locator("#switch-person"))
            press(page.get_by_role("button", name="另一测试工作区"))
            expect(page.locator("#identity")).to_have_text("另一测试工作区")
            expect(page.locator("#projects")).not_to_contain_text("浏览器导入原稿")
            context.close()
        browser.close()
    assert calls == before
    print("PASS TXT/MD/DOCX/PDF import, scanned rejection, exact raw prompt and immutable snapshot on all three adapters, desktop/mobile stable project tabs")


def accept_generation_batches(origin, store, alice, bob, evidence, calls):
    from PIL import Image
    from playwright.sync_api import expect, sync_playwright

    from production_duration import estimate

    assert estimate("总时长：12.4 秒\n0–12.2秒，动作")["seconds"] == 12.4
    assert estimate("00:00:01.080 --> 00:00:19.210\n镜头")["seconds"] == 19.21
    assert estimate("总时长：12 秒\n0–12.2秒，动作")["kind"] == "conflict"
    assert estimate("西语：Hola, necesito ayuda.\n英语：Please wait here.")["kind"] == "speech"
    assert estimate("### **总时长：** **１２．４ 秒**。")["seconds"] == 12.4
    assert estimate("**Total duration**: 1 minute 2.5 seconds.")["seconds"] == 62.5
    assert estimate("A 15-second vertical video")["seconds"] == 15
    assert estimate("## 时间轴\n- **00:00–00:04.25** opening\n- **00:04.25 to 00:12.6** ending")["seconds"] == 12.6
    assert estimate("| Time | Action |\n| --- | --- |\n| 0–3 | opening |\n| 3–12.4 | finish |")["seconds"] == 12.4
    assert estimate("镜头 1：0–2 秒\n镜头 2：0–3 秒")["kind"] == "unknown"
    assert estimate("镜头 1：2–3 秒\n局部抬手。")["kind"] == "unknown"
    assert estimate("视频时长：7 岁")["kind"] == "unknown"
    unspecified = "**拍摄** 9:16 竖屏，演员 7 岁，抬手后停 2 秒。"
    assert estimate(unspecified)["kind"] == "unknown"
    before = list(calls)
    user = {"tenant":"feishu-lan", "subject":"alice"}
    project = store.create(user, {"title":"接口批量文案验收"})
    board = fixture_asset(store, "alice", "画板 1.png", "image", "shared")
    with store.db() as conn:
        conn.execute("UPDATE assets SET product_id=? WHERE id=?", ("neurobuddie-n1", board))
        asset = conn.execute("SELECT blob, name FROM assets WHERE id=?", (board,)).fetchone()
    for file in store.asset_paths(asset["blob"], asset["name"]):
        Image.new("RGB", (160, 110), "#7f9578").save(file)
    first = ("**总时长**：**8.4 秒**\n镜头第一行。\n镜头第二行。\n"
             "[00:00.150 --> 00:01,400] 镜头移近。Ana（西班牙语原声）「¿Dónde está?」\n"
             "1.4–2.84秒 动作。 米黄色机器（英语译音）“Where is it?”")
    second = "### **0–4.2s**，镜头。\n### **4.2–14.2s**，第二份原文。"
    third = "总时长：9 秒\n隔离第三条。"

    def api(path, payload=None, token=alice, status=200):
        response = requests.request("GET" if payload is None else "POST", origin + auth.API + path,
                                    json=payload, cookies={auth.LAN_SESSION:token},
                                    headers={"Origin":origin, "X-Workbench-Context":auth.digest(token)})
        assert response.status_code == status, (path, response.status_code, response.text)
        return response.json()

    request = {"project":project["id"], "revision":1, "account":"mock-vidu", "platform":"vidu", "model":"happywan",
               "ratio":"9:16", "duration":20, "size":"480p", "count":1, "refs":[board],
               "input_mode":"batch", "duration_mode":"auto", "entries":[first,second], "mock_one_failure":True,
               "transient":True}
    quote = api("/plans", request)
    assert quote["price"] == 0 and quote["quantity"] == 2
    assert [shot["duration"] for shot in quote["spec"]["shots"]] == [9,15]
    assert [shot["prompt"] for shot in quote["spec"]["shots"]] == [first,second]
    fallback = api("/duration-preview", request | {"entries":[unspecified]})[0]
    assert fallback["duration"] == 20 and fallback["basis"] == "fallback" and "未识别" in fallback["note"]
    assert "不受" in api("/plans", request | {"entry_durations":[None, 46]}, status=422)["error"]
    assert "短于" in api("/plans", request | {"entry_durations":[None, 14]}, status=422)["error"]
    api("/plans", request | {"entry_durations":[10]}, status=422)
    for value in (0, 61, 9.5):
        assert "1–60" in api("/plans", request | {"entry_durations":[None, value]}, status=422)["error"]
    q4 = api("/duration-preview", request | {"model":"3.4", "size":"720p", "entries":[unspecified],
                                            "entry_durations":[1]})
    assert q4[0]["duration"] == 1
    assert [shot["duration"] for shot in api("/plans", request | {"duration_mode":"manual",
                                                               "entry_durations":[None, 22]})["spec"]["shots"]] == [20,20]
    assert [shot["duration"] for shot in api("/plans", request | {"duration_mode":"manual"})["spec"]["shots"]] == [20,20]
    assert "上限" in api("/plans", request | {"entries":["总时长：46.1 秒"]}, status=422)["error"]
    assert "矛盾" in api("/plans", request | {"entries":["总时长：9 秒\n0–10秒，动作"]}, status=422)["error"]
    api("/plans", request | {"entries":[first,first]}, status=422)
    api("/plans", request, token=bob, status=404)
    for length, copies in ((7,1), (10,1), (7,3)):
        longer = [f"总时长：{8 + index / 10:g} 秒\n隔离样本 {length}-{copies}-{index}" for index in range(length)]
        expanded = api("/plans", request | {"entries":longer, "count":copies})
        assert expanded["quantity"] == length * copies and len(expanded["spec"]["shots"]) == length
        committed = api("/jobs", {"plan":expanded["id"], "budget":0, "confirm":True})
        assert len(committed["items"]) == length * copies
    consent = {"plan":quote["id"], "budget":0, "confirm":True}
    job = api("/jobs", consent)
    assert api("/jobs", consent)["id"] == job["id"]
    reordered = api("/plans", request | {"entries":[second,first]})
    assert api("/jobs", consent | {"plan":reordered["id"]})["id"] == job["id"]
    overlap = api("/plans", request | {"entries":[first,third]})
    api("/jobs", consent | {"plan":overlap["id"]}, status=409)
    resource = "/jobs/" + job["id"]
    failed_id, other_id = [item["id"] for item in job["items"]]
    api(resource + "/retry/" + failed_id, {"confirm":True,"attempt":0}, status=409)
    job = api(resource + "/advance", {})
    assert job["items"][0]["retry_safe"] and job["items"][1]["state"] == "running"
    assert api(resource + "/advance", {})["items"][1]["state"] == "query_error"
    api(resource + "/retry/" + other_id, {"confirm":True,"attempt":0}, status=409)
    retry = api(resource + "/retry/" + failed_id, {"confirm":True,"attempt":0})
    assert retry["items"][0]["id"] == failed_id and retry["items"][1]["id"] == other_id
    assert api(resource + "/retry/" + failed_id, {"confirm":True,"attempt":0}) == retry
    api(resource + "/retry/" + failed_id, {"confirm":True,"attempt":0}, token=bob, status=404)
    with patch.object(store, "fixture", return_value=Path("/isolated/mock.mp4")):
        for _ in range(3):
            done = api(resource + "/advance", {})
    assert [item["state"] for item in done["items"]] == ["succeeded","succeeded"]
    with patch.object(store, "job_media", side_effect=AssertionError("batch subtitle lookup must use the selected manuscript")):
        captions = api(resource + "/subtitles/" + failed_id)
        assert [(cue["start"], cue["end"], cue["language"], cue["speaker"]) for cue in captions["source"]["cues"]] == [
            (150, 1400, "西语", "person"), (1400, 2840, "英语", "machine")]
        assert [cue["text"] for cue in captions["source"]["cues"]] == ["¿Dónde está?", "Where is it?"]
        assert captions["source"]["entry"] == "文案 1"
        assert all(cue["timing"] == "script" for cue in captions["source"]["cues"])
        assert "确认时的原稿" in api(resource + "/subtitles/" + other_id)["source"]["reason"]

    # Exercise production scheduling and provider inputs using an entirely in-process adapter.
    fake_account = {"id":"fake", "mode":"live", "binding":"isolated-ref", "label":"隔离账号",
                    "platform":"vidu", "authorization":"connected"}
    config = {**store.config(), "live":True}
    observed = []
    submissions = []

    def provider(account, action, spec=None, refs=(), **kwargs):
        if action == "quote":
            observed.append(spec["duration"])
            return {"credits":spec["duration"] * 2}
        if action == "submit":
            submissions.append((spec["prompt"], spec["duration"], spec["unit_price"], kwargs["job"]))
            return {"remote":["isolated-" + kwargs["job"]]}
        assert action == "status"
        return {"state":"connected", "balance":100}

    with patch.object(store, "config", return_value=config), patch.object(store, "account", return_value=fake_account), \
            patch.object(store, "provider", side_effect=provider):
        quoted = store.plan(user, request | {"entry_durations":[None, 22]})
        assert observed == [9,22] and quoted["price"] == 62
        assert [shot["unit_price"] for shot in quoted["spec"]["shots"]] == [18,44]
        with patch.object(store, "provider", side_effect=[{"credits":18}, {"credits":None}, {"state":"connected"}]):
            unpriced = store.plan(user, request)
        assert unpriced["price"] is None and not unpriced["can_submit"] and not unpriced["unknown_charge"]
        store.worker_slots.acquire()
        store.worker_slots.acquire()
        try:
            live = store.confirm(user, {"plan":quoted["id"], "budget":62, "confirm":True})
            aged = [{**item, "remote":[], "started":0} for item in live["items"]]
            with store.db() as conn:
                conn.execute("UPDATE jobs SET items=? WHERE id=?", (json.dumps(aged), live["id"]))
            waiting = store.advance(user, live["id"])
            assert [item["state"] for item in waiting["items"]] == ["confirmed", "confirmed"]
        finally:
            store.worker_slots.release()
            store.worker_slots.release()
        store.batch_queue.join()
        assert submissions == [(first,9,18,live["items"][0]["id"]), (second,22,44,live["items"][1]["id"])]

    jimeng = request | {"platform":"jimeng", "account":"real-jimeng-1", "model":"Seedance_2.6_flash", "size":"720p",
                        "entries":[first,second], "entry_durations":[9,30], "duration":60}
    jimeng_account = fake_account | {"id":"real-jimeng-1", "platform":"jimeng"}
    observed.clear()
    submissions.clear()
    with patch.object(store, "config", return_value=config), patch.object(store, "account", return_value=jimeng_account), \
            patch.object(store, "provider", side_effect=provider):
        preview = store.preview_durations(user, jimeng)
        assert [row["duration"] for row in preview] == [9,30]
        assert "4–30" in store.preview_durations(user, jimeng | {"entry_durations":[9,60]})[1]["error"]
        quoted = store.plan(user, jimeng)
        assert observed == [9,30] and quoted["price"] == 78
        assert [shot["duration"] for shot in quoted["spec"]["shots"]] == [9,30]
        live = store.confirm(user, {"plan":quoted["id"], "budget":78, "confirm":True})
        store.batch_queue.join()
        assert sorted((text, seconds) for text, seconds, _, _ in submissions) == sorted([(first,9), (second,30)])
        assert len(live["items"]) == 2
        cli_spec = jimeng | {"duration":9, "prompt":first}
        assert "duration=9" in platforms.cli_args("jimeng", "quote", cli_spec)
        args = platforms.cli_args("jimeng", "submit", cli_spec)
        assert args[args.index("--duration") + 1] == "9"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            current = store.create(user, {"title":"批量浏览器验收 " + device, "source":first})
            empty = store.create(user, {"title":"空项目浏览器验收 " + device})
            context = browser.new_context(viewport={"width":390 if mobile else 1440, "height":940},
                                          is_mobile=mobile, has_touch=mobile)
            context.add_cookies([{"name":auth.LAN_SESSION, "value":alice, "domain":urlsplit(origin).hostname,
                                  "path":auth.API, "httpOnly":True, "sameSite":"Strict"}])
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            duration_requests = []
            page.on("request", lambda request: duration_requests.append(request.url) if request.url.endswith("/duration-preview") else None)
            press = lambda locator: locator.tap() if mobile else locator.click()
            page.goto(origin + auth.PAGE)
            if mobile:
                press(page.locator("#project-toggle"))
            press(page.get_by_role("button", name=empty["title"], exact=True))
            press(page.locator("#tab-story"))
            expect(page.locator("#project-title")).to_have_text(empty["title"])
            press(page.get_by_role("button", name="已有失败草稿"))
            expect(page.locator("#happywan-saved-drafts")).to_contain_text("当前脚本版本没有失败草稿")
            page.locator("#happywan-failed-list-dialog .dialog-close").click()
            press(page.get_by_role("button", name=empty["title"], exact=True))
            expect(page.locator("#jobs")).to_contain_text("当前项目暂无生成任务")
            expect(page.locator("#generation-batch-summary")).to_contain_text("还没有文案")
            expect(page.locator("#generation-quote")).to_be_disabled()
            expect(page.locator("#notice")).to_be_hidden()
            assert not duration_requests
            if evidence:
                page.locator("#render-layout").screenshot(path=evidence / f"{device}-batch-empty.png")
            press(page.get_by_role("button", name=current["title"], exact=True))
            press(page.locator("#tab-story"))
            press(page.get_by_role("button", name="用原稿生成"))
            page.locator("#platform").select_option("vidu")
            page.locator("#model").select_option("happywan")
            board_check = page.locator("#reference-list").get_by_role("checkbox", name="画板 1.png")
            expect(board_check).to_be_checked()
            expect(page.locator("#generation-size-note")).to_have_text("")
            expect(page.locator("#size")).to_have_value("480p")
            expect(page.locator("#generation-preview")).to_contain_text("自动匹配 9 秒")
            board_check.uncheck()
            page.locator("#platform").select_option("jimeng")
            expect(page.locator("#generation-size-note")).to_contain_text("720p、1080p")
            expect(page.locator("#size")).to_have_value("720p")
            page.locator("#platform").select_option("vidu")
            expect(board_check).not_to_be_checked()
            page.locator("#model").select_option("happywan")
            board_check.check()
            expect(board_check).to_be_checked()
            page.locator("#generation-batch-files").set_input_files([
                {"name":"第一条.txt","mimeType":"text/plain","buffer":first.encode()},
                {"name":"第二条.md","mimeType":"text/markdown","buffer":second.encode()},
                {"name":"损坏.docx","mimeType":"application/octet-stream","buffer":b"bad"},
            ])
            expect(page.locator("#generation-batch-import-errors")).to_contain_text("损坏.docx")
            expect(page.get_by_role("textbox", name="文案 1", exact=True)).to_have_value(first)
            expect(page.get_by_role("textbox", name="文案 2", exact=True)).to_have_value(second)
            press(page.get_by_text("粘贴多条文案", exact=True))
            page.locator("#generation-batch-paste").fill(third + "\n===下一条===\n" + first)
            press(page.get_by_role("button", name="加入本批次"))
            expect(page.locator("#generation-batch-summary")).to_contain_text("3 条")
            press(page.get_by_role("button", name="移除文案 3"))
            expect(page.locator("#generation-batch-rows")).to_contain_text("自动匹配 15 秒")
            entry_mode = page.get_by_role("combobox", name="文案 2 时长方式")
            per_entry = page.get_by_role("spinbutton", name="文案 2 时长（秒）")
            entry_mode.select_option("manual")
            per_entry.fill("22")
            expect(page.locator("#generation-batch-rows")).to_contain_text("本条指定 22 秒")
            page.locator("#model").select_option("3.4")
            expect(page.locator("#generation-batch-rows")).to_contain_text("不受当前模型支持")
            page.locator("#model").select_option("happywan")
            expect(per_entry).to_have_value("22")
            page.locator("#platform").select_option("jimeng")
            expect(page.locator("#generation-duration-support")).to_have_text("所选模型支持 4–30 秒")
            first_mode = page.get_by_role("combobox", name="文案 1 时长方式")
            first_duration = page.get_by_role("spinbutton", name="文案 1 时长（秒）")
            first_mode.select_option("manual")
            expect(first_duration).to_have_attribute("min", "1")
            expect(first_duration).to_have_attribute("max", "60")
            expect(first_duration).to_have_attribute("step", "1")
            first_duration.fill("1")
            expect(page.get_by_role("button", name="文案 1 减少 1 秒")).to_be_disabled()
            press(page.get_by_role("button", name="文案 1 增加 1 秒"))
            expect(first_duration).to_have_value("2")
            first_duration.fill("60")
            expect(page.get_by_role("button", name="文案 1 增加 1 秒")).to_be_disabled()
            expect(page.locator("#generation-batch-rows")).to_contain_text("本条指定的 60 秒不受当前模型支持")
            expect(page.locator("#generation-quote")).to_be_disabled()
            if evidence:
                page.locator("#generation-batch-rows article").first.screenshot(path=evidence / f"{device}-duration-limit.png")
            first_duration.fill("9")
            expect(page.locator("#generation-batch-rows")).to_contain_text("本条指定 9 秒")
            expect(per_entry).to_have_value("22")
            press(page.locator("#generation-quote"))
            jimeng_confirmation = page.locator("#confirm-dialog")
            expect(jimeng_confirmation.locator("#plan-summary")).to_contain_text("即梦")
            expect(jimeng_confirmation.locator("#plan-batch")).to_contain_text("9 秒")
            expect(jimeng_confirmation.locator("#plan-batch")).to_contain_text("22 秒")
            if evidence:
                jimeng_confirmation.screenshot(path=evidence / f"{device}-jimeng-duration-quote.png")
            press(jimeng_confirmation.get_by_role("button", name="关闭", exact=True))
            page.locator("#platform").select_option("vidu")
            page.locator("#model").select_option("happywan")
            expect(first_duration).to_have_value("9")
            expect(per_entry).to_have_value("22")
            first_mode.select_option("auto")
            expect(first_duration).not_to_be_visible()
            page.locator("#duration-mode").select_option("manual")
            page.locator("#duration").select_option("20")
            expect(per_entry).not_to_be_visible()
            expect(page.locator("#generation-batch-rows")).to_contain_text("手动设置 20 秒")
            page.locator("#duration-mode").select_option("auto")
            expect(page.locator("#generation-batch-rows")).to_contain_text("本条指定 22 秒")
            press(page.get_by_role("button", name="保存制作清单"))
            expect(page.locator("#production-state")).to_have_text("已保存")
            page.reload()
            expect(per_entry).to_have_value("22")
            if evidence:
                page.locator("#generation").screenshot(path=evidence / f"{device}-batch-editor.png")
            length = 10 if mobile else 7
            additions = [unspecified, *(f"总时长：{index + 8} 秒\n浏览器隔离文案 {index}" for index in range(3, length))]
            press(page.get_by_text("粘贴多条文案", exact=True))
            page.locator("#generation-batch-paste").fill("\n===下一条===\n".join(additions))
            press(page.get_by_role("button", name="加入本批次"))
            page.locator("#count").select_option("2")
            expect(page.locator("#generation-batch-summary")).to_contain_text(f"共 {length * 2} 份")
            page.locator("#batch-failure").check()
            press(page.get_by_role("button", name="查看报价与确认单"))
            confirm = page.locator("#confirm-dialog")
            expect(confirm).to_contain_text(f"{length} 条文案")
            expect(confirm).to_contain_text("9 秒")
            expect(confirm).to_contain_text("22 秒")
            expect(confirm.locator("#plan-summary")).to_contain_text("未识别到可靠时长，将使用统一兜底 20 秒")
            expect(confirm).to_contain_text(current["title"])
            if evidence:
                confirm.screenshot(path=evidence / f"{device}-batch-quote.png")
            confirm.get_by_role("checkbox").check()
            press(confirm.get_by_role("button", name="确认提交", exact=True))
            card = page.locator("#jobs .job").first
            press(card.get_by_role("button", name="回查原任务"))
            retry = card.get_by_role("button", name="仅重试本份")
            expect(retry).to_have_count(1)
            expect(card).to_contain_text("未向平台提交")
            if evidence:
                card.screenshot(path=evidence / f"{device}-batch-retry.png")
            page.once("dialog", lambda prompt: prompt.accept())
            press(retry)
            expect(retry).to_have_count(0)
            expect(card).to_contain_text(current["title"])
            expect(card).to_contain_text("第二条.md")
            context.close()
        browser.close()
    assert calls == before
    print("PASS duration steps, 1–60 input, exact Jimeng 9s quote and submit parameters, per-row persistence, batches, desktop/mobile")


def accept_collections(origin, store, evidence, calls):
    from PIL import Image
    from playwright.sync_api import expect, sync_playwright

    before = list(calls)
    user = {"tenant":"feishu-lan", "subject":"collections-author"}
    token = auth.issue_session(store.db, *store.principal(user), "集合隔离作者", verified=False)
    outsider = auth.issue_session(store.db, "feishu-lan", "collections-peer", "集合隔离同事", verified=False)
    board = fixture_asset(store, user["subject"], "画板 1.png", "image")
    project = store.create(user, {"title":"文案独立流程验收"})
    settings = {"duration":30, "segment_durations":[30], "ratio":"9:16", "camera":"隔离单机位",
                "sound_mode":"paired", "confirmed":""}
    script = {"format":happywan.FORMAT, "settings":settings, "manifest":[],
              "input":{"mode":"topic", "topic":"隔离选题", "use_source":False},
              "parts":happywan.validate([duplex()], settings, [])}
    saved_part = store.render_happywan(project["id"], script)[0]
    history_account = {"id":"history-vidu", "platform":"vidu", "mode":"live", "binding":uid(),
                       "label":"隔离真实账号", "authorization":"connected"}
    with store.db() as conn:
        conn.execute("UPDATE assets SET product_id=? WHERE id=?", ("neurobuddie-n1", board))
        reference = dict(conn.execute("SELECT id, name, kind, blob FROM assets WHERE id=?", (board,)).fetchone())
        conn.execute("INSERT INTO revisions VALUES (?, 2, ?, '隔离提示词', 1, ?)",
                     (project["id"], pack(script), project["source_hash"]))
        conn.execute("UPDATE projects SET head=2 WHERE id=?", (project["id"],))
        snapshot = {"platform":"vidu", "account":history_account["id"], "binding":history_account["binding"],
                    "model":"happywan", "ratio":"9:16", "size":"480p", "duration":29, "count":1, "mode":"live",
                    "input_mode":"source", "schedule_mode":"normal", "revision":1, "refs":[reference],
                    "source_hash":auth.digest("私有历史正文隔离标记"), "account_label":"隔离历史账号", "budget":0,
                    "shots":[{"id":uid(), "raw":True, "prompt":"私有历史正文隔离标记"}]}
        accepted_at = int(time.time()) - 3600
        for data, remote, created in ((snapshot, ["fixture-accepted"], accepted_at),
                                      (snapshot | {"ratio":"1:1"}, [], accepted_at + 1),
                                      (snapshot | {"mode":"mock", "size":"1080p"}, ["fixture-mock"], accepted_at + 2)):
            conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (uid(), *store.principal(user), project["id"], pack(data), uid(),
                          pack([{"id":uid(), "shot":data["shots"][0]["id"], "sample":1, "remote":remote,
                                 "state":"failed"}]), created))
    for path in store.asset_paths(reference["blob"], reference["name"]):
        Image.new("RGB", (120, 80), "#738c8b").save(path)

    def api(path, data=None, current=token, status=200):
        response = requests.request("GET" if data is None else "POST", origin + auth.API + path, json=data,
                                    cookies={auth.LAN_SESSION:current},
                                    headers={"Origin":origin, "X-Workbench-Context":auth.digest(current)})
        assert response.status_code == status, (path, response.status_code, response.text)
        return response.json()

    real_accounts = store.accounts

    def accounts(principal, config):
        mapped = real_accounts(principal, config)
        if principal["subject"] == user["subject"]:
            mapped[history_account["id"]] = history_account
        return mapped

    # Reuse only actually accepted settings, never previous manuscript text, billing data or chosen clip duration.
    with patch.object(store, "accounts", side_effect=accounts):
        bootstrap = api("/bootstrap")
        defaults = bootstrap["generation_defaults"]
        assert defaults["video"] == {"platform":"vidu", "model":"happywan", "size":"480p", "ratio":"9:16", "count":1,
                                     "account":history_account["id"], "refs":[board], "schedule_mode":"normal", "duration_mode":"auto"}
        assert defaults["created"] == accepted_at and defaults["script"] is None
        assert "私有历史正文隔离标记" not in pack(defaults) and history_account["binding"] not in pack(defaults)
        assert api("/bootstrap", current=outsider)["generation_defaults"] is None
        editing = {"title":"集合 API 验收", "entries":[{"text":"总时长：6 秒\n选中的原文", "checked":True},
                                                     {"text":"未选择的原文", "checked":False}],
                   "settings":defaults["video"] | {"account":"mock-vidu", "duration":15}}
        collection = api("/collections", editing)
        key = collection["id"]
        api("/collections/" + key, current=outsider, status=404)
        api("/collections", editing | {"id":key, "revision":1}, current=outsider, status=404)
        api("/plans", {"collection":key, "collection_revision":1}, current=outsider, status=404)
        assert key not in {entry["id"] for entry in api("/projects")}
        quote = api("/plans", {"collection":key, "collection_revision":1, "entries":["tampered body"]})
        assert len(quote["spec"]["shots"]) == 1 and quote["spec"]["shots"][0]["prompt"] == editing["entries"][0]["text"]
        assert quote["spec"]["shots"][0]["duration"] == 6 and quote["quantity"] == 1
        submitted = api("/jobs", {"plan":quote["id"], "budget":0, "confirm":True})
        assert len(submitted["items"]) == 1 and submitted["spec"]["shots"][0]["prompt"] == editing["entries"][0]["text"]
        assert api("/jobs", {"plan":quote["id"], "budget":0, "confirm":True})["id"] == submitted["id"]
        stale_quote = api("/plans", {"collection":key, "collection_revision":1})
        api("/collections", editing | {"id":key, "revision":1, "title":"集合更新"})
        api("/collections", editing | {"id":key, "revision":1}, status=409)
        api("/jobs", {"plan":stale_quote["id"], "budget":0, "confirm":True}, status=409)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            peer = browser.new_context()
            peer.add_cookies([{"name":auth.LAN_SESSION, "value":outsider, "domain":urlsplit(origin).hostname,
                               "path":auth.API, "httpOnly":True, "sameSite":"Strict"}])
            peer.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            empty_page = peer.new_page()
            empty_page.goto(origin + auth.PAGE)
            empty_page.get_by_role("link", name="生成文案").click()
            expect(empty_page.locator("#story-empty")).to_be_visible()
            empty_page.get_by_role("link", name="平台与账号").click()
            expect(empty_page.locator("#platform-view")).to_be_visible()
            empty_page.get_by_role("link", name="素材库").click()
            expect(empty_page.locator("#assets")).to_be_visible()
            assert api("/originals", current=outsider) == []
            peer.close()
            for mobile in (False, True):
                device = "mobile" if mobile else "desktop"
                target = store.create(user, {"title":"视频项目 " + device})
                api("/projects/" + target["id"] + "/production", current=outsider, status=404)
                context = browser.new_context(viewport={"width":390 if mobile else 1440, "height":900},
                                              is_mobile=mobile, has_touch=mobile)
                context.add_cookies([{"name":auth.LAN_SESSION, "value":token, "domain":urlsplit(origin).hostname,
                                      "path":auth.API, "httpOnly":True, "sameSite":"Strict"}])
                context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
                page = context.new_page()
                press = lambda locator: locator.tap() if mobile else locator.click()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(origin + auth.PAGE)
                nav = page.locator(".sidebar #workbench-navigation")
                expect(nav.get_by_role("link")).to_have_count(3)
                assert page.locator("#work-tabs, #collection-select, #generation-input").count() == 0
                if mobile:
                    press(page.locator("#project-toggle"))
                press(nav.get_by_role("link", name="生成文案"))
                page.locator("#story-project").select_option(project["id"])
                expect(page.locator("#happywan-results pre")).to_have_text(saved_part["text"])
                raw = "总时长：8.4 秒\n原稿第一行 " + device + "\n原稿第二行"
                press(page.get_by_role("button", name="查看或编辑原稿"))
                source = page.locator("#source-dialog")
                source.locator("#source-text").fill(raw)
                press(source.get_by_role("button", name="保存原稿"))
                expect(source).to_be_hidden()
                page.locator("#happywan-topic").fill("尚未保存的选题")
                destination = page.get_by_role("button", name=target["title"], exact=True)
                page.once("dialog", lambda confirmation: confirmation.dismiss())
                press(destination)
                expect(page.locator("#story-view")).to_be_visible()
                expect(page.locator("#happywan-topic")).to_have_value("尚未保存的选题")
                page.once("dialog", lambda confirmation: confirmation.accept())
                press(destination)
                expect(page.locator("#production-context")).to_contain_text(target["title"])
                expect(destination).to_have_attribute("aria-current", "true")
                expect(page.locator("#video-default-source")).to_contain_text("实际接单")
                expect(page.locator("#platform")).to_have_value("vidu")
                expect(page.locator("#account")).to_have_value(history_account["id"])
                expect(page.locator("#model")).to_have_value("happywan")
                expect(page.locator("#size")).to_have_value("480p")
                expect(page.locator("#duration-mode")).to_have_value("auto")
                expect(page.locator("#duration")).not_to_have_value("29")
                expect(page.locator(f"#reference-list input[value='{board}']")).to_be_checked()
                importer = page.locator("#production-import-dialog")
                press(page.get_by_role("button", name="导入原稿", exact=True))
                record = importer.locator("article").filter(has_text=project["title"])
                press(record.get_by_text("预览原稿"))
                expect(record.locator("pre")).to_have_text(raw)
                expect(record.locator("pre")).not_to_contain_text("【连续时间轴】")
                if evidence:
                    importer.screenshot(path=evidence / f"{device}-project-original-import.png")
                press(record.get_by_role("checkbox"))
                press(importer.get_by_role("button", name="导入勾选原稿"))
                first = page.get_by_role("textbox", name="文案 1", exact=True)
                expect(first).to_have_value(raw)
                edited = raw + "\n制作清单单独编辑"
                first.fill(edited)
                press(page.get_by_role("button", name="导入原稿", exact=True))
                press(record.get_by_role("checkbox"))
                press(importer.get_by_role("button", name="导入勾选原稿"))
                expect(page.locator("#generation-batch-summary")).to_contain_text("已勾选 1 条")
                expect(page.locator("#generation-batch-import-status")).to_contain_text("跳过 1 条重复")
                page.locator("#account").select_option("mock-vidu")
                press(page.get_by_role("button", name="保存制作清单"))
                expect(page.locator("#production-state")).to_have_text("已保存")
                press(nav.get_by_role("link", name="素材库"))
                press(destination)
                expect(page.locator("#production-context")).to_contain_text(target["title"])
                if evidence:
                    page.screenshot(path=evidence / f"{device}-sidebar-production.png")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                press(nav.get_by_role("link", name="平台与账号"))
                expect(nav.get_by_role("link", name="平台与账号")).to_have_attribute("aria-current", "page")
                page.go_back()
                expect(page.locator("#render-view")).to_be_visible()
                page.reload()
                expect(first).to_have_value(edited)
                expect(page.locator("#video-default-source")).to_contain_text("项目保存")
                press(page.get_by_role("button", name="查看报价与确认单"))
                dialog = page.locator("#confirm-dialog")
                expect(dialog).to_contain_text("1 条文案")
                expect(dialog).to_contain_text("9 秒")
                assert dialog.locator("#plan-prompts").text_content() == edited
                if evidence:
                    dialog.screenshot(path=evidence / f"{device}-project-confirmation.png")
                press(dialog.get_by_role("button", name="关闭"))
                press(nav.get_by_role("link", name="生成文案"))
                page.locator("#story-project").select_option(project["id"])
                expect(page.locator("#happywan-results pre")).to_have_text(saved_part["text"])
                assert page.request.get(origin + auth.API + "/projects/" + project["id"] + "/original").json()["text"] == raw
                press(page.get_by_role("button", name="加入视频项目"))
                page.locator("#production-transfer-project").select_option(target["id"])
                press(page.get_by_role("button", name="加入项目", exact=True))
                expect(page.locator("#notice")).to_contain_text("已将提示词加入")
                assert api("/projects/" + target["id"] + "/production")["entries"][1]["kind"] == "prompt"
                page.goto(origin + auth.PAGE + "#collection=" + key)
                expect(page.locator("#production-context")).to_contain_text("旧集合")
                expect(page.locator("#jobs")).to_contain_text("选中的原文")
                page.goto(origin + auth.PAGE + "#libtv-accounts")
                expect(nav.get_by_role("link", name="平台与账号")).to_have_attribute("aria-current", "page")
                assert not errors, errors
                context.close()
            browser.close()
    assert calls == before
    print("PASS desktop/mobile sidebar, project production, exact script originals, duplicate imports, historical routes and defaults")


def accept_burned_subtitles(origin, store, evidence):
    from playwright.sync_api import expect, sync_playwright

    user = {"tenant":"feishu-lan", "subject":"burn-owner"}
    alice = auth.issue_session(store.db, *store.principal(user), "压制验收", verified=False)
    bob = auth.issue_session(store.db, "feishu-lan", "burn-peer", "压制隔离同事", verified=False)
    raw = "0.4–1.5秒 Ana（西语原声）「Texto original」\n1.5–2.1秒 米黄色机器（英语译音）「Machine translation」"
    project = store.create(user, {"title":"本地硬字幕验收", "source":raw})
    job, clip, shot = uid(), uid(), uid()
    folder = store.root.parent / platforms.SOCKET_FILE.parent / "workbench-results" / clip
    folder.mkdir(parents=True)
    source = folder / "result.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=0x17232e:size=360x640:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=620:sample_rate=48000", "-t", "4", "-c:v", "libx264",
                    "-c:a", "aac", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(source)], check=True)
    frozen = source.read_bytes()
    spec = {"project":project["id"], "title":project["title"], "platform":"vidu", "account_label":"隔离",
            "mode":"live", "model":"happywan", "input_mode":"source", "source_hash":auth.digest(raw), "revision":1,
            "duration":4, "size":"480p", "budget":0, "shots":[{"id":shot, "raw":True, "prompt":raw, "timing":"原稿全文"}],
            "refs":[]}
    with store.db() as conn:
        conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                     (job, *store.principal(user), project["id"], pack(spec), uid(),
                      pack([{"id":clip, "shot":shot, "sample":1, "state":"succeeded", "remote":[]}])))
    base = f"/jobs/{job}/"
    captions, status, media = (base + action + "/" + clip for action in ("subtitles", "subtitle-output", "media"))

    def api(path, body=None, code=200, token=alice):
        response = requests.request("GET" if body is None else "POST", origin + auth.API + path, json=body,
                                    cookies={auth.LAN_SESSION:token},
                                    headers={"Origin":origin, "X-Workbench-Context":auth.digest(token)})
        assert response.status_code == code, (path, response.status_code, response.text[:160])
        return response

    def frame(video, position):
        return subprocess.check_output(["ffmpeg", "-v", "error", "-ss", position, "-i", str(video),
                                        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])

    def brightness(image):
        return sum(min(image[index:index + 3]) > 150 for index in range(0, len(image), 3))

    def audio_packets(video):
        command = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets", "-show_data_hash", "sha256",
                   "-show_entries", "packet=data_hash", "-of", "json", str(video)]
        return [item["data_hash"] for item in json.loads(subprocess.check_output(command))["packets"]]

    api(status, code=404, token=bob)
    api(media + "?download=1", code=404, token=bob)
    api(base + "subtitle-align/" + clip, {}, code=404)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            context = browser.new_context(viewport={"width":390 if mobile else 1280, "height":880},
                                          is_mobile=mobile, has_touch=mobile)
            context.add_cookies([{"name":auth.LAN_SESSION, "value":alice, "domain":urlsplit(origin).hostname,
                                  "path":auth.API, "httpOnly":True, "sameSite":"Strict"}])
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            requested_downloads = []
            recognition = []
            page.on("request", lambda request: requested_downloads.append(request.url) if "download=1" in request.url else None)
            page.on("request", lambda request: recognition.append(request.url)
                    if any(term in request.url.lower() for term in ("subtitle-align", "transcribe", "whisper")) else None)
            page.goto(origin + auth.PAGE + "#project=" + project["id"])
            press = lambda locator: locator.tap() if mobile else locator.click()
            cover = page.locator(".result-cover")
            press(cover)
            modal = page.locator("#media-dialog")
            player = page.locator("#player")
            toggle = modal.get_by_role("button", name="字幕", exact=True)
            press(toggle)
            editor = modal.locator("#subtitle-editor")
            assert editor.locator("#subtitle-timing").get_attribute("open") is None
            expect(editor.locator("#subtitle-import")).to_have_count(0)
            if mobile:
                press(editor.get_by_role("button", name="从脚本提取"))
            first = editor.get_by_role("textbox", name="第 1 条字幕正文")
            expect(editor.locator("#subtitle-source")).to_contain_text("以提交脚本为底稿")
            first.fill("ORIGINAL CAPTION\nSECOND LINE")
            save = editor.get_by_role("button", name="保存字幕")
            with page.expect_response(lambda response: response.url.endswith(captions) and response.request.method == "POST") as saved:
                press(save)
            version = saved.value.json()["revision"]
            assert saved.value.json()["output"]["state"] in {"processing", "ready"}
            expect(player).to_have_attribute("src", auth.API + media + "?subtitled=" + str(version), timeout=15000)
            assert not requested_downloads
            hardened = store.root / ("qa-" + device + ".mp4")
            hardened.write_bytes(api(media + "?subtitled=" + str(version)).content)
            original_ink = frame(hardened, "0.8")
            assert brightness(original_ink) > 150
            pixels = [(index // 3 % 360, index // 3 // 360) for index in range(0, len(original_ink), 3)
                      if min(original_ink[index:index + 3]) > 150]
            left, right = min(x for x, _ in pixels), max(x for x, _ in pixels)
            top, bottom = min(y for _, y in pixels), max(y for _, y in pixels)
            assert abs((left + right) / 2 - 183.5) < 10 and abs((top + bottom) / 2 - 456.5) < 18
            assert brightness(frame(hardened, "2.8")) == 0
            assert audio_packets(hardened) == audio_packets(source) and audio_packets(source)
            video_info = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                                 "stream=width,height,duration", "-of", "json", str(hardened)])
            assert json.loads(video_info)["streams"][0] == {"width":360, "height":640, "duration":"4.000000"}
            player.evaluate("(video) => {video.pause(); video.currentTime = .8;}")
            page.wait_for_function("!document.getElementById('player').seeking")
            expect(page.locator("#subtitle-paint")).to_be_hidden()
            if evidence:
                modal.screenshot(path=evidence / f"{device}-subtitle-burned.png")
            press(modal.get_by_role("button", name="关闭"))
            press(cover)
            expect(player).to_have_attribute("src", auth.API + media + "?subtitled=" + str(version))
            modal.get_by_role("checkbox", name="显示字幕").uncheck()
            expect(player).to_have_attribute("src", auth.API + media)
            with page.expect_download() as received:
                press(modal.get_by_role("link", name="下载成片"))
            assert received.value.path().read_bytes() == hardened.read_bytes()
            press(toggle)
            expect(first).to_have_value("ORIGINAL CAPTION\nSECOND LINE")
            first.fill("EDITED")
            modal.get_by_role("checkbox", name="显示字幕").check()
            press(save)
            expect(player).to_have_attribute("src", auth.API + media + "?subtitled=" + str(version + 1), timeout=15000)
            api(media + "?subtitled=" + str(version), code=409)
            press(modal.get_by_role("button", name="关闭"))
            with page.expect_download() as received:
                press(page.locator("#jobs").get_by_role("link", name="下载", exact=True))
            updated = received.value.path()
            assert frame(updated, "0.8") != original_ink and audio_packets(updated) == audio_packets(source)
            press(cover)
            press(toggle)
            expect(first).to_have_value("EDITED")
            page.once("dialog", lambda confirmation: confirmation.accept())
            press(editor.get_by_role("button", name="清空字幕"))
            with page.expect_response(lambda response: response.url.endswith(captions) and response.request.method == "POST") as cleared:
                press(save)
            assert cleared.value.json()["output"]["state"] == "original"
            expect(editor.locator("#subtitle-state")).to_have_text("已保存")
            expect(player).to_have_attribute("src", auth.API + media)
            with page.expect_download() as received:
                press(modal.get_by_role("link", name="下载成片"))
            assert received.value.path().read_bytes() == frozen == source.read_bytes()
            assert not recognition, recognition
            context.close()
        browser.close()

    original_cues = subtitles.from_manuscript(raw)
    stored = api(captions).json()
    with patch.object(subtitles, "burn_video", side_effect=WorkbenchError("隔离压制失败", 422)):
        api(captions, {"revision":stored["revision"], "cues":original_cues, "style":subtitles.PORTRAIT_STYLE})
        store.subtitle_queue.join()
        assert api(status).json()["state"] == "failed"
        api(media + "?download=1", code=422)
    assert api(status, {"retry":True}).json()["state"] == "processing"
    store.subtitle_queue.join()
    assert api(status).json()["state"] == "ready"
    old_revision = api(captions).json()["revision"]
    queued, release = threading.Event(), threading.Event()
    burn = subtitles.burn_video

    def defer_old(source_path, temp, cues, style):
        if cues[0]["text"] == "QUEUED OLD":
            queued.set()
            assert release.wait(10)
        return burn(source_path, temp, cues, style)

    with patch.object(subtitles, "burn_video", side_effect=defer_old):
        try:
            first = [{"start":400, "end":1400, "text":"QUEUED OLD"}]
            second = [{"start":1400, "end":2100, "text":"LATEST OVERLAY"}]
            first_revision = api(captions, {"revision":old_revision, "cues":first}).json()["revision"]
            assert queued.wait(10)
            second_revision = api(captions, {"revision":first_revision, "cues":second}).json()["revision"]
            api(media + "?download=1", code=409)
        finally:
            release.set()
        store.subtitle_queue.join()
    assert api(status).json() == {"state":"ready", "revision":second_revision}
    api(media + "?subtitled=" + str(first_revision), code=409)
    latest = store.root / "qa-latest.mp4"
    latest.write_bytes(api(media + "?download=1").content)
    assert brightness(frame(latest, "0.8")) == 0 and brightness(frame(latest, "1.8")) > 100
    assert source.read_bytes() == frozen
    print("PASS hard subtitles on save, actual desktop/mobile MP4 downloads, frames, copied audio, revisions, clear and retry")


def accept_subtitle_wrapping(origin, store, evidence):
    from PIL import Image
    from playwright.sync_api import expect, sync_playwright

    user = {"tenant":"feishu-lan", "subject":"wrap-owner"}
    token = auth.issue_session(store.db, *store.principal(user), "换行测试", verified=False)
    raw = (
        "0–2 秒 镜头靠近。Ana（墨西哥西语原声）「Hola, muy buenas.」\n"
        "2–5 秒 她向里走。\n"
        "5–8 秒 Ana（墨西哥西语原声）「¿Puede ayudarme con el menú?」\n"
        "8–12 秒 米黄色机器（英语画外音）「Could you point to the combo in the center picture, please?」\n"
        "12–14 秒 Kai（美式英语原声）「Which one do you mean?」\n"
        "14–16.3 秒 米黄色机器（西语画外音）「¿Cuál de todos quiere?」\n"
        "16.3–17.8 秒 Ana（墨西哥西语原声）「El del centro.」\n"
        "17.8–19.4 秒 米黄色机器（英语画外音）「The center one.」\n"
        "19.4–23 秒 看向屏幕。\n"
        "23–29 秒 Kai（美式英语原声）「Thank you for waiting.」"
    )
    expected = [(0,2000,"西语","person"), (5000,8000,"西语","person"), (8000,12000,"英语","machine"),
                (12000,14000,"英语","person"), (14000,16300,"西语","machine"), (16300,17800,"西语","person"),
                (17800,19400,"英语","machine"), (23000,29000,"英语","person")]
    extracted = subtitles.from_manuscript(raw)
    assert [(cue["start"],cue["end"],cue["language"],cue["speaker"]) for cue in extracted] == expected
    project = store.create(user, {"title":"竖屏字幕换行验收", "source":raw})
    job, item, shot = uid(), uid(), uid()
    folder = store.root.parent / platforms.SOCKET_FILE.parent / "workbench-results" / item
    folder.mkdir(parents=True)
    source = folder / "result.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=0x17232e:size=480x854:rate=8",
                    "-t", "29", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)], check=True)
    spec = {"project":project["id"], "title":project["title"], "platform":"vidu", "account_label":"隔离",
            "mode":"live", "model":"happywan", "input_mode":"source", "source_hash":auth.digest(raw), "revision":1,
            "duration":29, "size":"480p", "budget":0, "refs":[],
            "shots":[{"id":shot, "raw":True, "prompt":raw, "timing":"原稿全文"}]}
    legacy_cues = [cue for cue in extracted if cue["speaker"] == "machine"]
    styling = subtitles.PORTRAIT_STYLE
    with store.db() as conn:
        conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                     (job, *store.principal(user), project["id"], pack(spec), uid(),
                      pack([{"id":item, "shot":shot, "sample":1, "state":"succeeded", "remote":[]}])))
        conn.execute("INSERT INTO job_subtitles VALUES (?, ?, 1, ?, ?)", (job,item,pack(legacy_cues),pack(styling)))
    folder.joinpath("old.ass").write_text(subtitles.ass_track(legacy_cues, styling, 480, 854), encoding="utf-8")
    prior = source.stat()
    old_stamp = auth.digest(pack(["hard-subtitles-v1",job,item,1,pack(legacy_cues),pack(styling),
                                  str(source),prior.st_dev,prior.st_ino,prior.st_size,prior.st_mtime_ns]))
    old_file = store.root / "results" / (old_stamp + ".subtitled.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(source), "-vf", "ass=old.ass", "-c:v", "libx264", str(old_file)],
                   cwd=folder, check=True)
    _, _, current, _, _ = store.subtitle_snapshot(user, job, item)
    assert current != old_stamp
    saved = store.job_subtitles(user, job, item)
    assert saved["revision"] == 1 and saved["cues"] == legacy_cues and saved["source"]["cues"] == extracted
    output, _ = store.subtitle_output(user, job, item)
    assert output["state"] == "processing"
    store.subtitle_queue.join()
    output, media = store.subtitle_output(user, job, item)
    assert output == {"state":"ready", "revision":1} and media[0] != old_file
    canonical = store.subtitle_layout(user, job, item)
    machine = [cue for cue in canonical["cues"] if 8000 <= cue["start"] < 12000]
    assert machine[0]["start"] == 8000 and machine[-1]["end"] == 12000
    assert all(len(cue["text"].splitlines()) <= 2 for cue in machine)
    assert all(cue["end"] - cue["start"] >= 900 and len(cue["text"].split()) >= 3 for cue in machine)
    assert " ".join(cue["text"].replace("\n", " ") for cue in machine) == legacy_cues[0]["text"]
    assert all(a["end"] == b["start"] for a,b in zip(machine,machine[1:]))
    assert r"\an5\pos(367,913)" in canonical["ass"] and r"\N" in canonical["ass"]

    def bounds(path, label, second):
        image = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", second, "-i", str(path), "-frames:v",
                                         "1", "-c:v", "png", "-threads", "1", "-f", "image2pipe", "pipe:1"])
        if evidence:
            (evidence / label).write_bytes(image)
        array = Image.open(io.BytesIO(image)).convert("RGB")
        pixels = [(index % 480, index // 480) for index,(r,g,b) in enumerate(array.getdata()) if r > 210 and g > 195 and 85 < b < 205]
        return min(x for x,_ in pixels), max(x for x,_ in pixels)

    before_left, before_right = bounds(old_file, "subtitle-480-before.png", "9")
    assert before_left <= 3 and before_right >= 464, (before_left,before_right)
    for index, cue in enumerate(machine, 1):
        left,right = bounds(media[0], f"subtitle-480-after-{index}.png", str((cue["start"] + cue["end"]) / 2000))
        assert left >= 78 and right <= 411, (left,right)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        for mobile in (False, True):
            device = "mobile" if mobile else "desktop"
            context = browser.new_context(viewport={"width":390 if mobile else 1360, "height":900}, is_mobile=mobile, has_touch=mobile)
            context.add_cookies([{"name":auth.LAN_SESSION, "value":token, "domain":urlsplit(origin).hostname,
                                  "path":auth.API, "httpOnly":True, "sameSite":"Strict"}])
            context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
            page = context.new_page()
            page.goto(origin + auth.PAGE + "#project=" + project["id"])
            press = lambda locator: locator.tap() if mobile else locator.click()
            press(page.locator(".result-cover"))
            player = page.locator("#player")
            expect(player).to_have_attribute("src", f"{auth.API}/jobs/{job}/media/{item}?subtitled=1")
            player.evaluate("video => {video.pause(); video.currentTime=9;}")
            page.wait_for_function("document.getElementById('player').readyState >= 2 && !document.getElementById('player').seeking")
            if evidence:
                page.locator("#media-dialog").screenshot(path=evidence / f"{device}-subtitle-wrap.png")
            press(page.get_by_role("button", name="字幕", exact=True))
            with page.expect_download() as exported:
                press(page.get_by_role("button", name="导出 ASS"))
            assert exported.value.path().read_text(encoding="utf-8") == canonical["ass"]
            with page.expect_download() as downloaded:
                press(page.get_by_role("link", name="下载成片"))
            assert downloaded.value.path().read_bytes() == media[0].read_bytes()
            page.once("dialog", lambda confirmation: confirmation.accept())
            press(page.get_by_role("button", name="从脚本提取"))
            expect(page.locator("#subtitle-cues li")).to_have_count(8)
            assert store.job_subtitles(user, job, item)["cues"] == legacy_cues
            context.close()
        browser.close()
    print("PASS all eight authored lines including dialect tags, old cache regeneration, glyph-safe 480x854 frames, and ASS/MP4 parity")


def main():
    validate_contract()
    accept_analysis_adapter()
    evidence = Path(os.environ["HAPPYWAN_TEST_EVIDENCE"]) if os.getenv("HAPPYWAN_TEST_EVIDENCE") else None
    if evidence:
        evidence.mkdir(parents=True, exist_ok=True)
    calls = []

    def mock_vision(path, _):
        assert path.read_bytes().startswith(b"synthetic placeholder")
        calls.append("vision")
        return {name: "证据结构占位" for name in happywan.EXTRACT_FIELDS}

    def mock_text(**kwargs):
        prompt = kwargs["prompt"]
        if prompt.startswith("只纠正给出的同一轮"):
            calls.append("repair")
            context = json.loads(prompt.split("\n", 1)[1])
            assert set(context) == {"conflict", "pair"} and len(context["pair"]) == 2
            assert "保留原稿" not in prompt and kwargs["max_tokens"] == 1024
            pair = context["pair"]
            if pair[0]["text"] == "timeout cue":
                raise requests.Timeout()
            fixes = [{"segment":item["segment"], "line":item["line"], "text":item["text"], "language":language}
                     for item, language in zip(pair, ("英语", "西语"))]
            if pair[0]["text"] == "out of scope":
                fixes[0]["line"] = 1
            return {"choices":[{"message":{"content":pack({"fixes":fixes})}}]}
        calls.append("text")
        assert "仅称 NeuroBuddie" in prompt and "米黄色机器" in prompt and "NeuroBuddie N1" not in prompt
        if "超时占位" in prompt:
            raise requests.Timeout()
        parts = [duplex()]
        if "缺失占位" in prompt:
            parts = []
        elif any(label in prompt for label in ("浏览器配对占位", "修订配对占位", "越界纠错占位", "纠错断开占位")):
            parts = [language_conflict()]
            if "越界纠错占位" in prompt:
                parts[0]["timeline"][2]["voice"]["text"] = "out of scope"
            if "纠错断开占位" in prompt:
                parts[0]["timeline"][2]["voice"]["text"] = "timeout cue"
        elif "无法定位占位" in prompt:
            parts[0]["timeline"][0]["voice"]["text"] = ""
        elif "只改占位描述" in prompt:
            revised = part(ending="接点占位", cut="transition")
            revised["goal"] = "已经修订的占位。"
            parts = [revised]
        elif '"duration": 60' in prompt:
            assert "证据结构占位" in prompt
            id_ = json.loads(prompt.split("\n以下 JSON 是本次输入", 1)[1].split("\n", 1)[1])["material"][0]["id"]
            first = part(ending="接点占位", cut="transition")
            first["refs"] = [{"id": id_, "use": "素材用途占位。"}]
            parts = [first, part(opening="接点占位")]
        return {"choices": [{"message": {"content": pack({"parts": parts})}}]}

    with TemporaryDirectory() as root:
        store = Workbench(Path(root))
        with patch.object(store, "config", return_value={"test_simulation":True}):
            accept_vidu_studio(store)
        alice = auth.issue_session(store.db, "feishu-lan", "alice", "测试操作员", verified=False)
        bob = auth.issue_session(store.db, "feishu-lan", "bob", "测试同事", verified=False)
        video = fixture_asset(store, "alice", "视频资料占位.mp4", "video")
        blocked = fixture_asset(store, "bob", "仅预览占位.mp4", "video", "preview")
        with serve(store) as server:
            host = f"127.0.0.1:{server.server_port}"
            origin = "http://" + host
            send = requests.sessions.Session.send

            def local_only(client, request, **kwargs):
                assert request.url.startswith(origin + "/"), "non-fixture network call blocked"
                return send(client, request, **kwargs)

            with patch.dict(os.environ, {"WEB_PORT": "4003", "DEEPSEEK_API_KEY": "synthetic", "VISION_API_KEY": "synthetic"}), \
                    patch.object(auth, "LAN_HOSTS", {host}), \
                    patch.object(store, "config", return_value={"text_live": True, "test_simulation":True}), \
                    patch.object(happywan, "video_facts", side_effect=mock_vision), \
                    patch("deepseek_postprocess.call_deepseek", side_effect=mock_text), \
                    patch.object(requests.sessions.Session, "send", local_only):
                runner = threading.Thread(target=server.serve_forever, daemon=True)
                runner.start()
                try:
                    accept_api(origin, store, alice, bob, video, blocked, calls)
                    accept_ai_and_projects(origin, store, alice, bob, video, calls)
                    accept_dialog_icons(origin, store, evidence)
                    def duration_probe(command, **kwargs):
                        allowed = (command[0] == "ffprobe" and ("format=duration" in command or "-show_streams" in command)
                                   or command[0] == "ffmpeg" and "ass=track.ass" in command and "copy" in command
                                   or command[0] == "fc-match")
                        assert allowed, "only video metadata and subtitle burn-in are allowed"
                        return subprocess.run(command, **kwargs)

                    process_guard = SimpleNamespace(**(vars(subprocess) | {"run":duration_probe}))
                    with patch.object(subtitles, "subprocess", process_guard):
                        accept_manual_and_results(origin, store, alice, bob, evidence, calls)
                        accept_source_files_and_direct(origin, store, alice, bob, evidence, calls)
                        accept_generation_batches(origin, store, alice, bob, evidence, calls)
                    accept_collections(origin, store, evidence, calls)
                    accept_burned_subtitles(origin, store, evidence)
                    accept_subtitle_wrapping(origin, store, evidence)
                    accept_browser(origin, video, evidence)
                    accept_project_icons(origin, evidence)
                finally:
                    server.shutdown()
                    runner.join()


if __name__ == "__main__":
    main()
