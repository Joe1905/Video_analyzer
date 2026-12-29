#!/usr/bin/env python3
"""Offline Studio discovery, interruption, and ordered resume regression tests."""

import asyncio
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty
from socket import socket
from tempfile import TemporaryDirectory
from threading import Thread
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, main
from unittest.mock import Mock, patch

import proxy_pool
import tiktok_list_scan as scan
import tiktok_studio_collect as collect
from test_proxy_pool_lifecycle import isolated_proxy_db
from tiktok_detail_worker import DetailFailure, DetailWorker


def source(number, date="2026-12-10"):
    video_id = str((int(datetime(2026, 12, 10, tzinfo=timezone.utc).timestamp()) << 32) + number)
    return {
        "id": video_id, "published_date": date, "title_hint": f"Fixture\n{date}",
        "url": f"https://www.tiktok.com/tiktokstudio/analytics/{video_id}",
    }


def state(sources, position, *, bottom=False, loading=False, move=True):
    return {
        "rows": sources, "viewport": [row["id"] for row in sources], "on_list": True,
        "root": "fixture", "height": 999999 if not bottom else position + 500,
        "client": 500, "before": position, "after": position + int(move),
        "at_end": bottom, "loading": loading,
    }


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ListScanTests(IsolatedAsyncioTestCase):
    async def test_discovery_tracks_finished_and_failed_requests_in_real_browser(self):
        from playwright.async_api import async_playwright

        row = source(1)
        job = {"publish_date_start": "2026-12-01", "publish_date_end": "2026-12-20"}
        url = "https://www.tiktok.com/tiktokstudio/content"
        html = f'<a href="{row["url"]}">{row["published_date"]}</a>'
        ready = {name: asyncio.Event() for name in ("finish", "fail")}
        release = {name: asyncio.Event() for name in ready}
        checkpoints = []
        loading = []
        clock = Clock()
        scan_list = scan.scan

        with TemporaryDirectory() as directory, socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            debug_port = reservation.getsockname()[1]
            reservation.close()

            async with async_playwright() as playwright:
                context = await playwright.chromium.launch_persistent_context(
                    directory, headless=True,
                    args=["--no-sandbox", "--disable-background-networking", "--proxy-server=http://127.0.0.1:9",
                          f"--remote-debugging-port={debug_port}"],
                )
                page = context.pages[0]

                async def fixture(route):
                    if route.request.url == url:
                        await route.fulfill(body=html, content_type="text/html")
                        return
                    path = route.request.url.rsplit("/", 1)[-1]
                    if path in ready:
                        ready[path].set()
                        await release[path].wait()
                    if path == "finish":
                        await route.fulfill(body="fixture")
                    else:
                        await route.abort()

                async def scan_with_requests(probe, match, checkpoint, *, target, pause):
                    async def probe_with_requests(reset):
                        step = len(loading)
                        if step == 1:
                            await page.evaluate("""() => {
                                fetch('/fixture/finish').then(response => response.text());
                                fetch('/fixture/fail').catch(() => {});
                            }""")
                            await asyncio.gather(*(event.wait() for event in ready.values()))
                        elif step in (2, 3):
                            name, event = ("finish", "requestfinished") if step == 2 else ("fail", "requestfailed")
                            async with page.expect_event(event, predicate=lambda request: request.url.endswith(f"/{name}")):
                                release[name].set()
                            clock.advance(1)
                        elif step == 4:
                            clock.advance(scan.IDLE_SECONDS - 2)
                        result = await probe(reset)
                        loading.append(result["loading"])
                        return result

                    return await scan_list(probe_with_requests, match, checkpoint, target=target, pause=0, clock=clock)

                try:
                    await page.route("**/*", fixture)
                    await page.goto(url)
                    with patch.object(scan, "scan", scan_with_requests):
                        result = await asyncio.wait_for(collect._discover_video_links(
                            job, debug_port, lambda *args: checkpoints.append(args) and False,
                        ), timeout=15)
                finally:
                    for event in release.values():
                        event.set()
                    await context.close()

        self.assertEqual(loading, [False, True, True, False, False])
        self.assertEqual(checkpoints[0][:3], ([], 0, 0))
        self.assertEqual(result["stop_reason"], "list_end_reached")
        self.assertEqual([item["id"] for item in result["videos"]], [row["id"]])

    async def test_browser_probe_keeps_virtual_list_order_and_dedupes_alias_links(self):
        from playwright.async_api import async_playwright

        rows = [source(i) for i in range(3)]
        html = '<div style="height:150px;overflow:auto">' + "".join(
            f'<section style="height:120px"><a href="{row["url"]}">{row["published_date"]}</a>'
            f'<a href="/@fixture/video/{row["id"]}">same video</a></section>' for row in rows
        ) + '</div>'
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page()

            async def route_request(route):
                if route.request.url.endswith("/tiktokstudio/content"):
                    await route.fulfill(body=html, content_type="text/html")
                else:
                    await route.abort()

            await page.route("**/*", route_request)
            await page.goto("https://www.tiktok.com/tiktokstudio/content")
            await page.evaluate(scan.PROBE, {"step": 120, "reset": True})
            first = await page.evaluate(scan.PROBE, {"step": 120, "reset": False})
            second = await page.evaluate(scan.PROBE, {"step": 120, "reset": False})
            self.assertEqual([item["id"] for item in first["rows"]], [item["id"] for item in rows])
            self.assertNotEqual(first["viewport"], second["viewport"])
            self.assertTrue(second["at_end"])
            await browser.close()

    async def test_oversized_list_and_pinned_duplicates_reach_real_bottom(self):
        clock = Clock()
        result_rows = [source(i) for i in range(320)]
        pinned = source(999, "2026-11-25")
        after_range = source(1000, "2026-12-21")
        result_rows[0] = source(0, "2026-12-20")
        result_rows[-1] = source(319, "2026-12-01")
        scans = 0

        async def probe(reset):
            nonlocal scans
            if reset:
                return state([], 0)
            clock.advance(1 if scans < len(result_rows) else 5)
            scans += 1
            if scans <= len(result_rows):
                return state([pinned, after_range, result_rows[scans - 1]], scans)
            return state([pinned, result_rows[-1]], 320, bottom=True, move=False)

        result = await scan.scan(
            probe, lambda row: collect._match_studio_source(row, "2026-12-01", "2026-12-20"),
            lambda *_: False, pause=0, clock=clock,
        )
        self.assertGreater(result["rounds"], 240)
        self.assertGreater(clock.now - 1000, 2 * scan.IDLE_SECONDS)
        self.assertEqual(result["stop_reason"], "list_end_reached")
        self.assertEqual([row["id"] for row in result["videos"]], [row["id"] for row in result_rows])

    async def test_slow_load_progress_at_119_and_repeated_pages_expire(self):
        clock = Clock()
        first, second = source(0), source(1)
        sequence = iter([(0, [first]), (59, [first]), (60, [first, second]), (119, [first, second]),
                         (1, [first, second])])
        progress = []

        async def probe(reset):
            delay, rows = next(sequence)
            clock.advance(delay)
            return state(rows, int(clock.now), bottom=delay == 59, loading=delay == 59)

        result = await scan.scan(
            probe, lambda row: row, lambda *args: progress.append(args) and False, pause=0, clock=clock,
        )
        self.assertEqual(result["stop_reason"], "stalled")
        self.assertEqual(result["videos"], [first, second])
        self.assertEqual(clock.now, 1239)
        self.assertTrue(progress)

    async def test_hung_browser_probe_expires_even_while_heartbeat_runs(self):
        clock = Clock()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        few = source(1)
        progress = []

        async def probe(reset):
            if reset:
                return state([few], 0)
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        with patch.object(scan, "HEARTBEAT_SECONDS", 0.001):
            running = asyncio.create_task(scan.scan(
                probe, lambda row: row, lambda *args: progress.append(args) and False, pause=0, clock=clock,
            ))
            await asyncio.wait_for(started.wait(), 1)
            clock.advance(119)
            await asyncio.sleep(0.01)
            self.assertFalse(running.done())
            clock.advance(1)
            result = await asyncio.wait_for(running, 1)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(result["stop_reason"], "stalled")
        self.assertEqual(result["videos"], [few])
        self.assertGreaterEqual(len(progress), 2)

    async def test_target_can_finish_without_scanning_unrelated_dates(self):
        target = source(2)

        async def probe(_):
            return state([source(1), target], 0)

        result = await scan.scan(
            probe, lambda row: collect._match_studio_source(row, "", "", target=target["id"]),
            lambda *_: False, target=target["id"], pause=0,
        )
        self.assertEqual(result["stop_reason"], "target_video_found")
        self.assertEqual([row["id"] for row in result["videos"]], [target["id"]])


