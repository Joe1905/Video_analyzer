"""Validate a plain-text subtitle track against its actual local video."""

import subprocess
from decimal import Decimal, InvalidOperation

from production_auth import WorkbenchError


MAX_CUES = 500
MAX_TEXT_BYTES = 160_000


def media_duration(video):
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_entries",
             "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(video)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            timeout=8, check=True, text=True,
        )
        duration = int(Decimal(probe.stdout.strip()) * 1000)
        if duration <= 0:
            raise ValueError("Missing video duration")
        return duration
    except (OSError, subprocess.SubprocessError, InvalidOperation, ValueError, OverflowError) as exc:
        raise WorkbenchError("无法读取成片时长，字幕修改尚未保存", 422) from exc


def validate(cues, duration):
    if not isinstance(cues, list) or len(cues) > MAX_CUES:
        raise WorkbenchError(f"每份成片最多保存 {MAX_CUES} 条字幕", 422)
    result = []
    size = 0
    for index, cue in enumerate(cues, 1):
        if not isinstance(cue, dict):
            raise WorkbenchError(f"第 {index} 条字幕格式无效", 422)
        start, end, text = (cue.get(field) for field in ("start", "end", "text"))
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= duration:
            raise WorkbenchError(f"第 {index} 条字幕须在 0 至 {duration / 1000:g} 秒内，且开始时间早于结束时间", 422)
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise WorkbenchError(f"第 {index} 条字幕需要 1 至 2000 个字符", 422)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        try:
            size += len(text.encode("utf-8"))
        except UnicodeError as exc:
            raise WorkbenchError(f"第 {index} 条字幕包含无效字符", 422) from exc
        if any(ord(char) < 32 and char not in "\n\t" for char in text):
            raise WorkbenchError(f"第 {index} 条字幕包含无效字符", 422)
        result.append({"start":start, "end":end, "text":text})
    if size > MAX_TEXT_BYTES:
        raise WorkbenchError("字幕文字总量超过 160 KB", 422)
    return sorted(result, key=lambda cue: cue["start"])
