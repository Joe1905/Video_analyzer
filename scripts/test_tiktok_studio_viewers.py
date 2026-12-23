#!/usr/bin/env python3
"""Exercise per-video Viewers collection, SQLite, the dashboard and its detail UI."""
import json
from copy import deepcopy
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import proxy_pool
import tiktok_studio_collect as collect
import web_app
from test_proxy_pool_lifecycle import isolated_proxy_db
from video_performance_context import load_performance_context


VIDEO_ID = "7000000000000000001"
MISSING_ID = "7000000000000000002"
LEGACY_ID = "7000000000000000003"
REDIRECT_ID = "7000000000000000004"
ANALYTICS = "https://www.tiktok.com/tiktokstudio/analytics/"
OVERVIEW = """<!doctype html><meta charset="utf-8">
<div>Video views</div><div>278</div><div>Watched full video</div><div>20%</div>
<div>Posted on Aug 12</div><div>278</div><div>13</div><div>2</div><div>4</div><div>5</div>
<div>Traffic source</div><div>For You</div><div>95%</div>
<div>Search queries</div><div>fixture search</div><div>5%</div>"""
AGE = """<div><div><span>Age</span></div>
<div><span>18–24</span><span>40%</span></div>
<div><span>25–34</span><span>33%</span></div>
<div><span>35–44</span><span>18.00%</span></div>
<div><span>45–54</span><span>5%</span></div>
<div><span>55+</span><span></span></div></div>"""
GENDER = """<div><div><span>Gender</span></div>
<div><span>Male</span><span>56%</span></div>
<div><span>Female</span><span>44%</span></div>
<div><span>Other</span><span>0%</span></div>
<div><span>Unspecified</span><span>&lt; 1%</span></div></div>"""


def serve_studio(route, missing_gender):
    url = route.request.url
    if not url.endswith("/viewers"):
        route.fulfill(content_type="text/html; charset=utf-8", body=OVERVIEW)
        return
    if url == f"{ANALYTICS}{REDIRECT_ID}/viewers":
        route.fulfill(content_type="text/html; charset=utf-8", body=(
            f"<script>history.replaceState(null, '', '{ANALYTICS}{VIDEO_ID}/viewers')</script>{GENDER}"
        ))
        return
    delayed_gender = "" if missing_gender else (
        "<div id='gender-placeholder'><div>Gender</div><div>Other —</div></div>"
        f"<template id='gender'>{GENDER}</template>"
        "<script>setTimeout(() => document.querySelector('#gender-placeholder').replaceWith("
        "document.querySelector('#gender').content), 180)</script>"
    )
    route.fulfill(content_type="text/html; charset=utf-8", body=f"""<!doctype html><meta charset="utf-8">
    <nav><button>Overview</button><button>Viewers</button></nav>
    <main><div><div><div>Viewer types</div><div><span>Followers</span><span>1%</span></div></div>
    {AGE}</div><div>{delayed_gender}
    <div><div>Locations</div><div><span>United States</span><span>97.6%</span></div></div></div></main>""")


def collect_video(page, job, video_id):
    return collect._collect_video(page, job, {
        "id": video_id, "url": f"{ANALYTICS}{video_id}", "title_hint": "Fixture video",
    }, proxy_pool.DATA_DIR)