class JobResumeTests(TestCase):
    def setUp(self):
        self.enterContext(isolated_proxy_db())
        self.enterContext(patch.object(collect, "LOG_ROOT", proxy_pool.DATA_DIR))
        self.session = {"id": 1, "debug_port": 9222}
        self.browser = self.enterContext(patch.object(proxy_pool, "start_automation_session", return_value={"session": self.session}))
        self.enterContext(patch.object(proxy_pool, "finish_automation_session"))
        self.enterContext(patch.object(collect, "_refresh_feishu_viewer_target", side_effect=lambda target: target))
        self.client = self.enterContext(patch.object(collect, "_feishu_client"))
        self.client.create_bitable_record.side_effect = [
            {"recordId": f"fixture-record-{i}"} for i in range(500)
        ]
        self.enterContext(patch.object(collect, "_feishu_fields", return_value={"fixture": "value"}))
        now = collect._iso()
        with proxy_pool.connect() as conn:
            pool = conn.execute("INSERT INTO proxy_profiles(name,created_at,updated_at) VALUES ('fixture',?,?)", (now, now)).lastrowid
            self.account = conn.execute(
                "INSERT INTO tiktok_accounts(username,proxy_profile_id,proxy_bound,created_at,updated_at) VALUES ('fixture',?,1,?,?)",
                (pool, now, now),
            ).lastrowid
            conn.execute(
                """INSERT INTO browser_sessions
                   (id,slot,proxy_profile_id,account_id,username,status,created_at,updated_at)
                   VALUES (1,1,?,?, 'fixture','running',?,?)""",
                (pool, self.account, now, now),
            )
            row = conn.execute("SELECT * FROM tiktok_accounts WHERE id=?", (self.account,)).fetchone()
            self.job_id = collect._insert_job(
                conn, row, "manual", "2026-12-01", "2026-12-20", '{"appToken":"fixture","tableId":"fixture"}',
            )
            conn.commit()
        self.collected = []
        self.detail = self.enterContext(patch.object(collect, "DetailWorker"))
        self.detail.return_value.__enter__.return_value.collect.side_effect = self.collect_video
        self.interrupt_id = ""
        self.fail_once = ""

    def collect_video(self, job, row, directory, progress):
        self.collected.append(row["id"])
        if row["id"] == self.interrupt_id:
            raise DetailFailure("逐条采集连续 120 秒无有效进展", interrupted=True)
        if row["id"] == self.fail_once:
            self.fail_once = ""
            raise RuntimeError("Fixture metrics missing")
        return {"video": {"id": row["id"], "url": row["url"], "published_at": row["published_date"]},
                "collected_at": collect._iso()}

    def run_job(self):
        self.assertEqual(collect._claim_due_jobs(), [self.job_id])
        collect._run_job(self.job_id)
        return collect._load_job(self.job_id)

    def test_stalled_scan_automatically_collects_47_then_retries_known_first(self):
        rows = [source(i) for i in range(47)]
        self.fail_once = rows[12]["id"]
        with patch.object(collect, "_scan_job_video_list", return_value={"stop_reason": "stalled", "videos": rows}):
            job = self.run_job()
        self.assertEqual(self.collected, [row["id"] for row in rows])
        self.assertEqual((job["status"], job["stage"], job["total_videos"], job["completed_videos"]),
                         ("partial", "scan_incomplete", 47, 46))
        self.assertIn("120 秒", job["last_error"])
        self.assertIn("未扫完", job["status_detail"])
        self.assertEqual(collect._pending_video_sources(self.job_id), [rows[12]])
        self.assertEqual(self.client.create_bitable_record.call_count, 46)
        collect.retry_job({"job_id": self.job_id})
        collect.retry_job({"job_id": self.job_id})
        extra = [source(90)]

        def rescan(*_):
            self.assertEqual(self.collected[47:], [rows[12]["id"]])
            return {"stop_reason": "list_end_reached", "videos": [*rows, *extra]}

        with patch.object(collect, "_scan_job_video_list", side_effect=rescan):
            job = self.run_job()
        self.assertEqual(self.collected[47:], [rows[12]["id"], extra[0]["id"]])
        self.assertEqual((job["status"], job["total_videos"], job["completed_videos"]), ("complete", 48, 48))
        self.assertEqual(self.client.create_bitable_record.call_count, 48)

    def test_collect_interruption_keeps_order_after_process_recovery(self):
        rows = [source(i) for i in (8, 1, 5)]
        self.interrupt_id = rows[1]["id"]
        with patch.object(collect, "_scan_job_video_list", return_value={"stop_reason": "list_end_reached", "videos": rows}):
            job = self.run_job()
        self.assertEqual((job["status"], job["completed_videos"]), ("partial", 1))
        self.assertEqual([item["id"] for item in job["scan_checkpoint"]["sources"]], [row["id"] for row in rows])
        self.assertEqual(self.collected, [rows[0]["id"], rows[1]["id"]])
        collect.retry_job({"job_id": self.job_id})
        self.assertEqual(collect._claim_due_jobs(), [self.job_id])
        collect._recover_interrupted()
        self.interrupt_id = ""
        with patch.object(collect, "_scan_job_video_list") as scanner:
            job = self.run_job()
        scanner.assert_not_called()
        self.assertEqual(self.collected, [rows[0]["id"], rows[1]["id"], rows[1]["id"], rows[2]["id"]])
        self.assertEqual((job["status"], job["completed_videos"]), ("complete", 3))
        self.assertEqual(self.client.create_bitable_record.call_count, 3)

    def test_zero_candidates_and_cancel_are_distinct_retryable_results(self):
        with patch.object(collect, "_scan_job_video_list", return_value={"stop_reason": "stalled", "videos": []}):
            job = self.run_job()
        self.assertEqual((job["status"], job["total_videos"]), ("failed", 0))
        self.assertIn("120 秒", job["last_error"])
        self.assertFalse(self.collected)
        collect.retry_job({"job_id": self.job_id})
        row = source(5)

        def cancelled(job, session, checkpoint):
            collect.cancel_job({"job_id": self.job_id})
            self.assertTrue(checkpoint([row], 1, 1, 50))
            return {"stop_reason": "cancelled", "videos": [row]}

        with patch.object(collect, "_scan_job_video_list", side_effect=cancelled):
            job = self.run_job()
        self.assertEqual((job["status"], job["total_videos"]), ("cancelled", 1))
        self.assertEqual(collect._pending_video_sources(self.job_id), [row])
        self.assertFalse(self.collected)
        self.client.create_bitable_record.assert_not_called()

    def test_only_failed_sync_retries_without_reopening_browser(self):
        rows = [source(1), source(2)]
        self.client.create_bitable_record.side_effect = [
            {"recordId": "first"}, collect.FeishuCapabilityError("fixture rejected before create", 400),
            {"recordId": "second"},
        ]
        with patch.object(collect, "_scan_job_video_list", return_value={"stop_reason": "list_end_reached", "videos": rows}):
            job = self.run_job()
        self.assertEqual((job["status"], job["completed_videos"]), ("partial", 2))
        collect.retry_job({"job_id": self.job_id})
        with patch.object(collect, "_scan_job_video_list") as scanner:
            job = self.run_job()
        self.assertEqual(job["status"], "complete")
        self.assertEqual(self.collected, [row["id"] for row in rows])
        self.assertEqual(self.browser.call_count, 1)
        scanner.assert_not_called()
        self.assertEqual(self.client.create_bitable_record.call_count, 3)

    def test_legacy_without_checkpoint_scans_once_and_skips_saved_success(self):
        previous, new = source(3), source(8)
        job = collect._load_job(self.job_id)
        collect._save_result(job, self.collect_video(job, previous, None, None))
        self.collected.clear()
        collect._set_job(self.job_id, "failed", "failed", "legacy list stopped")
        collect.retry_job({"job_id": self.job_id})
        with patch.object(
            collect, "_scan_job_video_list", return_value={"stop_reason": "list_end_reached", "videos": [previous, new]},
        ) as scanner:
            job = self.run_job()
        scanner.assert_called_once()
        self.assertEqual(self.collected, [new["id"]])
        self.assertEqual((job["status"], job["completed_videos"]), ("complete", 2))
        self.assertEqual(self.client.create_bitable_record.call_count, 2)

    def test_320_videos_finish_and_all_result_pages_are_reachable(self):
        rows = [source(i) for i in range(320)]
        with proxy_pool.connect() as conn:
            conn.execute("UPDATE collect_jobs SET auto_sync=0 WHERE id=?", (self.job_id,))
            conn.commit()
        with patch.object(collect, "_scan_job_video_list", return_value={"stop_reason": "list_end_reached", "videos": rows}):
            job = self.run_job()
        self.assertEqual((job["status"], job["completed_videos"]), ("complete", 320))
        self.assertEqual(self.collected, [row["id"] for row in rows])
        ordered = []
        for page in range(1, 5):
            results = collect.dashboard(self.account, result_job_id=self.job_id, result_page=page)
            self.assertEqual(results["results_has_more"], page < 4)
            ordered.extend(row["video_id"] for row in results["results"])
        self.assertEqual(ordered, self.collected)
        self.client.create_bitable_record.assert_not_called()


