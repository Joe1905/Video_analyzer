"""Scan Studio's virtualized content list with an inactivity deadline."""

import asyncio
import time
from collections import deque


IDLE_SECONDS = 120
HEARTBEAT_SECONDS = 2
BOTTOM_SETTLE_SECONDS = 10

# Read the current rows before moving, in the same browser call. A second
# locator call can race with React replacing the virtualized rows.
PROBE = r"""({step, reset}) => {
    const ids = /\/(?:tiktokstudio\/analytics|video)\/(\d{10,})/;
    const links = [...document.querySelectorAll(
        "a[href*='/tiktokstudio/analytics/'], a[href*='/video/']"
    )].filter(link => ids.test(new URL(link.href).pathname));
    const candidates = new Map();
    const rows = new Map();
    for (const link of links) {
        const id = new URL(link.href).pathname.match(ids)[1];
        const direct = new URL(link.href).pathname.includes('/tiktokstudio/analytics/');
        let text = link.innerText.trim();
        let node = link.parentElement;
        for (let depth = 0; node && node !== document.documentElement; depth++, node = node.parentElement) {
            if (node.scrollHeight > node.clientHeight + 20) {
                if (!candidates.has(node)) candidates.set(node, new Set());
                candidates.get(node).add(id);
            }
            if (depth < (direct ? 3 : 6)) {
                const candidate = node.innerText.trim();
                if (direct ? !text && candidate : candidate.length <= 1000 && /^\d{1,2}:\d{2}$/m.test(candidate)) {
                    text = candidate.slice(0, 2000);
                    if (!direct && !rows.has(id)) {
                        rows.set(id, {id, url: new URL('/tiktokstudio/analytics/' + id, location.href).href,
                                      title_hint: text});
                    }
                }
            }
        }
        if (!rows.has(id)) rows.set(id, {
            id, url: direct ? link.href : new URL('/tiktokstudio/analytics/' + id, location.href).href,
            title_hint: text.slice(0, 2000),
        });
    }
    const ranked = [...candidates].sort(([a, aIds], [b, bIds]) =>
        bIds.size - aIds.size || (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
    const root = ranked[0]?.[0] || document.scrollingElement;
    const bounds = root === document.scrollingElement ? {top: 0, bottom: innerHeight} : root.getBoundingClientRect();
    const visible = new Set();
    for (const link of links) {
        const rect = link.getBoundingClientRect();
        if (rect.height && rect.bottom > bounds.top && rect.top < bounds.bottom) {
            visible.add(new URL(link.href).pathname.match(ids)[1]);
        }
    }
    const loading = [...root.querySelectorAll(
        '[aria-busy="true"], [role="progressbar"], [data-testid*="loading"], [class*="spinner" i]'
    )].some(node => {
        const rect = node.getBoundingClientRect();
        return rect.height && rect.bottom > bounds.top && rect.top < bounds.bottom;
    });
    const problem = [...document.querySelectorAll('iframe[src*="captcha"], [role="alert"], button')].some(node => {
        const rect = node.getBoundingClientRect();
        return rect.height && rect.bottom > 0 && rect.top < innerHeight &&
            (node.tagName === "IFRAME" || /^(?:(?:try again|something went wrong|unable to load)\b|加载失败|重试)/i.test(node.innerText.trim()));
    });
    const before = root.scrollTop;
    const height = root.scrollHeight;
    const client = root.clientHeight;
    root.scrollTop = reset ? 0 : before + step;
    return {
        rows: reset ? [] : [...rows.values()],
        viewport: [...visible],
        root: root === document.scrollingElement ? "document" : root.tagName + "." + root.className,
        before, after: root.scrollTop, height, client, loading, problem,
        at_end: root.scrollTop + client >= height - 2,
        on_list: /^\/tiktokstudio\/(?:content|manage)(?:\/|$)/.test(location.pathname),
    };
}"""


async def scan(probe, match, checkpoint, *, target="", pause=0.55, clock=time.monotonic):
    """Return the ordered candidates and how the scan ended.

    The deadline also covers a probe that never returns. Heartbeats publish
    progress and observe cancellation while that browser call is in flight.
    """
    seen = set()
    matches = {}
    positions = {}
    viewports = set()
    events = deque(maxlen=300)
    started = last_progress = clock()
    last_checkpoint = started - HEARTBEAT_SECONDS
    bottom_key = None
    bottom_since = None
    round_number = 0

    def report():
        nonlocal last_checkpoint
        now = clock()
        if now - last_checkpoint < HEARTBEAT_SECONDS:
            return False
        last_checkpoint = now
        return checkpoint(list(matches.values()), round_number, len(seen), now - last_progress)

    reason = "stalled"
    error = ""
    while True:
        if report():
            reason = "cancelled"
            break
        now = clock()
        if now - last_progress >= IDLE_SECONDS:
            if bottom_since is not None and now - bottom_since >= BOTTOM_SETTLE_SECONDS:
                reason = "list_end_reached"
            break
        task = asyncio.create_task(probe(round_number == 0))
        try:
            while not task.done():
                remaining = IDLE_SECONDS - (clock() - last_progress)
                if remaining <= 0:
                    break
                await asyncio.wait({task}, timeout=min(HEARTBEAT_SECONDS, remaining))
                if report():
                    reason = "cancelled"
                    break
            if reason == "cancelled" or not task.done():
                break
            state = task.result()
        except Exception as exc:
            reason, error = "browser_error", str(exc)
            break
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        if not state["on_list"]:
            reason, error = "browser_error", "TikTok Studio 已离开视频列表，请检查账号会话或页面状态"
            break
        now = clock()
        old_size = len(seen)
        for row in state["rows"]:
            seen.add(row["id"])
            source = match(row)
            if source:
                matches.setdefault(source["id"], source)
        if target and target in matches:
            reason = "target_video_found"
            break
        viewport = tuple(state["viewport"])
        root, before, after = state["root"], state["before"], state["after"]
        new_position = before > positions.get(root, before)
        positions[root] = max(before, positions.get(root, before))
        if len(seen) > old_size or (new_position and viewport and viewport not in viewports):
            last_progress = now
        if viewport:
            viewports.add(viewport)

        # A transient bottom during lazy loading is not a terminal page.
        # Allow the full no-progress window for more items, and require a
        # stable, non-loading bottom during its final part.
        key = (root, after, state["height"], state["client"], viewport)
        if state["at_end"] and before == after and viewport and not (state["loading"] or state.get("problem")):
            if key != bottom_key:
                bottom_key, bottom_since = key, now
        else:
            bottom_key = bottom_since = None
        round_number += 1
        events.append({
            "round": round_number, "root": root, "before_px": before, "after_px": after,
            "at_end": state["at_end"], "loading": state["loading"],
            "discovered_videos": len(seen), "idle_seconds": round(now - last_progress, 1),
        })
        idle = now - last_progress
        if idle >= IDLE_SECONDS:
            if bottom_since is not None and now - bottom_since >= BOTTOM_SETTLE_SECONDS:
                reason = "list_end_reached"
            break
        await asyncio.sleep(min(pause, IDLE_SECONDS - idle))
    return {
        "stop_reason": reason,
        "error": error,
        "rounds": round_number,
        "discovered_video_count": len(seen),
        "matched_video_count": len(matches),
        "scroll_events": list(events),
        "videos": list(matches.values()),
    }
