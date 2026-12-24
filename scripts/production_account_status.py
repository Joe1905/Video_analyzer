"""Sanitized workbench account observations, separate from generation grants."""

import re
import threading
import time
from datetime import datetime

import production_platforms as platforms
from production_auth import WorkbenchError
from jimeng_preflight import PROFILE_HOMES


CONNECTIONS = {
    "libtv": ("CLI", "只读核验", "LibTV CLI 未提供可核验的单次报价，工作台不能提交"),
    "jimeng": ("CLI", "可查询余额和报价", "当前账号仅提供只读核验"),
    "vidu": ("CLI", "可查询余额和报价", "当前账号仅提供只读核验"),
}
CONNECTED = {"connected", "personal_connected"}
STATES = CONNECTED | {"expired", "unconnected", "disconnected", "unknown", "team_required"}
REFRESH_INTERVAL = 12
STALE_AFTER = 900


class PlatformStatus:
    def __init__(self, root, db, pool):
        self.root = root
        self.db = db
        self.pool = pool
        self.lock = threading.Lock()

    def entries(self, config):
        entries = {}
        for profile in ("1", "2"):
            entries[f"libtv-cli-{profile}"] = ("libtv", profile, False, None)
        for platform, profiles in (("jimeng", PROFILE_HOMES), ("vidu", platforms.VIDU_PROFILE_HOMES)):
            for profile in profiles:
                entries[f"{platform}-{profile}"] = (platform, profile, False, None)
        pending = config.get("platform_status_pending", {})
        if isinstance(pending, dict):
            for platform, numbers in pending.items():
                if platform not in CONNECTIONS or not isinstance(numbers, list):
                    continue
                for number in numbers:
                    if type(number) is int and number > 0:
                        profile = str(number)
                        entries.setdefault(f"{platform}-{profile}", (platform, profile, True, None))
        return entries

    @staticmethod
    def _view(key, entry, snapshot):
        platform, profile, pending, native = entry
        method, capability, reason = CONNECTIONS[platform]
        state = snapshot["state"] if snapshot else "unknown"
        balance = snapshot["balance"] if snapshot else None
        checked = snapshot["checked_at"] if snapshot else None
        balance_at = snapshot["balance_at"] if snapshot else None
        attempt = snapshot["attempted_at"] if snapshot else None
        if native:
            state = native["status"] if native["status"] in STATES and native["status"] != "unknown" else state
            if native["refreshed_at"]:
                verified = datetime.fromisoformat(native["refreshed_at"]).timestamp()
                checked = max(checked or 0, verified)
        if pending:
            state = "unconnected"
            balance = balance_at = None
        stale = bool(checked and (state == "disconnected" or time.time() - checked > STALE_AFTER))
        generation = platform != "libtv" and state == "connected" and not stale
        if state == "connected" and stale and platform != "libtv":
            reason = "账号状态已过时，请刷新后核对"
        if state == "personal_connected":
            reason = "个人账号供他人使用须经 LibTV 书面同意。CLI 无可核验的单次报价，请本人前往官网核价制作。"
        return {"id":key, "label":f"账号 {profile.zfill(2)}", "platform":platform, "method":method,
                "mode":"real", "configured":not pending, "state":state, "balance":balance,
                "checked_at":checked, "balance_at":balance_at, "attempted_at":attempt,
                "stale":stale,
                "capability":capability if state == "connected" or platform == "libtv" else "余额与报价待核验",
                "generation":generation, "reason":"账号未授权，请先登录授权" if state == "unconnected" else
                "官网登录已保留，请从安全入口查看可用空间" if state == "team_required" else
                "授权已过期" if state == "expired" else "接口断连，暂无法核验" if state == "disconnected" else reason}

    def snapshot(self, config):
        with self.db() as conn:
            saved = {row["id"]: row for row in conn.execute("SELECT * FROM platform_account_status")}
        observed = self.entries(config)
        result = []
        for platform, (method, _, _) in CONNECTIONS.items():
            accounts = [self._view(key, entry, saved.get(key)) for key, entry in observed.items() if entry[0] == platform]
            accounts.sort(key=lambda account: (not account["configured"], len(account["label"]), account["label"]))
            result.append({"id":platform, "label":platforms.CONTRACTS[platform]["label"], "method":method,
                           "accounts":accounts, "total":len(accounts),
                           "configured":sum(account["configured"] for account in accounts),
                           "connected":sum(account["state"] in CONNECTED for account in accounts),
                           "unconnected":sum(account["state"] == "unconnected" for account in accounts),
                           "unknown":sum(account["state"] == "unknown" for account in accounts),
                           "simulation":{"label":"模拟账号", "mode":"mock", "state":"mock"}})
        return result

    def refresh_libtv(self, config):
        for profile in ("1", "2"):
            self.refresh(f"libtv-cli-{profile}", config)

    def refresh(self, key, config, *, force=False):
        if not re.fullmatch(r"(libtv-cli|jimeng|vidu)-[0-9]+", key):
            raise WorkbenchError("找不到该账号", 404)
        with self.lock:
            entry = self.entries(config).get(key)
            if entry is None:
                raise WorkbenchError("找不到该账号", 404)
            with self.db() as conn:
                saved = conn.execute("SELECT * FROM platform_account_status WHERE id=?", (key,)).fetchone()
            if not force and saved and time.time() - saved["attempted_at"] < REFRESH_INTERVAL:
                return {**self._view(key, entry, saved), "cached":True}
            platform, profile, pending, _ = entry
            if pending:
                result = {"state":"unconnected"}
            else:
                account = {"platform":platform, "profile":profile, "transport":"cli"}
                if platform == "libtv":
                    account["team_id"] = config.get("libtv_cli", {}).get(profile, {}).get("team_id")
                result = platforms.call(self.root, self.pool, account, "observe")
            state = result.get("state")
            state = state if state in STATES else "disconnected"
            attempt = time.time()
            checked = (saved["checked_at"] if saved else None) if state == "disconnected" else attempt
            balance = platforms.quote_value(result.get("balance"))
            balance_at = attempt if balance is not None else None
            if balance is None and not pending and saved:
                balance, balance_at = saved["balance"], saved["balance_at"]
            snapshot = {"state":state, "balance":balance, "checked_at":checked,
                        "balance_at":balance_at, "attempted_at":attempt}
            with self.db() as conn:
                conn.execute("""INSERT INTO platform_account_status
                                (id,state,balance,checked_at,balance_at,attempted_at)
                                VALUES (:id,:state,:balance,:checked_at,:balance_at,:attempted_at)
                                ON CONFLICT(id) DO UPDATE SET state=excluded.state, balance=excluded.balance,
                                checked_at=excluded.checked_at, balance_at=excluded.balance_at,
                                attempted_at=excluded.attempted_at""", {"id":key, **snapshot})
            return self._view(key, self.entries(config).get(key, entry), snapshot)
