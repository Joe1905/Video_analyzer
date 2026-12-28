"""Estimate clip length from a manuscript without rewriting it."""

import re
from decimal import Decimal

import production_happywan as dialogue
from production_auth import WorkbenchError


MAX_ITEMS = 6
CLOCK = r"(?:\d{1,3}:){0,2}\d{1,4}(?:[.,]\d{1,3})?"
TOTAL = re.compile(rf"(?:总\s*时长|全片时长|成片时长|视频时长|overall\s+duration|total\s+(?:duration|runtime)|duraci[oó]n\s+total"
                   r"|^\s*(?:时长|duration|duraci[oó]n)\s*(?=[:：=]))"
                   rf"\s*[:：=]?\s*(?:约|about\s+)?(?P<duration>{CLOCK})\s*(?:秒|s(?:ec(?:onds?)?)?|segundos?)?",
                   re.I | re.M)
RANGE = re.compile(rf"(?m)^[ \t]*(?:[-*]\s+)?(?:\[|【)?[ \t]*(?P<start>{CLOCK})[ \t]*(?:秒|s)?[ \t]*"
                   rf"(?:-->|[-–—~～]|至|到)[ \t]*(?P<end>{CLOCK})(?P<unit>[ \t]*(?:秒|s\b|segundos?\b))?"
                   r"(?=$|[ \t\]】）(:：,，;；。])", re.I)
SPEECH = re.compile(r"^[ \t]*(?:(?:英语|西语|Español|English)[ \t]*[：:]|"
                    r"(?P<role>[\w .'-]{1,25})(?:（(?P<language>英语|西语)[^）]*）)?\s*[：:])\s*(?P<words>.+)$", re.I)
CONVERSATION = re.compile(r"\b(?:I|you|we|me|your|my|hello|hey|please|thanks|yo|tú|usted|ustedes|hola|gracias|quiero|tengo|puedo)\b|[¿¡?]",
                          re.I)


def seconds(text):
    value = Decimal(0)
    for component in text.replace(",", ".").split(":"):
        value = value * 60 + Decimal(component)
    return value


def estimate(text):
    totals = {seconds(match["duration"]) for match in TOTAL.finditer(text)}
    ranges = [(seconds(match["start"]), seconds(match["end"])) for match in RANGE.finditer(text)
              if match["unit"] or ":" in match["start"] or ":" in match["end"]]
    end = max((last for _, last in ranges), default=Decimal(0))
    total = max(totals, default=Decimal(0))
    if len(totals) > 1 or (totals and (total <= 0 or end > total)) or any(start >= last for start, last in ranges):
        return {"kind":"conflict", "seconds":None, "note":"总时长与时间轴矛盾，或时间区间无效，请修正文案"}
    if total:
        return {"kind":"explicit", "seconds":float(total), "note":"文案标注的总时长"}
    if end:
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
    return {"kind":"unknown", "seconds":None, "note":"没有可核对的时长信息"}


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
    duration = next((value for value in supported if value >= requested), None)
    if duration is None:
        raise WorkbenchError(f"文案需约 {requested:g} 秒，所选模型上限为 {max(supported)} 秒，请换模型或调整文案", 422)
    return duration
