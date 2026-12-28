"""Extract submitted script cues and validate saved subtitle tracks."""

import json
import re
import subprocess
import unicodedata
from decimal import Decimal, InvalidOperation
from functools import lru_cache

from PIL import ImageFont

from production_auth import WorkbenchError


MAX_CUES = 500
MAX_TEXT_BYTES = 160_000
LEGACY_STYLE = {"layout":"legacy", "x":540, "y":1560, "size":60, "color":"#FFFFFF", "machine_color":"#FFFFFF"}
PORTRAIT_STYLE = {"layout":"portrait", "x":367, "y":913, "size":38, "color":"#FFFFFF", "machine_color":"#FFF1AF"}
TIMECODE = r"(?:\d{1,2}:){0,2}\d{1,3}(?:[.,]\d{1,3})?"
INTERVAL = re.compile(rf"^\s*(?:[-*]\s+)?[【\[]?\s*(?P<start>{TIMECODE})\s*(?:秒|s)?\s*"
                      rf"(?:-->|[-–—~～]|至)\s*(?P<end>{TIMECODE})(?P<unit>\s*(?:秒|s\b))?"
                      r"(?=$|[\s】\]：:])\s*[】\]]?\s*[：:]?\s*", re.I)
VOICE = re.compile(r"[（(](?:墨西哥|拉丁美洲|拉美|卡斯蒂利亚|美式|英式|澳式|美国|英国|西班牙)?\s*"
                   r"(英语|西班牙语|西语|汉语|中文|普通话|法语|英文|西文|English|Español)"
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


def ass_time(ms):
    ticks = (ms + 5) // 10
    return f"{ticks // 360000}:{ticks // 6000 % 60:02}:{ticks // 100 % 60:02}.{ticks % 100:02}"


@lru_cache(maxsize=1)
def caption_font():
    probe = subprocess.run(["fc-match", "-f", "%{family}\n%{file}", "Arial:style=Bold"],
                           capture_output=True, text=True, timeout=5, check=True)
    family, filename = probe.stdout.splitlines()
    return family.split(",")[0], filename


@lru_cache(maxsize=24)
def caption_metrics(size):
    _, filename = caption_font()
    return ImageFont.truetype(filename, size * 2)


def glyph_groups(word):
    group = ""
    for char in word:
        if group and (unicodedata.combining(char) or char in "\ufe0f\u200d" or group.endswith("\u200d")):
            group += char
        else:
            if group:
                yield group
            group = char
    if group:
        yield group


def caption_lines(text, size, limit):
    font = caption_metrics(size)

    @lru_cache(maxsize=256)
    def measured(value):
        left, _, right, _ = font.getbbox(value)
        return max(font.getlength(value), max(0, right) - min(0, left)) / 2 + 5.6

    def atoms(words):
        result = []
        for token in words:
            previous = result[-1][0] if result else ""
            together = (previous.istitle() and token.rstrip(",.!?").istitle()
                        or re.fullmatch(r"\d[\d.,]*", previous) and token.rstrip(",.!?").lower()
                        in {"cm", "mm", "km", "m", "kg", "g", "ml", "lb", "lbs", "oz", "min", "mph", "s", "%", "°", "segundos"})
            if together and measured(previous + " " + token) <= limit:
                result[-1] = (previous + " " + token, result[-1][1])
            elif measured(token) <= limit:
                result.append((token, " "))
            else:
                chunk, prefix = "", " "
                for group in glyph_groups(token):
                    if measured(group) > limit:
                        raise WorkbenchError("字幕中心或字号超出画面可容纳的宽度，请调整后重试。", 422)
                    if chunk and measured(chunk + group) > limit:
                        result.append((chunk, prefix))
                        chunk, prefix = "", ""
                    chunk += group
                if chunk:
                    result.append((chunk, prefix))
        return result

    lines = []
    for paragraph in text.split("\n"):
        pieces = atoms(paragraph.split())
        if not pieces:
            lines.append("")
        offset = 0
        while offset < len(pieces):
            candidates = []
            value = ""
            for index in range(offset, len(pieces)):
                token, prefix = pieces[index]
                value += (prefix if value else "") + token
                width = measured(value)
                if width > limit:
                    break
                pause = 2 if re.search(r"[.!?;:…][”’\")]*$", token) else 1 if token.endswith((",", "–", "—")) else 0
                candidates.append((value, width, index + 1, pause))
            full = candidates[-1]
            if full[2] < len(pieces):
                full = max((candidate for candidate in candidates if candidate[1] >= full[1] * .73),
                           key=lambda candidate: (candidate[3], candidate[2]))
            lines.append(full[0])
            offset = full[2]
    return lines


def balanced_blocks(text, size, limit):
    lines = caption_lines(text, size, limit)
    total = (len(lines) + 1) // 2
    if total > 1 and "\n" not in text:
        # Keep punctuation and continuous phrases together while avoiding a one-word tail.
        halfway = total // 2
        target = halfway / total
        words = list(re.finditer(r"\S+", text))
        candidates = []
        for previous, following in zip(words, words[1:]):
            position = following.start()
            delta = abs(position / len(text) - target)
            if delta > .24:
                continue
            pause = .12 if re.search(r"[,.!?;:…][”’\")]*$", previous[0]) else .08 if re.fullmatch(
                r"in|on|at|near|with|from|and|but|because|en|con|por|para|y|pero|porque", following[0], re.I) else 0
            candidates.append((delta - pause, position))
        for _, position in sorted(candidates)[:16]:
            left, right = text[:position].rstrip(), text[position:]
            if len(caption_lines(left, size, limit)) <= 2 * halfway and len(caption_lines(right, size, limit)) <= 2 * (total - halfway):
                return balanced_blocks(left, size, limit) + balanced_blocks(right, size, limit)
    return ["\n".join(lines[offset:offset + 2]) for offset in range(0, len(lines), 2)]


def format_portrait(cues, styling):
    limit = min(500, 2 * min(styling["x"], 720 - styling["x"])) - 3
    output = []
    for index, cue in enumerate(cues):
        blocks = balanced_blocks(cue["text"], styling["size"], limit)
        start = max(cue["start"], output[-1]["end"] if output else 0)
        end = min(cue["end"], cues[index + 1]["start"]) if index + 1 < len(cues) else cue["end"]
        if end - start < 10 * len(blocks):
            raise WorkbenchError(f"第 {index + 1} 条字幕的时间不足或与下一句重叠，请校时后保存。", 422)
        minimum = min(900, (end - start) // len(blocks))
        weights = [max(1, len(block.replace("\n", ""))) for block in blocks]
        total = sum(weights)
        cursor, used = start, 0
        for number, (block, weight) in enumerate(zip(blocks, weights), 1):
            used += weight
            upper = end - minimum * (len(blocks) - number)
            boundary = max(cursor + minimum, min(upper, start + round((end - start) * used / total)))
            output.append({**cue, "start":cursor, "end":boundary, "text":block, "words":[],
                           "estimated":bool(cue.get("estimated") or len(blocks) > 1 or start != cue["start"] or end != cue["end"]),
                           "split":len(blocks) > 1})
            cursor = boundary
    return output


def ass_track(cues, styling, width, height):
    portrait = styling["layout"] == "portrait"
    if portrait:
        play_x = 720
        play_y = 1280 if abs(width / height - 9 / 16) < .006 else round(720 * height / width)
        x, y = styling["x"], round(styling["y"] * play_y / 1280)
        font, bold, stroke, outline, shadow, align = caption_font()[0], -1, "0F0F0F", 2.5, 0.6, 5
    else:
        scale = min(width / 1080, height / 1920)
        play_x, play_y = round(width / scale), round(height / scale)
        x, y = round(styling["x"] * play_x / 1080), round(styling["y"] * play_y / 1920)
        font, bold, stroke, outline, shadow, align = "Arial Unicode MS", 0, "000000", 4, 0, 2
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {play_x}", f"PlayResY: {play_y}",
             "WrapStyle: 2", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
             "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
             "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, "
             "Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"]
    human = "Human" if portrait else "Caption"
    for name, field in ((human, "color"), ("Machine", "machine_color")):
        color = styling[field]
        bgr = color[5:7] + color[3:5] + color[1:3]
        lines.append(f"Style: {name},{font},{styling['size']},&H00{bgr},&H00FFFFFF,&H00{stroke},&H00{stroke},"
                     f"{bold},0,0,0,100,100,0,0,1,{outline},{shadow},{align},0,0,0,1")
    lines.extend(("", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"))
    for cue in cues:
        speaker = "Machine" if cue["speaker"] == "machine" else human
        start, end = ass_time(cue["start"]), ass_time(cue["end"])
        if start == end:
            end = ass_time(cue["end"] + 10)
        position = rf"{{\an{align}\pos({x},{y})}}"
        text = cue["text"].replace("\\", "\\\u2060").replace("{", r"\{").replace("}", r"\}")
        if portrait:
            lines.append(f"Dialogue: 0,{start},{end},{speaker},,0,0,0,,{position}" + text.replace("\n", r"\N"))
        else:
            rows = text.split("\n")
            for index, row in enumerate(rows):
                bottom = round(y - (len(rows) - index - 1) * styling["size"] * 1.12)
                lines.append(f"Dialogue: 0,{start},{end},{speaker},,0,0,0,," + rf"{{\an2\pos({x},{bottom})}}" + row)
    return "\n".join(lines) + "\n"


def media_layout(source, cues, styling):
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-show_format", "-show_streams",
             "-of", "json", str(source)], capture_output=True, timeout=8, check=True, text=True,
        )
        info = json.loads(probe.stdout)
        stream = next(item for item in info["streams"] if item.get("codec_type") == "video")
        width, height = stream["width"], stream["height"]
        if width <= 0 or height <= 0:
            raise ValueError("Missing frame dimensions")
        rotation = next((side["rotation"] for side in stream.get("side_data_list", []) if "rotation" in side),
                        stream.get("tags", {}).get("rotate", 0))
        if abs(int(rotation)) % 180 == 90:
            width, height = height, width
        duration = Decimal(info["format"]["duration"])
        cues = validate(cues, int(duration * 1000))
        if styling["layout"] == "portrait":
            cues = format_portrait(cues, styling)
        return {"cues":cues, "ass":ass_track(cues, styling, width, height),
                "width":width, "height":height, "duration":float(duration)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration, InvalidOperation) as exc:
        raise WorkbenchError("无法读取成片或字幕字形，请重试。", 422) from exc


def burn_video(source, folder, cues, styling):
    layout = media_layout(source, cues, styling)
    try:
        (folder / "track.ass").write_text(layout["ass"], encoding="utf-8")
        width, height = layout["width"], layout["height"]
        pixel_format = "yuv420p" if width % 2 == 0 and height % 2 == 0 else "yuv444p"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-i", str(source),
             "-map", "0:v:0", "-map", "0:a?", "-vf", "ass=track.ass", "-c:v", "libx264", "-threads", "2",
             "-preset", "veryfast", "-crf", "17", "-pix_fmt", pixel_format, "-c:a", "copy",
             "-movflags", "+faststart", "render.mp4"],
            cwd=folder, capture_output=True, check=True, timeout=min(360, max(90, layout["duration"] * 5)),
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkbenchError("字幕压制超时，可以重试。", 504) from exc
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration, InvalidOperation) as exc:
        raise WorkbenchError("本地字幕压制失败，请重试。原片和已保存字幕均已保留。", 422) from exc
    return folder / "render.mp4"