class DetailTimeoutTests(TestCase):
    def test_browser_worker_returns_real_offline_analytics_and_closes_its_tab(self):
        from playwright.sync_api import sync_playwright
        from test_tiktok_studio_viewers import AGE, GENDER, OVERVIEW

        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                html = AGE + GENDER if self.path.endswith("/viewers") else OVERVIEW
                self.wfile.write(html.encode())

            def log_message(self, *_):
                pass

        with TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            with socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                debug_port = reservation.getsockname()[1]
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as playwright:
                    context = playwright.chromium.launch_persistent_context(
                        directory, headless=True,
                        args=["--no-sandbox", "--disable-background-networking",
                              "--proxy-server=http://127.0.0.1:9",
                              f"--remote-debugging-port={debug_port}"],
                    )
                    video = source(1)
                    video["url"] = f"http://127.0.0.1:{server.server_port}/tiktokstudio/analytics/{video['id']}"
                    job = {
                        "id": "fixture", "account_id": 1, "username": "fixture", "proxy_profile_id": 1,
                        "observed_ip": "", "session_id": 1, "trigger_type": "manual",
                        "publish_date_start": "2026-12-01", "publish_date_end": "2026-12-20",
                    }
                    with DetailWorker(debug_port, 120) as worker:
                        payload = worker.collect(job, video, Path(directory), lambda _: None)
                    self.assertEqual(payload["video"]["id"], video["id"])
                    self.assertEqual(payload["overview"]["play_count"], "278")
                    self.assertEqual(len(context.pages), 1)
                    context.close()
            finally:
                server.shutdown()

    def test_real_progress_resets_per_video_deadline(self):
        clock = Clock()
        worker = DetailWorker(9222, 120, clock=clock)
        worker.process = SimpleNamespace(stdin=Mock())
        events = iter([(119, {"progress": "概览"}), (119, {"progress": "留存"}), (118, {"payload": {"ok": True}})])

        def message(timeout):
            seconds, result = next(events)
            clock.advance(seconds)
            return result

        worker.messages = SimpleNamespace(get=message)
        fields = ("id", "account_id", "username", "proxy_profile_id", "observed_ip", "session_id",
                  "trigger_type", "publish_date_start", "publish_date_end")
        job = dict.fromkeys(fields, "fixture")
        progress = Mock()
        self.assertEqual(worker.collect(job, source(1), "/tmp", progress), {"ok": True})
        self.assertEqual(progress.call_count, 2)

        def empty(timeout):
            clock.advance(timeout)
            raise Empty

        worker.messages = SimpleNamespace(get=empty)
        started = clock.now
        with self.assertRaisesRegex(DetailFailure, "120 秒"):
            worker.collect(job, source(1), "/tmp", progress)
        self.assertEqual(clock.now - started, 120)


if __name__ == "__main__":
    main()
