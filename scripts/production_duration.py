"""Estimate clip length from a manuscript without rewriting it."""

import re
import unicodedata
from decimal import Decimal

import production_happywan as dialogue
from production_auth import WorkbenchError


NUMBER = r"\d{1,4}(?:[.,]\d{1,3})?"
CLOCK = r"(?:\d{1,3}:[0-5]\d|\d{1,3}):[0-5]\d(?:[.,]\d{1,3})?"
SECOND = r"(?:秒(?:钟)?|s(?:ec(?:ond)?s?)?\b|segundos?\b)"
MINUTE = r"(?:分(?:钟)?|m(?:in(?:ute)?s?)?\b|minutos?\b)"
MEASURE = rf"(?:{CLOCK}|{NUMBER}\s*{MINUTE}(?:\s*{NUMBER}\s*{SECOND})?|{NUMBER}(?:\s*{SECOND})?)"
FULL_LABEL = (r"(?:(?:视频|成片|全片)\s*(?:总\s*)?时长|总\s*(?:时长|片长)|全长|"
              r"(?:total|overall|full(?:\s+video)?|(?:video|clip)(?:\s+total)?)\s+(?:duration|run\s*time)|"
              r"duraci[oó]n\s+total)")
GENERAL_LABEL = r"(?:时长|片长|duration|run\s*time|duraci[oó]n)"
VALUE = (rf"(?:约(?:为)?|about|approximately|~)?\s*(?P<duration>{MEASURE})"
         r"(?![\d.,:]\d|\s*(?:岁|%|years?\b))(?=$|\s|[)\]】,.!;。?])")
TOTAL = re.compile(rf"(?<![\w]){FULL_LABEL}\s*(?:为|is\b|[:=])?\s*{VALUE}", re.I)
STANDALONE_TOTAL = re.compile(rf"^{GENERAL_LABEL}\s*(?:[:=]|(?=约|about\b|approximately\b))\s*{VALUE}", re.I)
WRAPPED_TOTAL = re.compile(rf"^(?:\[|【)({FULL_LABEL}|{GENERAL_LABEL})(?:\]|】)\s*[:=]?\s*", re.I)
UNIT_TOTAL = re.compile(rf"^(?:总计|全程|total)\s*[:=]?\s*(?:约|about\b)?\s*"
                        rf"(?P<duration>{CLOCK}|{NUMBER}\s*(?:{MINUTE}(?:\s*{NUMBER}\s*{SECOND})?|{SECOND}))"
                        r"(?=$|\s|[,.;。!])", re.I)
NATURAL_TOTAL = re.compile(rf"^(?:整条|制作|生成|拍摄|a\s+|create\s+(?:a\s+)?|make\s+(?:a\s+)?)?\s*"
                           rf"(?P<duration>{NUMBER})\s*(?:{SECOND}|-second)\s*(?:的)?\s*(?:竖屏|横屏|vertical|portrait|horizontal|landscape)?\s*"
                           r"(?:短片|短视频|视频|成片|video\b|clip\b)", re.I)
RANGE = re.compile(rf"^(?:from\s+|从\s*)?(?:[\[【(]\s*)?(?P<start>{CLOCK}|{NUMBER})\s*(?P<start_unit>{SECOND})?\s*"
                   rf"(?P<separator>-->|→|[-–—~]|至|到|\bto\b)\s*(?P<end>{CLOCK}|{NUMBER})\s*"
                   rf"(?P<unit>{SECOND})?(?=$|[\s\]】)(:,;。|])", re.I)
SCENE = re.compile(r"^(?:镜头|场景|片段|分镜|shot|scene|segment)\s*(?:第\s*)?[\w.-]+(?=\s|[:(\[【])"
                   r"\s*(?:[:]\s*)?", re.I)
TIMELINE = re.compile(r"^(?:连续时间轴|时间轴|镜头时间轴|time\s*line|timecodes?)(?:\s*:\s*|\s*$)", re.I)
TIME_COLUMN = re.compile(r"(?:时间|时间段|时段|区间|time(?:\s+range)?)", re.I)
MARKDOWN_PREFIX = re.compile(r"^(?:#{1,6}\s+|>\s*|[-+*•]\s+|\d{1,3}[.)、]\s+)+")
SPEECH = re.compile(r"^[ \t]*(?:(?:英语|西语|Español|English)[ \t]*[：:]|"
                    r"(?P<role>[\w .'-]{1,25})(?:（(?P<language>英语|西语)[^）]*）)?\s*[：:])\s*(?P<words>.+)$", re.I)
CONVERSATION = re.compile(r"\b(?:I|you|we|me|your|my|hello|hey|please|thanks|yo|tú|usted|ustedes|hola|gracias|quiero|tengo|puedo)\b|[¿¡?]",
                          re.I)


def seconds(text):
    value = Decimal(0)
    for component in text.replace(",", ".").split(":"):
        value = value * 60 + Decimal(component)
    return value


