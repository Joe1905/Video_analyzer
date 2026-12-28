"""Extract submitted script cues and validate saved subtitle tracks."""

import re
import subprocess
from decimal import Decimal, InvalidOperation

from production_auth import WorkbenchError


MAX_CUES = 500
MAX_TEXT_BYTES = 160_000
LEGACY_STYLE = {"layout":"legacy", "x":540, "y":1560, "size":60, "color":"#FFFFFF", "machine_color":"#FFFFFF"}
PORTRAIT_STYLE = {"layout":"portrait", "x":367, "y":913, "size":38, "color":"#FFFFFF", "machine_color":"#FFF1AF"}
TIMECODE = r"(?:\d{1,2}:){0,2}\d{1,3}(?:[.,]\d{1,3})?"
INTERVAL = re.compile(rf"^\s*(?:[-*]\s+)?[【\[]?\s*(?P<start>{TIMECODE})\s*(?:秒|s)?\s*"
                      rf"(?:-->|[-–—~～]|至)\s*(?P<end>{TIMECODE})(?P<unit>\s*(?:秒|s\b))?"
                      r"(?=$|[\s】\]：:])\s*[】\]]?\s*[：:]?\s*", re.I)
VOICE = re.compile(r"[（(](英语|西班牙语|西语|汉语|中文|普通话|法语|英文|西文|English|Español)"
                   r"(?:\s*(?:原声|画外音|译音|播报|跟读))?[）)]\s*[：:]?\s*"
                   r"(?:「([^「」]+)」|“([^“”]+)”|\"([^\"]+)\")", re.I)
LANGUAGE_NAMES = {"english":"英语", "英文":"英语", "español":"西语", "西班牙语":"西语", "西文":"西语", "汉语":"中文"}
DEVICE = re.compile(r"(?:^|[\s：:；;。？！])米黄色机器$")


def timestamp(value):
    seconds = Decimal(0)
    for component in value.replace(",", ".").split(":"):
        seconds = seconds * 60 + Decimal(component)
    return int(seconds * 1000)


def from_manuscript(text):
    cues = []
    for line in text.splitlines():
        interval = INTERVAL.match(line)
        if not interval or not (interval["unit"] or ":" in interval["start"] or ":" in interval["end"]):
            continue
        utterance = line[interval.end():]
        voices = list(VOICE.finditer(utterance))
        if not voices:
            continue
        voice = voices[0]
        speaker = utterance[:voice.start()].strip()
        if not speaker:
            continue
        start, end = (timestamp(interval[field]) for field in ("start", "end"))
        if len(voices) != 1 or start >= end or (cues and start < cues[-1]["end"]) or len(cues) >= MAX_CUES:
            return []
        language = voice[1]
        cues.append({"start":start, "end":end, "language":LANGUAGE_NAMES.get(language.casefold(), language),
                     "text":next(part for part in voice.groups()[1:] if part is not None),
                     "speaker":"machine" if DEVICE.search(speaker) else "person",
                     "speaker_checked":False, "timing":"script"})
    return cues


def style(value):
    if value is None:
        return LEGACY_STYLE.copy()
    if not isinstance(value, dict):
        raise WorkbenchError("字幕样式无效", 422)
    layout = value.get("layout", "legacy")
    if layout not in ("legacy", "portrait"):
        raise WorkbenchError("字幕版式无效", 422)
    width, height = (720, 1280) if layout == "portrait" else (1080, 1920)
    result = {"layout":layout}
    for key, low, high in (("x", 0, width), ("y", 0, height), ("size", 18, 160)):
        field = value.get(key)
        if type(field) is not int or not low <= field <= high:
            raise WorkbenchError("字幕位置或字号超出允许范围", 422)
        result[key] = field
    for key, default in (("color", None), ("machine_color", value.get("color") if layout == "legacy" else "#FFF1AF")):
        color = value.get(key, default)
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise WorkbenchError("字幕颜色须为六位十六进制颜色", 422)
        result[key] = color.upper()
    return result


def cue_metadata(cue, start, end, index):
    speaker = cue.get("speaker", "unknown")
    checked = cue.get("speaker_checked", False)
    estimated = cue.get("estimated", False)
    language = cue.get("language", "")
    stamps = cue.get("words", [])
    if (speaker not in ("person", "machine", "unknown") or type(checked) is not bool or type(estimated) is not bool
            or not isinstance(language, str) or len(language) > 32
            or not isinstance(stamps, list) or len(stamps) > 500):
        raise WorkbenchError(f"第 {index} 条字幕的声源、语种或词时码无效", 422)
    last = start
    for pair in stamps:
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(ms) is not int for ms in pair)
                or not last <= pair[0] <= pair[1] <= end):
            raise WorkbenchError(f"第 {index} 条字幕的词时码超出区间", 422)
        last = pair[0]
    return {"speaker":speaker, "speaker_checked":checked and speaker != "unknown", "estimated":estimated,
            "language":language, "words":stamps}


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
        timing = cue.get("timing", "manual")
        if timing not in ("script", "audio", "manual", "imported"):
            raise WorkbenchError(f"第 {index} 条字幕的时码来源无效", 422)
        result.append({"start":start, "end":end, "text":text, "timing":timing, **cue_metadata(cue, start, end, index)})
    if size > MAX_TEXT_BYTES:
        raise WorkbenchError("字幕文字总量超过 160 KB", 422)
    return sorted(result, key=lambda cue: cue["start"])