def test_viewer_demographics():
    with (
        isolated_proxy_db(),
        patch.object(collect, "VIEWER_CARDS_TIMEOUT_SECONDS", 1.2),
        patch.object(collect, "_sync_result_to_feishu") as feishu_write,
        patch.object(web_app.feishu_capability_client, "list_bitable_targets", return_value={"targets": []}),
        sync_playwright() as playwright,
        ThreadingHTTPServer(("127.0.0.1", 0), web_app.Handler) as server,
    ):
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            profile = conn.execute(
                "INSERT INTO proxy_profiles(name,created_at,updated_at) VALUES (?,?,?)",
                ("fixture", now, now),
            ).lastrowid
            account = conn.execute(
                "INSERT INTO tiktok_accounts(username,proxy_profile_id,proxy_bound,created_at,updated_at) VALUES (?,?,1,?,?)",
                ("fixture", profile, now, now),
            ).lastrowid
        job = collect.create_job({"account_id": account, "target_video_id": VIDEO_ID, "write_to_feishu": False})["job"]
        job.update(username="fixture", observed_ip="")

        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        studio = browser.new_page()
        def route_studio(route):
            url = route.request.url
            if url.startswith(ANALYTICS):
                serve_studio(route, url.startswith(f"{ANALYTICS}{MISSING_ID}"))
            else:
                route.abort()

        studio.route("**/*", route_studio)
        complete = collect_video(studio, job, VIDEO_ID)
        demographics = complete["viewer_demographics"]
        assert demographics["age"]["distribution"] == {
            "18–24": "40%", "25–34": "33%", "35–44": "18.00%", "45–54": "5%", "55+": None,
        }, demographics
        assert demographics["gender"]["distribution"] == {
            "Male": "56%", "Female": "44%", "Other": "0%", "Unspecified": "< 1%",
        }, demographics
        assert complete["overview"]["play_count"] == "278"
        assert complete["traffic_sources"] == {"For You": "95%"}
        assert complete["search_queries"] == {"fixture search": "5%"}
        assert complete["video"]["url"] == f"{ANALYTICS}{VIDEO_ID}"

        missing = collect_video(studio, job, MISSING_ID)
        assert missing["viewer_demographics"]["age"] == demographics["age"]
        assert missing["viewer_demographics"]["gender"]["status"] == "unavailable"
        assert missing["overview"] == complete["overview"]
        redirected = collect_video(studio, job, REDIRECT_ID)
        assert redirected["video"]["id"] == REDIRECT_ID
        assert all(card["reason"] == "unexpected_page" for card in redirected["viewer_demographics"].values())
        studio.set_content("<div><span>Age</span><p>Not enough data to display viewer age</p></div>")
        assert collect._viewer_cards(studio)["age"] == {"status": "no_data", "distribution": {}}
        studio.close()

        legacy = deepcopy(complete)
        legacy.pop("viewer_demographics")
        legacy["video"].update(id=LEGACY_ID, url=f"{ANALYTICS}{LEGACY_ID}")
        for payload in (complete, missing, legacy, complete):
            collect._save_result(job, payload)
        feishu_write.assert_not_called()
        assert collect._completed_video_ids(job["id"]) == {VIDEO_ID, MISSING_ID, LEGACY_ID}
        with patch.dict("os.environ", {"REVIEW_COLLECTION_DB": str(proxy_pool.DB_PATH)}):
            assert load_performance_context(proxy_pool.DATA_DIR, VIDEO_ID)["viewer_demographics"] == demographics

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_port}"
            ui = browser.new_page()
            ui.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base_url + "/") else route.abort())
            endpoint = f"/api/proxy/collect/dashboard?account_id={account}&platform=tiktok"
            response = ui.request.get(base_url + endpoint)
            assert response.ok
            rows = response.json()["results"]
            assert len(rows) == 3
            by_video = {row["video_id"]: row for row in rows}
            assert by_video[VIDEO_ID]["payload"]["viewer_demographics"] == demographics
            assert "viewer_demographics" not in by_video[LEGACY_ID]["payload"]
            assert by_video[MISSING_ID]["feishu_sync_status"] == "not_synced"
            ui.goto(base_url + "/proxy")
            ui.wait_for_function("id => state.accounts.some(account => account.id === id)", arg=account)
            ui.evaluate("id => openStatsModal(id)", account)
            detail = ui.locator("#collectDetail")

            def show(video_id):
                result_id = by_video[video_id]["id"]
                ui.locator(f"#collectResults button[onclick='showCollectResult({result_id})']").click()

            show(VIDEO_ID)
            expect(detail).to_be_visible()
            assert detail.text_content().startswith(
                "观众年龄占比\n18–24  40%\n25–34  33%\n35–44  18.00%\n45–54  5%\n55+  空值\n\n"
                "观众性别占比\nMale  56%\nFemale  44%\nOther  0%\nUnspecified  < 1%\n\n"
            )
            show(MISSING_ID)
            assert "观众性别占比\n未采集到" in detail.text_content()
            show(LEGACY_ID)
            assert detail.text_content().startswith("{")
            assert "观众年龄占比" not in detail.text_content()
        finally:
            browser.close()
            server.shutdown()
            thread.join()


