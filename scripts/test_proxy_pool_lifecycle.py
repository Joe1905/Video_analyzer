#!/usr/bin/env python3
"""Focused regression tests for proxy exit checks and safe proxy deletion."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import proxy_pool  # noqa: E402


@contextmanager
def isolated_proxy_db(*, mock_geo: bool = True) -> Iterator[None]:
    original_data_dir = proxy_pool.DATA_DIR
    original_db_path = proxy_pool.DB_PATH
    original_lookup = proxy_pool.lookup_ip_geo
    original_remove = proxy_pool._remove_mihomo_pool_config
    original_sync = proxy_pool._sync_mihomo_pool_config
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir,
        patch.dict(os.environ, {"PROXY_REALITY_CORE": "mihomo"}),
    ):
        data_dir = Path(temp_dir)
        proxy_pool.DATA_DIR = data_dir
        proxy_pool.DB_PATH = data_dir / "proxy_pool.sqlite"
        if mock_geo:
            proxy_pool.lookup_ip_geo = lambda _ip: {
                "country": "",
                "region": "",
                "city": "",
                "address": "",
            }
        proxy_pool._remove_mihomo_pool_config = lambda pool: (
            {"removed": True, "port": int(pool["local_port"] or 0)},
            None,
        )
        proxy_pool._sync_mihomo_pool_config = lambda pool: {
            "loaded": True,
            "listener_port": int(pool["local_port"] or 0),
        }
        try:
            yield
        finally:
            proxy_pool.DATA_DIR = original_data_dir
            proxy_pool.DB_PATH = original_db_path
            proxy_pool.lookup_ip_geo = original_lookup
            proxy_pool._remove_mihomo_pool_config = original_remove
            proxy_pool._sync_mihomo_pool_config = original_sync


def create_manual_pool(name: str, expected_ip: str) -> dict:
    return proxy_pool.upsert_pool(
        {
            "name": name,
            "source_type": "vless",
            "expected_exit_ip": expected_ip,
            "status": proxy_pool.STATUS_ACTIVE,
        }
    )["pool"]


def test_duplicate_exit_ip_is_terminal_until_manual_recheck() -> None:
    with isolated_proxy_db():
        older = create_manual_pool("existing", "203.0.113.10")
        newer = create_manual_pool("duplicate", "203.0.113.10")

        assert older["status"] == proxy_pool.STATUS_ACTIVE
        assert newer["status"] == proxy_pool.STATUS_DUPLICATE
        assert newer["auto_check_failures"] == 0
        assert newer["next_auto_check_at"] == ""
        assert "状态已标记为 IP重复" in newer["parse_error"]

        scheduled_at = proxy_pool.schedule_proxy_recheck_for_pending_job(
            newer["id"],
            "network error",
        )
        assert scheduled_at == ""
        unchanged = proxy_pool.get_pool(newer["id"])
        assert unchanged["status"] == proxy_pool.STATUS_DUPLICATE
        assert unchanged["next_auto_check_at"] == ""

        checked = proxy_pool.check_binding(
            {
                "proxy_profile_id": newer["id"],
                "observed_ip": "203.0.113.10",
                "bind": True,
            }
        )
        assert checked["allowed"] is False
        assert checked["pool"]["status"] == proxy_pool.STATUS_DUPLICATE
        assert checked["pool"]["next_auto_check_at"] == ""
        assert "existing" in checked["reason"]
        assert str(older["local_port"]) in checked["reason"]
        assert proxy_pool.recheck_unavailable_proxies()["attempted"] == 0

        with proxy_pool.connect() as conn:
            conn.execute(
                "UPDATE proxy_profiles SET deleted_at = ?, status = ? WHERE id = ?",
                (proxy_pool.now_iso(), proxy_pool.STATUS_PAUSED, older["id"]),
            )
            conn.commit()

        recovered = proxy_pool.check_binding(
            {
                "proxy_profile_id": newer["id"],
                "observed_ip": "203.0.113.10",
                "bind": True,
            }
        )
        assert recovered["allowed"] is True
        assert recovered["pool"]["status"] == proxy_pool.STATUS_ACTIVE


def test_existing_duplicate_error_is_migrated_without_retry() -> None:
    with isolated_proxy_db():
        older = create_manual_pool("existing", "203.0.113.30")
        newer = create_manual_pool("duplicate", "203.0.113.30")
        old_reason = (
            f"出口 IP 203.0.113.30 已被代理「existing」（本地端口 {older['local_port']}）使用，"
            "重复 IP 已强制标记为不可用"
        )
        with proxy_pool.connect() as conn:
            conn.execute(
                """UPDATE proxy_profiles
                   SET status = ?, parse_error = ?, auto_check_failures = 3,
                       next_auto_check_at = '2099-01-01T00:00:00Z'
                   WHERE id = ?""",
                (proxy_pool.STATUS_ERROR, old_reason, newer["id"]),
            )
            conn.commit()

        migrated = proxy_pool.get_pool(newer["id"])
        assert migrated["status"] == proxy_pool.STATUS_DUPLICATE
        assert migrated["auto_check_failures"] == 0
        assert migrated["next_auto_check_at"] == ""
        assert "状态已标记为 IP重复" in migrated["parse_error"]
        assert "标记为不可用" not in migrated["parse_error"]

        with proxy_pool.connect() as conn:
            conn.execute(
                "UPDATE proxy_profiles SET parse_error = ? WHERE id = ?",
                (old_reason, newer["id"]),
            )
            conn.commit()

        remigrated = proxy_pool.get_pool(newer["id"])
        assert remigrated["status"] == proxy_pool.STATUS_DUPLICATE
        assert "状态已标记为 IP重复" in remigrated["parse_error"]
        assert "标记为不可用" not in remigrated["parse_error"]


def test_delete_pool_preserves_archived_history_and_releases_port() -> None:
    with isolated_proxy_db():
        pool = create_manual_pool("deletable", "203.0.113.20")
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            account_id = int(
                conn.execute(
                    """INSERT INTO tiktok_accounts (
                           username, proxy_profile_id, status, created_at, updated_at, deleted_at
                       ) VALUES (?, ?, ?, ?, ?, ?)""",
                    ("archived", pool["id"], proxy_pool.ACCOUNT_STATUS_PAUSED, now, now, now),
                ).lastrowid
            )
            conn.execute(
                """INSERT INTO publish_assets (id, account_id, original_name, stored_path, created_at)
                   VALUES ('asset-1', ?, 'video.mp4', 'data/video.mp4', ?)""",
                (account_id, now),
            )
            conn.execute(
                """INSERT INTO publish_jobs (
                       id, account_id, proxy_profile_id, asset_id, scheduled_at,
                       status, created_at, updated_at
                   ) VALUES ('publish-1', ?, ?, 'asset-1', ?, 'published', ?, ?)""",
                (account_id, pool["id"], now, now, now),
            )
            conn.execute(
                """INSERT INTO collect_jobs (
                       id, account_id, proxy_profile_id, status, created_at, updated_at
                   ) VALUES ('collect-1', ?, ?, 'complete', ?, ?)""",
                (account_id, pool["id"], now, now),
            )
            conn.commit()

        deleted = proxy_pool.delete_pool(pool["id"])
        assert deleted["pools"] == []

        with proxy_pool.connect() as conn:
            archived_pool = conn.execute(
                "SELECT deleted_at FROM proxy_profiles WHERE id = ?",
                (pool["id"],),
            ).fetchone()
            assert archived_pool and archived_pool["deleted_at"]
            assert conn.execute("SELECT COUNT(*) FROM tiktok_accounts").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM publish_jobs").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM collect_jobs").fetchone()[0] == 1

        replacement = create_manual_pool("replacement", "203.0.113.21")
        assert replacement["local_port"] == pool["local_port"]


def test_delete_bound_pool_unbinds_account_until_explicit_rebind() -> None:
    with isolated_proxy_db():
        pool = create_manual_pool("removed-static", "203.0.113.25")
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            account_id = int(
                conn.execute(
                    """INSERT INTO tiktok_accounts (
                           username, proxy_profile_id, proxy_bound, status, profile_json,
                           last_checked_ip, last_check_status, created_at, updated_at
                       ) VALUES (?, ?, 1, ?, ?, ?, '通过', ?, ?)""",
                    (
                        "needs_rebind",
                        pool["id"],
                        proxy_pool.ACCOUNT_STATUS_ACTIVE,
                        json.dumps({
                            "proxy_binding": {"proxy_profile_id": pool["id"]},
                            "browser_settings": {"proxy_server": f"127.0.0.1:{pool['local_port']}", "locale": "en-US"},
                        }),
                        "203.0.113.25",
                        now,
                        now,
                    ),
                ).lastrowid
            )
            conn.execute(
                """INSERT INTO publish_assets (id, account_id, original_name, stored_path, created_at)
                   VALUES ('asset-rebind', ?, 'video.mp4', 'data/video.mp4', ?)""",
                (account_id, now),
            )
            conn.execute(
                """INSERT INTO publish_jobs (
                       id, account_id, proxy_profile_id, asset_id, scheduled_at,
                       status, created_at, updated_at
                   ) VALUES ('publish-rebind', ?, ?, 'asset-rebind', ?, 'queued', ?, ?)""",
                (account_id, pool["id"], now, now, now),
            )
            conn.execute(
                """INSERT INTO collect_jobs (
                       id, account_id, proxy_profile_id, status, created_at, updated_at
                   ) VALUES ('collect-rebind', ?, ?, 'delayed', ?, ?)""",
                (account_id, pool["id"], now, now),
            )
            conn.commit()

        deleted = proxy_pool.delete_pool(pool["id"])
        account = next(item for item in deleted["accounts"] if item["id"] == account_id)
        assert account["proxy_bound"] is False
        assert account["last_check_status"] == "未绑定"
        assert account["last_checked_ip"] == ""
        assert "proxy_binding" not in account["profile"]
        assert "proxy_server" not in account["profile"]["browser_settings"]
        assert deleted["unbound_accounts"] == 1
        assert deleted["delayed_jobs"] == {"publish": 1, "collect": 1}

        with proxy_pool.connect() as conn:
            publish = conn.execute("SELECT * FROM publish_jobs WHERE id = 'publish-rebind'").fetchone()
            collect = conn.execute("SELECT * FROM collect_jobs WHERE id = 'collect-rebind'").fetchone()
            assert (publish["status"], publish["stage"]) == ("delayed", "waiting_proxy")
            assert (collect["status"], collect["stage"]) == ("delayed", "waiting_proxy")

        rebound = proxy_pool.update_account_proxy_binding({
            "action": "bind",
            "account_id": account_id,
            "proxy_profile_id": "direct",
        })
        assert rebound["account"]["proxy_bound"] is True
        direct_pool = next(item for item in rebound["pools"] if item["id"] == rebound["account"]["proxy_profile_id"])
        assert direct_pool["source_type"] == "direct"
        assert rebound["resumed"] == {"publish_jobs": 1, "collect_jobs": 1}
        with proxy_pool.connect() as conn:
            publish = conn.execute("SELECT * FROM publish_jobs WHERE id = 'publish-rebind'").fetchone()
            collect = conn.execute("SELECT * FROM collect_jobs WHERE id = 'collect-rebind'").fetchone()
            assert publish["proxy_profile_id"] == direct_pool["id"]
            assert (publish["status"], publish["stage"]) == ("queued", "proxy_rebound")
            assert collect["proxy_profile_id"] == direct_pool["id"]
            assert (collect["status"], collect["stage"]) == ("queued", "proxy_rebound")


def test_direct_pool_recovers_after_successful_recheck() -> None:
    with isolated_proxy_db():
        pool = proxy_pool.upsert_pool({
            "name": "server-global",
            "source_type": "direct",
            "status": proxy_pool.STATUS_ACTIVE,
        })["pool"]
        with proxy_pool.connect() as conn:
            conn.execute(
                "UPDATE proxy_profiles SET status = ?, parse_error = ? WHERE id = ?",
                (proxy_pool.STATUS_ERROR, "transient failure", pool["id"]),
            )
            conn.commit()

        checked = proxy_pool.check_binding({
            "proxy_profile_id": pool["id"],
            "observed_ip": "203.0.113.50",
        })
        assert checked["allowed"] is True
        assert checked["pool"]["status"] == proxy_pool.STATUS_ACTIVE
        assert checked["pool"]["parse_error"] == ""


def test_semidynamic_pool_rebinds_changed_ip_on_check() -> None:
    with isolated_proxy_db():
        pool = create_manual_pool("semi-dynamic", "203.0.113.70")
        with proxy_pool.connect() as conn:
            conn.execute(
                "UPDATE proxy_profiles SET status = ?, parse_error = ? WHERE id = ?",
                (proxy_pool.STATUS_ERROR, "old exit changed", pool["id"]),
            )
            conn.commit()

        checked = proxy_pool.check_binding({
            "proxy_profile_id": pool["id"],
            "observed_ip": "203.0.113.71",
            "bind": True,
        })
        assert checked["allowed"] is True
        assert checked["ip_updated"] is True
        assert checked["previous_expected_exit_ip"] == "203.0.113.70"
        assert checked["expected_exit_ip"] == "203.0.113.71"
        assert checked["pool"]["status"] == proxy_pool.STATUS_ACTIVE
        assert checked["pool"]["auto_check_failures"] == 0
        assert "已从 203.0.113.70 更新为 203.0.113.71" in checked["reason"]

        preflight = proxy_pool.check_binding({
            "proxy_profile_id": pool["id"],
            "observed_ip": "203.0.113.72",
        })
        assert preflight["allowed"] is True
        assert preflight["ip_updated"] is True
        assert preflight["expected_exit_ip"] == "203.0.113.72"


def test_proxy_checks_query_geo_by_observed_ip() -> None:
    ip = "66.80.112.159"
    misleading_echo = {"ip": ip, "country": "United States", "region": "Texas", "city": "Dallas"}
    geo_reply = {"query": ip, "status": "success", "country": "Mexico", "regionName": "Mexico City", "city": "Mexico City"}

    for source_type, runtime_core in (("vless", "sing-box"), ("static", "mihomo"), ("direct", "mihomo")):
        with isolated_proxy_db(mock_geo=False):
            pool = proxy_pool.upsert_pool({"name": "geo-check", "source_type": source_type})["pool"]
            with (
                patch.dict(os.environ, {"PROXY_TIKTOK_CHECK_URL": "https://www.tiktok.com/"}),
                patch.object(proxy_pool, "_sing_box_reality_pool", return_value=runtime_core == "sing-box"),
                patch.object(proxy_pool, "_port_open", return_value=True),
                patch.object(proxy_pool, "_mihomo_listener_matches", return_value=True),
                patch.object(proxy_pool, "_proxy_get_json", return_value=(True, misleading_echo, "")),
                patch.object(proxy_pool, "_proxy_url_reachable", return_value=(True, "HTTP 200")) as reachability,
                patch.object(proxy_pool, "_http_get_json", return_value=(True, geo_reply, "")) as lookup,
            ):
                checked = proxy_pool.check_binding({"proxy_profile_id": pool["id"]})

            lookup.assert_called_once_with(
                f"http://ip-api.com/json/{ip}?fields=status,country,regionName,city,query",
                timeout=4,
            )
            reachability.assert_called_once()
            assert checked["allowed"] is True
            assert checked["expected_exit_ip"] == ("" if source_type == "direct" else ip)
            assert checked["pool"]["detected_exit_ip"] == ip
            assert checked["pool"]["detected_country"] == "Mexico"
            assert checked["pool"]["detected_address"] == "Mexico / Mexico City / Mexico City"
            assert checked["detected"]["runtime_core"] == runtime_core
            assert checked["detected"]["geo"]["country"] == "Mexico"


def test_geo_failure_clears_stale_region_without_failing_ip_check() -> None:
    us_ip = "8.8.8.8"
    mexico_ip = "66.80.112.159"
    us_reply = {"query": us_ip, "status": "success", "country": "United States", "regionName": "Virginia"}
    for failed_lookup in (
        (True, us_reply, ""),  # Successful response for the wrong IP.
        (True, {**us_reply, "query": ""}, ""),
        (True, {"query": mexico_ip, "status": "success"}, ""),
        (False, None, "timed out"),
    ):
        with isolated_proxy_db(mock_geo=False):
            pool = create_manual_pool("geo-check", us_ip)
            with patch.object(proxy_pool, "_http_get_json", return_value=(True, us_reply, "")):
                original = proxy_pool.check_binding({"proxy_profile_id": pool["id"], "observed_ip": us_ip})
            assert original["pool"]["detected_address"] == "United States / Virginia"

            with (
                patch.object(proxy_pool, "_detect_exit_ip_with_single_repair", return_value={"ip": mexico_ip}),
                patch.object(proxy_pool, "_http_get_json", return_value=failed_lookup),
            ):
                changed = proxy_pool.check_binding({"proxy_profile_id": pool["id"]})

            assert changed["allowed"] is True
            assert changed["expected_exit_ip"] == mexico_ip
            assert changed["pool"]["detected_exit_ip"] == mexico_ip
            assert changed["pool"]["status"] == proxy_pool.STATUS_ACTIVE
            assert changed["pool"]["auto_check_failures"] == 0
            assert changed["pool"]["detected_country"] == ""
            assert changed["pool"]["detected_address"] == ""
            assert changed["pool"]["region"] == ""


def test_public_geo_lookup_sends_no_mihomo_credentials() -> None:
    with (
        patch.dict(os.environ, {"MIHOMO_SECRET": "test-controller-secret"}),
        patch.object(proxy_pool.http.client, "HTTPConnection") as connect,
    ):
        response = connect.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"query":"2001:4860:4860::8888","status":"success","country":"United States"}'

        assert proxy_pool.lookup_ip_geo("2001:4860:4860:0:0:0:0:8888")["country"] == "United States"
        assert proxy_pool.lookup_ip_geo("fe80::1%private-interface")["address"] == ""

        connect.assert_called_once_with("ip-api.com", 80, timeout=4)
        connect.return_value.request.assert_called_once_with(
            "GET", "/json/2001:4860:4860::8888?fields=status,country,regionName,city,query", headers={},
        )


def test_background_recheck_rebinds_semidynamic_ip() -> None:
    with isolated_proxy_db():
        pool = create_manual_pool("background-refresh", "203.0.113.75")
        with proxy_pool.connect() as conn:
            conn.execute(
                """UPDATE proxy_profiles
                   SET status = ?, parse_error = ?, next_auto_check_at = ?
                   WHERE id = ?""",
                (proxy_pool.STATUS_ERROR, "old exit changed", "2000-01-01T00:00:00Z", pool["id"]),
            )
            conn.commit()
        original_detect = proxy_pool._detect_exit_ip_with_single_repair
        proxy_pool._detect_exit_ip_with_single_repair = lambda _pool: {
            "ip": "203.0.113.76",
            "geo": {"country": "", "region": "", "city": "", "address": ""},
        }
        try:
            result = proxy_pool.recheck_unavailable_proxies()
        finally:
            proxy_pool._detect_exit_ip_with_single_repair = original_detect

        assert result["recovered"] == [pool["id"]]
        assert proxy_pool.get_pool(pool["id"])["expected_exit_ip"] == "203.0.113.76"


def test_source_uri_change_refreshes_exit_ip_and_account_state() -> None:
    with isolated_proxy_db():
        pool = create_manual_pool("uri-refresh", "203.0.113.80")
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            conn.execute(
                """INSERT INTO tiktok_accounts (
                       username, proxy_profile_id, proxy_bound, status,
                       last_checked_ip, last_check_status, created_at, updated_at
                   ) VALUES (?, ?, 1, ?, ?, '通过', ?, ?)""",
                (
                    "uri_refresh_account",
                    pool["id"],
                    proxy_pool.ACCOUNT_STATUS_ACTIVE,
                    "203.0.113.80",
                    now,
                    now,
                ),
            )
            conn.commit()
        original_detect = proxy_pool._detect_exit_ip_with_single_repair
        proxy_pool._detect_exit_ip_with_single_repair = lambda _pool: {
            "ip": "203.0.113.81",
            "geo": {"country": "US", "region": "Texas", "city": "Dallas", "address": "US / Texas / Dallas"},
        }
        try:
            updated = proxy_pool.upsert_pool({
                "id": pool["id"],
                "name": pool["name"],
                "source_type": "vless",
                "source_uri": "vless://11111111-1111-1111-1111-111111111111@proxy.example:443?security=tls#updated",
                "status": proxy_pool.STATUS_ACTIVE,
                "expected_exit_ip": "203.0.113.80",
            })
        finally:
            proxy_pool._detect_exit_ip_with_single_repair = original_detect

        assert updated["ip_refresh"]["allowed"] is True
        assert updated["ip_refresh"]["ip_updated"] is True
        assert updated["pool"]["expected_exit_ip"] == "203.0.113.81"
        account = next(item for item in updated["accounts"] if item["username"] == "uri_refresh_account")
        assert account["last_checked_ip"] == "203.0.113.81"
        assert account["last_check_status"] == "通过"


def test_wait_for_mihomo_node_allows_reload_visibility_delay() -> None:
    original_request = proxy_pool._mihomo_request
    original_sleep = proxy_pool.time.sleep
    calls = {"count": 0}

    def delayed_proxy_map(_method: str, _path: str, timeout: float = 0.0):
        calls["count"] += 1
        proxies = {} if calls["count"] < 3 else {"delayed-node": {}}
        return True, {"proxies": proxies}, ""

    proxy_pool._mihomo_request = delayed_proxy_map
    proxy_pool.time.sleep = lambda _seconds: None
    try:
        proxy_pool._wait_for_mihomo_node("delayed-node", attempts=3)
    finally:
        proxy_pool._mihomo_request = original_request
        proxy_pool.time.sleep = original_sleep

    assert calls["count"] == 3


def test_yaml_scalar_quotes_numeric_proxy_names() -> None:
    assert proxy_pool._yaml_scalar("108.84") == '"108.84"'
    assert proxy_pool._yaml_scalar("on") == '"on"'
    assert proxy_pool._yaml_scalar("proxy-node") == '"proxy-node"'


def test_stale_mihomo_listener_cleanup_preserves_unmanaged_config() -> None:
    with (
        isolated_proxy_db(),
        patch.object(proxy_pool, "PROXY_CONFIG_NAMESPACE", "formal"),
        patch.object(proxy_pool, "PROXY_PORT_START", 18900),
        patch.object(proxy_pool, "PROXY_PORT_END", 18999),
    ):
        stale = create_manual_pool("deleted-static", "203.0.113.60")
        with proxy_pool.connect() as conn:
            conn.execute(
                "UPDATE proxy_profiles SET status = ?, deleted_at = ? WHERE id = ?",
                (proxy_pool.STATUS_PAUSED, proxy_pool.now_iso(), stale["id"]),
            )
            conn.commit()
        config_path = proxy_pool.DATA_DIR / "mihomo.yaml"
        config_path.write_text(
            f"""mode: global
