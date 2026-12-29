#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import string
import subprocess
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import proxy_pool
from vision_provider import recognize_image
from browser_page_state import (
    BrowserPageBlocked,
    BrowserPageTimeout,
    wait_for_page_state,
)


ROOT = Path.cwd()
PUBLISH_ROOT = ROOT / "videos" / "tiktok_publish"
LOG_ROOT = ROOT / "data" / "tiktok_publish_jobs"
MAX_UPLOAD_BYTES = int(os.getenv("TIKTOK_PUBLISH_MAX_BYTES", str(2 * 1024 * 1024 * 1024)))
TIMEZONE_NAME = os.getenv("TZ", "America/Los_Angeles") or "America/Los_Angeles"
NATIVE_MIN_MINUTES = max(15, int(os.getenv("TIKTOK_NATIVE_SCHEDULE_MIN_MINUTES", "20") or "20"))
DRY_RUN = os.getenv("TIKTOK_PUBLISH_DRY_RUN", "1").strip().lower() in {"1", "true", "yes", "on"}
FINAL_CLICK_ENABLED = os.getenv("TIKTOK_PUBLISH_FINAL_CLICK_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
UPLOAD_TIMEOUT_SECONDS = max(60, int(os.getenv("TIKTOK_PUBLISH_UPLOAD_TIMEOUT_SECONDS", "1800") or "1800"))
ALLOWED_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm"}
EDITABLE_STATUSES = {"draft", "queued", "delayed", "failed", "cancelled", "dry_run", "manual_ready"}
RETRYABLE_STATUSES = {"failed", "product_link_failed", "product_link_review"}
DELETE_BLOCKED_STATUSES = {"preparing", "uploading", "publishing", "scheduled_on_tiktok"}
STATUS_LABELS = {
    "draft": "草稿箱",
    "queued": "待发布",
    "delayed": "延迟等待",
    "preparing": "准备中",
    "uploading": "上传中",
    "publishing": "发布中",
    "published": "已发布",
    "failed": "发布失败",
    "result_uncertain": "结果待确认",
    "product_link_review": "商品绑定待确认",
    "product_link_failed": "商品未绑定成功",
    "cancelled": "已取消",
    "scheduled_on_tiktok": "TikTok已排程",
    "dry_run": "演练完成",
    "manual_ready": "等待手动发布",
}

SAFE_POPUP_BUTTONS = {
    "allow": "allow",
    "cancel": "cancel",
    "close": "close",
    "got it": "got it",
    "later": "later",
    "maybe later": "maybe later",
    "not now": "not now",
    "skip": "skip",
}

SAFE_PAGE_RECOVERY_BUTTONS = {
    **SAFE_POPUP_BUTTONS,
    "continue": "continue",
    "discard": "discard",
    "reload": "reload",
    "retry": "retry",
}

_worker_started = False
_worker_lock = threading.Lock()
_active_jobs: set[str] = set()


class ManualReviewRequired(RuntimeError):
    pass


class ProductLinkReviewRequired(RuntimeError):
    pass


class ProductLinkUnavailable(RuntimeError):
    pass


class ManualPublishReady(RuntimeError):
    pass


class ResultUncertain(RuntimeError):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _utc_now()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_schedule(value: Any) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        return _utc_now()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("发布时间格式无效") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(TIMEZONE_NAME))
    return parsed.astimezone(timezone.utc)


def _normalize_native_schedule(value: datetime) -> datetime:
    normalized = value.astimezone(timezone.utc).replace(second=0, microsecond=0)
    remainder = normalized.minute % 5
    if remainder:
        normalized += timedelta(minutes=5 - remainder)
    return normalized


def _clean_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _clean_product_link(value: Any) -> str:
    return _clean_text(value, 2000)


def _clean_linked_product_name(value: str) -> str:
    # Common marks like + and ＋ fall outside Unicode's punctuation categories.
    fullwidth_punctuation = "".join(chr(ord(char) + 0xFEE0) for char in string.punctuation)
    separators = string.punctuation + fullwidth_punctuation + "°¥￥"
    name = "".join(
        " " if char in separators or unicodedata.category(char).startswith("P") else char
        for char in value
    )
    # Match the input's 30 UTF-16 code unit limit without splitting a character.
    collapsed = " ".join(name.split())
    return collapsed.encode("utf-16-le")[:30 * 2].decode("utf-16-le", errors="ignore").rstrip()


