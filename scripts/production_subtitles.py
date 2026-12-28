"""Validate a plain-text subtitle track against its actual local video."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path

from production_auth import WorkbenchError


MAX_CUES = 500
MAX_TEXT_BYTES = 160_000
LEGACY_STYLE = {"layout":"legacy", "x":540, "y":1560, "size":60, "color":"#FFFFFF", "machine_color":"#FFFFFF"}
PORTRAIT_STYLE = {"layout":"portrait", "x":367, "y":913, "size":38, "color":"#FFFFFF", "machine_color":"#FFF1AF"}
LOCAL_MODEL = Path("/workspace/data/model_cache/huggingface/hub/models--Systran--faster-whisper-small/"
                   "snapshots/536b0662742c02347bc0e980a01041f333bce120")
LANGUAGES = {"英语":"en", "西语":"es", "中文":"zh", "普通话":"zh", "法语":"fr"}


def from_manuscript(text):
    # Only use explicitly timed speech. Prose and scene directions are not subtitles.
    lines = re.finditer(r"(?m)^[ \t]*(\d{1,3}(?:\.\d{1,3})?)[ \t]*[–—-][ \t]*(\d{1,3}(?:\.\d{1,3})?)"
                        r"[ \t]*秒[ \t]+([^\n（）「」]{1,60})（(英语|西语|中文|普通话|法语)(?:原声|画外音|译音|播报)?）"
                        r"[ \t]*[：:]?[ \t]*「([^「」\n]+)」[ \t]*$", text)
    cues = []
    for line in lines:
        start, end = (int(Decimal(value) * 1000) for value in line.group(1, 2))
        if not start < end or (cues and start < cues[-1]["end"]) or len(cues) >= MAX_CUES:
            return []
        cues.append({"start":start, "end":end, "language":line[4], "text":line[5],
                     "speaker":"machine" if line[3].strip() == "米黄色机器" else "person",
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


def words(text):
    value = "".join(char for char in unicodedata.normalize("NFKD", text.casefold())
                    if not unicodedata.combining(char))
    return re.findall(r"[^\W_]+", value)


def match_audio(cues, recognized, duration):
    result = []
    last = 0
    for cue in cues:
        wanted = words(cue["text"])
        tokens = recognized.get(LANGUAGES.get(cue["language"]), [])
        options = []
        if len(wanted) >= 2:
            for index in range(len(tokens) - len(wanted) + 1):
                span = tokens[index:index + len(wanted)]
                start, end = span[0][1], span[-1][2]
                if (last <= start < end <= duration and abs(start - cue["start"]) <= 2500
                        and abs(end - cue["end"]) <= 3200
                        and [word[0] for word in span] == wanted and all(word[3] >= .55 for word in span)):
                    options.append((start, end, [[word[1], min(word[2], end)] for word in span]))
        if len(options) == 1:
            start, end, stamps = options[0]
            result.append({**cue, "start":start, "end":end, "timing":"audio", "words":stamps})
            last = end
        else:
            result.append(cue)
            last = max(last, cue["end"])
    # Keep measured cues only where they and the necessary estimates form a sequential timeline.
    for index in range(len(result) - 2, -1, -1):
        if result[index]["timing"] == "audio" and result[index]["end"] > result[index + 1]["start"]:
            result[index] = cues[index]
    return result


def align(video, cues):
    duration = media_duration(video)
    if duration > 120_000:
        raise WorkbenchError("本地对齐支持不超过 120 秒的成片，请使用逐句听校", 422)
    if not all((LOCAL_MODEL / name).is_file() for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")):
        raise WorkbenchError("本地转录模型未就绪，可用脚本预估和逐句听校", 503)
    try:
        reply = subprocess.run([sys.executable, __file__, str(video)],
                               input=json.dumps({"cues":cues, "duration":duration}, ensure_ascii=False).encode("utf-8"),
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=110, check=True,
                               env={**os.environ, "HF_HUB_OFFLINE":"1", "TRANSFORMERS_OFFLINE":"1"})
        result = json.loads(reply.stdout)
    except subprocess.TimeoutExpired as exc:
        raise WorkbenchError("本地音频对齐超时，当前字幕未修改", 504) from exc
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise WorkbenchError("成片无可读音轨或本地识别未完成，可继续逐句听校", 422) from exc
    return {"cues":result, "matched":sum(cue["timing"] == "audio" for cue in result)}


def recognize(video, cues, duration):
    from faster_whisper import WhisperModel

    supported = sorted({LANGUAGES[cue["language"]] for cue in cues if cue["language"] in LANGUAGES})
    if not supported:
        return cues
    recognized = {}
    with tempfile.TemporaryDirectory() as folder:
        wav = Path(folder) / "audio.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-i", video,
                        "-map", "0:a:0", "-ac", "1", "-ar", "16000", str(wav)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=12)
        model = WhisperModel(str(LOCAL_MODEL), device="cpu", compute_type="int8", cpu_threads=4,
                             num_workers=1, local_files_only=True)
        for language in supported:
            segments, _ = model.transcribe(str(wav), language=language, beam_size=1,
                                           condition_on_previous_text=False, word_timestamps=True)
            recognized[language] = [(token, round(word.start * 1000), round(word.end * 1000), word.probability)
                                    for segment in segments for word in (segment.words or []) for token in words(word.word)]
    return match_audio(cues, recognized, duration)


if __name__ == "__main__":
    value = json.load(sys.stdin)
    print(json.dumps(recognize(sys.argv[1], value["cues"], value["duration"]), ensure_ascii=True))