def test_viewer_demographics_feishu_sync():
    target = {"appToken": "fixture-app", "tableId": "fixture-table", "fields": [
        {"name": "24小时播放量", "type": 1},
    ]}
    current_target = {**target, "fields": [*target["fields"],
        {"name": "年龄占比", "type": 1}, {"name": "性别占比", "type": 1},
    ]}
    payload = {
        "video": {"id": VIDEO_ID}, "overview": {"play_count": "278"},
        "viewer_demographics": {
            "age": {"status": "available", "distribution": {
                "18-24": "45%", "25-34": "29%", "35-44": "17%", "45-54": "8%", "55+": "1%",
            }},
            "gender": {"status": "available", "distribution": {
                "Male": "52%", "Female": "48%", "Other": "0%", "Unspecified": "<1%", "Unknown": None,
            }},
        },
        "collected_at": proxy_pool.now_iso(),
    }
    expected = {"24小时播放量": "278",
                "年龄占比": "18-24 45%\n25-34 29%\n35-44 17%\n45-54 8%\n55+ 1%",
                "性别占比": "Male 52%\nFemale 48%\nOther 0%\nUnspecified <1%"}
    assert collect._feishu_fields(target, payload) == {"24小时播放量": "278"}
    assert collect._feishu_fields(current_target, {**payload, "viewer_demographics": None}) == {"24小时播放量": "278"}
    partial = deepcopy(payload)
    partial["viewer_demographics"]["age"] = {"status": "no_data", "distribution": {}}
    assert collect._feishu_fields(current_target, partial) == {"24小时播放量": "278", "性别占比": expected["性别占比"]}

    with (
        isolated_proxy_db(),
        patch.object(collect._feishu_client, "list_bitable_targets", return_value={"targets": [current_target]}) as targets,
        patch.object(collect._feishu_client, "create_bitable_record", return_value={"recordId": "fixture-record"}) as create,
        patch.object(collect._feishu_client, "update_bitable_record", return_value={"recordId": "fixture-record"}) as update,
    ):
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            profile = conn.execute(
                "INSERT INTO proxy_profiles(name,created_at,updated_at) VALUES (?,?,?)", ("fixture", now, now),
            ).lastrowid
            account = conn.execute(
                "INSERT INTO tiktok_accounts(username,proxy_profile_id,proxy_bound,created_at,updated_at) VALUES (?,?,1,?,?)",
                ("fixture", profile, now, now),
            ).lastrowid
        job = collect.create_job({
            "account_id": account, "target_video_id": VIDEO_ID, "feishu_target": target,
            "publish_date_start": "2026-12-20", "publish_date_end": "2026-12-20",
        })["job"]
        collect._save_result(job, payload)
        targets.assert_called_once()
        create.assert_called_once()
        assert create.call_args.args[0]["fields"] == expected

        # An existing job may still hold metadata saved before the columns were added.
        with proxy_pool.connect() as conn:
            conn.execute("UPDATE collect_jobs SET feishu_target_json = ?", (json.dumps(target),))
            conn.execute("UPDATE collect_results SET feishu_sync_status = 'failed'")
        targets.reset_mock()
        outcome = collect.retry_failed_feishu_sync({"job_id": job["id"]})
        assert outcome["synced"] == 1, outcome
        targets.assert_called_once()
        update.assert_called_once()
        assert update.call_args.args[0]["recordId"] == "fixture-record"
        assert update.call_args.args[0]["fields"] == expected


if __name__ == "__main__":
    test_viewer_demographics()
    test_viewer_demographics_feishu_sync()
    print("TikTok Studio Viewers fixture passed")