def _row_to_job(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "account_id": row["account_id"],
        "proxy_profile_id": row["proxy_profile_id"],
        "asset_id": row["asset_id"],
        "original_name": row["original_name"],
        "size_bytes": row["size_bytes"],
        "content_type": row["content_type"],
        "description": row["description"],
        "ai_generated": bool(row["ai_generated"]),
        "product_link": row["product_link"],
        "product_link_status": "待绑定" if row["product_link"] else "不添加",
        "keep_observing": bool(row["keep_observing"]),
        "manual_publish": bool(row["manual_publish"]),
        "schedule_mode": row["schedule_mode"],
        "scheduled_at": row["scheduled_at"],
        "status": row["status"],
        "status_label": STATUS_LABELS.get(row["status"], row["status"]),
        "stage": row["stage"],
        "status_detail": row["status_detail"],
        "attempt_count": row["attempt_count"],
        "session_id": row["session_id"],
        "actual_publish_at": row["actual_publish_at"],
        "result_url": row["result_url"],
        "last_error": row["last_error"],
        "preview_url": f"/api/proxy/publish/videos/{row['asset_id']}",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _job_query(where: str = "", params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    sql = (
        "SELECT j.*, a.original_name, a.size_bytes, a.content_type, a.stored_path "
        "FROM publish_jobs j JOIN publish_assets a ON a.id = j.asset_id "
        "WHERE j.deleted_at = '' "
    )
    if where:
        sql += "AND (" + where + ") "
    sql += "ORDER BY j.created_at DESC"
    with proxy_pool.connect() as conn:
        return [_row_to_job(row) for row in conn.execute(sql, params).fetchall()]


def list_jobs(account_id: int) -> dict[str, Any]:
    if not account_id:
        raise ValueError("account_id is required")
    return {"jobs": _job_query("j.account_id = ?", (account_id,)), "timezone": TIMEZONE_NAME, "dry_run": DRY_RUN}


def _validate_schedule(mode: str, scheduled_at: datetime, queued: bool) -> None:
    if mode not in {"server", "tiktok"}:
        raise ValueError("发布模式配置无效")
    if queued and mode == "tiktok" and scheduled_at < _utc_now() + timedelta(minutes=NATIVE_MIN_MINUTES):
        raise ValueError(f"TikTok 定时发布至少需要提前 {NATIVE_MIN_MINUTES} 分钟")


def _resolve_schedule_mode(mode: str, scheduled_at: datetime, queued: bool) -> str:
    if queued and mode == "tiktok" and scheduled_at <= _utc_now():
        return "server"
    return mode


def create_job(form: Any) -> dict[str, Any]:
    account_id = int(form.getfirst("account_id") or 0)
    if not account_id:
        raise ValueError("account_id is required")
    action = _clean_text(form.getfirst("action"), 20) or "queue"
    if action not in {"draft", "queue", "immediate", "manual"}:
        raise ValueError("发布操作无效")
    queued = action != "draft"
    manual_publish = action == "manual"
    keep_observing = action in {"immediate", "manual"}
    requested_session_id = int(form.getfirst("observation_session_id") or 0)
    schedule_mode = "server" if action == "immediate" else "tiktok"
    scheduled_at = _parse_schedule(form.getfirst("scheduled_at"))
    schedule_mode = _resolve_schedule_mode(schedule_mode, scheduled_at, queued)
    if not manual_publish:
        if queued and schedule_mode == "tiktok":
            scheduled_at = _normalize_native_schedule(scheduled_at)
        _validate_schedule(schedule_mode, scheduled_at, queued)
    try:
        file_item = form["video"]
    except KeyError as exc:
        raise ValueError("请选择视频文件") from exc
    if isinstance(file_item, list):
        file_item = file_item[0]
    original_name = Path(str(getattr(file_item, "filename", "") or "")).name
    suffix = Path(original_name).suffix.lower()
    if not original_name or suffix not in ALLOWED_SUFFIXES:
        raise ValueError("仅支持 MP4、MOV、M4V 或 WebM 视频")

    with proxy_pool.connect() as conn:
        account = conn.execute("SELECT * FROM tiktok_accounts WHERE id = ? AND deleted_at = ''", (account_id,)).fetchone()
        if not account:
            raise ValueError("account not found")
        proxy_pool.require_account_proxy_bound(account)
        proxy_profile_id = int(account["proxy_profile_id"])

    asset_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    target_dir = PUBLISH_ROOT / str(account_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{asset_id}{suffix}"
    digest = hashlib.sha256()
    size = 0
    try:
        with target.open("wb") as output:
            while True:
                chunk = file_item.file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise ValueError("视频超过 2GB 上传限制")
                digest.update(chunk)
                output.write(chunk)
        if size <= 0:
            raise ValueError("视频文件为空")
        now = _iso()
        stored_path = target.relative_to(ROOT).as_posix()
        content_type = _clean_text(getattr(file_item, "type", ""), 120) or mimetypes.guess_type(original_name)[0] or "video/mp4"
        with proxy_pool.connect() as conn:
            conn.execute(
                "INSERT INTO publish_assets (id, account_id, original_name, stored_path, content_type, size_bytes, sha256, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (asset_id, account_id, original_name, stored_path, content_type, size, digest.hexdigest(), now),
            )
            conn.execute(
                """
                INSERT INTO publish_jobs (
                    id, account_id, proxy_profile_id, asset_id, description, ai_generated,
                    product_link, keep_observing, manual_publish, schedule_mode, scheduled_at, status, stage, attempt_count, next_attempt_at,
                    session_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, '', ?, ?, ?)
                """,
                (
                    job_id,
                    account_id,
                    proxy_profile_id,
                    asset_id,
                    _clean_text(form.getfirst("description"), 2200),
                    1 if str(form.getfirst("ai_generated") or "").lower() in {"1", "true", "yes", "on"} else 0,
                    _clean_product_link(form.getfirst("product_link")),
                    1 if keep_observing else 0,
                    1 if manual_publish else 0,
                    schedule_mode,
                    _iso(scheduled_at),
                    "queued" if queued else "draft",
                    requested_session_id or None,
                    now,
                    now,
                ),
            )
            conn.commit()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return {"job": _job_query("j.id = ?", (job_id,))[0], **list_jobs(account_id)}


def update_job(payload: dict[str, Any]) -> dict[str, Any]:
    job_id = _clean_text(payload.get("id") or payload.get("job_id"), 80)
    if not job_id:
        raise ValueError("job_id is required")
    with proxy_pool.connect() as conn:
        row = conn.execute("SELECT * FROM publish_jobs WHERE id = ? AND deleted_at = ''", (job_id,)).fetchone()
        if not row:
            raise ValueError("publish job not found")
        account = conn.execute(
            "SELECT * FROM tiktok_accounts WHERE id = ? AND deleted_at = ''",
            (int(row["account_id"]),),
        ).fetchone()
        if not account:
            raise ValueError("account not found")
        proxy_pool.require_account_proxy_bound(account)
        if row["status"] not in EDITABLE_STATUSES:
            raise ValueError("当前任务状态不能编辑")
        scheduled = _parse_schedule(payload.get("scheduled_at") or row["scheduled_at"])
        product_link = _clean_product_link(payload["product_link"]) if "product_link" in payload else str(row["product_link"] or "")
        manual_publish = bool(payload.get("manual_publish"))
        keep_observing = bool(payload["keep_observing"]) if "keep_observing" in payload else bool(row["keep_observing"])
        requested_session_id = (
            int(payload.get("observation_session_id") or 0) or None
            if "observation_session_id" in payload
            else row["session_id"]
        )
        queue = bool(payload.get("queue"))
        mode = "server" if keep_observing else "tiktok"
        mode = _resolve_schedule_mode(mode, scheduled, queue)
        if manual_publish:
            keep_observing = True
            mode = "tiktok"
        else:
            if queue and mode == "tiktok":
                scheduled = _normalize_native_schedule(scheduled)
            _validate_schedule(mode, scheduled, queue)
        status = "queued" if queue else "draft"
        conn.execute(
            "UPDATE publish_jobs SET description = ?, ai_generated = ?, product_link = ?, keep_observing = ?, manual_publish = ?, schedule_mode = ?, scheduled_at = ?, status = ?, stage = '', status_detail = '', attempt_count = 0, next_attempt_at = '', session_id = ?, final_click_at = '', actual_publish_at = '', result_url = '', last_error = '', updated_at = ? WHERE id = ?",
            (
                _clean_text(payload.get("description"), 2200),
                1 if payload.get("ai_generated") else 0,
                product_link,
                1 if keep_observing else 0,
                1 if manual_publish else 0,
                mode,
                _iso(scheduled),
                status,
                requested_session_id,
                _iso(),
                job_id,
            ),
        )
        conn.commit()
        account_id = int(row["account_id"])
    return {"job": _job_query("j.id = ?", (job_id,))[0], **list_jobs(account_id)}


def cancel_job(payload: dict[str, Any]) -> dict[str, Any]:
    job_id = _clean_text(payload.get("id") or payload.get("job_id"), 80)
    with proxy_pool.connect() as conn:
        row = conn.execute("SELECT * FROM publish_jobs WHERE id = ? AND deleted_at = ''", (job_id,)).fetchone()
        if not row:
            raise ValueError("publish job not found")
        if row["status"] not in EDITABLE_STATUSES:
            raise ValueError("只能取消尚未开始的发布任务")
        conn.execute("UPDATE publish_jobs SET status = 'cancelled', stage = '', status_detail = '', updated_at = ? WHERE id = ?", (_iso(), job_id))
        conn.commit()
        account_id = int(row["account_id"])
    return list_jobs(account_id)


def retry_job(payload: dict[str, Any]) -> dict[str, Any]:
    job_id = _clean_text(payload.get("id") or payload.get("job_id"), 80)
    if not job_id:
        raise ValueError("job_id is required")
    with proxy_pool.connect() as conn:
        row = conn.execute("SELECT * FROM publish_jobs WHERE id = ? AND deleted_at = ''", (job_id,)).fetchone()
        if not row:
            raise ValueError("publish job not found")
        account = conn.execute(
            "SELECT * FROM tiktok_accounts WHERE id = ? AND deleted_at = ''",
            (int(row["account_id"]),),
        ).fetchone()
        if not account:
            raise ValueError("account not found")
        proxy_pool.require_account_proxy_bound(account)
        if row["status"] not in RETRYABLE_STATUSES:
            raise ValueError("只有发布失败的任务可以重试")
        video_path(str(row["asset_id"]))
        account_id = int(row["account_id"])
        scheduled = _parse_schedule(row["scheduled_at"])
        now = _utc_now()
        mode = "tiktok"
        if scheduled <= now:
            mode = "server"
            scheduled = now
        else:
            scheduled = _normalize_native_schedule(scheduled)
            _validate_schedule(mode, scheduled, True)
        requested_session_id = int(payload.get("observation_session_id") or 0) or None
        conn.execute(
            """
            UPDATE publish_jobs
            SET keep_observing = ?, manual_publish = 0, schedule_mode = ?, scheduled_at = ?, status = 'queued',
                stage = 'retry_queued', status_detail = '', next_attempt_at = '', session_id = ?, final_click_at = '',
                actual_publish_at = '', result_url = '', last_error = '', updated_at = ?
            WHERE id = ?
            """,
            (1 if requested_session_id else 0, mode, _iso(scheduled), requested_session_id, _iso(now), job_id),
        )
        conn.execute(
            "UPDATE tiktok_accounts SET last_error = '', updated_at = ? WHERE id = ?",
            (_iso(now), account_id),
        )
        conn.commit()
    return {"job": _job_query("j.id = ?", (job_id,))[0], **list_jobs(account_id)}


def delete_job(payload: dict[str, Any]) -> dict[str, Any]:
    job_id = _clean_text(payload.get("id") or payload.get("job_id"), 80)
    if not job_id:
        raise ValueError("job_id is required")
    with proxy_pool.connect() as conn:
        row = conn.execute("SELECT * FROM publish_jobs WHERE id = ? AND deleted_at = ''", (job_id,)).fetchone()
        if not row:
            raise ValueError("publish job not found")
        if row["status"] in DELETE_BLOCKED_STATUSES:
            raise ValueError("运行中或 TikTok 已排程的任务不能删除")
        now = _iso()
        status = "cancelled" if row["status"] in {"draft", "queued", "delayed"} else row["status"]
        conn.execute(
            "UPDATE publish_jobs SET status = ?, stage = '', status_detail = '', deleted_at = ?, updated_at = ? WHERE id = ?",
            (status, now, now, job_id),
        )
        conn.commit()
        account_id = int(row["account_id"])
    return list_jobs(account_id)


def video_path(asset_id: str) -> Path:
    with proxy_pool.connect() as conn:
        row = conn.execute("SELECT stored_path FROM publish_assets WHERE id = ?", (_clean_text(asset_id, 80),)).fetchone()
    if not row:
        raise ValueError("publish video not found")
    path = (ROOT / str(row["stored_path"])).resolve()
    root = PUBLISH_ROOT.resolve()
    if root != path.parent and root not in path.parents:
        raise ValueError("invalid publish video path")
    if not path.is_file():
        raise ValueError("发布视频文件不存在，请重新上传后再重试")
    return path


def runtime_status() -> dict[str, Any]:
    with proxy_pool.connect() as conn:
        counts = {row["status"]: int(row["count"]) for row in conn.execute("SELECT status, COUNT(*) AS count FROM publish_jobs WHERE deleted_at = '' GROUP BY status")}
    with _worker_lock:
        active = sorted(_active_jobs)
    return {
        "worker_started": _worker_started,
        "dry_run": DRY_RUN,
        "final_click_enabled": FINAL_CLICK_ENABLED,
        "timezone": TIMEZONE_NAME,
        "max_automatic_slots": proxy_pool.browser_max_slots(),
        "active_jobs": active,
        "counts": counts,
        "native_schedule_lead_seconds": 0,
        "native_schedule_starts_immediately": True,
    }


def _set_job(job_id: str, status: str, stage: str = "", error: str = "", **values: Any) -> None:
    status_detail = _clean_text(values.pop("status_detail", ""), 500)
    fields = ["status = ?", "stage = ?", "status_detail = ?", "last_error = ?", "updated_at = ?"]
    params: list[Any] = [status, stage, status_detail, _clean_text(error, 2000), _iso()]
    allowed = {"session_id", "final_click_at", "actual_publish_at", "result_url", "next_attempt_at"}
    for key, value in values.items():
        if key in allowed:
            fields.append(f"{key} = ?")
            params.append(value)
    params.append(job_id)
    with proxy_pool.connect() as conn:
        conn.execute(f"UPDATE publish_jobs SET {', '.join(fields)} WHERE id = ?", params)
        conn.commit()


def _update_account(account_id: int, error: str = "", published_at: str = "") -> None:
    with proxy_pool.connect() as conn:
        conn.execute(
            "UPDATE tiktok_accounts SET last_error = ?, last_publish_at = COALESCE(NULLIF(?, ''), last_publish_at), updated_at = ? WHERE id = ?",
            (_clean_text(error, 2000), published_at, _iso(), account_id),
        )
        conn.commit()


def _delay_for_proxy(job_id: str, job: dict[str, Any], error: Exception | str) -> None:
    message = str(error)
    next_attempt_at = _iso(_utc_now() + timedelta(seconds=proxy_pool.PROXY_QUEUE_RECHECK_SECONDS))
    _set_job(job_id, "delayed", "waiting_proxy", message, session_id=None, next_attempt_at=next_attempt_at)
    _update_account(int(job["account_id"]), error=message)
    proxy_pool.schedule_proxy_recheck_for_pending_job(int(job["proxy_profile_id"]), message)


def _delay_for_page(job_id: str, job: dict[str, Any], error: Exception | str) -> None:
    message = str(error)
    _set_job(
        job_id,
        "delayed",
        "waiting_page",
        message,
        session_id=None,
        next_attempt_at=_iso(_utc_now() + timedelta(seconds=60)),
        status_detail="页面加载超时，60 秒后自动重试",
    )
    _update_account(int(job["account_id"]), error=message)


def _first_visible(locators: list[Any]) -> Any | None:
    for locator in locators:
        try:
            count = min(locator.count(), 8)
            for index in range(count):
                item = locator.nth(index)
                if item.is_visible():
                    return item
        except Exception:
            continue
    return None


def _skip_onboarding(page: Any) -> None:
    pattern = re.compile(r"^(skip|skip for now|not now|got it|later|跳过|暂不|稍后|知道了)$", re.I)
    for _ in range(4):
        button = _first_visible([page.get_by_role("button", name=pattern), page.get_by_text(pattern, exact=True)])
        if not button:
            return
        button.click(timeout=3000)
        page.wait_for_timeout(500)


def _dismiss_upload_prompts(page: Any) -> None:
    for _ in range(6):
        got_it = _first_visible([
            page.get_by_role("button", name=re.compile(r"^got it$|^知道了$", re.I)),
        ])
        if not got_it:
            break
        got_it.click(timeout=3000, force=True)
        page.wait_for_timeout(500)

    automatic_checks = _first_visible([
        page.get_by_text(re.compile(r"turn on automatic content checks|开启自动内容检查", re.I)),
    ])
    if automatic_checks:
        cancel = _first_visible([
            page.get_by_role("button", name=re.compile(r"^cancel$|^取消$", re.I)),
        ])
        if cancel:
            cancel.click(timeout=3000)
            page.wait_for_timeout(500)


def _assert_account_ready(page: Any) -> None:
    url = page.url.lower()
    if "/login" in url:
        raise ManualReviewRequired("TikTok 登录已失效，请从观测通道重新登录")
    challenge = _first_visible([
        page.get_by_text(re.compile(r"captcha|verify to continue|security verification|验证码|安全验证", re.I)),
        page.locator("iframe[src*='captcha']"),
    ])
    if challenge:
        raise ManualReviewRequired("TikTok 要求验证码或安全验证，请从观测通道人工处理")


def _set_description(page: Any, description: str) -> None:
    if not description:
        return
    target = _first_visible([
        page.locator("[data-e2e*='caption'] [contenteditable='true']"),
        page.locator(".public-DraftEditor-content[contenteditable='true']"),
        page.locator("[contenteditable='true'][role='combobox']"),
        page.locator("[contenteditable='true'][role='textbox']"),
        page.get_by_label(re.compile(r"description|caption|说明|描述", re.I)),
        page.locator("textarea[placeholder*='caption' i], textarea[placeholder*='description' i]"),
    ])
    if not target:
        raise RuntimeError("未找到 TikTok Studio 的 Description 输入框")

    def current_value() -> str:
        try:
            value = target.input_value()
        except Exception:
            try:
                value = target.inner_text()
            except Exception:
                value = target.text_content()
        return str(value or "").replace("\xa0", " ").strip()

    expected = description.replace("\xa0", " ").strip()

    # TikTok Studio often pre-fills this contenteditable.  `fill()` can report
    # success while the editor keeps that draft text, so clear it explicitly
    # and verify the resulting value instead of silently appending a caption.
    target.click()
    target.press("Control+A")
    target.press("Backspace")
    target.type(description)
    if current_value() == expected:
        return

    # Retry with Playwright's native replacement before failing the job.  The
    # caller will retain the parameter-page screenshot for manual diagnosis.
    target.click()
    target.press("Control+A")
    target.press("Backspace")
    try:
        target.fill(description)
    except Exception as exc:
        raise RuntimeError(f"无法替换 TikTok Studio 的 Description 内容：{exc}") from exc
    if current_value() != expected:
        raise RuntimeError("TikTok Studio 的 Description 未能替换预填内容")


def _set_ai_generated(page: Any, enabled: bool) -> None:
    if not enabled:
        return
    show_more = _first_visible([
        page.get_by_role("button", name=re.compile(r"show more|更多|展开", re.I)),
        page.get_by_text(re.compile(r"^show more$|^显示更多$|^更多设置$", re.I), exact=True),
    ])
    if show_more:
        show_more.click()
        page.wait_for_timeout(500)
    label_pattern = re.compile(r"AI.generated content|AI 生成|人工智能生成", re.I)
    checkbox = _first_visible([
        page.locator("[data-e2e='aigc_container'] input[role='switch']"),
        page.get_by_role("checkbox", name=label_pattern),
        page.get_by_label(label_pattern),
    ])
    if checkbox:
        confirmation = _first_visible([
            page.get_by_text(re.compile(r"labeling AI.generated content|标记 AI 生成内容", re.I)),
        ])
        if not checkbox.is_checked() and not confirmation:
            switch = _first_visible([
                page.locator("[data-e2e='aigc_container'] .Switch__content"),
                page.locator("[data-e2e='aigc_container'] [data-layout='switch-root']"),
            ])
            if switch:
                switch.click(timeout=3000)
            else:
                checkbox.click(timeout=3000, force=True)
            page.wait_for_timeout(300)
            confirmation = _first_visible([
                page.get_by_text(re.compile(r"labeling AI.generated content|标记 AI 生成内容", re.I)),
            ])
        if confirmation:
            turn_on = _first_visible([
                page.get_by_role("button", name=re.compile(r"^turn on$|^开启$", re.I)),
            ])
            if not turn_on:
                raise RuntimeError("未找到 AI-generated content 确认按钮")
            turn_on.click(timeout=3000)
            page.wait_for_timeout(300)
        if not checkbox.is_checked() and checkbox.get_attribute("aria-checked") != "true":
            raise RuntimeError("无法启用 AI-generated content 设置")
        return
    label = _first_visible([page.get_by_text(label_pattern)])
    if not label:
        raise RuntimeError("未找到 AI-generated content 设置")
    label.click()


def _radio_selected(locator: Any) -> bool:
    try:
        if not locator.count():
            return False
        item = locator.first
        try:
            if item.is_checked():
                return True
        except Exception:
            pass
        if str(item.get_attribute("aria-checked") or "").lower() == "true":
            return True
        classes = str(item.get_attribute("class") or "")
        return bool(re.search(r"(?:^|[-_\s])(checked|selected|active)(?:$|[-_\s])", classes, re.I))
    except Exception:
        return False


def _popup_snapshot(page: Any, log_dir: Path, step: str) -> Path:
    target = log_dir / f"parameter-{step}-{int(time.time())}.png"
    page.screenshot(path=str(target), full_page=False)
    return target


def _visible_dialog(page: Any) -> Any | None:
    return _first_visible([
        page.get_by_role("dialog"),
        page.locator("[role='dialog']"),
        page.locator("[aria-modal='true']"),
    ])


def _dialog_details(dialog: Any) -> tuple[str, list[str]]:
    try:
        text = _clean_text(dialog.inner_text(), 2000)
    except Exception:
        text = ""
    buttons: list[str] = []
    try:
        locator = dialog.get_by_role("button")
        for index in range(min(locator.count(), 12)):
            label = _clean_text(locator.nth(index).inner_text(), 80)
            if label:
                buttons.append(label)
    except Exception:
        pass
    return text, buttons


def _vision_popup_decision(snapshot: Path, step: str, dialog_text: str, buttons: list[str]) -> dict[str, Any]:
    prompt = (
        "分析 TikTok Studio 参数页的弹窗。只能返回 JSON："
        '{"action":"click|manual_review","button_text":"","x":0,"y":0,"reason":""}。'
        "仅当弹窗是说明、提示或可安全处理的参数授权时才选择 click；"
        "button_text 必须原样来自候选按钮，x/y 是截图中的按钮中心坐标。"
        "只有弹窗明确询问 scheduled posting storage 时才可选择 Allow。"
        "禁止选择 Post、Publish、Next、Confirm、Delete。"
        f"\n当前步骤：{step}\n弹窗文字：{dialog_text}\n候选按钮：{buttons}"
    )
    content = recognize_image(snapshot, prompt, max_tokens=240, temperature=0, timeout=45)
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return {"action": "manual_review", "reason": "视觉模型未返回 JSON"}
    parsed = json.loads(match.group(0))
    return {
        "action": _clean_text(parsed.get("action"), 40),
        "button_text": _clean_text(parsed.get("button_text"), 80),
        "x": parsed.get("x"),
        "y": parsed.get("y"),
        "reason": _clean_text(parsed.get("reason"), 300),
    }


def _click_popup_coordinate(page: Any, dialog: Any, button_text: str, x: Any, y: Any) -> bool:
    button = _first_visible([
        dialog.get_by_role("button", name=re.compile(rf"^{re.escape(button_text)}$", re.I)),
    ])
    if not button:
        return False
    box = button.bounding_box()
    dialog_box = dialog.bounding_box()
    if not box or not dialog_box:
        return False
    try:
        click_x = float(x)
        click_y = float(y)
    except (TypeError, ValueError):
        click_x = box["x"] + box["width"] / 2
        click_y = box["y"] + box["height"] / 2
    inside_button = box["x"] <= click_x <= box["x"] + box["width"] and box["y"] <= click_y <= box["y"] + box["height"]
    inside_dialog = dialog_box["x"] <= click_x <= dialog_box["x"] + dialog_box["width"] and dialog_box["y"] <= click_y <= dialog_box["y"] + dialog_box["height"]
    if not inside_button or not inside_dialog:
        click_x = box["x"] + box["width"] / 2
        click_y = box["y"] + box["height"] / 2
    page.mouse.click(click_x, click_y)
    page.wait_for_timeout(500)
    return True


def _handle_parameter_popup(page: Any, log_dir: Path, step: str) -> bool:
    dialog = _visible_dialog(page)
    if not dialog:
        return False
    dialog_text, buttons = _dialog_details(dialog)
    snapshot = _popup_snapshot(page, log_dir, step)
    normalized = dialog_text.lower()
    try:
        decision = _vision_popup_decision(snapshot, step, dialog_text, buttons)
    except Exception as exc:
        decision = {"action": "manual_review", "reason": f"视觉模型调用失败：{exc}"}
    known_schedule_permission = "allow your video to be saved for scheduled posting" in normalized
    if known_schedule_permission and not (
        decision.get("action") == "click" and str(decision.get("button_text") or "").strip().lower() == "allow"
    ):
        decision = {
            "source": "known_popup_fallback",
            "action": "click",
            "button_text": "Allow",
            "x": None,
            "y": None,
            "reason": "已确认的 TikTok 定时发布存储授权弹窗",
        }
    (log_dir / f"parameter-{step}-decision.json").write_text(
        json.dumps(decision, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    button_text = str(decision.get("button_text") or "").strip()
    safe_name = SAFE_POPUP_BUTTONS.get(button_text.lower())
    allow_allowed = button_text.lower() != "allow" or known_schedule_permission
    if decision.get("action") == "click" and safe_name and allow_allowed and button_text in buttons:
        if _click_popup_coordinate(page, dialog, button_text, decision.get("x"), decision.get("y")):
            return True
    reason = str(decision.get("reason") or "弹窗不属于可自动处理的安全类型")
    raise ManualReviewRequired(f"参数页出现未识别弹窗，已保留观测通道：{reason}")


def _page_details(page: Any) -> tuple[str, list[str]]:
    try:
        text = _clean_text(page.locator("body").inner_text(timeout=3000), 3000)
    except Exception:
        text = ""
    buttons: list[str] = []
    try:
        locator = page.get_by_role("button")
        for index in range(min(locator.count(), 30)):
            item = locator.nth(index)
            try:
                label = _clean_text(item.inner_text(), 80) if item.is_visible() else ""
            except Exception:
                label = ""
            if label and label not in buttons:
                buttons.append(label)
    except Exception:
        pass
    return text, buttons


def _page_is_blank(page: Any) -> bool:
    text, _buttons = _page_details(page)
    if len(text) >= 40:
        return False
    try:
        controls = page.locator("input, textarea, button, [role='button'], [role='dialog']")
        for index in range(min(controls.count(), 30)):
            if controls.nth(index).is_visible():
                return False
    except Exception:
        pass
    return True


def _vision_page_recovery_decision(
    snapshot: Path,
    step: str,
    page_url: str,
    page_text: str,
    buttons: list[str],
    error: str,
) -> dict[str, Any]:
    prompt = (
        "分析 TikTok Studio 自动发布过程中遇到的异常页面，只返回 JSON："
        '{"action":"reload|click|manual_review","button_text":"","x":0,"y":0,"reason":""}。'
        "页面空白、主体未加载或网络加载明显失败时可以选择 reload；"
        "click 只能选择候选按钮中的 Continue、Discard、Reload、Retry、Cancel、Close、Got it、Later、Not now、Skip；"
        "禁止选择 Post、Publish、Next、Add、Confirm、Delete、Schedule、Now，也禁止提交或发布内容。"
        "不能确定时必须选择 manual_review。"
        f"\n步骤：{step}\nURL：{page_url}\n错误：{error}\n页面文字：{page_text}\n候选按钮：{buttons}"
    )
    content = recognize_image(snapshot, prompt, max_tokens=260, temperature=0, timeout=45)
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return {"action": "manual_review", "reason": "视觉模型未返回 JSON"}
    parsed = json.loads(match.group(0))
    return {
        "action": _clean_text(parsed.get("action"), 40),
        "button_text": _clean_text(parsed.get("button_text"), 80),
        "x": parsed.get("x"),
        "y": parsed.get("y"),
        "reason": _clean_text(parsed.get("reason"), 300),
    }


def _click_safe_page_button(page: Any, button_text: str, x: Any, y: Any) -> bool:
    button = _first_visible([
        page.get_by_role("button", name=re.compile(rf"^{re.escape(button_text)}$", re.I)),
    ])
    if not button:
        return False
    box = button.bounding_box()
    if not box:
        return False
    try:
        click_x = float(x)
        click_y = float(y)
    except (TypeError, ValueError):
        click_x = box["x"] + box["width"] / 2
        click_y = box["y"] + box["height"] / 2
    if not (box["x"] <= click_x <= box["x"] + box["width"] and box["y"] <= click_y <= box["y"] + box["height"]):
        click_x = box["x"] + box["width"] / 2
        click_y = box["y"] + box["height"] / 2
    page.mouse.click(click_x, click_y)
    page.wait_for_timeout(1200)
    return True


def _recover_unexpected_page(page: Any, log_dir: Path, step: str, error: Exception | str) -> bool:
    snapshot = _popup_snapshot(page, log_dir, f"page-{step}")
    page_text, buttons = _page_details(page)
    blank = _page_is_blank(page)
    try:
        decision = _vision_page_recovery_decision(
            snapshot,
            step,
            page.url,
            page_text,
            buttons,
            _clean_text(error, 500),
        )
    except Exception as exc:
        decision = {"action": "manual_review", "reason": f"视觉模型调用失败：{exc}"}
    if blank and decision.get("action") == "manual_review":
        decision = {
            "source": "blank_page_safe_fallback",
            "action": "reload",
            "button_text": "",
            "reason": "截图和 DOM 均显示 TikTok Studio 主体为空，执行一次安全刷新",
        }
    (log_dir / f"page-{step}-decision.json").write_text(
        json.dumps(decision, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    action = str(decision.get("action") or "").strip().lower()
    host = (urlparse(page.url).hostname or "").lower()
    if action == "reload" and (host == "tiktok.com" or host.endswith(".tiktok.com")):
        page.reload(wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
        return True
    button_text = str(decision.get("button_text") or "").strip()
    if (
        action == "click"
        and button_text.lower() in SAFE_PAGE_RECOVERY_BUTTONS
        and button_text in buttons
        and _click_safe_page_button(page, button_text, decision.get("x"), decision.get("y"))
    ):
        return True
    reason = str(decision.get("reason") or "页面不属于可自动恢复的安全类型")
    raise ManualReviewRequired(f"页面异常，已保留观测通道：{reason}")


def _discard_stale_edit(page: Any, log_dir: Path) -> bool:
    notice = _first_visible([
        page.locator("[data-e2e='local_draft_container']"),
        page.get_by_text(
            re.compile(r"video you were editing.*(?:wasn[’']t|was not) saved|continue editing", re.I)
        ),
    ])
    if not notice:
        return False
    discard = _first_visible([
        notice.get_by_role("button", name=re.compile(r"^discard$|^放弃$|^丢弃$", re.I)),
        page.get_by_role("button", name=re.compile(r"^discard$|^放弃$|^丢弃$", re.I)),
    ])
    if not discard:
        raise ManualReviewRequired("检测到未保存的旧视频提示，但没有找到 Discard 按钮")
    page.screenshot(path=str(log_dir / "stale-edit-before-discard.png"), full_page=False)
    discard.click(timeout=5000)
    deadline = time.time() + 6
    confirmation_clicked = False
    while time.time() < deadline:
        discard_confirmation = _first_visible([
            page.get_by_role("dialog").filter(
                has_text=re.compile(r"discard this post\?|will be discarded permanently", re.I)
            ),
        ])
        if discard_confirmation and not confirmation_clicked:
            confirm_discard = _first_visible([
                discard_confirmation.get_by_role(
                    "button", name=re.compile(r"^discard$|^放弃$|^丢弃$", re.I)
                ),
            ])
            if not confirm_discard:
                raise ManualReviewRequired("检测到丢弃旧视频的二次确认，但没有找到确认 Discard 按钮")
            confirm_discard.click(timeout=5000)
            confirmation_clicked = True
        stale_card = _first_visible([page.locator("[data-e2e='local_draft_container']")])
        if not stale_card and not discard_confirmation and time.time() + 2 <= deadline:
            page.wait_for_timeout(2000)
            if not _first_visible([
                page.locator("[data-e2e='local_draft_container']"),
                page.get_by_role("dialog").filter(
                    has_text=re.compile(r"discard this post\?|will be discarded permanently", re.I)
                ),
            ]):
                break
        page.wait_for_timeout(200)
    else:
        raise ManualReviewRequired("旧视频草稿提示未关闭，已保留观测通道")
    page.screenshot(path=str(log_dir / "stale-edit-discarded.png"), full_page=False)
    return True


def _goto_with_proxy_retries(page: Any, target: str) -> Any:
    retryable_markers = (
        "err_connection_closed",
        "err_tunnel_connection_failed",
        "err_proxy_connection_failed",
        "unexpected eof",
        "connection reset",
        "remote end closed",
    )
    attempts = max(1, int(os.getenv("TIKTOK_PROXY_NAVIGATION_ATTEMPTS", "10") or "10"))
    for attempt in range(attempts):
        try:
            return page.goto(target, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            retryable = any(marker in str(exc).lower() for marker in retryable_markers)
            if not retryable or attempt + 1 >= attempts:
                raise
            page.wait_for_timeout(min(2000, 500 * (attempt + 1)))
    raise RuntimeError(f"TikTok 页面无法加载：{target}")


def _ensure_studio_page(page: Any, log_dir: Path, on_status: Any = None) -> None:
    parsed = urlparse(page.url)
    already_in_studio = (parsed.hostname or "").endswith("tiktok.com") and parsed.path.startswith("/tiktokstudio")
    if already_in_studio and not _page_is_blank(page):
        return
    if already_in_studio and _recover_unexpected_page(page, log_dir, "studio-blank", "TikTok Studio 页面主体为空"):
        if not _page_is_blank(page):
            return
    target = "https://www.tiktok.com/tiktokstudio?lang=en"
    for attempt in range(2):
        try:
            _goto_with_proxy_retries(page, target)
            try:
                wait_for_page_state(
                    page,
                    label="TikTok Studio",
                    ready=lambda: not _page_is_blank(page),
                    on_status=on_status,
                    timeout_seconds=60,
                    reload_attempts=1,
                    retry_action=lambda: _goto_with_proxy_retries(page, target),
                    diagnostic_dir=log_dir,
                    diagnostic_step="studio",
                )
                return
            except BrowserPageBlocked as exc:
                raise ManualReviewRequired(str(exc)) from exc
        except Exception as exc:
            if isinstance(exc, BrowserPageTimeout):
                raise
            if attempt == 0 and _recover_unexpected_page(page, log_dir, "studio-navigation", exc):
                if not _page_is_blank(page):
                    return
                continue
            raise ManualReviewRequired(f"TikTok Studio 无法加载，已保留观测通道：{exc}") from exc


def _upload_page_ready(page: Any) -> bool:
    return bool(_first_visible([
        page.locator("input[type='file'][accept*='video']"),
        page.locator("input[type='file']"),
        page.locator("button[data-e2e='select_video_button']"),
        page.get_by_role("button", name=re.compile(r"^select video$|^选择视频$|^上传视频$", re.I)),
        page.get_by_text(re.compile(r"drag and drop|select video to upload|选择视频上传|拖放", re.I)),
    ]))


def _ensure_upload_page(page: Any, log_dir: Path, on_status: Any = None) -> None:
    if "/tiktokstudio/upload" in page.url and _upload_page_ready(page):
        return
    upload_link = _first_visible([
        page.locator("a[href*='/tiktokstudio/upload']"),
        page.get_by_role("link", name=re.compile(r"upload|create|上传|发布", re.I)),
        page.get_by_role("button", name=re.compile(r"upload|create|上传|发布", re.I)),
    ])
    if upload_link:
        upload_link.click(timeout=5000)
        page.wait_for_timeout(500)
    target = "https://www.tiktok.com/tiktokstudio/upload?from=creator_center&tab=video"
    for attempt in range(2):
        try:
            _goto_with_proxy_retries(page, target)
            try:
                wait_for_page_state(
                    page,
                    label="TikTok 上传页",
                    ready=lambda: "/tiktokstudio/upload" in page.url and _upload_page_ready(page),
                    on_status=on_status,
                    timeout_seconds=75,
                    reload_attempts=1,
                    retry_action=lambda: _goto_with_proxy_retries(page, target),
                    diagnostic_dir=log_dir,
                    diagnostic_step="upload-page",
                )
                return
            except BrowserPageBlocked as exc:
                raise ManualReviewRequired(str(exc)) from exc
        except Exception as exc:
            if isinstance(exc, BrowserPageTimeout):
                raise
            if attempt == 0 and _recover_unexpected_page(page, log_dir, "upload-navigation", exc):
                if not _page_is_blank(page):
                    return
                continue
            raise ManualReviewRequired(f"TikTok Studio 上传页无法加载，已保留观测通道：{exc}") from exc


def _run_parameter_step(page: Any, log_dir: Path, step: str, action: Any) -> None:
    try:
        action()
        return
    except ManualReviewRequired:
        raise
    except Exception as first_error:
        _record_publish_error(log_dir, first_error)
        try:
            _popup_snapshot(page, log_dir, f"{step}-error")
        except Exception as diagnostic_error:
            raise ManualReviewRequired(
                f"{step} 参数设置失败：{first_error}；诊断截图不可用：{diagnostic_error}"
            ) from first_error
        if _handle_parameter_popup(page, log_dir, step):
            try:
                action()
                return
            except Exception as retry_error:
                raise ManualReviewRequired(
                    f"{step} 参数设置失败，已保留观测通道：{retry_error}"
                ) from retry_error
        if _recover_unexpected_page(page, log_dir, step, first_error):
            try:
                action()
                return
            except Exception as retry_error:
                raise ManualReviewRequired(
                    f"{step} 页面恢复后参数设置仍失败，已保留观测通道：{retry_error}"
                ) from retry_error
        raise ManualReviewRequired(f"{step} 参数设置失败，已保留观测通道：{first_error}") from first_error


def _select_schedule_radio(page: Any, value: str, label_pattern: re.Pattern[str], log_dir: Path) -> None:
    selector = f"input[name='postSchedule'][value='{value}']"
    input_locator = page.locator(selector)
    role_locator = page.get_by_role("radio", name=label_pattern)
    label_locator = page.locator(f"label:has({selector})")
    state_locators = [input_locator, role_locator, label_locator]
    if any(_radio_selected(locator) for locator in state_locators):
        return
    candidates = [label_locator, role_locator, page.get_by_text(label_pattern, exact=True)]
    if input_locator.count():
        item = input_locator.first
        candidates.extend([
            item.locator("xpath=ancestor::label[1]"),
            item.locator("xpath=.."),
            item.locator("xpath=../.."),
            input_locator,
        ])
    for locator in candidates:
        option = _first_visible([locator])
        if not option:
            continue
        try:
            option.click(timeout=3000)
        except Exception:
            continue
        _handle_parameter_popup(page, log_dir, "schedule")
        for _ in range(10):
            if any(_radio_selected(state) for state in state_locators):
                return
            page.wait_for_timeout(150)
    label = "定时发布" if value == "schedule" else "立即发布"
    raise RuntimeError(f"无法选择 TikTok Studio 的{label}选项")


def _custom_schedule_fields(page: Any) -> tuple[Any | None, Any | None]:
    container = page.locator("[data-e2e='schedule_container']")
    deadline = time.time() + 5
    while time.time() < deadline:
        time_field = None
        date_field = None
        date_picker = container.get_by_role("combobox", name="Select date", exact=True)
        time_picker = container.get_by_role("combobox", name="Select time", exact=True)
        if date_picker.count() and time_picker.count() and date_picker.is_visible() and time_picker.is_visible():
            return time_picker, date_picker
        fields = container.locator("input.TUXTextInputCore-input[readonly]")
        for index in range(fields.count()):
            field = fields.nth(index)
            try:
                if not field.is_visible():
                    continue
                value = field.input_value()
            except Exception:
                continue
            if re.fullmatch(r"\d{2}:\d{2}", value):
                time_field = field
            elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                date_field = field
        if time_field and date_field:
            return time_field, date_field
        page.wait_for_timeout(200)
    return None, None


def _wait_schedule_picker_value(page: Any, field: Any, expected: str) -> None:
    deadline = time.monotonic() + 5
    stable_since = None
    current = ""
    while time.monotonic() < deadline:
        current = field.locator(".Picker__value").inner_text().strip()
        if current == expected:
            stable_since = stable_since or time.monotonic()
            if time.monotonic() - stable_since >= .5:
                return
        else:
            stable_since = None
        page.wait_for_timeout(100)
    raise RuntimeError(f"TikTok 定时设置未生效：期望 {expected}，当前 {current}")


def _select_picker_date(page: Any, field: Any, target: datetime) -> None:
    expected = f"{target.strftime('%b')} {target.day}, {target.year}"
    if field.locator(".Picker__value").inner_text().strip() == expected:
        if field.get_attribute("aria-expanded") == "true":
            field.click(timeout=5000)
        return
    if field.get_attribute("aria-expanded") != "true":
        field.click(timeout=5000)
    calendar = page.locator(".DatePicker__panel:visible")
    calendar.wait_for(state="visible", timeout=5000)
    target_month = (target.year, target.month)
    for _ in range(24):
        month_text = calendar.locator(".DatePicker__titleMonth").inner_text().strip()
        year_text = calendar.locator(".DatePicker__titleYear").inner_text().strip()
        try:
            current = datetime.strptime(f"{month_text} {year_text}", "%B %Y")
        except ValueError as exc:
            raise RuntimeError(f"无法识别 TikTok 日历月份：{month_text} {year_text}") from exc
        current_month = (current.year, current.month)
        if current_month == target_month:
            break
        direction = "Previous month" if current_month > target_month else "Next month"
        calendar.get_by_role("button", name=direction, exact=True).click(timeout=5000)
        page.wait_for_timeout(200)
    else:
        raise RuntimeError("目标日期超出 TikTok 日期选择范围")
    # Adjacent-month cells can have the same day number; never choose those.
    day = calendar.locator("button.DatePicker__day[data-outside='false']").filter(
        has_text=re.compile(rf"^{target.day}$")
    )
    if day.count() != 1 or not day.is_enabled() or day.get_attribute("data-disabled") == "true":
        raise RuntimeError(f"TikTok 日期选择器中没有可选日期 {target:%Y-%m-%d}")
    day.click(timeout=5000)
    _wait_schedule_picker_value(page, field, expected)


def _select_picker_time(page: Any, field: Any, target: datetime) -> None:
    expected = target.strftime("%H:%M")
    if field.locator(".Picker__value").inner_text().strip() != expected:
        if field.get_attribute("aria-expanded") != "true":
            field.click(timeout=5000)
        for label, value in (("Hours", target.strftime("%H")), ("Minutes", target.strftime("%M"))):
            column = page.get_by_role("listbox", name=label, exact=True)
            column.wait_for(state="visible", timeout=5000)
            option = column.get_by_role("option", name=f"{label} {value}", exact=True)
            if option.count() != 1 or not option.is_enabled() or option.get_attribute("data-disabled") == "true":
                raise RuntimeError(f"TikTok 时间选择器中没有可选值 {label} {value}")
            option.scroll_into_view_if_needed()
            option.click(timeout=5000)
            page.wait_for_timeout(150)
    if field.get_attribute("aria-expanded") == "true":
        field.click(timeout=5000)
    _wait_schedule_picker_value(page, field, expected)


def _select_custom_date(page: Any, date_field: Any, target: datetime) -> None:
    if date_field.get_attribute("role") == "combobox":
        _select_picker_date(page, date_field, target)
        return
    expected = target.strftime("%Y-%m-%d")
    if date_field.input_value() == expected:
        return
    date_field.click(timeout=5000)
    calendar = _first_visible([page.locator(".calendar-wrapper")])
    if not calendar:
        raise RuntimeError("TikTok 日期选择器未打开")
    target_month = (target.year, target.month)
    for _ in range(24):
        month_text = calendar.locator(".month-title").inner_text().strip()
        year_text = calendar.locator(".year-title").inner_text().strip()
        try:
            current = datetime.strptime(f"{month_text} {year_text}", "%B %Y")
        except ValueError as exc:
            raise RuntimeError(f"无法识别 TikTok 日历月份：{month_text} {year_text}") from exc
        current_month = (current.year, current.month)
        if current_month == target_month:
            break
        arrows = calendar.locator(".month-header-wrapper .arrow")
        if arrows.count() < 2:
            raise RuntimeError("TikTok 日期选择器缺少月份切换按钮")
        arrows.first.click() if current_month > target_month else arrows.last.click()
        page.wait_for_timeout(200)
    else:
        raise RuntimeError("目标日期超出 TikTok 日期选择范围")
    day = calendar.locator("span.day.valid").filter(has_text=re.compile(rf"^{target.day}$"))
    if not day.count():
        raise RuntimeError(f"TikTok 日期选择器中没有可选日期 {expected}")
    day.first.click(timeout=5000)
    page.wait_for_timeout(200)
    if date_field.input_value() != expected:
        raise RuntimeError(f"TikTok 日期设置未生效：期望 {expected}，当前 {date_field.input_value()}")


def _select_custom_time(page: Any, time_field: Any, target: datetime) -> None:
    if time_field.get_attribute("role") == "combobox":
        _select_picker_time(page, time_field, target)
        return
    expected = target.strftime("%H:%M")
    picker_locator = page.locator(".tiktok-timepicker-time-picker-container")

    def open_picker() -> Any | None:
        for index in range(picker_locator.count()):
            candidate = picker_locator.nth(index)
            try:
                classes = str(candidate.get_attribute("class") or "")
                box = candidate.bounding_box()
                if "tiktok-timepicker-invisible" not in classes and box and box["height"] > 20:
                    return candidate
            except Exception:
                continue
        return None

    picker = open_picker()
    if time_field.input_value() == expected:
        if picker:
            time_field.locator("xpath=..").click(timeout=5000)
            page.wait_for_timeout(150)
        return
    if not picker:
        time_field.locator("xpath=..").click(timeout=5000)
        deadline = time.time() + 3
        while time.time() < deadline and not picker:
            page.wait_for_timeout(100)
            picker = open_picker()
    if not picker:
        raise RuntimeError("TikTok 时间选择器未打开")
    option_lists = picker.locator(".tiktok-timepicker-option-list")
    if option_lists.count() < 2:
        raise RuntimeError("TikTok 时间选择器结构异常")
    values = (target.strftime("%H"), target.strftime("%M"))
    for index, value in enumerate(values):
        option = option_lists.nth(index).locator(".tiktok-timepicker-option-text").filter(
            has_text=re.compile(rf"^{re.escape(value)}$")
        )
        if not option.count():
            raise RuntimeError(f"TikTok 时间选择器中没有可选值 {value}")
        option.first.scroll_into_view_if_needed()
        option.first.click(timeout=5000)
        page.wait_for_timeout(150)
    if open_picker():
        time_field.locator("xpath=..").click(timeout=5000)
        page.wait_for_timeout(150)
    deadline = time.monotonic() + 5
    stable_since = None
    current = ""
    while time.monotonic() < deadline:
        current = time_field.input_value().strip()
        if current == expected:
            stable_since = stable_since or time.monotonic()
            if time.monotonic() - stable_since >= .5:
                return
        else:
            stable_since = None
        page.wait_for_timeout(100)
    raise RuntimeError(f"TikTok 时间设置未生效：期望 {expected}，当前 {current}")


def _set_schedule(page: Any, mode: str, scheduled_at: str, log_dir: Path) -> None:
    if mode == "server":
        _select_schedule_radio(page, "post_now", re.compile(r"^now$|立即|现在", re.I), log_dir)
        return

    _select_schedule_radio(page, "schedule", re.compile(r"^schedule$|定时发布", re.I), log_dir)
    local = _normalize_native_schedule(_parse_schedule(scheduled_at)).astimezone(ZoneInfo(TIMEZONE_NAME))
    date_value = local.strftime("%Y-%m-%d")
    time_value = local.strftime("%H:%M")
    custom_time, custom_date = _custom_schedule_fields(page)
    if custom_time and custom_date:
        _select_custom_date(page, custom_date, local)
        _select_custom_time(page, custom_time, local)
        return
    date_input = None
    time_input = None
    deadline = time.time() + 5
    while time.time() < deadline and (not date_input or not time_input):
        date_input = date_input or _first_visible([
            page.locator("input[type='date']"),
            page.locator("input[placeholder*='MM/DD'], input[placeholder*='YYYY']"),
            page.get_by_label(re.compile(r"date|日期", re.I)),
        ])
        time_input = time_input or _first_visible([
            page.locator("input[type='time']"),
            page.locator("input[placeholder*='HH'], input[placeholder*='hh']"),
            page.get_by_label(re.compile(r"time|时间", re.I)),
        ])
        if not date_input or not time_input:
            page.wait_for_timeout(200)
    if not date_input or not time_input:
        raise RuntimeError("未找到 TikTok 定时发布的日期或时间输入框")
    placeholder = str(date_input.get_attribute("placeholder") or "")
    if date_input.get_attribute("type") != "date" and "/" in placeholder:
        date_value = local.strftime("%m/%d/%Y")
    date_input.fill(date_value)
    time_input.fill(time_value)


def _file_input_selected(file_input: Any) -> bool:
    try:
        return bool(file_input.evaluate("input => Boolean(input.files && input.files.length)", timeout=1000))
    except Exception:
        return False


def _file_input_selection_state(input_handle: Any) -> dict[str, Any]:
    try:
        result = input_handle.evaluate(
            "input => ({ connected: input.isConnected, files: input.files ? input.files.length : 0 })"
        )
        return result if isinstance(result, dict) else {}
    except Exception:
        return {}


def _append_file_input_trace(log_dir: Path, event: str, **details: Any) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    payload = {"at": datetime.now(timezone.utc).isoformat(), "event": event, **details}
    with (log_dir / "file-input-trace.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")


def _cdp_file_input_state(page: Any) -> dict[str, Any]:
    selector = "input[type='file'][accept*='video'], input[type='file']"
    session = None
    try:
        session = page.context.new_cdp_session(page)
        document = session.send("DOM.getDocument", {"depth": 1})
        node_id = int(document["root"]["nodeId"])
        input_node_id = int(session.send("DOM.querySelector", {"nodeId": node_id, "selector": selector}).get("nodeId") or 0)
        state: dict[str, Any] = {"reachable": True, "input_node_id": input_node_id}
        if input_node_id:
            described = session.send("DOM.describeNode", {"nodeId": input_node_id})
            state["backend_node_id"] = int((described.get("node") or {}).get("backendNodeId") or 0)
        evaluated = session.send(
            "Runtime.evaluate",
            {
                "expression": """(() => { const input = document.querySelector("input[type='file'][accept*='video'], input[type='file']"); return input ? { connected: input.isConnected, disabled: input.disabled, accept: input.accept, files: input.files ? input.files.length : -1 } : null; })()""",
                "returnByValue": True,
            },
        )
        state["runtime_value"] = ((evaluated.get("result") or {}).get("value"))
        return state
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}
    finally:
        if session:
            try:
                session.detach()
            except Exception:
                pass


def _video_upload_state(page: Any) -> str:
    if _first_visible([page.get_by_text(re.compile(r"upload failed|couldn't upload|上传失败|处理失败", re.I))]):
        return "failed"
    if _first_visible([page.locator(
        "[data-e2e*='caption'] [contenteditable='true'], "
        ".public-DraftEditor-content[contenteditable='true'], "
        "[contenteditable='true'][role='combobox'], "
        "textarea[placeholder*='description' i]"
    )]):
        return "editor"
    if _first_visible([
        page.locator("button[data-e2e='select_video_button'][data-loading='true']"),
        page.locator(".upload-text-container").filter(has_text=re.compile(r"uploading|processing|上传中|处理中|\d+\s*%", re.I)),
    ]):
        return "uploading"
    inputs = page.locator("input[type='file']")
    if inputs.count() and _file_input_selected(inputs.first):
        return "selected"
    button = _first_visible([page.get_by_role("button", name=re.compile(r"^select video$|^选择视频$", re.I))])
    if inputs.count() and button and button.is_enabled():
        return "idle"
    return "unknown"


def _wait_for_upload_editor(page: Any, log_dir: Path, on_status: Any = None) -> None:
    wait_for_page_state(
        page, label="视频编辑页", ready=lambda: _video_upload_state(page) == "editor",
        failure=lambda: "TikTok Studio 报告视频上传或处理失败" if _video_upload_state(page) == "failed" else "",
        timeout_seconds=UPLOAD_TIMEOUT_SECONDS, reload_attempts=0,
        on_status=on_status, diagnostic_dir=log_dir, diagnostic_step="upload-editor",
    )


def _set_video_file_via_cdp(page: Any, video: Path, file_input: Any, log_dir: Path) -> None:
    """Set the file through Chrome DevTools directly, bypassing Playwright's stalled wrapper."""
    selector = "input[type='file'][accept*='video'], input[type='file']"
    session = None
    started_at = time.monotonic()
    input_handle = file_input.element_handle(timeout=1000)
    try:
        session = page.context.new_cdp_session(page)
        document = session.send("DOM.getDocument", {"depth": 1})
        root_node_id = int(document["root"]["nodeId"])
        node_id = int(session.send(
            "DOM.querySelector", {"nodeId": root_node_id, "selector": selector}
        ).get("nodeId") or 0)
        if not node_id:
            raise RuntimeError("CDP 未找到 TikTok Studio 视频选择控件")
        described = session.send("DOM.describeNode", {"nodeId": node_id})
        backend_node_id = int((described.get("node") or {}).get("backendNodeId") or 0)
        if not backend_node_id:
            raise RuntimeError("CDP 未获取到视频选择控件的 backendNodeId")
        session.send(
            "DOM.setFileInputFiles",
            {"files": [str(video)], "backendNodeId": backend_node_id},
        )
        selection_state: dict[str, Any] = {}
        for _ in range(75):
            selection_state = _file_input_selection_state(input_handle)
            upload_state = _video_upload_state(page)
            if upload_state == "failed":
                raise RuntimeError("TikTok Studio 报告视频上传或处理失败")
            if upload_state in {"selected", "uploading", "editor"}:
                break
            page.wait_for_timeout(200)
        else:
            raise RuntimeError("CDP 返回后未检测到已选文件、上传进度或编辑页")
        _append_file_input_trace(
            log_dir,
            "cdp_direct_injection_succeeded",
            elapsed_seconds=round(time.monotonic() - started_at, 3),
            backend_node_id=backend_node_id,
            selection_state=selection_state,
            upload_state=upload_state,
            cdp_state=_cdp_file_input_state(page),
        )
    finally:
        if session:
            try:
                session.detach()
            except Exception:
                pass


def _set_video_file_via_native_chooser(
    page: Any,
    video: Path,
    display: str,
    file_input: Any,
    log_dir: Path,
) -> None:
    if not display:
        raise RuntimeError("浏览器会话未提供虚拟显示器，无法使用系统文件选择器降级")
    select_button = _first_visible([
        page.locator("button[data-e2e='select_video_button']"),
        page.get_by_role("button", name=re.compile(r"^select video$|^选择视频$", re.I)),
    ])
    if not select_button:
        raise RuntimeError("未找到 TikTok Studio 的选择视频按钮")
    _append_file_input_trace(log_dir, "native_chooser_opening", display=display, video=str(video))
    x11_env = {**os.environ, "DISPLAY": display}

    def xdotool(*args: str, allow_failure: bool = False) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["xdotool", *args],
            env=x11_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode and not allow_failure:
            detail = (result.stderr or result.stdout or "unknown xdotool error").strip()
            raise RuntimeError(f"系统文件选择器操作失败：{detail}")
        return result

    def visible_windows() -> list[str]:
        result = xdotool("search", "--onlyvisible", "--name", ".", allow_failure=True)
        if result.returncode:
            return []
        return [window_id for window_id in result.stdout.split() if window_id]

    before_windows = visible_windows()
    select_button.click(timeout=5000)
    page.wait_for_timeout(1000)
    after_windows = visible_windows()
    chooser_windows = [window_id for window_id in after_windows if window_id not in before_windows]
    _append_file_input_trace(
        log_dir,
        "native_chooser_windows",
        before=before_windows,
        after=after_windows,
        chooser_candidates=chooser_windows,
    )
    if len(chooser_windows) != 1:
        raise RuntimeError(
            "无法唯一定位系统文件选择器窗口"
            f"（打开前={before_windows}，打开后={after_windows}，候选={chooser_windows}）"
        )
    chooser_window = chooser_windows[0]
    focus = xdotool("windowfocus", "--sync", chooser_window, allow_failure=True)
    if focus.returncode:
        detail = (focus.stderr or focus.stdout or "unknown xdotool error").strip()
        raise RuntimeError(f"无法将输入焦点切换到系统文件选择器窗口 {chooser_window}：{detail}")
    _append_file_input_trace(log_dir, "native_chooser_focused", window_id=chooser_window)

    xdotool("key", "--clearmodifiers", "ctrl+l")
    page.wait_for_timeout(300)
    xdotool("type", "--clearmodifiers", "--delay", "10", str(video))
    page.wait_for_timeout(500)
    geometry = xdotool("getwindowgeometry", "--shell", chooser_window).stdout
    dimensions = dict(
        line.split("=", 1) for line in geometry.splitlines() if "=" in line
    )
    width = int(dimensions.get("WIDTH") or 0)
    height = int(dimensions.get("HEIGHT") or 0)
    if width < 400 or height < 300:
        raise RuntimeError(f"系统文件选择器窗口尺寸异常：{geometry.strip()}")
    open_x, open_y = width - 205, height - 100
    xdotool("mousemove", "--window", chooser_window, str(open_x), str(open_y))
    xdotool("click", "1")
    _append_file_input_trace(
        log_dir,
        "native_chooser_open_clicked",
        window_id=chooser_window,
        window_width=width,
        window_height=height,
        click_x=open_x,
        click_y=open_y,
    )
    for _ in range(25):
        if _file_input_selected(file_input):
            _append_file_input_trace(log_dir, "native_chooser_selected", selection_state="files")
            return
        if chooser_window not in visible_windows() and _video_upload_state(page) in {"uploading", "editor"}:
            _append_file_input_trace(
                log_dir,
                "native_chooser_selected",
                selection_state="input_replaced",
            )
            return
        page.wait_for_timeout(200)
    raise RuntimeError("系统文件选择器未将视频选入 TikTok 上传控件")


def _set_video_file(page: Any, video: Path, display: str = "", log_dir: Path | None = None) -> None:
    trace_dir = log_dir or LOG_ROOT
    file_inputs = page.locator("input[type='file'][accept*='video']")
    if not file_inputs.count():
        file_inputs = page.locator("input[type='file']")
    if not file_inputs.count():
        raise RuntimeError("未找到 TikTok Studio 视频选择控件")
    file_input = file_inputs.first
    _append_file_input_trace(
        trace_dir,
        "cdp_direct_injection_start",
        video=str(video),
        video_bytes=video.stat().st_size,
        display=display,
        cdp_state=_cdp_file_input_state(page),
    )
    try:
        _set_video_file_via_cdp(page, video, file_input, trace_dir)
        return
    except Exception as cdp_error:
        cdp_error_message = str(cdp_error)
        _append_file_input_trace(
            trace_dir,
            "cdp_direct_injection_failed",
            error_type=type(cdp_error).__name__,
            error=cdp_error_message,
            cdp_state=_cdp_file_input_state(page),
        )
    upload_state = _video_upload_state(page)
    if upload_state in {"selected", "uploading", "editor"}:
        _append_file_input_trace(trace_dir, "upload_already_started", upload_state=upload_state)
        return
    if upload_state != "idle":
        raise ManualReviewRequired(
            f"上传状态为 {upload_state}，不重复选择文件，请检查观测页面；原始错误：{cdp_error_message}"
        )
    _append_file_input_trace(
        trace_dir,
        "native_chooser_fallback_start",
        video=str(video),
        video_bytes=video.stat().st_size,
        display=display,
        cdp_state=_cdp_file_input_state(page),
    )
    try:
        _set_video_file_via_native_chooser(page, video, display, file_input, trace_dir)
        return
    except Exception as native_error:
        _append_file_input_trace(
            trace_dir,
            "native_chooser_primary_failed",
            error_type=type(native_error).__name__,
            error=str(native_error),
            cdp_state=_cdp_file_input_state(page),
        )
        if _video_upload_state(page) in {"selected", "uploading", "editor"}:
            _append_file_input_trace(trace_dir, "upload_already_started", source="native_chooser")
            return
        raise RuntimeError(
            f"CDP 直接文件注入失败：{cdp_error_message}; 系统文件选择器降级也失败：{native_error}"
        ) from native_error


def _selected_product(product_id: str) -> dict[str, Any]:
    product_id = product_id.strip()
    conn = proxy_pool.connect()
    try:
        row = conn.execute(
            "SELECT product_id, product_name FROM tiktok_products WHERE product_id = ?",
            (product_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        # A job keeps the selected ID even after the product leaves the catalog.
        if re.fullmatch(r"[0-9]{1,120}", product_id):
            return {"product_id": product_id, "product_name": ""}
        raise ProductLinkUnavailable(f"公共商品库中未找到商品 ID：{product_id}")
    return {"product_id": str(row["product_id"]), "product_name": str(row["product_name"])}


def _cancel_product_link(page: Any) -> None:
    cancel = _first_visible([
        page.get_by_role("button", name=re.compile(r"^cancel$|^取消$", re.I)),
    ])
    if cancel:
        cancel.click(timeout=5000)
        page.wait_for_timeout(400)


def _find_product_row(page: Any, product_id: str) -> Any | None:
    dialog = _visible_dialog(page)
    root = dialog if dialog else page
    for selector in ("tr", "[role='row']"):
        rows = root.locator(selector)
        for index in range(min(rows.count(), 80)):
            row = rows.nth(index)
            try:
                if row.is_visible() and re.search(rf"(?<!\d){re.escape(product_id)}(?!\d)", row.inner_text()):
                    return row
            except Exception:
                continue
    return None


def _wait_for_product_row(page: Any, product_id: str, timeout_ms: int = 8000) -> Any | None:
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        row = _find_product_row(page, product_id)
        if row:
            return row
        page.wait_for_timeout(300)
    return None


def _linked_product_labels(page: Any, product_name: str) -> list[Any]:
    # TikTok removes punctuation/spaces from the confirmed display name.
    # Restrict tolerant matching to the actual Add link field, not descriptions.
    field = _product_link_field(page)
    if field:
        normalized = "".join(c for c in product_name.casefold() if c.isalnum())
        matches = []
        for node in field.locator("span, a, [title]").all():
            if not node.is_visible():
                continue
            values = [node.inner_text(), node.get_attribute("title") or ""]
            if normalized and any("".join(c for c in v.casefold() if c.isalnum()) == normalized for v in values):
                matches.append(node)
        if matches:
            return matches
    candidates = page.get_by_text(product_name, exact=True).or_(page.get_by_title(product_name, exact=True)).filter(visible=True)
    return [label for label in candidates.all() if not label.locator(
        "xpath=ancestor-or-self::*[@role='dialog' or @aria-modal='true' or self::dialog "
        "or @contenteditable='true' or self::textarea or self::input]"
    ).count()]


def _wait_for_linked_product(page: Any, product_name: str, timeout_ms: int = 10000, previous_count: int = 0) -> Any | None:
    product_name = product_name.strip()
    if not product_name:
        return None
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        labels = _linked_product_labels(page, product_name)
        if len(labels) > previous_count:
            return labels[-1]
        page.wait_for_timeout(250)
    return None


def _submission_succeeded(page: Any) -> bool:
    try:
        current_url = str(page.url or "")
    except Exception:
        current_url = ""
    parsed = urlparse(current_url)
    if parsed.hostname not in {"www.tiktok.com", "tiktok.com"}:
        return False
    if re.search(r"^/tiktokstudio/(?:content|manage)(?:/|$)", parsed.path, re.I):
        return True
    success = _first_visible([
        page.get_by_text(
            re.compile(
                r"^(?:(?:your\s+)?(?:video|post)\s+(?:has\s+been\s+)?)?"
                r"(?:published|scheduled)(?:\s+successfully)?[.!]?$"
                r"|^(?:视频)?(?:发布成功|已发布|已排程|排程成功|已定时|定时成功|已成功(?:发布|排程|定时))[！。]?$",
                re.I,
            ),
            exact=True,
        ),
    ])
    return bool(success)


def _wait_for_submission_result(page: Any, timeout_seconds: float = 45) -> None:
    deadline = time.monotonic() + timeout_seconds
    confirmation_clicked = False
    while time.monotonic() < deadline:
        confirmation = _first_visible([page.get_by_text(
            re.compile(r"^continue to post\?$|^(?:是否)?继续发布[？?]?$", re.I), exact=True,
        )])
        if confirmation and not confirmation_clicked:
            # Only accept the unfinished-check prompt, not arbitrary warnings.
            panel = confirmation.locator("xpath=ancestor::*[.//button][1]")
            pending = re.search(
                r"still checking your video|before the check is complete|检查尚未完成|检查完成前",
                panel.inner_text() if panel.count() else "", re.I,
            )
            button = panel.get_by_role("button", name=re.compile(r"^post now$|^立即发布$", re.I))
            if not pending or button.count() != 1 or not button.is_visible():
                raise ResultUncertain("TikTok 出现未知发布确认，需人工核对，系统不会自动重发")
            confirmation_clicked = True
            button.click(timeout=5000)
            deadline = time.monotonic() + timeout_seconds
        if _submission_succeeded(page):
            return
        page.wait_for_timeout(250)
    raise ResultUncertain("已点击发布，但未收到明确成功信号，请人工确认，系统不会自动重试")


def _record_publish_error(log_dir: Path, error: Exception) -> None:
    # Diagnostics must never hide the original browser/parameter error.
    try:
        chain = []
        seen = set()
        current = error
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            chain.append({"type": type(current).__name__, "message": str(current)})
            current = current.__cause__ or current.__context__
        (log_dir / "error.json").write_text(json.dumps(chain, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _trigger_product_search(page: Any, search: Any) -> None:
    wrapper = search.locator("xpath=..")
    search_button = _first_visible([
        wrapper.get_by_role("button", name=re.compile(r"search|搜索", re.I)),
        wrapper.locator("button"),
        wrapper.locator("[role='button']"),
        search.locator("xpath=following-sibling::button[1]"),
        search.locator("xpath=following-sibling::*[@role='button'][1]"),
    ])
    if search_button:
        search_button.click(timeout=5000)
    else:
        search.press("Enter")


def _search_product(page: Any, search: Any, query: str, product_id: str, log_dir: Path, label: str) -> Any | None:
    search.fill(query)
    _trigger_product_search(page, search)
    page.wait_for_timeout(1200)
    page.screenshot(path=str(log_dir / f"product-search-{label}.png"), full_page=True)
    return _wait_for_product_row(page, product_id)


def _scan_product_pages(page: Any, product_id: str, log_dir: Path) -> Any | None:
    row = _find_product_row(page, product_id)
    if row:
        return row
    dialog = _visible_dialog(page)
    root = dialog if dialog else page
    page_buttons = root.get_by_role("button", name=re.compile(r"^\d+$"))
    page_numbers: list[int] = []
    for index in range(min(page_buttons.count(), 30)):
        button = page_buttons.nth(index)
        try:
            label = button.inner_text().strip()
            number = int(label)
            if button.is_visible() and 1 <= number <= 30 and number not in page_numbers:
                page_numbers.append(number)
        except Exception:
            continue
    for number in sorted(page_numbers):
        button = _first_visible([
            root.get_by_role("button", name=re.compile(rf"^{number}$")),
        ])
        if not button:
            continue
        try:
            if button.get_attribute("aria-current") == "page":
                continue
        except Exception:
            pass
        button.click(timeout=5000)
        page.wait_for_timeout(1200)
        page.screenshot(path=str(log_dir / f"product-page-{number}.png"), full_page=True)
        row = _wait_for_product_row(page, product_id, 3000)
        if row:
            return row
    return None


def _product_link_field(page: Any) -> Any | None:
    labels = page.get_by_text(re.compile(r"^add link$|^添加链接$", re.I), exact=True)
    for index in range(labels.count()):
        label = labels.nth(index)
        if not label.is_visible():
            continue
        field = label
        # TikTok wraps the label separately from the sibling button. Walk only
        # the small field, never fall back to an unrelated Add elsewhere.
        for _ in range(5):
            field = field.locator("..")
            if field.evaluate("el => ['BODY','HTML','MAIN'].includes(el.tagName)"):
                break
            text = re.sub(r"\s+", " ", field.inner_text()).strip()
            if len(text) > 500 or field.locator("input, textarea, select, [contenteditable='true']").count():
                continue
            buttons = field.get_by_role("button", name=re.compile(r"^[+＋]?\s*(?:add|添加)$", re.I))
            visible = [buttons.nth(i) for i in range(buttons.count()) if buttons.nth(i).is_visible()]
            if len(visible) == 1:
                return field
    return None


def _product_link_field_button(page: Any) -> Any | None:
    field = _product_link_field(page)
    if field:
        return _first_visible([field.get_by_role("button", name=re.compile(r"^[+＋]?\s*(?:add|添加)$", re.I))])
    return None


def _open_product_link(page: Any) -> None:
    if _submission_succeeded(page):
        raise ResultUncertain("商品绑定前出现提交成功提示，需核对平台记录，系统不会重复提交")
    add_link = _first_visible([
        page.locator("button[data-e2e*='add-link' i]"),
        page.get_by_role("button", name=re.compile(r"^add link$|^添加链接$", re.I)),
    ])
    if not add_link:
        add_link = _product_link_field_button(page)
    if not add_link:
        raise ManualReviewRequired("已填写商品信息，但未找到 TikTok Studio 的 Add link 控件")
    panel = _first_visible([page.locator("aside, div.aside").filter(
        has=page.locator("[class*='MusicPanel'], [class*='Timeline__'], [class*='SideModuleRenderBox__']")
    )])
    if panel:
        close = _first_visible([panel.get_by_role("button", name=re.compile(r"^close$|^cancel$|^关闭$|^取消$", re.I))])
        if not close:
            raise ManualReviewRequired("音乐/视频编辑面板遮挡商品入口，未找到明确关闭按钮，请人工关闭后重试")
        close.click(timeout=5000)
        try:
            panel.wait_for(state="hidden", timeout=5000)
        except Exception as exc:
            raise ManualReviewRequired("编辑面板仍未关闭，请人工确认后重试商品绑定") from exc
    add_link.scroll_into_view_if_needed(timeout=3000)
    try:
        add_link.click(timeout=5000, trial=True)
    except Exception as exc:
        raise ManualReviewRequired("商品入口仍被遮挡或未就绪，请人工确认；未强制点击") from exc
    add_link.click(timeout=5000)


def _add_product_link(page: Any, product_id: str, log_dir: Path) -> bool:
    product = _selected_product(product_id)
    if _submission_succeeded(page):
        raise ResultUncertain("商品绑定前出现提交成功提示，需核对平台记录，系统不会重复提交")
    field = _product_link_field(page)
    if field:
        text = re.sub(r"\s+", " ", field.inner_text()).strip()
        if not re.fullmatch(r"(?:add link|添加链接)\s*[+＋]?\s*(?:add|添加)", text, re.I):
            # A display name alone cannot establish product identity.
            linked_ids = set(field.locator("[data-product-id]").evaluate_all(
                "nodes => nodes.map(n => n.getAttribute('data-product-id'))"))
            if linked_ids == {product["product_id"]}:
                return False
            raise ProductLinkReviewRequired("页面已有商品关联，无法确认与目标商品 ID 一致，请核对；未重复添加或提交")
    _open_product_link(page)
    page.wait_for_timeout(800)
    dialog = _first_visible([
        page.get_by_role("dialog"),
        page.get_by_text(re.compile(r"^add link$|^添加链接$", re.I), exact=True),
    ])
    if not dialog:
        raise ManualReviewRequired("已点击 Add link，但未检测到商品绑定弹窗")
    page.screenshot(path=str(log_dir / "product-link-dialog.png"), full_page=True)
    product_list_title = _first_visible([
        page.get_by_text(re.compile(r"^add product links$|^添加商品链接$", re.I), exact=True),
    ])
    if not product_list_title:
        next_button = _first_visible([
            page.get_by_role("button", name=re.compile(r"^next$|^下一步$", re.I)),
        ])
        if not next_button or not next_button.is_enabled():
            _cancel_product_link(page)
            raise ProductLinkUnavailable("Add link 的 Products 步骤未就绪，已取消商品绑定")
        next_button.click(timeout=5000)
        page.wait_for_timeout(900)

    page.screenshot(path=str(log_dir / "product-list-initial.png"), full_page=True)
    row = _find_product_row(page, product["product_id"])
    if not row:
        search = _first_visible([
            page.get_by_placeholder(re.compile(r"search products|搜索商品", re.I)),
            page.locator("input[placeholder*='search products' i]"),
        ])
        if not search:
            row = _scan_product_pages(page, product["product_id"], log_dir)
            if not row:
                _cancel_product_link(page)
                raise ProductLinkUnavailable(
                    f"当前账号没有商品 ID {product['product_id']}，且页面没有搜索框，已遍历分页并取消 Add link"
                )
        else:
            row = _search_product(
                page, search, product["product_id"], product["product_id"], log_dir, "id"
            )
            if not row:
                row = _scan_product_pages(page, product["product_id"], log_dir)
            if not row and product["product_name"]:
                row = _search_product(
                    page, search, product["product_name"], product["product_id"], log_dir, "name"
                )
            if not row:
                search.fill("")
                _trigger_product_search(page, search)
                page.wait_for_timeout(1200)
                row = _scan_product_pages(page, product["product_id"], log_dir)
    if not row:
        page.screenshot(path=str(log_dir / "product-not-found.png"), full_page=True)
        _cancel_product_link(page)
        raise ProductLinkUnavailable(
            f"当前账号搜索及分页均未找到商品 ID {product['product_id']}，已取消 Add link"
        )

    row.scroll_into_view_if_needed(timeout=3000)
    selector = _first_visible([row.locator("input[type='radio']")])
    if selector:
        selector.check(timeout=5000)
    else:
        row.click(timeout=5000)
    page.wait_for_timeout(500)
    next_button = _first_visible([
        page.get_by_role("button", name=re.compile(r"^next$|^下一步$", re.I)),
    ])
    if not next_button or not next_button.is_enabled():
        _cancel_product_link(page)
        raise ProductLinkUnavailable(f"商品 ID {product['product_id']} 未能选中，已取消 Add link")
    page.screenshot(path=str(log_dir / "product-selected.png"), full_page=True)
    next_button.click(timeout=5000)
    product_name_hint = page.get_by_text(
        re.compile(r"product name will appear on your video|商品名称.*视频", re.I)
    )
    try:
        product_name_hint.wait_for(state="visible", timeout=60000)
    except Exception as exc:
        page.screenshot(path=str(log_dir / "product-next-failed.png"), full_page=True)
        if _find_product_row(page, product["product_id"]):
            raise ManualReviewRequired("商品已选中，但 Next 后 60 秒仍停留商品列表，可能仍在加载；请核对，未重复点击 Next") from exc
        if _handle_parameter_popup(page, log_dir, "product-next"):
            try:
                product_name_hint.wait_for(state="visible", timeout=10000)
            except Exception as retry_exc:
                raise ManualReviewRequired("LLM 已处理 Next 后的提示，但仍未进入商品名称确认页") from retry_exc
        else:
            raise ManualReviewRequired("商品已选中，但点击 Next 后未进入商品名称确认页") from exc

    detail_dialog = _visible_dialog(page)
    if not detail_dialog:
        raise ManualReviewRequired("商品名称确认页已出现，但未检测到 Add product links 弹窗")
    product_name_input = _first_visible([
        detail_dialog.get_by_role("textbox"),
        detail_dialog.locator("input:not([type='hidden'])"),
    ])
    if not product_name_input:
        raise ManualReviewRequired("商品名称确认页没有可用的默认商品名称")
    default_name = product_name_input.input_value()
    linked_name = _clean_linked_product_name(default_name)
    if not linked_name:
        raise ManualReviewRequired("商品名称确认页没有可用的默认商品名称")
    if linked_name != default_name:
        product_name_input.fill(linked_name)
    # Identity was checked by product ID; this label only confirms the Add transition.
    previous_count = len(_linked_product_labels(page, linked_name))
    add_button = _first_visible([
        detail_dialog.get_by_role("button", name=re.compile(r"^add$|^添加$", re.I)),
    ])
    if not add_button or not add_button.is_enabled():
        raise ManualReviewRequired("商品名称确认页的 Add 按钮不可用")
    page.screenshot(path=str(log_dir / "product-name-ready.png"), full_page=True)
    add_button.click(timeout=5000)
    try:
        detail_dialog.wait_for(state="hidden", timeout=15000)
    except Exception as exc:
        page.screenshot(path=str(log_dir / "product-add-failed.png"), full_page=True)
        raise ManualReviewRequired("点击 Add 后商品绑定弹窗未关闭") from exc
    product_name = _wait_for_linked_product(page, linked_name, previous_count=previous_count)
    if not product_name:
        if _submission_succeeded(page):
            page.screenshot(path=str(log_dir / "product-link-submission-succeeded.png"), full_page=True)
            return True
        page.screenshot(path=str(log_dir / "product-link-unconfirmed.png"), full_page=True)
        raise ResultUncertain("商品弹窗已关闭，但页面未显示商品或明确提交成功信号，请人工确认，系统不会自动重试")
    page.screenshot(path=str(log_dir / "product-linked.png"), full_page=True)
    return False


def _dismiss_native_dialog(dialog: Any, log_dir: Path) -> None:
    # Explicit handling avoids an unhandled driver auto-dismiss promise when
    # another CDP client or the user has already closed the native dialog.
    try:
        if dialog.type == "beforeunload":
            dialog.accept()
        else:
            dialog.dismiss()
    except Exception as exc:
        with (log_dir / "native-dialog-errors.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"time": _iso(), "error": str(exc)}, ensure_ascii=False) + "\n")


def _wait_for_file_control(page: Any, log_dir: Path, on_status: Any = None) -> None:
    wait_for_page_state(
        page, label="视频选择控件", on_status=on_status,
        ready=lambda: page.locator("input[type='file']").count() > 0 and _upload_page_ready(page),
        timeout_seconds=75, reload_attempts=0,
        diagnostic_dir=log_dir, diagnostic_step="file-control",
    )


def _execute_browser(job: dict[str, Any], session: dict[str, Any]) -> tuple[str, str]:
    from playwright.sync_api import sync_playwright

    log_dir = LOG_ROOT / job["id"] / f"attempt-{job.get('attempt_count', 0)}-{uuid.uuid4().hex[:8]}"
    log_dir.mkdir(parents=True, exist_ok=True)
    video = video_path(job["asset_id"])
    final_clicked = False
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{session['debug_port']}")
        try:
            context = browser.contexts[0]
            context.on("dialog", lambda dialog: _dismiss_native_dialog(dialog, log_dir))
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:
                pass
            page.wait_for_timeout(2000)
            def page_status(status: str, stage: str) -> Any:
                def update(event: dict[str, Any]) -> None:
                    _set_job(
                        job["id"],
                        status,
                        stage,
                        session_id=session["id"],
                        status_detail=event.get("message", ""),
                    )
                return update

            _ensure_studio_page(page, log_dir, page_status("preparing", "loading_studio"))
            _assert_account_ready(page)
            _skip_onboarding(page)
            _ensure_upload_page(page, log_dir, page_status("preparing", "loading_upload_page"))
            _skip_onboarding(page)
            _assert_account_ready(page)
            _discard_stale_edit(page, log_dir)
            _wait_for_file_control(page, log_dir, page_status("preparing", "waiting_file_control"))
            _set_job(job["id"], "uploading", "uploading", session_id=session["id"])
            _set_video_file(page, video, str(session.get("display") or ""), log_dir)
            _wait_for_upload_editor(page, log_dir, page_status("uploading", "loading_editor"))
            _dismiss_upload_prompts(page)
            if job["manual_publish"]:
                page.screenshot(path=str(log_dir / "manual-ready.png"), full_page=True)
                raise ManualPublishReady("视频已上传，等待在 noVNC 中手动填写参数并发布")
            _run_parameter_step(page, log_dir, "description", lambda: _set_description(page, job["description"]))
            _run_parameter_step(page, log_dir, "ai-generated", lambda: _set_ai_generated(page, bool(job["ai_generated"])))
            _run_parameter_step(
                page,
                log_dir,
                "schedule",
                lambda: _set_schedule(page, job["schedule_mode"], job["scheduled_at"], log_dir),
            )
            post_button = _first_visible([
                page.get_by_role("button", name=re.compile(r"^post$|^publish$|^发布$", re.I)),
                page.locator("button[data-e2e*='post']"),
            ])
            if not post_button:
                raise RuntimeError("未找到 TikTok Studio 最终发布按钮")
            def upload_failure() -> str:
                upload_error = _first_visible([
                    page.get_by_text(re.compile(r"upload failed|couldn't upload|上传失败|处理失败", re.I)),
                ])
                return "TikTok Studio 报告视频上传或处理失败" if upload_error else ""

            try:
                wait_for_page_state(
                    page,
                    label="视频上传处理",
                    ready=lambda: bool(post_button.is_enabled()),
                    failure=upload_failure,
                    on_status=page_status("uploading", "processing_video"),
                    timeout_seconds=UPLOAD_TIMEOUT_SECONDS,
                    reload_attempts=0,
                    diagnostic_dir=log_dir,
                    diagnostic_step="video-processing",
                )
            except BrowserPageBlocked as exc:
                raise ManualReviewRequired(str(exc)) from exc
            page.screenshot(path=str(log_dir / "ready-to-publish.png"), full_page=True)
            submitted_during_product_link = False
            if job["product_link"]:
                submitted_during_product_link = _add_product_link(page, str(job["product_link"]), log_dir)
            if submitted_during_product_link:
                _set_job(
                    job["id"],
                    "publishing",
                    "submission_detected",
                    session_id=session["id"],
                    final_click_at=_iso(),
                    status_detail="商品绑定后已检测到 TikTok 提交成功信号",
                )
                return ("scheduled_on_tiktok" if job["schedule_mode"] == "tiktok" else "published"), page.url
            if DRY_RUN or not FINAL_CLICK_ENABLED:
                return "dry_run", page.url
            _set_job(job["id"], "publishing", "final_click", session_id=session["id"], final_click_at=_iso())
            post_button.click()
            final_clicked = True
            _wait_for_submission_result(page)
            return ("scheduled_on_tiktok" if job["schedule_mode"] == "tiktok" else "published"), page.url
        except (ManualReviewRequired, ManualPublishReady, ProductLinkReviewRequired, ProductLinkUnavailable, ResultUncertain) as exc:
            _record_publish_error(log_dir, exc)
            raise
        except Exception as exc:
            _record_publish_error(log_dir, exc)
            if final_clicked:
                raise ResultUncertain(f"最终发布后页面异常：{exc}") from exc
            raise
        finally:
            try:
                current_page = context.pages[0] if context.pages else None
                if current_page:
                    current_page.screenshot(path=str(log_dir / "last-state.png"), full_page=True)
            except Exception:
                pass
            # Leaving the CDP browser alive here lets proxy_pool own process cleanup
            # and preserves the same noVNC channel for manual review when required.


def _run_job(job_id: str) -> None:
    session_id = 0
    keep_for_review = False
    reused_observation = False
    keep_observing = False
    try:
        jobs = _job_query("j.id = ?", (job_id,))
        if not jobs:
            return
        job = jobs[0]
        keep_observing = bool(job.get("keep_observing"))
        requested_session_id = int(job.get("session_id") or 0)
        session = proxy_pool.claim_observation_session_for_job(int(job["account_id"]), requested_session_id, job_id, reuse_idle=True)
        if session is not None:
            reused_observation = True
        else:
            session = proxy_pool.start_automation_session(int(job["account_id"]), job_id)["session"]
        session_id = int(session["id"])
        _set_job(job_id, "preparing", "browser_ready", session_id=session_id)
        status, result_url = _execute_browser(job, session)
        actual = job["scheduled_at"] if status == "scheduled_on_tiktok" else (_iso() if status == "published" else "")
        _set_job(job_id, status, "complete", result_url=result_url, actual_publish_at=actual)
        if status in {"published", "scheduled_on_tiktok"}:
            _update_account(int(job["account_id"]), published_at=actual)
        if status == "dry_run" and session_id:
            keep_for_review = True
            proxy_pool.handoff_automation_session(session_id, "演练已到达最终发布前，保留观测通道")
        elif keep_observing and session_id:
            keep_for_review = True
            proxy_pool.handoff_automation_session(session_id, "立即发布完成，保留观测通道")
    except ProductLinkReviewRequired as exc:
        keep_for_review = True
        _set_job(job_id, "product_link_review", "product_link_review", str(exc), session_id=session_id or None)
        if session_id:
            proxy_pool.handoff_automation_session(session_id, str(exc))
    except ManualPublishReady as exc:
        keep_for_review = True
        _set_job(job_id, "manual_ready", "manual_ready", str(exc), session_id=session_id or None)
        if session_id:
            proxy_pool.handoff_automation_session(session_id, str(exc))
    except ProductLinkUnavailable as exc:
        keep_for_review = True
        _set_job(job_id, "product_link_failed", "product_link_failed", str(exc), session_id=session_id or None)
        _update_account(int(job["account_id"]), error=str(exc))
        if session_id:
            proxy_pool.handoff_automation_session(session_id, str(exc))
    except ManualReviewRequired as exc:
        keep_for_review = True
        _set_job(job_id, "failed", "manual_review", str(exc), session_id=session_id or None)
        _update_account(int(job["account_id"]), error=str(exc))
        if session_id:
            proxy_pool.handoff_automation_session(session_id, str(exc))
    except ResultUncertain as exc:
        keep_for_review = True
        _set_job(job_id, "result_uncertain", "confirm_required", str(exc), session_id=session_id or None)
        _update_account(int(job["account_id"]), error=str(exc))
        if session_id:
            proxy_pool.handoff_automation_session(session_id, str(exc))
    except Exception as exc:
        message = str(exc)
        if any(marker in message for marker in ("槽位已满", "已经处于唤醒状态", "正在执行其他任务", "账号正在唤醒")):
            _set_job(job_id, "delayed", "waiting_slot", message, next_attempt_at=_iso(_utc_now() + timedelta(seconds=30)))
        elif 'job' in locals() and proxy_pool.is_retryable_proxy_error(message):
            _delay_for_proxy(job_id, job, message)
        elif 'job' in locals() and isinstance(exc, BrowserPageTimeout) and int(job.get("attempt_count") or 0) < 3:
            _delay_for_page(job_id, job, message)
        else:
            _set_job(job_id, "failed", "failed", message, session_id=session_id or None)
            if 'job' in locals():
                _update_account(int(job["account_id"]), error=message)
            if session_id and (DRY_RUN or reused_observation or keep_observing):
                keep_for_review = True
                proxy_pool.handoff_automation_session(session_id, f"发布失败，保留观测通道：{message}")
    finally:
        if session_id and reused_observation and not keep_for_review:
            try:
                proxy_pool.release_observation_session_job(session_id, job_id)
            except Exception as exc:
                print(f"Publish observation session release failed for {job_id}: {exc}", flush=True)
        elif session_id and not keep_for_review:
            try:
                proxy_pool.finish_automation_session(session_id)
            except Exception as exc:
                print(f"Publish session cleanup failed for {job_id}: {exc}", flush=True)
        with _worker_lock:
            _active_jobs.discard(job_id)


def _claim_due_jobs() -> list[str]:
    now = _utc_now()
    with _worker_lock:
        capacity = max(0, proxy_pool.browser_max_slots() - len(_active_jobs))
    if capacity <= 0:
        return []
    claimed: list[str] = []
    with proxy_pool.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT p.id, p.account_id FROM publish_jobs p
            WHERE p.status IN ('queued','delayed')
              AND EXISTS (
                  SELECT 1 FROM tiktok_accounts a
                  WHERE a.id = p.account_id AND a.deleted_at = '' AND a.proxy_bound = 1
              )
              AND (p.next_attempt_at = '' OR p.next_attempt_at <= ?)
              AND (p.manual_publish = 1
                OR p.schedule_mode = 'tiktok'
                OR (p.schedule_mode = 'server' AND p.scheduled_at <= ?))
              AND NOT EXISTS (
                  SELECT 1 FROM collect_jobs c
                  WHERE c.account_id = p.account_id
                    AND c.status IN ('preparing','collecting')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM publish_jobs running
                  WHERE running.account_id = p.account_id AND running.deleted_at = ''
                    AND running.status IN ('preparing','uploading','publishing')
              )
            ORDER BY p.scheduled_at ASC LIMIT ?
            """,
            (_iso(now), _iso(now), capacity * 4),
        ).fetchall()
        claimed_accounts: set[int] = set()
        for row in rows:
            account_id = int(row["account_id"])
            if account_id in claimed_accounts or len(claimed) >= capacity:
                continue
            job_id = str(row["id"])
            changed = conn.execute(
                "UPDATE publish_jobs SET status = 'preparing', stage = 'claimed', status_detail = '', attempt_count = attempt_count + 1, next_attempt_at = '', updated_at = ? WHERE id = ? AND status IN ('queued','delayed')",
                (_iso(), job_id),
            ).rowcount
            if changed:
                claimed.append(job_id)
                claimed_accounts.add(account_id)
        conn.commit()
    return claimed


def _recover_interrupted() -> None:
    now = _iso()
    proxy_failures: list[tuple[int, str]] = []
    with proxy_pool.connect() as conn:
        conn.execute(
            "UPDATE publish_jobs SET status = CASE WHEN final_click_at <> '' THEN 'result_uncertain' ELSE 'queued' END, stage = 'recovered', status_detail = '服务器重启，任务状态已恢复', last_error = '服务器重启后恢复任务', session_id = NULL, next_attempt_at = '', updated_at = ? WHERE status IN ('preparing','uploading','publishing')",
            (now,),
        )
        retry_at = _iso(_utc_now() + timedelta(seconds=proxy_pool.PROXY_QUEUE_RECHECK_SECONDS))
        rows = conn.execute(
            "SELECT id, proxy_profile_id, last_error FROM publish_jobs WHERE status = 'failed' AND final_click_at = '' AND deleted_at = ''"
        ).fetchall()
        for row in rows:
            message = str(row["last_error"] or "")
            if not proxy_pool.is_retryable_proxy_error(message):
                continue
            conn.execute(
                "UPDATE publish_jobs SET status = 'delayed', stage = 'waiting_proxy', status_detail = '', session_id = NULL, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                (retry_at, now, row["id"]),
            )
            proxy_failures.append((int(row["proxy_profile_id"]), message))
        conn.commit()
    for pool_id, message in proxy_failures:
        proxy_pool.schedule_proxy_recheck_for_pending_job(pool_id, message)


def _worker_loop() -> None:
    while True:
        try:
            for job_id in _claim_due_jobs():
                with _worker_lock:
                    if job_id in _active_jobs:
                        continue
                    _active_jobs.add(job_id)
                threading.Thread(target=_run_job, args=(job_id,), daemon=True, name=f"tiktok-publish-{job_id[:8]}").start()
        except Exception as exc:
            print(f"TikTok publish scheduler failed: {exc}", flush=True)
        time.sleep(5)


def start_worker() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    PUBLISH_ROOT.mkdir(parents=True, exist_ok=True)
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    with proxy_pool.connect():
        pass
    _recover_interrupted()
    threading.Thread(target=_worker_loop, daemon=True, name="tiktok-publish-scheduler").start()