listeners:
  - name: user-listener
    type: mixed
    port: 18080
    proxy: DIRECT
  - name: tiktok-stale
    type: mixed
    port: 18901
    proxy: stale-node
    # proxy-pool-managed-formal-id: {stale['id']}
profile:
  store-selected: true
""",
            encoding="utf-8",
        )
        original_path = os.environ.get("MIHOMO_CONFIG_PATH")
        original_reload = proxy_pool._reload_mihomo_config
        os.environ["MIHOMO_CONFIG_PATH"] = str(config_path)
        proxy_pool._reload_mihomo_config = lambda: {"reloaded": True}
        try:
            cleaned = proxy_pool.cleanup_stale_mihomo_pool_configs()
            text = config_path.read_text(encoding="utf-8")
            assert cleaned["removed_ports"] == [18901]
            assert "tiktok-stale" not in text
            assert "user-listener" in text
            assert "mode: global" in text
            assert "store-selected: true" in text
            assert proxy_pool.cleanup_stale_mihomo_pool_configs()["removed"] == []
        finally:
            proxy_pool._reload_mihomo_config = original_reload
            if original_path is None:
                os.environ.pop("MIHOMO_CONFIG_PATH", None)
            else:
                os.environ["MIHOMO_CONFIG_PATH"] = original_path


def test_mihomo_cleanup_preserves_other_environments() -> None:
    def listener(name: str, port: int, target: str, marker: str = "") -> str:
        block = f'  - name: "{name}"\n    port: {port}\n    proxy: {proxy_pool._yaml_scalar(target)}\n'
        return block + (f"    # proxy-pool-managed{marker}\n" if marker else "")

    formal_stale = listener("tiktok-25-old", 18908, "old", "-formal-id: 25")
    formal_current = listener("tiktok-25-prod", 18905, "prod-node", "-formal-id: 25")
    formal_legacy = listener("tiktok-93-old", 18909, "old", "-id: 93")
    formal_unmarked = listener("tiktok-26-old", 18912, "old")
    dev_current = listener("tiktok-dev-25-direct", 19006, "GLOBAL", "-dev-id: 25")
    dev_stale = listener("tiktok-dev-91-old", 19010, "old", "-dev-id: 91")
    dev_unmarked = listener("tiktok-dev-26-old", 19013, "old")
    foreign_name_on_formal_port = listener("tiktok-dev-27-foreign", 18913, "DIRECT")
    foreign_name_on_dev_port = listener("tiktok-27-foreign", 19014, "DIRECT")
    outside_owned_ports = listener("tiktok-99-outside", 19019, "old", "-formal-id: 99")
    unmanaged = listener("user-listener", 18080, "DIRECT")
    formal_old_node = "  - name: prod-old\n    # proxy-pool-managed-id: 93\n"
    dev_old_node = "  - name: dev-old\n    # proxy-pool-managed-dev-id: 91\n"
    config = (
        "mode: global\nproxies:\n"
        '  - name: "prod-node"\n    # proxy-pool-managed-formal-id: 25\n'
        + formal_old_node + dev_old_node + "listeners:\n"
        + formal_stale + formal_current + formal_legacy + formal_unmarked
        + dev_current + dev_stale + dev_unmarked + foreign_name_on_formal_port
        + foreign_name_on_dev_port + outside_owned_ports + unmanaged
    )
    reality_profile = json.dumps({
        "server": "proxy.example", "port": 443, "uuid": "fixture", "query": {"pbk": "fixture"},
    })
    for namespace, start, live_pool, reality_ports, removed, preserved, removed_ports in (
        ("formal", 18900, ("prod", "vmess", 18905, "prod-node"), (18912, 18913),
         (formal_stale, formal_legacy, formal_unmarked, formal_old_node),
         (dev_stale, dev_unmarked, dev_old_node), [18908, 18909, 18912]),
        ("dev", 19000, ("direct", "direct", 19006, ""), (19013, 19014),
         (dev_stale, dev_unmarked, dev_old_node),
         (formal_stale, formal_legacy, formal_unmarked, formal_old_node), [19010, 19013]),
    ):
        with (
            isolated_proxy_db(),
            patch.object(proxy_pool, "PROXY_CONFIG_NAMESPACE", namespace),
            patch.object(proxy_pool, "PROXY_MIHOMO_NAME_PREFIX", "" if namespace == "formal" else "dev-"),
            patch.object(proxy_pool, "PROXY_PORT_START", start),
            patch.object(proxy_pool, "PROXY_PORT_END", start + 99),
            patch.object(proxy_pool, "_reload_mihomo_config") as reload,
        ):
            config_path = proxy_pool.DATA_DIR / "shared-mihomo.yaml"
            config_path.write_text(config, encoding="utf-8")
            now = proxy_pool.now_iso()
            with proxy_pool.connect() as conn:
                conn.executemany(
                    """INSERT INTO proxy_profiles (
                        id, name, source_type, local_port, mihomo_name, parsed_json,
                        parse_status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'ok', ?, ?)""",
                    [
                        (25, *live_pool, "{}", now, now),
                        (26, "first-reality", "vless", reality_ports[0], "", reality_profile, now, now),
                        (27, "second-reality", "vless", reality_ports[1], "", reality_profile, now, now),
                    ],
                )
            with patch.dict(os.environ, {"MIHOMO_CONFIG_PATH": str(config_path), "PROXY_REALITY_CORE": "sing-box"}):
                assert proxy_pool.cleanup_stale_mihomo_pool_configs()["removed_ports"] == removed_ports
                updated = config_path.read_text(encoding="utf-8")
                assert all(block not in updated for block in removed)
                assert all(block in updated for block in (
                    *preserved, formal_current, dev_current, foreign_name_on_formal_port,
                    foreign_name_on_dev_port, outside_owned_ports, unmanaged,
                ))
                assert proxy_pool.cleanup_stale_mihomo_pool_configs()["removed"] == []
            reload.assert_called_once()


def test_account_state_exposes_instagram_login_without_cookie_value() -> None:
    with isolated_proxy_db():
        pool = create_manual_pool("instagram", "203.0.113.40")
        profile_dir = proxy_pool.DATA_DIR / "tiktok_browser_profiles" / "account" / "user-data"
        cookie_path = profile_dir / "Default" / "Cookies"
        cookie_path.parent.mkdir(parents=True)
        with sqlite3.connect(cookie_path) as cookie_conn:
            cookie_conn.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT)")
            cookie_conn.execute(
                "INSERT INTO cookies VALUES (?, ?, ?)",
                (".instagram.com", "sessionid", "must-not-leak"),
            )
            cookie_conn.execute(
                "INSERT INTO cookies VALUES (?, ?, ?)",
                (".tiktok.com", "sessionid", "also-must-not-leak"),
            )
            cookie_conn.commit()
        now = proxy_pool.now_iso()
        with proxy_pool.connect() as conn:
            account_id = int(
                conn.execute(
                    """INSERT INTO tiktok_accounts (
                           username, proxy_profile_id, status, profile_json, created_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        "instagram_account",
                        pool["id"],
                        proxy_pool.ACCOUNT_STATUS_ACTIVE,
                        json.dumps({"isolation": {"user_data_dir": str(profile_dir)}}),
                        now,
                        now,
                    ),
                ).lastrowid
            )
            conn.commit()

        account = proxy_pool.get_account(account_id)
        assert account["platforms"]["instagram"] == {
            "status": "logged_in",
            "profile_available": True,
            "logged_in": True,
        }
        assert account["platforms"]["tiktok"]["linked"] is True
        assert "must-not-leak" not in str(account)

        instagram_deleted = proxy_pool.delete_account_platform(account_id, "instagram")
        kept_account = next(item for item in instagram_deleted["accounts"] if item["id"] == account_id)
        assert kept_account["platforms"]["instagram"]["logged_in"] is False
        assert kept_account["platforms"]["tiktok"]["linked"] is True
        assert instagram_deleted["deleted_account"] is False

        tiktok_deleted = proxy_pool.delete_account_platform(account_id, "tiktok")
        assert tiktok_deleted["deleted_account"] is True
        assert not any(item["id"] == account_id for item in tiktok_deleted["accounts"])


def main() -> None:
    test_duplicate_exit_ip_is_terminal_until_manual_recheck()
    test_existing_duplicate_error_is_migrated_without_retry()
    test_delete_pool_preserves_archived_history_and_releases_port()
    test_delete_bound_pool_unbinds_account_until_explicit_rebind()
    test_direct_pool_recovers_after_successful_recheck()
    test_semidynamic_pool_rebinds_changed_ip_on_check()
    test_proxy_checks_query_geo_by_observed_ip()
    test_geo_failure_clears_stale_region_without_failing_ip_check()
    test_public_geo_lookup_sends_no_mihomo_credentials()
    test_background_recheck_rebinds_semidynamic_ip()
    test_source_uri_change_refreshes_exit_ip_and_account_state()
    test_wait_for_mihomo_node_allows_reload_visibility_delay()
    test_yaml_scalar_quotes_numeric_proxy_names()
    test_stale_mihomo_listener_cleanup_preserves_unmanaged_config()
    test_mihomo_cleanup_preserves_other_environments()
    test_account_state_exposes_instagram_login_without_cookie_value()
    print("proxy pool lifecycle tests passed")


if __name__ == "__main__":
    main()