def measure_seconds(text):
    parts = re.fullmatch(rf"(?P<minute>{NUMBER})\s*{MINUTE}(?:\s*(?P<second>{NUMBER})\s*{SECOND})?", text, re.I)
    if parts:
        return seconds(parts["minute"]) * 60 + seconds(parts["second"] or "0")
    return seconds(re.sub(rf"\s*{SECOND}$", "", text, flags=re.I))


def timing_evidence(text):
    totals = set()
    ranges = []
    in_timeline = False
    separate_scene = False
    for raw in unicodedata.normalize("NFKC", text).replace("−", "-").splitlines():
        line = MARKDOWN_PREFIX.sub("", raw.strip()).replace("**", "").replace("__", "")
        line = line.replace("`", "").strip().lstrip("|").strip()
        if not line:
            continue
        first, *cells = [cell.strip() for cell in line.split("|")]
        heading = first.strip("【】[] ") if first.startswith("【") else first
        timeline = TIMELINE.match(heading)
        if timeline or cells and TIME_COLUMN.fullmatch(heading):
            in_timeline = True
            first = heading[timeline.end():] if timeline else ""
            if not first:
                continue
        has_scene = SCENE.match(first)
        separate_scene = separate_scene or bool(has_scene)
        total_line = line if not cells else re.sub(r"\s*\|\s*", ": ", line.strip(" |"), count=1)
        total_line = WRAPPED_TOTAL.sub(r"\1: ", total_line)
        total = TOTAL.search(total_line) or UNIT_TOTAL.match(total_line)
        if not total and not (in_timeline or separate_scene or ranges):
            total = STANDALONE_TOTAL.match(total_line) or NATURAL_TOTAL.match(total_line)
        if total:
            totals.add(measure_seconds(total["duration"]))
        candidate = first[has_scene.end():] if has_scene else first
        if cells and (not candidate or first.isdecimal()):
            candidate = cells[0]
        match = RANGE.match(candidate)
        if not match:
            continue
        is_timestamp = match["separator"] == "-->" or ":" in match["start"] or ":" in match["end"]
        if not (match["unit"] or match["start_unit"] or is_timestamp or in_timeline or has_scene):
            continue
        start, end = seconds(match["start"]), seconds(match["end"])
        ranges.append((start, end, bool(is_timestamp or in_timeline)))
    return totals, ranges


def estimate(text):
    totals, ranges = timing_evidence(text)
    end = max((last for _, last, _ in ranges), default=Decimal(0))
    total = max(totals, default=Decimal(0))
    if len(totals) > 1 or (totals and (total <= 0 or end > total)) or any(start >= last for start, last, _ in ranges):
        return {"kind":"conflict", "seconds":None, "note":"总时长与时间轴矛盾，或时间区间无效，请修正文案"}
    if total:
        return {"kind":"explicit", "seconds":float(total), "note":"文案标注的总时长"}
    if end and (ranges[0][0] == 0 or any(marked for _, _, marked in ranges)):
        starts = [start for start, _, _ in ranges]
        if any(start < prior or start == prior == 0 for prior, start in zip(starts, starts[1:])):
            return {"kind":"unknown", "seconds":None, "note":"未识别到全片时长，时间轴存在重复起点或倒序"}
        return {"kind":"timeline", "seconds":float(end), "note":"时间轴末尾"}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    spoken = Decimal(0)
    for line in lines:
        match = SPEECH.fullmatch(line)
        quoted = re.fullmatch(r'["“「«](.+)["”」»]', line)
        if match:
            phrase = match["words"]
            lang = match["language"] or ("西语" if line.lower().startswith(("西语", "español")) else "")
        elif quoted:
            phrase, lang = quoted[1], ""
        elif CONVERSATION.search(line) and not re.search(r"[:：\[\]【】]", line):
            phrase, lang = line, ""
        else:
            break
        if re.search(r"[\u3400-\u9fff]", phrase) or dialogue.SPELLED.search(phrase):
            break
        rate = dialogue.RATE.get(lang or dialogue.distinct_speech_language(phrase) or "英语")
        spoken += Decimal(len(dialogue.WORD.findall(phrase))) * 60 / rate
    else:
        if spoken:
            return {"kind":"speech", "seconds":float(spoken.quantize(Decimal(".001"))),
                    "note":"对白语速估时（英语 188／西语 223 词每分钟，语种不明确时按 188）"}
    return {"kind":"unknown", "seconds":None, "note":"未识别到可靠的总时长或时间轴"}


def choose(result, supported, manual, mode):
    if mode not in {"auto", "manual"}:
        raise WorkbenchError("时长须选择自动匹配或统一手动", 422)
    if result["kind"] == "conflict":
        raise WorkbenchError(result["note"], 422)
    requested = result["seconds"]
    if result["kind"] in {"explicit", "timeline"} and mode == "manual" and manual < requested:
        raise WorkbenchError(f"所选 {manual} 秒短于文案要求的 {requested:g} 秒", 422)
    if mode == "manual" or requested is None:
        return manual
    duration = min((value for value in supported if value >= requested), default=None)
    if duration is None:
        raise WorkbenchError(f"文案需约 {requested:g} 秒，所选模型上限为 {max(supported)} 秒，请换模型或调整文案", 422)
    return duration
